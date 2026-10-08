"""通过真实 HTTP 入口验证输入整理、服务调用和业务响应。"""

from datetime import date
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from src.runtime.hardware_lock import HardwareOwnershipLock
from src.runtime.runtime_host import RuntimeHost
from src.api.app import create_app
from src.result import Result
from src.service.abnormal_event_service import AbnormalEventServiceError
from src.service.machine_service import MachineDuplicateFieldError, MachineService, MachineServiceError
from src.service.cycle_record_service import (
    CycleRecordService,
    CycleRecordServiceError,
    CycleReviewAlreadyCompletedError,
)


@pytest.fixture
def api_services(tmp_path):
    """注入三个业务服务替身与真实运行宿主。

    Args:
        tmp_path: pytest 临时目录。

    Returns:
        (
            TestClient(...),  # 已认证的回环客户端
            Mock(),  # 机器服务
            Mock(),  # 历史服务
            Mock(),  # 异常事件服务
        )
    """
    # 隔离宿主机器快照读取与接口服务调用。
    machine_service = Mock()
    cycle_record_service = Mock()
    abnormal_event_service = Mock()
    host = RuntimeHost(tmp_path, lambda: {"machines": []})
    token = "api-service-regression-token-000000000000"
    application = create_app(
        tmp_path,
        token=token,
        machine_service=machine_service,
        cycle_record_service=cycle_record_service,
        abnormal_event_service=abnormal_event_service,
        runtime_host=host,
    )

    # 启动真实生命周期，并在退出时等待宿主清理。
    with TestClient(
        application,
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 51000),
        headers={"Authorization": f"Bearer {token}"},
        raise_server_exceptions=False,
    ) as client:
        yield client, machine_service, cycle_record_service, abnormal_event_service


def test_result_factories_preserve_public_fields():
    """验证迁移后的结果类保持原字段。

    Args:
        无外部参数。

    Returns:
        None  # 成功与失败结果字段保持一致
    """
    assert Result.ok({"machines": []}) == Result(True, {"machines": []}, "")
    assert Result.error("失败", data=True) == Result(False, True, "失败")


def test_state_response_preserves_io_connection_status(api_services):
    """验证 HTTP 状态接口保留 IO 的断线、恢复和未运行状态。

    Args:
        api_services: 已认证客户端和业务服务替身。

    Returns:
        返回示例：
            None  # HTTP 响应包含 disconnected、connected 或 null
    """
    client, _, _, _ = api_services
    host = client.app.state.runtime_host
    assert client.get("/api/v1/state").json()["data"]["io_status"] is None

    # 在 API 事件循环中发布断线与恢复，检查真实 HTTP 响应。
    for io_status in ("disconnected", "connected"):
        client.portal.call(host.receive_io_status, io_status)
        response = client.get("/api/v1/state")
        assert response.status_code == 200
        assert response.json()["data"]["io_status"] == io_status


def test_machine_calls_return_api_results(api_services):
    """验证机器原始字段转交、增改查删及重复字段错误。

    Args:
        api_services: 客户端和三个业务服务。

    Returns:
        None  # 数据、错误字段和 HTTP 状态码符合原契约
    """
    client, machine_service, _, _ = api_services
    machines = [{"id": 1, "machine_name": "皮带机"}]
    machine_service.list_machines.return_value = {"machines": machines}
    machine_service.create_machine.return_value = {"machine_id": 1}
    machine_service.update_machine.return_value = {"machine_id": 1}
    body = {
        "machine_name": " 皮带机 ",
        "camera_serial": " CAM001 ",
        "frequency_meter_serial": " FREQ001 ",
    }

    # 查询和新增保留服务数据，写入参数原样交给服务。
    assert client.get("/api/v1/machines").json()["data"] == {"machines": machines}
    response = client.post("/api/v1/machines", json=body)
    assert response.status_code == 200
    assert response.json()["data"] == {"machine_id": 1}
    machine_service.create_machine.assert_called_once_with(" 皮带机 ", " CAM001 ", " FREQ001 ", True, None)

    # 修改成功保留编号及原始参数。
    response = client.put("/api/v1/machines/1", json=body)
    assert response.status_code == 200
    assert response.json()["data"] == {"machine_id": 1}
    machine_service.update_machine.assert_called_once_with(1, " 皮带机 ", " CAM001 ", " FREQ001 ", True, None)

    # 逐一保留新增和修改时的重复字段定位。
    for field_name in ("machine_name", "camera_serial", "frequency_meter_serial"):
        error = MachineDuplicateFieldError(field_name)
        machine_service.create_machine.side_effect = error
        machine_service.update_machine.side_effect = error
        for method, url in (("POST", "/api/v1/machines"), ("PUT", "/api/v1/machines/1")):
            response = client.request(method, url, json=body)
            assert response.status_code == 409
            assert response.json() == {
                "success": False,
                "data": {"field": field_name},
                "message": str(error),
            }

    # 删除成功不附加数据，预期故障保留业务提示。
    assert client.delete("/api/v1/machines/1").json() == {
        "success": True,
        "data": None,
        "message": "",
    }
    machine_service.delete_machine.assert_called_once_with(1)
    machine_service.delete_machine.side_effect = MachineServiceError("机器删除失败")
    response = client.delete("/api/v1/machines/1")
    assert response.status_code == 409
    assert response.json()["message"] == "机器删除失败"


@pytest.mark.parametrize(
    ("machine_name", "camera_serial", "frequency_meter_serial", "field_name"),
    (
        (" ", " ", " ", "machine_name"),
        ("皮带机", " ", " ", "camera_serial"),
        ("皮带机", "CAM001", " ", "frequency_meter_serial"),
    ),
)
def test_machine_required_fields_are_checked(
    api_services, machine_name, camera_serial, frequency_meter_serial, field_name
):
    """验证空白必填字段按固定顺序拒绝。

    Args:
        api_services: 客户端和三个业务服务。
        machine_name: 机器名称。
        camera_serial: 相机编号。
        frequency_meter_serial: 频率仪编号。
        field_name: 第一个错误字段。

    Returns:
        None  # 空白字段返回 409，仓储没有查询或写入
    """
    client, _, _, _ = api_services
    machine_repo = Mock()
    client.app.state.machine_service = MachineService(machine_repo)
    body = {
        "machine_name": machine_name,
        "camera_serial": camera_serial,
        "frequency_meter_serial": frequency_meter_serial,
    }
    field_titles = {
        "machine_name": "机器名称",
        "camera_serial": "相机序列号",
        "frequency_meter_serial": "频率仪序列号",
    }

    # 两个保存接口保持相同的必填错误响应。
    for method, url in (("POST", "/api/v1/machines"), ("PUT", "/api/v1/machines/1")):
        response = client.request(method, url, json=body)
        assert response.status_code == 409
        assert response.json()["data"] == {"field": field_name}
        assert response.json()["message"] == f"请填写{field_titles[field_name]}。"
    assert machine_repo.mock_calls == []


@pytest.mark.parametrize("status", ["starting", "running", "stopping", "ownership"])
def test_mutation_guard_precedes_blank_field_validation(api_services, status):
    """验证运行状态和设备占用优先于机器字段校验。

    Args:
        api_services: 客户端和三个业务服务。
        status: 活动状态或设备锁占用。

    Returns:
        None  # 拒绝响应没有字段错误，所有写入服务未调用
    """
    client, machine_service, _, _ = api_services
    host = client.app.state.runtime_host
    ownership = HardwareOwnershipLock()
    if status == "ownership":
        ownership.acquire()
    else:
        host.status = status

    # 在保护生效时提交空白字段及删除请求。
    try:
        body = {"machine_name": " ", "camera_serial": " ", "frequency_meter_serial": " "}
        for method, url in (
            ("POST", "/api/v1/machines"),
            ("PUT", "/api/v1/machines/1"),
            ("DELETE", "/api/v1/machines/1"),
        ):
            response = client.request(method, url, json=body if method != "DELETE" else None)
            assert response.status_code == 409
            assert response.json()["data"] is None
            expected_message = "占用" if status == "ownership" else "监测"
            assert expected_message in response.json()["message"]
        machine_service.create_machine.assert_not_called()
        machine_service.update_machine.assert_not_called()
        machine_service.delete_machine.assert_not_called()

        # 配置保存同样先拒绝占用，再处理非法草稿和不存在的版本文件。
        response = client.put("/api/v1/configuration", json={
            "settings": {"camera_gain": -1},
            "revision": "0" * 64,
        })
        assert response.status_code == 409
        assert response.json()["data"] is None
    finally:
        host.status = "stopped"
        ownership.release()


def test_today_measurement_summary_uses_local_date(api_services):
    """验证今日统计使用本地日期并保留服务统计口径。

    Args:
        api_services: 客户端和三个业务服务。

    Returns:
        None  # 日期及两个计数字段原样返回
    """
    client, _, cycle_record_service, _ = api_services
    summary = {"recognition_count": 128, "pending_review_count": 6}
    cycle_record_service.get_daily_summary.return_value = summary
    target_date = date.today()
    assert client.get("/api/v1/records/summary").json()["data"] == summary
    cycle_record_service.get_daily_summary.assert_called_once_with(target_date)


def test_history_parameters_and_review_failure(api_services):
    """验证历史参数边界、参数转发及重复复核标记。

    Args:
        api_services: 客户端和三个业务服务。

    Returns:
        None  # 请求校验、业务校验与复核错误保持各自状态码
    """
    client, _, service, _ = api_services

    # 使用真实服务验证业务错误没有进入仓储。
    record_repo = Mock()
    client.app.state.cycle_record_service = CycleRecordService(record_repo)

    # 原有请求模型参数继续返回 422。
    for query in (
        {"review_status": "invalid"}, {"page": 0}, {"page_size": 0},
        {"text_match_mode": "like"}, {"text_match_mode": "EXACT"}, {"text_match_mode": ""},
    ):
        assert client.get("/api/v1/records", params=query).status_code == 422

    # 日期顺序与文字位数保留普通业务失败。
    response = client.get("/api/v1/records", params={"start_date": "2026-09-29", "end_date": "2026-09-28"})
    assert response.status_code == 400
    assert response.json()["message"] == "开始日期不能晚于结束日期。"
    for text_length in (0, 4, 7):
        response = client.get("/api/v1/records", params={"text_length": text_length})
        assert response.status_code == 400
        assert response.json()["message"] == "文字位数无效，请选择全部、20 位、8 位、3 位或 2 位。"
    assert record_repo.mock_calls == []

    # 空白周期编号不进入详情查询和复核写入。
    for method, url, expected_status in (
        ("GET", "/api/v1/records/%20%20", 400),
        ("POST", "/api/v1/records/%20%20/review", 409),
    ):
        response = client.request(method, url, json={} if method == "POST" else None)
        assert response.status_code == expected_status
        assert response.json()["message"] == "周期编号 不能为空。"
    assert record_repo.mock_calls == []

    # 详情和复核均通过真实服务清理编号。
    record_repo.get_record.return_value = None
    response = client.get("/api/v1/records/%20session-1%20")
    assert response.status_code == 404
    record_repo.get_record.assert_called_once_with("session-1")
    record_repo.complete_review.return_value = True
    response = client.post("/api/v1/records/%20session-1%20/review", json={})
    assert response.status_code == 200
    assert record_repo.complete_review.call_args.args[0] == "session-1"

    # 合法筛选保留日期对象和未标准化的查询文字。
    client.app.state.cycle_record_service = service
    service.list_records.return_value = {
        "records": [{"cycle_id": "session-1"}],
        "page": 2,
        "page_size": 20,
        "total": 21,
        "total_pages": 2,
    }
    response = client.get("/api/v1/records", params={
        "review_status": "pending",
        "machine_id": "1",
        "page": 2,
        "start_date": "2026-09-27",
        "end_date": "2026-09-28",
        "text_query": " 2926\t215c ",
        "text_match_mode": "exact",
        "text_length": "8",
    })
    assert response.status_code == 200
    assert response.json()["data"] == service.list_records.return_value
    service.list_records.assert_called_once_with(
        "pending", "1", 2, 20, date(2026, 9, 27), date(2026, 9, 28),
        text_query=" 2926\t215c ", text_match_mode="exact", text_length=8,
    )
    client.get("/api/v1/records")
    service.list_records.assert_called_with(
        None, None, 1, 20, None, None, text_query=None, text_match_mode="contains", text_length=None,
    )

    # 重复复核保留 data=True，普通错误保持 data=None。
    for error, expected_data in (
        (CycleReviewAlreadyCompletedError("该记录已完成复核。"), True),
        (CycleRecordServiceError("人工复核保存失败"), None),
    ):
        service.complete_review.side_effect = error
        response = client.post("/api/v1/records/%20session-1%20/review", json={})
        assert response.status_code == 409
        assert response.json() == {"success": False, "data": expected_data, "message": str(error)}
        service.complete_review.assert_called_with(" session-1 ", None)


@pytest.mark.parametrize(
    ("service_index", "method_name", "url", "error_type"),
    (
        (1, "list_machines", "/api/v1/machines", MachineServiceError),
        (2, "get_daily_summary", "/api/v1/records/summary", CycleRecordServiceError),
        (2, "list_record_machines", "/api/v1/records/machines", CycleRecordServiceError),
        (2, "list_records", "/api/v1/records", CycleRecordServiceError),
        (2, "get_record_details", "/api/v1/records/session-1", CycleRecordServiceError),
        (3, "list_events", "/api/v1/abnormal-events", AbnormalEventServiceError),
        (3, "list_machine_ids", "/api/v1/abnormal-events/machines", AbnormalEventServiceError),
        (3, "get_event", "/api/v1/abnormal-events/3", AbnormalEventServiceError),
    ),
)
def test_service_errors_become_business_responses(api_services, service_index, method_name, url, error_type):
    """验证各查询入口仅转换对应预期业务错误。

    Args:
        api_services: 客户端和三个业务服务。
        service_index: 服务在夹具中的位置。
        method_name: 抛出错误的方法。
        url: 请求路径。
        error_type: 预期业务异常类型。

    Returns:
        None  # HTTP 400 与原始业务提示保持一致
    """
    client = api_services[0]
    getattr(api_services[service_index], method_name).side_effect = error_type("业务读取失败")
    response = client.get(url)
    assert response.status_code == 400
    assert response.json() == {"success": False, "data": None, "message": "业务读取失败"}
    assert not client.app.state.runtime_host.is_active


def test_simple_requests_forward_service_data(api_services):
    """验证历史、异常详情、空筛选和成功复核。

    Args:
        api_services: 客户端和三个业务服务。

    Returns:
        None  # 原始参数转交给服务，数据与错误响应保持原样
    """
    client, _, records, events = api_services
    records.list_record_machines.return_value = {"machines": [{"machine_id": "1"}]}
    records.get_record_details.return_value = {"record": {"cycle_id": "session-1"}}
    events.list_machine_ids.return_value = {"machine_ids": ["1"]}
    events.list_events.return_value = {"events": [{"abnormal_event_id": 3}]}
    events.get_event.return_value = {"event": {"abnormal_event_id": 3}}

    # 查询入口保持服务返回的数据结构。
    for url, expected in (
        ("/api/v1/records/machines", records.list_record_machines.return_value),
        ("/api/v1/records/%20session-1%20", records.get_record_details.return_value),
        ("/api/v1/abnormal-events/machines", events.list_machine_ids.return_value),
        ("/api/v1/abnormal-events", events.list_events.return_value),
        ("/api/v1/abnormal-events/3", events.get_event.return_value),
    ):
        response = client.get(url)
        assert response.status_code == 200
        assert response.json()["data"] == expected
    records.get_record_details.assert_called_once_with(" session-1 ")

    # 异常筛选字段原样交给服务整理。
    for machine_id, cycle_id in (
        (" 1 ", " session-1 "), (" ", " "),
    ):
        client.get("/api/v1/abnormal-events", params={"machine_id": machine_id, "cycle_id": cycle_id})
        events.list_events.assert_called_with(
            machine_id, cycle_id, start_date=None, end_date=None,
            handling_status=None, page=1, page_size=20,
        )

    # 复核成功不附加数据，人工编辑文字原样传递。
    response = client.post("/api/v1/records/%20session-1%20/review", json={"edited_text": " 人工文字 "})
    assert response.status_code == 200
    assert response.json()["data"] is None
    records.complete_review.assert_called_once_with(" session-1 ", " 人工文字 ")

    # 缺失历史和异常记录继续返回 404。
    records.get_record_details.return_value = {"record": None}
    events.get_event.return_value = {"event": None}
    assert client.get("/api/v1/records/missing").status_code == 404
    assert client.get("/api/v1/abnormal-events/3").status_code == 404


def test_unexpected_service_error_is_not_hidden(api_services):
    """验证未知异常进入系统错误处理并保留响应头。

    Args:
        api_services: 客户端和三个业务服务。

    Returns:
        None  # HTTP 500 不包含底层异常且保留安全与来源头
    """
    client, machine_service, _, _ = api_services
    machine_service.list_machines.side_effect = RuntimeError("程序错误")
    response = client.get("/api/v1/machines", headers={"Origin": "http://localhost:1421"})
    assert response.status_code == 500
    assert response.json()["message"] == "服务处理失败，请查看本机日志后重试。"
    assert "程序错误" not in response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["access-control-allow-origin"] == "http://localhost:1421"
