"""保留原界面的纯业务回归，不加载历史 Qt 控件。"""


import os

import sqlite3

import time as system_time

from contextlib import closing

from datetime import date, datetime, time, timedelta, timezone

from pathlib import Path

from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from src.runtime.runtime_host import RuntimeHost
from src.api.app import create_app

from src.enums import EventType
from src.repo.abnormal_event_repo import AbnormalEventRepo

from src.service.abnormal_event_service import AbnormalEventService

SESSION_ID = "5ad75ed720044b2a9da465055e8ea424"

@pytest.fixture
def abnormal_event_service(tmp_path: Path) -> AbnormalEventService:
    """建立包含多台机器和多种异常原因的事件表。

    Args:
        tmp_path: pytest 提供的临时目录。

    Returns:
        返回示例：
            AbnormalEventService(...)  # 已保存三条异常事件的服务
    """
    # 创建现有表结构并写入目标记录与其他筛选记录。
    database_path = tmp_path / "measurements.recovery.sqlite3"
    with closing(sqlite3.connect(database_path)) as connection, connection:
        AbnormalEventRepo.initialize_schema(connection)
    abnormal_event_repo = AbnormalEventRepo(database_path)
    abnormal_event_repo.insert(100.0, "1", SESSION_ID, "OCR_TIMEOUT")
    abnormal_event_repo.insert(
        150.0, "1", "session-other", "CAPTURE_FAILED", detail="相机异常"
    )
    abnormal_event_repo.insert(
        200.0, "2", "session-two", "CUSTOM_REASON", detail="未知原因"
    )
    return AbnormalEventService(abnormal_event_repo)


@pytest.mark.parametrize(
    "reason",
    ("周期超时", "OCR 识别执行失败"),
)
def test_chinese_reason_passes_through_service(
    abnormal_event_service: AbnormalEventService,
    reason: str,
) -> None:
    """确认新写入的中文原因在查询结果中保持原值。

    Args:
        abnormal_event_service: 已保存异常事件的服务。
        reason: 待核对的中文异常原因。

    Returns:
        返回示例：
            None  # 查询结果直接返回已写入的中文原因
    """
    # 写入中文原因并通过正式查询服务读取。
    cycle_id = f"session-{reason}"
    abnormal_event_service.abnormal_event_repo.insert(300.0, "1", cycle_id, reason)
    events = abnormal_event_service.list_events(cycle_id=cycle_id)["events"]

    # 核对列表和详情均保留原始中文原因。
    assert len(events) == 1
    assert events[0]["reason"] == reason
    detail = abnormal_event_service.get_event(events[0]["abnormal_event_id"])["event"]
    assert detail["reason"] == reason


def test_service_filters_events_and_preserves_reason(
    abnormal_event_service: AbnormalEventService,
) -> None:
    """验证时间排序、精确搜索和历史英文原因原样返回。

    Args:
        abnormal_event_service: 已保存三条异常事件的服务。

    Returns:
        返回示例：
            None  # 查询结果符合筛选条件且历史原因原样保留
    """
    # 核对机器选项和默认时间倒序。
    assert abnormal_event_service.list_machine_ids()["machine_ids"] == ["1", "2"]
    events = abnormal_event_service.list_events()["events"]
    assert [event["create_time"] for event in events] == [200.0, 150.0, 100.0]
    assert events[0]["reason"] == "CUSTOM_REASON"
    assert events[1]["reason"] == "CAPTURE_FAILED"

    # 核对机器过滤与完整 周期编号 精确匹配。
    machine_events = abnormal_event_service.list_events(machine_id="1")["events"]
    assert [event["cycle_id"] for event in machine_events] == [
        "session-other",
        SESSION_ID,
    ]
    target_events = abnormal_event_service.list_events(
        machine_id="1", cycle_id=SESSION_ID
    )["events"]
    assert len(target_events) == 1
    assert target_events[0]["reason"] == "OCR_TIMEOUT"
    assert abnormal_event_service.list_events(cycle_id=SESSION_ID[:8])["events"] == []

    # 按主键读取详情，确认历史英文原因和 payload 原样保留。
    target_event = abnormal_event_service.get_event(
        target_events[0]["abnormal_event_id"]
    )["event"]
    assert target_event["reason"] == "OCR_TIMEOUT"
    assert target_event["detail"] is None


@pytest.mark.parametrize(
    ("timezone_name", "selected_date", "utc_start", "utc_end"),
    (
        ("UTC", date(2026, 9, 27), "2026-09-27T00:00:00+00:00", "2026-09-28T00:00:00+00:00"),
        ("Asia/Shanghai", date(2026, 9, 27), "2026-09-26T16:00:00+00:00", "2026-09-27T16:00:00+00:00"),
        ("America/New_York", date(2026, 3, 8), "2026-03-08T05:00:00+00:00", "2026-03-09T04:00:00+00:00"),
        ("America/New_York", date(2026, 11, 1), "2026-11-01T04:00:00+00:00", "2026-11-02T05:00:00+00:00"),
    ),
)
@pytest.mark.skipif(not hasattr(system_time, "tzset"), reason="当前系统不支持测试进程切换本地时区")
def test_service_combines_local_record_dates_machine_and_cycle(
    abnormal_event_service: AbnormalEventService,
    event_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    timezone_name: str,
    selected_date: date,
    utc_start: str,
    utc_end: str,
) -> None:
    """验证本地日期边界、夏令时、组合筛选和同时间稳定排序。

    Args:
        abnormal_event_service: 使用临时数据库的异常事件服务。
        event_client: 使用该服务的真实 API 客户端。
        monkeypatch: pytest 提供的环境变量替换工具。
        timezone_name: 测试进程使用的本地时区。
        selected_date: 需要查询的本地自然日。
        utc_start: 该自然日起点对应的 UTC 时间。
        utc_end: 下一自然日起点对应的 UTC 时间。

    Returns:
        返回示例：
            None  # 起点包含、终点排除，日期与机器和精确周期条件同时生效
    """
    # 临时切换运行时区并按已知 UTC 边界准备记录。
    with monkeypatch.context() as timezone_patch:
        timezone_patch.setenv("TZ", timezone_name)
        system_time.tzset()
        try:
            start_timestamp = datetime.fromisoformat(utc_start).timestamp()
            end_timestamp = datetime.fromisoformat(utc_end).timestamp()
            middle_timestamp = (start_timestamp + end_timestamp) / 2
            repo = abnormal_event_service.abnormal_event_repo
            for timestamp, machine_id, cycle_id in (
                (start_timestamp - 0.001, "1", "before"),
                (start_timestamp, "1", "lower"),
                (middle_timestamp, "1", "middle"),
                (end_timestamp - 0.001, "1", "upper-inside"),
                (end_timestamp, "1", "after"),
                (middle_timestamp, "2", "other-machine"),
                (middle_timestamp, "1", "tie"),
            ):
                repo.insert(timestamp, machine_id, cycle_id, "周期超时")

            # API 清理空白筛选，日期条件在数据库中与机器组合。
            response = event_client.get(
                "/api/v1/abnormal-events",
                params={
                    "machine_id": " 1 ",
                    "cycle_id": " ",
                    "start_date": selected_date.isoformat(),
                    "end_date": selected_date.isoformat(),
                },
            )
            assert response.status_code == 200
            assert [
                event["cycle_id"] for event in response.json()["data"]["events"]
            ] == ["upper-inside", "tie", "middle", "lower"]
            all_machines = abnormal_event_service.list_events(
                start_date=selected_date, end_date=selected_date
            )
            assert len(all_machines["events"]) == 5

            # 完整周期编号继续精确匹配，SQL 参数不会被当作语句。
            matched = abnormal_event_service.list_events(
                "1", "middle", selected_date, selected_date
            )
            assert [event["cycle_id"] for event in matched["events"]] == ["middle"]
            assert (
                abnormal_event_service.list_events(
                    "1", "midd", selected_date, selected_date
                )["events"]
                == []
            )
            injected_query = abnormal_event_service.list_events(
                "1' OR 1=1 --", None, selected_date, selected_date
            )
            assert injected_query["events"] == []

            # 后端允许只设一侧边界，不传日期时仍返回原有全部记录。
            lower_only = abnormal_event_service.list_events(
                "1", start_date=selected_date
            )["events"]
            assert all(event["create_time"] >= start_timestamp for event in lower_only)
            assert lower_only[0]["cycle_id"] == "after"
            upper_only = abnormal_event_service.list_events(
                "1", end_date=selected_date
            )["events"]
            assert all(event["create_time"] < end_timestamp for event in upper_only)
            assert len(abnormal_event_service.list_events()["events"]) == 10
        finally:
            timezone_patch.undo()
            system_time.tzset()


def test_repo_applies_zero_timestamp_boundary(
    abnormal_event_service: AbnormalEventService,
) -> None:
    """验证零时间戳作为真实边界，不被忽略。

    Args:
        abnormal_event_service: 使用临时数据库的异常事件服务。

    Returns:
        返回示例：
            None  # 仅返回包含下界且小于上界的记录
    """
    repo = abnormal_event_service.abnormal_event_repo
    repo.insert(-1.0, "1", "before-epoch", "历史记录")
    repo.insert(0.0, "1", "at-epoch", "历史记录")
    events = repo.list_events("1", start_create_time=0.0, end_create_time=100.0)
    assert [event["cycle_id"] for event in events] == ["at-epoch"]


def test_structured_frequency_fields_pass_through_service(
    abnormal_event_service: AbnormalEventService,
) -> None:
    """验证异常列表和详情直接返回事件身份、频率和补充信息。

    Args:
        abnormal_event_service: 使用真实临时数据库的异常事件服务。

    Returns:
        返回示例：
            None  # 零频率和结构化字段保持原值，查询不返回 JSON 字段
    """
    # 将事件身份和零频率读数写入独立字段。
    repository = abnormal_event_service.abnormal_event_repo
    event_id = repository.insert(
        300.0,
        "1",
        SESSION_ID,
        "迟到的频率读数",
        event_type=EventType.FREQUENCY_MEASURED,
        event_id="frequency-event-1",
        frequency_meter_serial="FM01",
        frequency_value_hz=0.0,
        detail="保留已记录的补充信息",
    )

    # 核对列表与详情中的结构化业务字段。
    listed_event = abnormal_event_service.list_events()["events"][0]
    detail = abnormal_event_service.get_event(event_id)["event"]
    assert listed_event["event_type"] == EventType.FREQUENCY_MEASURED.value
    assert listed_event["event_id"] == "frequency-event-1"
    assert listed_event["frequency_meter_serial"] == "FM01"
    assert listed_event["frequency_value_hz"] == 0.0
    assert listed_event["detail"] == "保留已记录的补充信息"
    assert listed_event == {
        key: value for key, value in detail.items() if key != "traceback_text"
    }
    assert (
        not {"payload_json", "payload_summary", "created_at", "handled_at"}
        & detail.keys()
    )


@pytest.fixture
def event_client(abnormal_event_service: AbnormalEventService, tmp_path: Path):
    """建立直接访问异常事件服务的回环客户端。

    Args:
        abnormal_event_service: 临时数据库中的异常事件服务。
        tmp_path: pytest 临时目录。

    Returns:
        TestClient(...)  # 已认证且不启动设备的客户端
    """
    token = "abnormal-service-test-token-00000000000000"
    application = create_app(
        tmp_path,
        token=token,
        machine_service=Mock(),
        cycle_record_service=Mock(),
        abnormal_event_service=abnormal_event_service,
        runtime_host=RuntimeHost(tmp_path, lambda: {"machines": []}),
    )
    with TestClient(
        application,
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 51002),
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        yield client



def test_event_pages_share_filters_count_and_stable_order(
    abnormal_event_service: AbnormalEventService,
) -> None:
    """验证异常分页在筛选后计数并稳定处理同时间记录。

    Args:
        abnormal_event_service: 临时异常事件服务。

    Returns:
        None  # 两页共三条同机记录，其他机器不会混入总数
    """
    repository = abnormal_event_service.abnormal_event_repo
    repository.insert(150.0, "1", "tie-new", "测试异常", detail="保留原始内容")
    first_page = abnormal_event_service.list_events("1", page=1, page_size=2)
    second_page = abnormal_event_service.list_events("1", page=2, page_size=2)
    assert (
        first_page["total"],
        first_page["total_pages"],
        first_page["page_size"],
    ) == (3, 2, 2)
    assert [event["cycle_id"] for event in first_page["events"]] == [
        "tie-new",
        "session-other",
    ]
    assert [event["cycle_id"] for event in second_page["events"]] == [SESSION_ID]
    assert first_page["events"][0]["detail"] == "保留原始内容"


def test_event_page_filters_before_offset_and_preserves_literal_cycle(abnormal_event_service: AbnormalEventService):
    """验证完整周期筛选先于分页偏移且参数不被解释成 SQL。

    Args:
        abnormal_event_service: 临时异常事件服务。

    Returns:
        None  # 精确周期命中一条，超出页为空且总数保留
    """
    page = abnormal_event_service.list_events("1", SESSION_ID, page=1, page_size=1)
    assert page["total"] == 1
    assert page["events"][0]["cycle_id"] == SESSION_ID
    assert abnormal_event_service.list_events("1", SESSION_ID, page=2, page_size=1)["events"] == []
    empty = abnormal_event_service.list_events("1' OR 1=1 --", page=1, page_size=1)
    assert empty == {"events": [], "total": 0, "page": 1, "page_size": 1, "total_pages": 1}


@pytest.mark.parametrize("page", [None, 1])
def test_event_filters_normalize_optional_identities(abnormal_event_service, page):
    """验证完整查询与分页查询都整理机器和周期筛选。

    Args:
        abnormal_event_service: 含真实异常记录的临时服务。
        page: 完整查询或第一页。

    Returns:
        None  # 带空白筛选命中原记录，全空白筛选等同于未指定
    """
    # 带首尾空白的编号查询与规范编号结果相同。
    expected = abnormal_event_service.list_events("1", SESSION_ID, page=page)
    assert len(expected["events"]) == 1
    assert abnormal_event_service.list_events(" 1 ", f" {SESSION_ID} ", page=page) == expected

    # 空白筛选分别与未指定的机器或周期条件等价。
    assert abnormal_event_service.list_events(" ", SESSION_ID, page=page) == (
        abnormal_event_service.list_events(None, SESSION_ID, page=page)
    )
    assert abnormal_event_service.list_events("1", " ", page=page) == (
        abnormal_event_service.list_events("1", None, page=page)
    )
    assert abnormal_event_service.list_events(" \t ", " ", page=page) == (
        abnormal_event_service.list_events(page=page)
    )


@pytest.mark.parametrize("page", [None, 1])
def test_reversed_event_dates_keep_empty_query_result(abnormal_event_service, page):
    """验证异常查询保留反向日期范围的空结果。

    Args:
        abnormal_event_service: 含真实异常记录的临时服务。
        page: 完整查询或第一页。

    Returns:
        None  # 反向范围执行原有查询且不新增业务错误
    """
    result = abnormal_event_service.list_events(start_date=date(2026, 9, 29), end_date=date(2026, 9, 27), page=page)
    assert result["events"] == []
    if page is not None:
        assert result["total"] == 0
        assert result["total_pages"] == 1


def test_event_page_honors_zero_and_exclusive_end(
    abnormal_event_service: AbnormalEventService,
) -> None:
    """验证分页沿用零时间边界及排他上界。

    Args:
        abnormal_event_service: 临时异常事件服务。

    Returns:
        None  # 零时刻被保留，100 秒记录被排除
    """
    repository = abnormal_event_service.abnormal_event_repo
    repository.insert(0.0, "1", "epoch", "测试异常")
    repository.insert(-1.0, "1", "before", "测试异常")
    page = repository.get_event_page(
        "1", start_create_time=0.0, end_create_time=100.0, limit=1
    )
    assert page["total"] == 1
    assert [event["cycle_id"] for event in page["events"]] == ["epoch"]
