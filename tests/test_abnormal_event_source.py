"""验证异常来源筛选与分页、提醒的边界。"""

from datetime import date, datetime
from pathlib import Path
import sqlite3

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.database import initialize_database_schema
from src.enums import AbnormalHandlingStatus
from src.repo.abnormal_event_repo import AbnormalEventRepo
from src.repo.cycle_record_repo import CycleRecordRepo
from src.repo.machine_repo import MachineRepo
from src.service.abnormal_event_service import AbnormalEventService
from src.service.cycle_record_service import CycleRecordService
from src.service.machine_service import MachineService


@pytest.fixture
def event_service(tmp_path: Path) -> AbnormalEventService:
    """准备不同归属、日期和处理状态的真实异常记录。"""
    database_path = tmp_path / "events.sqlite3"
    initialize_database_schema(database_path)
    repository = AbnormalEventRepo(database_path)

    # 写入当天两类系统异常和前后两天的系统异常。
    for number, (machine_id, day) in enumerate([(None, 16), ("", 16), (None, 15), ("", 17)]):
        repository.insert(
            datetime(2026, 10, day).timestamp(), machine_id, None, f"系统异常 {number}"
        )
    repository.set_handling_status(2, AbnormalHandlingStatus.HANDLED, 1)

    # 最后写入机器异常，供全库新增提醒判断使用。
    for machine_id in ["1", "2"]:
        repository.insert(
            datetime(2026, 10, 16).timestamp(), machine_id, None, "机器异常"
        )
    return AbnormalEventService(repository)


@pytest.mark.parametrize(
    "filters, expected_ids",
    [
        ({}, [4, 6, 5, 2, 1, 3]),
        ({"system_only": True}, [4, 2, 1, 3]),
        ({"machine_id": "1"}, [5]),
        (
            {
                "system_only": True,
                "start_date": date(2026, 10, 16),
                "end_date": date(2026, 10, 16),
            },
            [2, 1],
        ),
        (
            {
                "system_only": True,
                "start_date": date(2026, 10, 16),
                "end_date": date(2026, 10, 16),
                "handling_status": AbnormalHandlingStatus.PENDING,
            },
            [1],
        ),
        (
            {
                "system_only": True,
                "start_date": date(2026, 10, 16),
                "end_date": date(2026, 10, 16),
                "handling_status": AbnormalHandlingStatus.HANDLED,
            },
            [2],
        ),
    ],
)
def test_source_queries_share_filter(event_service, filters, expected_ids):
    # 普通查询按时间和编号倒序返回对应归属的记录。
    events = event_service.list_events(**filters)["events"]
    assert [event["abnormal_event_id"] for event in events] == expected_ids

    # 逐页读取与普通查询相同的记录，并核对每页总数。
    page_events = []
    for page_number in range(1, len(expected_ids) + 1):
        result = event_service.list_events(**filters, page=page_number, page_size=1)
        assert result["total"] == len(expected_ids)
        assert result["total_pages"] == len(expected_ids)
        page_events.extend(result["events"])
    assert page_events == events


@pytest.fixture
def event_client(tmp_path: Path, event_service: AbnormalEventService):
    """启动使用临时数据库和正式异常处理器的接口。"""
    database_path = event_service.abnormal_event_repo.database_path
    token = "a" * 32
    application = create_app(
        tmp_path,
        token=token,
        machine_service=MachineService(MachineRepo(database_path)),
        cycle_record_service=CycleRecordService(CycleRecordRepo(database_path)),
        abnormal_event_service=event_service,
    )
    with TestClient(
        application,
        base_url="http://127.0.0.1/api/v1/",
        client=("127.0.0.1", 50000),
        headers={"Authorization": f"Bearer {token}"},
        raise_server_exceptions=False,
    ) as client:
        yield client


def test_source_api_conflicts_and_global_notifications(event_client):
    # 业务查询条件错误和请求类型错误使用各自的状态码。
    endpoint = "abnormal-events"
    response = event_client.get(endpoint + "?system_only=true&machine_id=1")
    assert response.status_code == 400
    assert response.json() == {
        "success": False,
        "message": "系统级异常不能同时指定机器编号。",
        "data": None,
    }
    response = event_client.get(endpoint + "?system_only=invalid")
    assert response.status_code == 422
    assert response.json()["data"]["errors"][0]["field"] == "query.system_only"
    assert event_client.get(endpoint + "?end_date=9999-12-31").status_code == 400

    # 空白机器条件沿用原有归一化规则，系统级筛选命中两种空归属。
    for machine_id in ["", "   "]:
        response = event_client.get(endpoint, params={"system_only": "true", "machine_id": machine_id})
        assert response.status_code == 200
        assert response.json()["data"]["total"] == 4

    # 系统级列表的提醒元数据仍能发现筛选范围之外的机器新增异常。
    result = event_client.get(endpoint + "?system_only=true&after_event_id=4&page_size=1").json()["data"]
    assert result["total"] == 4
    assert result["latest_event_id"] == 6
    assert result["has_new_pending_events"] is True

    # 默认查询保留全部归属，明确关闭系统筛选时仍可指定机器。
    assert event_client.get(endpoint).json()["data"]["total"] == 6
    result = event_client.get(endpoint + "?system_only=false&machine_id=1").json()["data"]
    assert [event["machine_id"] for event in result["events"]] == ["1"]


def test_missing_event_returns_not_found(event_client):
    response = event_client.get("abnormal-events/99")
    assert response.status_code == 404
    assert response.json()["message"] == "未找到异常事件。"

    response = event_client.put("abnormal-events/99/handling", json={"handling_status": "handled"})
    assert response.status_code == 404
    assert response.json()["message"] == "未找到异常事件。"


def test_event_database_failure_uses_global_response(event_client, event_service, monkeypatch, caplog):
    def fail_query(*args, **kwargs):
        raise sqlite3.OperationalError("测试数据库读取故障")

    # 在仓储边界模拟故障，检查 HTTP 响应与日志内容。
    monkeypatch.setattr(event_service.abnormal_event_repo, "get_event_page", fail_query)
    response = event_client.get("abnormal-events", headers={"Origin": "http://localhost:1421"})
    assert response.status_code == 500
    assert response.headers["access-control-allow-origin"] == "http://localhost:1421"
    assert response.json() == {
        "success": False,
        "message": "服务处理失败，请查看本机日志后重试。",
        "data": None,
    }
    assert "sqlite3.OperationalError: 测试数据库读取故障" in caplog.text


def test_filtered_bulk_handling(event_client, event_service):
    repository = event_service.abnormal_event_repo
    occurred = datetime(2026, 10, 16, 12).timestamp()
    first = repository.insert(occurred, "M-8", "belt-81", "测量失败", frequency_meter_serial="FM_%42")
    second = repository.insert(occurred, "M-8", "belt-82", "读数异常", detail="轴承温度高")
    third = repository.insert(occurred, "M-9", "belt-83", "读数异常", detail="轴承温度高")
    endpoint = "abnormal-events/handling"

    # 百分号和下划线按原文匹配，机器、周期、原因和详情也可检索。
    for keyword, matches in [("_%", [first]), ("M-8", [second, first]), ("belt-82", [second]),
                             ("测量失败", [first]), ("轴承温度", [third, second]), ("_%99", [])]:
        data = event_client.get("abnormal-events", params={"keyword": keyword}).json()["data"]
        assert [event["abnormal_event_id"] for event in data["events"]] == matches

    # 以编号处理保持幂等，重复编号和不存在的编号不会增加条数。
    payload = {"abnormal_event_ids": [first, first, 99999]}
    assert event_client.put(endpoint, json=payload).json()["data"]["updated_count"] == 1
    assert event_client.put(endpoint, json=payload).json()["data"]["updated_count"] == 0

    # 按筛选处理使用与列表一致的日期、周期、来源和关键词。
    filters = {
        "start_date": "2026-10-16",
        "end_date": "2026-10-16",
        "keyword": "温度",
        "machine_id": "M-8",
        "cycle_id": "belt-82",
        "handling_status": "pending",
    }
    assert event_client.put(endpoint, json={"filters": filters}).json()["data"]["updated_count"] == 1
    assert event_client.put(endpoint, json={"filters": filters}).json()["data"]["updated_count"] == 0
    assert repository.get_event(third)["handling_status"] == "pending"
    handled = event_client.put(endpoint, json={"filters": {"handling_status": "handled"}})
    assert handled.json()["data"]["updated_count"] == 0

    # 空请求或冲突的范围均不能误操作全库，显式空筛选表示全部待处理。
    for invalid in ({}, {"abnormal_event_ids": []}, {"filters": {}, "abnormal_event_ids": [third]}):
        assert event_client.put(endpoint, json=invalid).status_code == 422
    remaining = event_client.get("abnormal-events?handling_status=pending").json()["data"]["total"]
    assert event_client.put(endpoint, json={"filters": {}}).json()["data"]["updated_count"] == remaining


def test_cross_day_events(event_client, event_service):
    repository = event_service.abnormal_event_repo
    yesterday = datetime(2026, 11, 25, 23, 59, 59).timestamp()
    today = datetime(2026, 11, 26).timestamp()
    tomorrow = datetime(2026, 11, 27).timestamp()

    # 分别构造最近落在当天、首次落在当天以及只有中间日期落在当天的记录。
    recent = repository.insert(yesterday, "1", None, "跨日相机掉线")
    repository.insert(today, "1", None, "跨日相机掉线")
    first = repository.insert(today + 1, "2", None, "跨日队列积压")
    repository.insert(tomorrow, "2", None, "跨日队列积压")
    outside = repository.insert(yesterday, "", None, "跨日串口断线")
    repository.insert(tomorrow, "", None, "跨日串口断线")

    # 列表和批量处理使用相同的本地日期范围，次日零点不属于当天。
    day = "2026-11-26"
    filters = {
        "keyword": "跨日",
        "start_date": day,
        "end_date": day,
    }
    page = event_client.get("abnormal-events", params=filters).json()["data"]
    assert [row["abnormal_event_id"] for row in page["events"]] == [first, recent]
    assert page["total"] == 2
    result = event_client.put("abnormal-events/handling", json={"filters": filters}).json()["data"]
    assert result["updated_count"] == 2
    assert repository.get_event(outside)["handling_status"] == "pending"

    # 只选开始日或结束日时，任一发生时间满足该侧条件即可。
    for bound in ("start_date", "end_date"):
        page = event_client.get("abnormal-events", params={bound: day, "keyword": "跨日"}).json()["data"]
        assert page["total"] == 3


def test_event_log_fallback(event_client, event_service, tmp_path):
    repository = event_service.abnormal_event_repo
    first = datetime(2026, 10, 15, 23, 59).timestamp()
    latest = datetime(2026, 10, 16, 0, 1).timestamp()
    event_id = repository.insert(first, "1", None, "掉线")
    assert repository.insert(latest, "1", None, "掉线") == event_id
    url = f"abnormal-events/{event_id}/log-context"
    event_service.log_directory = tmp_path

    # 当日文件已清理时返回明确状态，异常本身不存在时仍返回 404。
    missing = event_client.get(url).json()["data"]
    assert missing["status"] == "missing" and missing["match_line"] is None
    assert event_client.get("abnormal-events/999999/log-context").status_code == 404

    # 摘要兜底按时间定位，超过四十行的连续堆栈完整返回。
    day = "2026-10-16"
    stack = "Traceback (most recent call last):\n" + "  现场调用\n" * 65 + "OSError: 串口故障\n"
    header = f"{day} 00:01:00 ERROR runtime "
    (tmp_path / f"{day}.log").write_text(header + "设备故障\n" + stack, encoding="utf-8")
    result = event_client.get(url).json()["data"]
    assert result["matched_by"] == "timestamp" and result["file"] == f"{day}.log"
    assert result["match_line"] == 1
    assert stack in result["text"]

    # 详细日志按完整编号定位，忽略前缀相同的编号和更近的无关时间行。
    debug = tmp_path / "debug"
    debug.mkdir()
    filler = (header + "其他记录\n") * 90
    content = header + f"abnormal_event_id={event_id} 根因现场\n" + stack + filler
    content += header + f"abnormal_event_id={event_id}0 其他编号\n"
    (debug / f"{day}.log").write_text(content, encoding="utf-8")
    result = event_client.get(url).json()["data"]
    assert result["file"] == f"debug/{day}.log" and result["matched_by"] == "abnormal_event_id"
    assert stack in result["text"] and "其他编号" not in result["text"]


def test_cycle_log_excerpt(event_client, event_service, tmp_path):
    from src.service.event_log_context import MAX_CONTEXT_BYTES

    event_service.log_directory = tmp_path
    occurred = datetime(2026, 10, 16, 8).timestamp()
    cycle_id = "abcd1234-production-26"
    event_id = event_service.abnormal_event_repo.insert(occurred, "1", cycle_id, "超时")
    url = f"abnormal-events/{event_id}/log-context"
    path = tmp_path / "2026-10-16.log"

    # 只有完整周期号命中，优先于创建时间完全一致的其他记录。
    filler = "2026-10-16 08:00:00 INFO 旁路记录\n"
    path.write_text(f"2026-10-16 06:00:00 ERROR cycle_id={cycle_id}\n" + filler * 100
                    + f"2026-10-16 08:00:00 ERROR cycle_id={cycle_id}-extra\n", encoding="utf-8")
    result = event_client.get(url).json()["data"]
    assert result["matched_by"] == "cycle_id" and "-extra" not in result["text"]

    # 摘要中的精确命中过大时返回提示，并清除详细日志的时间兜底片段。
    (tmp_path / "debug").mkdir()
    (tmp_path / "debug" / path.name).write_text(filler, encoding="utf-8")
    path.write_text(filler.rstrip() + f" abnormal_event_id={event_id}\n" + "X" * MAX_CONTEXT_BYTES, encoding="utf-8")
    result = event_client.get(url).json()["data"]
    assert result["status"] == "too_large" and result["text"] == "" and result["match_line"] is None


def test_nearest_log_timestamp(event_client, event_service, tmp_path):
    event_service.log_directory = tmp_path
    occurred = datetime(2026, 10, 16, 8, 0, 0, 200000).timestamp()
    event_id = event_service.abnormal_event_repo.insert(occurred, "1", None, "读数失败")
    path = tmp_path / "2026-10-16.log"

    # 同一秒内的两组日志相隔超过四十行，最近的一组使用逗号毫秒格式。
    text = "2026-10-16 08:00:00,199 ERROR 对应现场\n" + "2026-10-16 08:00:00.950 INFO 其他现场\n" * 90
    path.write_text(text + "2026-10-16 08:00:00.990 ERROR 无关错误\n", encoding="utf-8")
    result = event_client.get(f"abnormal-events/{event_id}/log-context").json()["data"]
    assert result["matched_by"] == "timestamp" and "对应现场" in result["text"]
    assert "无关错误" not in result["text"]


@pytest.mark.parametrize(
    ("debug_line", "summary_line", "matched_by", "source"),
    [
        ("", "12:15:00 abnormal_event_id={event_id}", "abnormal_event_id", "摘要"),
        ("08:00:00 无关", "09:00:00 abnormal_event_id={event_id}", "abnormal_event_id", "摘要"),
        ("12:00:01 近邻", "08:00:00 cycle_id=belt-71", "cycle_id", "摘要"),
        ("12:00:00 cycle_id=belt-71", "08:00:00 abnormal_event_id={event_id}", "abnormal_event_id", "摘要"),
        ("08:00:00 abnormal_event_id={event_id}", "12:00:00 abnormal_event_id={event_id}", "abnormal_event_id", "详细"),
        ("08:00:00 cycle_id=belt-71", "12:00:00 cycle_id=belt-71", "cycle_id", "详细"),
        ("12:04:30 近邻", "12:00:00 同秒", "timestamp", "详细"),
        ("08:00:00 无关", "12:00:00 同秒", "timestamp", "摘要"),
    ],
)
def test_log_source_priority(event_client, event_service, tmp_path, debug_line, summary_line, matched_by, source):
    event_service.log_directory = tmp_path
    day = "2026-10-16"
    event_time = datetime(2026, 10, 16, 12).timestamp()
    event_id = event_service.abnormal_event_repo.insert(event_time, "1", "belt-71", "读数失败")

    # 为同一天写两份不同内容的日志，空的详细文件也保留。
    debug_directory = tmp_path / "debug"
    debug_directory.mkdir()
    for directory, label, line in ((debug_directory, "详细", debug_line), (tmp_path, "摘要", summary_line)):
        entry = f"{day} {line.format(event_id=event_id)} {label}现场\n" if line else ""
        (directory / f"{day}.log").write_text(entry, encoding="utf-8")

    # 同时核对命中方式、文件来源和返回原文。
    context = event_client.get(f"abnormal-events/{event_id}/log-context").json()["data"]
    expected_file = f"debug/{day}.log" if source == "详细" else f"{day}.log"
    assert context["status"] == "available" and context["matched_by"] == matched_by
    assert context["file"] == expected_file and f"{source}现场" in context["text"]
    assert context["match_line"] == 1


@pytest.mark.parametrize(
    ("timestamp", "expected_status"),
    [("11:55:00", "available"), ("12:05:00", "available"), ("11:54:59.999", "unmatched"),
     ("12:05:00.001", "unmatched"), ("08:00:00", "unmatched")],
)
def test_log_time_window(event_client, event_service, tmp_path, timestamp, expected_status):
    event_service.log_directory = tmp_path
    event_time = datetime(2026, 10, 16, 12).timestamp()
    event_id = event_service.abnormal_event_repo.insert(event_time, "", None, "设备中断")
    log_name = "2026-10-16.log"

    # 两份文件都存在，摘要只保留数小时后的无关记录。
    (tmp_path / "debug").mkdir()
    (tmp_path / "debug" / log_name).write_text(f"2026-10-16 {timestamp} INFO 详细记录\n", encoding="utf-8")
    (tmp_path / log_name).write_text("2026-10-16 16:00:00 WARN 其他机器\n", encoding="utf-8")
    context = event_client.get(f"abnormal-events/{event_id}/log-context").json()["data"]
    assert context["status"] == expected_status
    if expected_status == "unmatched":
        assert context["match_line"] is None and context["matched_by"] is None and context["text"] == ""
    else:
        assert context["matched_by"] == "timestamp" and "详细记录" in context["text"]


@pytest.mark.parametrize("long_context, expected_line", [(False, 41), (True, 2)])
def test_excerpt_match_line(event_client, event_service, tmp_path, long_context, expected_line):
    from src.service.event_log_context import MAX_CONTEXT_BYTES

    event_service.log_directory = tmp_path
    latest = datetime(2026, 10, 16, 8).timestamp()
    repository = event_service.abnormal_event_repo
    event_id = repository.insert(latest - 1, "1", None, "掉线")
    assert repository.insert(latest, "1", None, "掉线") == event_id

    # 同一编号的两次发生都能出现在片段内，定位选最近的一次。
    header = "2026-10-16 07:59:59 INFO "
    context = (header + "上文\r\n") * 45
    if long_context:
        context = header + "X" * (MAX_CONTEXT_BYTES - 60) + "\r\n"
    previous = f"{header}abnormal_event_id={event_id} 第一次\r\n"
    anchor = f"2026-10-16 08:00:00 ERROR abnormal_event_id={event_id} 第二次"
    stack = "\r\nTraceback (most recent call last):\r\n  值班现场\r\nRuntimeError: 相机掉线\r\n"
    (tmp_path / "2026-10-16.log").write_bytes((context + previous + anchor + stack).encode())

    # 行号在字节裁剪后计算，原文和堆栈中的换行符保持完整。
    result = event_client.get(f"abnormal-events/{event_id}/log-context").json()["data"]
    assert result["match_line"] == expected_line
    assert result["text"].splitlines()[expected_line - 1] == anchor
    assert previous in result["text"] and result["text"].endswith(anchor + stack)
