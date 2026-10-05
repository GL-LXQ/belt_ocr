"""通过 API 验证共享配置基线、字段错误、版本保护及并发操作。"""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import os
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from src.runtime.runtime_host import RuntimeHost
from src.api.app import create_app
from src.service.configuration_service import ConfigurationService, ConfigurationServiceError
from src.service.machine_service import MachineServiceError


@pytest.fixture
def configuration_client(tmp_path):
    """使用临时 YAML、真实配置服务和运行宿主建立客户端。

    Args:
        tmp_path: pytest 临时目录。

    Returns:
        TestClient(...)  # 已认证且只访问临时文件的客户端
    """
    # 准备最小配置和启用机器记录。
    (tmp_path / "config.yaml").write_text(
        "application:\n  database_path: data.sqlite3\n  evidence_directory: evidence\n"
        "camera:\n  mvs_development_directory: sdk\n  camera_gain: 1.0\n"
        "ocr: {}\nfrequency: {}\nmachine: {}\n"
        "io:\n  modbus_serial_port: COM8\n  io_machine_channels: {'1': 0}\n",
        encoding="utf-8",
    )
    machine_service = Mock()
    machine_service.list_machines.return_value = {"machines": [{"id": 1, "enabled": True}]}
    host = RuntimeHost(tmp_path, lambda: {"machines": []})
    token = "configuration-api-regression-token-000000000"
    application = create_app(
        tmp_path,
        token=token,
        machine_service=machine_service,
        measurement_record_service=Mock(),
        abnormal_event_service=Mock(),
        runtime_host=host,
    )

    # 进入真实应用生命周期并在结束时等待清理。
    with TestClient(
        application,
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 51001),
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        yield client


def test_application_shares_configuration_service_and_returns_saved_settings(configuration_client):
    """验证应用持有共享配置服务，读校验保存形成完整闭环。

    Args:
        configuration_client: 临时配置 API 客户端。

    Returns:
        None  # 保存后的配置、版本和生效提示均已核对
    """
    client = configuration_client
    service = client.app.state.configuration_service
    assert isinstance(service, ConfigurationService)
    baseline = client.get("/api/v1/configuration").json()["data"]
    assert set(baseline) == {"settings", "revision", "invalid_fields"}
    assert baseline["revision"] == sha256(service.source_bytes).hexdigest()

    # 校验后使用同一版本保存，并重新读取落盘值。
    draft = {"camera_gain": 2.5}
    assert client.post("/api/v1/configuration/validate", json={"settings": draft}).json() == {
        "success": True,
        "data": None,
        "message": "",
    }
    response = client.put("/api/v1/configuration", json={"settings": draft, "revision": baseline["revision"]})
    assert response.status_code == 200
    assert response.json()["data"]["settings"]["camera_gain"] == 2.5
    assert "下次" in response.json()["message"]
    assert client.get("/api/v1/configuration").json()["data"]["settings"]["camera_gain"] == 2.5
    assert client.app.state.configuration_service is service


def test_api_refreshes_machine_records_for_validation_and_save(configuration_client):
    """验证校验后新启用的机器仍会在保存时检查。

    Args:
        configuration_client: 临时配置 API 客户端。

    Returns:
        None  # 缺失绑定拒绝保存且文件不变
    """
    client = configuration_client
    service = client.app.state.configuration_service
    machine_service = client.app.state.machine_service
    baseline = client.get("/api/v1/configuration").json()["data"]
    draft = {"camera_gain": 3.0}
    assert client.post("/api/v1/configuration/validate", json={"settings": draft}).status_code == 200
    original_bytes = service.configuration_path.read_bytes()

    # 新启用机器未配置通道时拒绝保存。
    machine_service.list_machines.return_value["machines"].append({"id": 2, "enabled": True})
    response = client.put("/api/v1/configuration", json={"settings": draft, "revision": baseline["revision"]})
    assert response.status_code == 409
    assert response.json()["data"] == {"field": "io_machine_channels.2"}
    assert machine_service.list_machines.call_count == 2
    assert service.configuration_path.read_bytes() == original_bytes


@pytest.mark.parametrize(("method", "url", "status"), [
    ("POST", "/api/v1/configuration/validate", 400), ("PUT", "/api/v1/configuration", 409),
])
def test_api_reports_service_field_errors_without_overwrite(configuration_client, method, url, status):
    """验证配置业务错误保留字段定位及原始文件。

    Args:
        configuration_client: 临时配置 API 客户端。
        method: 请求方法。
        url: 校验或保存路径。
        status: 预期 HTTP 状态。

    Returns:
        None  # 相机增益错误有定位，文件没有变化
    """
    client = configuration_client
    service = client.app.state.configuration_service
    baseline = client.get("/api/v1/configuration").json()["data"]
    original_bytes = service.configuration_path.read_bytes()
    body = {"settings": {"camera_gain": -1}}
    if method == "PUT":
        body["revision"] = baseline["revision"]
    response = client.request(method, url, json=body)
    assert response.status_code == status
    assert response.json()["data"] == {"field": "camera_gain"}
    assert response.json()["message"]
    assert service.configuration_path.read_bytes() == original_bytes


def test_api_read_failure_retains_service_error_fields(configuration_client):
    """验证读取异常保留服务错误字段。

    Args:
        configuration_client: 临时配置 API 客户端。

    Returns:
        None  # 读取错误返回 HTTP 400 和对应字段
    """
    client = configuration_client
    service = Mock()
    service.read_configuration.side_effect = ConfigurationServiceError("配置读取失败", "camera")
    client.app.state.configuration_service = service
    response = client.get("/api/v1/configuration")
    assert response.status_code == 400
    assert response.json() == {"success": False, "data": {"field": "camera"}, "message": "配置读取失败"}


@pytest.mark.parametrize(("method", "url", "status"), [
    ("POST", "/api/v1/configuration/validate", 400),
    ("PUT", "/api/v1/configuration", 409),
])
def test_machine_lookup_failure_precedes_revision_and_draft_checks(
    configuration_client,
    method,
    url,
    status,
):
    """验证机器读取错误优先于版本冲突和草稿错误。

    Args:
        configuration_client: 临时配置 API 客户端。
        method: 请求方法。
        url: 操作路径。
        status: 预期 HTTP 状态。

    Returns:
        None  # 机器错误保留原文，草稿未进入校验
    """
    client = configuration_client
    service = client.app.state.configuration_service
    client.get("/api/v1/configuration")
    service.prepare_configuration = Mock(wraps=service.prepare_configuration)
    client.app.state.machine_service.list_machines.side_effect = MachineServiceError("测试数据库不可用")
    body = {"settings": {"camera_gain": -1}}
    if method == "PUT":
        body["revision"] = "0" * 64
    response = client.request(method, url, json=body)
    assert response.status_code == status
    assert response.json()["message"] == "无法校验机器与 DI 绑定：测试数据库不可用"
    service.prepare_configuration.assert_not_called()


def test_concurrent_saves_with_same_revision_do_not_overwrite(configuration_client):
    """验证相同版本的并发保存只有一个成功。

    Args:
        configuration_client: 临时配置 API 客户端。

    Returns:
        None  # 一个版本冲突，最终文件与成功响应一致
    """
    client = configuration_client
    baseline = client.get("/api/v1/configuration").json()["data"]
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(
            client.put,
            "/api/v1/configuration",
            json={"settings": {"camera_gain": gain}, "revision": baseline["revision"]},
        ) for gain in (2.0, 3.0)]
        responses = [future.result(timeout=5) for future in futures]
    assert sorted(response.status_code for response in responses) == [200, 409]
    saved = next(response.json()["data"] for response in responses if response.status_code == 200)
    rejected = next(response.json() for response in responses if response.status_code == 409)
    assert rejected["data"] == {"field": "revision"}
    assert client.get("/api/v1/configuration").json()["data"] == saved


@pytest.mark.parametrize("operation", ["read", "validate", "save"])
def test_configuration_operations_share_lock_without_blocking_event_loop(configuration_client, monkeypatch, operation):
    """验证全部配置操作等待同一把锁且不占用事件循环。

    Args:
        configuration_client: 临时配置 API 客户端。
        monkeypatch: pytest 替换工具。
        operation: 读取、校验或保存操作。

    Returns:
        None  # 工作线程等待配置锁时健康接口仍可响应
    """
    client = configuration_client
    baseline = client.get("/api/v1/configuration").json()["data"]
    service = client.app.state.configuration_service
    configuration_lock = service._lock
    requested = Event()
    entered = Event()
    operation_names = {
        "read": "read_configuration",
        "validate": "validate_configuration",
        "save": "save_configuration",
    }
    original_operation = getattr(service, operation_names[operation])

    def observe_operation(*arguments, **keyword_arguments):
        """记录工作线程进入公共方法，再执行真实配置操作。

        Args:
            arguments: 配置服务的位置参数。
            keyword_arguments: 配置服务的关键字参数。

        Returns:
            None  # 校验成功，读取和保存返回原始配置快照
        """
        requested.set()
        return original_operation(*arguments, **keyword_arguments)

    # 在文件读取和机器查询处观察实际持锁操作。
    original_read_bytes = Path.read_bytes

    def read_configuration_bytes(configuration_path):
        """记录配置文件读取，再返回原始文件字节。

        Args:
            configuration_path: 当前读取的文件路径。

        Returns:
            b"camera: {}"  # 配置文件原始字节
        """
        if configuration_path == service.configuration_path:
            entered.set()
        return original_read_bytes(configuration_path)

    machine_records = client.app.state.machine_service.list_machines.return_value

    def read_machine_records():
        """记录机器查询并返回当前测试机器记录。

        Args:
            无外部参数。

        Returns:
            {
                "machines": [{  # 当前机器列表
                    "id": 1,  # 机器编号
                    "enabled": True,  # 启用状态
                }],
            }
        """
        entered.set()
        return machine_records

    monkeypatch.setattr(service, operation_names[operation], observe_operation)
    monkeypatch.setattr(Path, "read_bytes", read_configuration_bytes)
    client.app.state.machine_service.list_machines.side_effect = read_machine_records
    with ThreadPoolExecutor(max_workers=1) as executor:
        # 在另一线程持锁时发起配置请求。
        with configuration_lock:
            if operation == "read":
                future = executor.submit(client.get, "/api/v1/configuration")
            elif operation == "validate":
                future = executor.submit(
                    client.post,
                    "/api/v1/configuration/validate",
                    json={"settings": {"camera_gain": 2.0}},
                )
            else:
                future = executor.submit(
                    client.put,
                    "/api/v1/configuration",
                    json={"settings": {"camera_gain": 2.0}, "revision": baseline["revision"]},
                )
            assert requested.wait(5)
            assert not entered.wait(0.1)
            assert client.get("/api/v1/health").status_code == 200
            assert not future.done()
            client.app.state.machine_service.list_machines.assert_not_called()
        assert future.result(timeout=5).status_code == 200
        assert entered.is_set()


def test_read_cannot_replace_baseline_during_save(configuration_client, monkeypatch):
    """验证保存过程中并发读取会等待保存完成，再返回新配置。

    Args:
        configuration_client: 临时配置 API 客户端。
        monkeypatch: pytest 替换工具。

    Returns:
        None  # 保存完成后读取才执行，新版本与文件一致
    """
    # 读取初始配置，并准备控制保存和读取先后顺序的事件。
    client = configuration_client
    service = client.app.state.configuration_service
    baseline = client.get("/api/v1/configuration").json()["data"]
    save_entered = Event()
    release_save = Event()
    read_entered = Event()
    read_requested = Event()
    original_replace = os.replace
    original_read_bytes = Path.read_bytes
    original_read = service.read_configuration

    def pause_replace(source_path, destination_path):
        """在配置锁内暂停原子替换，随后继续真实保存。

        Args:
            source_path: 已写完的临时文件路径。
            destination_path: 待替换的配置文件路径。

        Returns:
            None  # 临时文件已替换配置文件
        """
        save_entered.set()
        assert release_save.wait(5)
        original_replace(source_path, destination_path)

    def request_read():
        """记录并发读取请求进入服务，再等待配置锁。

        Args:
            无外部参数。

        Returns:
            {
                "settings": {},  # 原始配置字段
                "revision": "摘要",  # 配置文件版本
            }
        """
        read_requested.set()
        return original_read()

    def observe_read_bytes(configuration_path):
        """记录保存暂停后配置文件的实际读取。

        Args:
            configuration_path: 当前读取的文件路径。

        Returns:
            b"camera: {}"  # 配置文件原始字节
        """
        if configuration_path == service.configuration_path and save_entered.is_set():
            read_entered.set()
        return original_read_bytes(configuration_path)

    # 暂停文件替换，并记录并发请求实际读取文件的时刻。
    monkeypatch.setattr("src.service.configuration_service.os.replace", pause_replace)
    monkeypatch.setattr(service, "read_configuration", request_read)
    monkeypatch.setattr(Path, "read_bytes", observe_read_bytes)

    # 先启动保存，再核对读取请求仍在等待配置锁。
    with ThreadPoolExecutor(max_workers=2) as executor:
        save_future = executor.submit(client.put, "/api/v1/configuration", json={
            "settings": {"camera_gain": 4.0},
            "revision": baseline["revision"],
        })
        try:
            assert save_entered.wait(5)
            read_future = executor.submit(client.get, "/api/v1/configuration")
            assert read_requested.wait(5)
            assert not read_entered.wait(0.1)
            assert client.get("/api/v1/health").status_code == 200
        finally:
            release_save.set()
        saved = save_future.result(timeout=5)
        read = read_future.result(timeout=5)

    # 保存放行后核对两次响应都对应磁盘上的新配置。
    assert read_entered.is_set()
    assert saved.status_code == read.status_code == 200
    assert read.json()["data"] == saved.json()["data"]
    assert read.json()["data"]["revision"] == sha256(service.configuration_path.read_bytes()).hexdigest()


def test_external_change_and_atomic_save_failure_preserve_file(configuration_client, monkeypatch):
    """验证外部修改冲突和原子替换失败均保留文件。

    Args:
        configuration_client: 临时配置 API 客户端。
        monkeypatch: pytest 替换工具。

    Returns:
        None  # 外部文件未覆盖，替换失败未改变配置基线
    """
    client = configuration_client
    service = client.app.state.configuration_service
    baseline = client.get("/api/v1/configuration").json()["data"]
    original_bytes = service.source_bytes

    # 外部修改后的旧版本请求优先返回版本冲突，不检查无效草稿。
    external_bytes = original_bytes + b"\n# external modification\n"
    service.configuration_path.write_bytes(external_bytes)
    response = client.put(
        "/api/v1/configuration",
        json={"settings": {"camera_gain": -1}, "revision": baseline["revision"]},
    )
    assert response.status_code == 409
    assert response.json() == {
        "success": False,
        "data": {"field": "revision"},
        "message": "配置已被其他窗口修改，请重新读取后再保存。",
    }
    assert service.configuration_path.read_bytes() == external_bytes

    # 即使提交当前文件摘要，未更新的 YAML 基线仍阻止覆盖。
    response = client.put(
        "/api/v1/configuration",
        json={"settings": {"camera_gain": 2.0}, "revision": sha256(external_bytes).hexdigest()},
    )
    assert response.status_code == 409
    assert "外部修改" in response.json()["message"]
    assert service.configuration_path.read_bytes() == external_bytes

    # 重新读取后模拟磁盘替换失败，原文件与基线均保留。
    baseline = client.get("/api/v1/configuration").json()["data"]
    monkeypatch.setattr("src.service.configuration_service.os.replace", Mock(side_effect=OSError("模拟磁盘故障")))
    response = client.put(
        "/api/v1/configuration",
        json={"settings": {"camera_gain": 3.0}, "revision": baseline["revision"]},
    )
    assert response.status_code == 409
    assert "配置保存失败" in response.json()["message"]
    assert service.configuration_path.read_bytes() == external_bytes
    assert service.source_bytes == external_bytes
    assert not list(service.configuration_directory.glob(".config-*.tmp"))

    # 版本读取失败保留独立错误提示，不进入草稿校验或磁盘保存。
    with monkeypatch.context() as patched:
        patched.setattr(Path, "read_bytes", Mock(side_effect=OSError("模拟读取故障")))
        response = client.put(
            "/api/v1/configuration",
            json={"settings": {"camera_gain": -1}, "revision": baseline["revision"]},
        )
    assert response.status_code == 409
    assert response.json() == {
        "success": False,
        "data": {"field": "revision"},
        "message": "无法读取配置版本，请重新读取配置。",
    }
    assert service.source_bytes == external_bytes
    assert service.configuration_path.read_bytes() == external_bytes
