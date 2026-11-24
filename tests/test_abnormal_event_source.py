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
    for machine_id, day in [(None, 16), ("", 16), (None, 15), ("", 17)]:
        repository.insert(
            datetime(2026, 10, day).timestamp(), machine_id, None, "系统异常"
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
