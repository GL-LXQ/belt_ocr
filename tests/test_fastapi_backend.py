"""验证本机 API 的认证、配置写保护和业务结果，不连接真实设备。"""

from pathlib import Path
from contextlib import closing
import sqlite3
from unittest.mock import Mock

from fastapi.testclient import TestClient
from fastapi.routing import iter_route_contexts
import pytest

from src.api.app import create_app
from src.config_util import AppConfig, read_configuration_settings
from src.database import Database
from src.enums import AbnormalHandlingStatus
from src.runtime.hardware_lock import HardwareOwnershipLock


TOKEN = "test-only-ephemeral-token-0000000000000000"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def configuration_directory(tmp_path: Path) -> Path:
    """建立所有文件均位于临时目录的最小配置。

    Args:
        tmp_path: pytest 临时目录。

    Returns:
        Path(...)  # 包含测试 config.yaml 的目录
    """
    (tmp_path / "config.yaml").write_text(
        "application:\n  database_path: data.sqlite3\n  evidence_directory: evidence\n"
        "camera:\n  mvs_development_directory: sdk\n  camera_gain: 1.0\n"
        "ocr: {}\nfrequency: {}\nmachine: {}\n"
        "io:\n  modbus_serial_port: COM8\n  io_machine_channels: {}\n",
        encoding="utf-8",
    )
    return tmp_path


@pytest.fixture
def api_client(configuration_directory: Path):
    """启动仅初始化临时数据库的 API 测试客户端。

    Args:
        configuration_directory: 测试配置目录。

    Returns:
        TestClient(...)  # 使用真实业务服务的回环客户端
    """
    application = create_app(configuration_directory, token=TOKEN)
    with TestClient(application, base_url="http://127.0.0.1", client=("127.0.0.1", 51000)) as client:
        yield client


def test_api_initialization_enables_wal(api_client):
    """验证 API 首次创建业务数据库后已持久启用 WAL。

    Args:
        api_client: 首次启动且使用临时数据库的回环客户端。

    Returns:
        返回示例：
            None  # 未启动监测时，独立连接已读取到 WAL 日志模式
    """
    # 确认 API 初始化后尚未创建监测运行时。
    assert api_client.app.state.runtime_host.runtime is None

    # 通过独立连接读取首次初始化后的持久日志模式。
    record_service = api_client.app.state.cycle_record_service
    database_path = record_service.cycle_record_repo.database_path
    with closing(sqlite3.connect(database_path)) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def test_api_review_succeeds_during_history_read_transaction(api_client):
    """验证 API 首次初始化后，历史读事务不阻塞真实人工复核。

    Args:
        api_client: 首次启动且使用真实业务服务的回环客户端。

    Returns:
        返回示例：
            None  # 复核已提交，未结束的历史读事务仍保留原始快照
    """
    # 在 API 创建的业务库中准备待复核记录。
    record_service = api_client.app.state.cycle_record_service
    database_path = record_service.cycle_record_repo.database_path
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute(
            "INSERT INTO cycle_records "
            "(cycle_id, machine_id, start_time, finish_time, recognized_lines, "
            "evidence_directory, needs_review) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "wal-review",
                "1",
                "2026-10-01T00:00:00+00:00",
                "2026-10-01T00:01:00+00:00",
                '["ABC"]',
                "",
                1,
            ),
        )

    # 执行历史查询并保持真实读事务打开。
    history_query = "SELECT reviewed_at FROM cycle_records WHERE cycle_id = ?"
    with closing(sqlite3.connect(database_path)) as history_connection:
        history_connection.execute("BEGIN")
        original_review = history_connection.execute(history_query, ("wal-review",))
        assert original_review.fetchone() == (None,)

        # 通过 HTTP 入口在独立连接中提交真实复核写入。
        response = api_client.post(
            "/api/v1/records/wal-review/review",
            json={},
            headers=AUTH,
        )
        assert response.status_code == 200
        assert response.json()["success"] is True
        assert record_service.get_record("wal-review")["record"]["reviewed_at"]

        # 核对原读事务仍打开，历史快照未混入已提交的复核结果。
        assert history_connection.in_transaction
        snapshot_review = history_connection.execute(history_query, ("wal-review",))
        assert snapshot_review.fetchone() == (None,)

        # 结束旧读事务后读取已提交的复核时间。
        history_connection.rollback()
        latest_review = history_connection.execute(history_query, ("wal-review",))
        assert latest_review.fetchone()[0] is not None


@pytest.mark.parametrize("initialization_entry", ["api", "runtime"])
def test_business_database_reinitialization_preserves_wal(
    api_client,
    configuration_directory,
    initialization_entry,
):
    """验证已有 WAL 业务库在历史读事务期间可由 API 或 Runtime 再次初始化。

    Args:
        api_client: 已完成首次初始化的回环客户端。
        configuration_directory: 临时配置目录。
        initialization_entry: 再次初始化业务数据库的入口。

    Returns:
        返回示例：
            None  # 再次初始化正常完成，日志模式、业务数据和表结构保持不变
    """
    # 在已有业务库中写入机器记录。
    machine_repository = api_client.app.state.machine_service.machine_repo
    machine_repository.insert("WAL 机器", "camera-wal", "frequency-wal", enabled=False)
    database_path = machine_repository.database_path

    # 保存 WAL 业务库的完整结构和数据。
    with closing(sqlite3.connect(database_path)) as history_connection:
        assert history_connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        original_database = list(history_connection.iterdump())

        # 查询业务数据并在再次初始化期间保持读事务。
        history_connection.execute("BEGIN")
        assert history_connection.execute("SELECT * FROM machine").fetchall()

        # 通过正式 API 生命周期或 Runtime 数据库入口再次初始化。
        if initialization_entry == "api":
            application = create_app(configuration_directory, token=TOKEN)
            with TestClient(
                application,
                base_url="http://127.0.0.1",
                client=("127.0.0.1", 51001),
            ) as repeated_client:
                response = repeated_client.get("/api/v1/machines", headers=AUTH)
                assert response.status_code == 200
        else:
            settings = read_configuration_settings(configuration_directory)
            configuration = AppConfig(**settings)
            with closing(Database(configuration)) as database:
                database.initialize()
        assert history_connection.in_transaction

        # 从独立连接核对再次初始化后的日志模式、结构和业务数据。
        with closing(sqlite3.connect(database_path)) as connection:
            assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)
            assert list(connection.iterdump()) == original_database


def test_health_requires_token_and_trusted_origin(api_client):
    """拒绝无令牌、过期令牌和未授权来源。

    Args:
        api_client: 回环 API 客户端。

    Returns:
        None  # 认证成功和失败响应均已验证
    """
    assert api_client.get("/api/v1/health").status_code == 401
    expired = api_client.get("/api/v1/health", headers={"Origin": "http://localhost:1421"})
    assert expired.headers["access-control-allow-origin"] == "http://localhost:1421"
    assert expired.json()["success"] is False
    assert api_client.get("/api/v1/health", headers=AUTH).json()["data"]["ready"] is True
    assert api_client.get("/api/v1/health", headers=AUTH).json()["data"]["protocol"] == 2
    blocked = api_client.get("/api/v1/health", headers=dict(AUTH, Origin="https://attacker.example"))
    assert blocked.status_code == 403
    assert "access-control-allow-origin" not in blocked.headers


def test_business_routes_preserve_methods_paths_and_names(configuration_directory):
    """验证十三个普通业务接口完整注册且保留方法、路径和名称。

    Args:
        configuration_directory: 临时配置目录。

    Returns:
        None  # 接口没有遗漏或重复，静态路径排在详情路径之前
    """
    # 按原有顺序列出普通业务接口。
    expected_routes = [
        ("GET", "/api/v1/machines", "list_machines"),
        ("POST", "/api/v1/machines", "create_machine"),
        ("PUT", "/api/v1/machines/{machine_id}", "update_machine"),
        ("DELETE", "/api/v1/machines/{machine_id}", "delete_machine"),
        ("GET", "/api/v1/records", "list_records"),
        ("GET", "/api/v1/records/machines", "record_machines"),
        ("GET", "/api/v1/records/summary", "record_summary"),
        ("GET", "/api/v1/records/{cycle_id}", "record_detail"),
        ("POST", "/api/v1/records/{cycle_id}/review", "review_record"),
        ("GET", "/api/v1/abnormal-events", "abnormal_events"),
        ("GET", "/api/v1/abnormal-events/machines", "abnormal_machines"),
        ("GET", "/api/v1/abnormal-events/{event_id}", "abnormal_detail"),
        ("PUT", "/api/v1/abnormal-events/{event_id}/handling", "set_abnormal_handling"),
    ]

    # 从完整应用读取真实注册顺序。
    application = create_app(configuration_directory, token=TOKEN)
    expected_paths = {path for method, path, name in expected_routes}
    actual_routes = [
        (method, route.path, route.name)
        for route in iter_route_contexts(application.routes)
        if route.path in expected_paths
        for method in sorted(route.methods)
    ]
    assert actual_routes == expected_routes


def test_business_queries_use_shared_services_and_match_static_paths(api_client, monkeypatch):
    """验证各领域查询复用共享服务，静态接口不进入详情入口。

    Args:
        api_client: 使用真实服务及临时数据库的回环客户端。
        monkeypatch: pytest 提供的属性替换工具。

    Returns:
        None  # 查询保持认证要求，重复请求复用服务且命中正确入口
    """
    # 记录两个详情入口的调用。
    record_service = api_client.app.state.cycle_record_service
    event_service = api_client.app.state.abnormal_event_service
    record_details = Mock(wraps=record_service.get_record_details)
    event_details = Mock(wraps=event_service.get_event)
    monkeypatch.setattr(record_service, "get_record_details", record_details)
    monkeypatch.setattr(event_service, "get_event", event_details)

    # 逐个核对列表、机器选项和统计请求使用的共享服务。
    for service_name, method_name, path, result_field in (
        ("machine_service", "list_machines", "/api/v1/machines", "machines"),
        ("cycle_record_service", "list_records", "/api/v1/records", "records"),
        ("cycle_record_service", "list_record_machines", "/api/v1/records/machines", "machines"),
        ("cycle_record_service", "get_daily_summary", "/api/v1/records/summary", "recognition_count"),
        ("abnormal_event_service", "list_events", "/api/v1/abnormal-events", "events"),
        ("abnormal_event_service", "list_machine_ids", "/api/v1/abnormal-events/machines", "machine_ids"),
    ):
        shared_service = getattr(api_client.app.state, service_name)
        query = Mock(wraps=getattr(shared_service, method_name))
        monkeypatch.setattr(shared_service, method_name, query)

        # 未认证请求不能进入查询服务。
        assert api_client.get(path).status_code == 401
        query.assert_not_called()

        # 重复请求继续使用同一服务实例。
        for _ in range(2):
            response = api_client.get(path, headers=AUTH)
            assert response.status_code == 200
            assert result_field in response.json()["data"]
        assert query.call_count == 2
        assert getattr(api_client.app.state, service_name) is shared_service

    # 静态接口没有被动态详情接口截获。
    record_details.assert_not_called()
    event_details.assert_not_called()


@pytest.mark.parametrize("host", ["attacker.example", "127.0.0.1.attacker.example", "[invalid"])
def test_dns_rebinding_and_malformed_host_are_rejected(api_client, host):
    """拒绝重绑定主机名和损坏的 IPv6 Host。

    Args:
        api_client: 回环 API 客户端。
        host: 恶意或损坏的 Host 请求头。

    Returns:
        None  # 所有 Host 均返回统一 HTTP 403
    """
    response = api_client.get("/api/v1/health", headers=dict(AUTH, Host=host))
    assert response.status_code == 403
    assert response.json()["success"] is False


def test_non_ascii_authorization_cannot_crash_middleware(api_client):
    """将非 ASCII 认证头视为无效令牌而不是服务器异常。

    Args:
        api_client: 回环 API 客户端。

    Returns:
        None  # 非 ASCII 输入返回 HTTP 401
    """
    response = api_client.get("/api/v1/health", headers={b"authorization": b"Bearer \xff"})
    assert response.status_code == 401


def test_remote_peer_is_rejected(configuration_directory):
    """即使持有正确令牌也不接受非回环网络连接。

    Args:
        configuration_directory: 测试配置目录。

    Returns:
        None  # 非回环客户端返回 HTTP 403
    """
    application = create_app(configuration_directory, token=TOKEN)
    with TestClient(application, base_url="http://127.0.0.1", client=("192.0.2.4", 1000)) as client:
        assert client.get("/api/v1/health", headers=AUTH).status_code == 403


def test_machine_crud_and_error_envelope(api_client):
    """通过原服务完成机器增改查和软删除。

    Args:
        api_client: 回环 API 客户端。

    Returns:
        None  # 业务服务结果与输入校验均保持统一格式
    """
    body = {"machine_name": " 一号机 ", "camera_serial": "CAM1", "frequency_meter_serial": "FREQ1"}
    created = api_client.post("/api/v1/machines", json=body, headers=AUTH)
    assert created.status_code == 200
    machine_id = created.json()["data"]["machine_id"]
    listed = api_client.get("/api/v1/machines", headers=AUTH).json()["data"]["machines"]
    assert listed[0]["machine_name"] == "一号机"
    duplicate = api_client.post("/api/v1/machines", json=body, headers=AUTH)
    assert duplicate.status_code == 409
    assert duplicate.json()["data"]["field"] == "machine_name"
    body["machine_name"] = "新名称"
    assert api_client.put(f"/api/v1/machines/{machine_id}", json=body, headers=AUTH).json()["success"]
    assert api_client.delete(f"/api/v1/machines/{machine_id}", headers=AUTH).json()["success"]
    assert api_client.get("/api/v1/machines", headers=AUTH).json()["data"]["machines"] == []
    invalid = api_client.post("/api/v1/machines", json=dict(body, enabled="true"), headers=AUTH)
    assert invalid.status_code == 422
    assert set(invalid.json()) == {"success", "data", "message"}


@pytest.mark.parametrize("status", ["starting", "running", "stopping"])
def test_machine_and_configuration_writes_blocked_in_active_states(api_client, status):
    """在启动、运行和停止清理阶段从后端拒绝全部配置写入。

    Args:
        api_client: 回环 API 客户端。
        status: 宿主生命周期状态。

    Returns:
        None  # 状态锁不依赖前端是否禁用按钮
    """
    snapshot = api_client.get("/api/v1/configuration", headers=AUTH).json()["data"]
    host = api_client.app.state.runtime_host
    host.status = status
    body = {"machine_name": "机", "camera_serial": "CAM1", "frequency_meter_serial": "FREQ1"}
    assert api_client.post("/api/v1/machines", json=body, headers=AUTH).status_code == 409
    assert api_client.put("/api/v1/machines/1", json=body, headers=AUTH).status_code == 409
    assert api_client.delete("/api/v1/machines/1", headers=AUTH).status_code == 409
    saved = api_client.put("/api/v1/configuration", json={
        "settings": {"camera_gain": 2.0}, "revision": snapshot["revision"],
    }, headers=AUTH)
    assert saved.status_code == 409
    host.status = "stopped"


def test_configuration_revision_rejects_stale_client(api_client):
    """配置读写沿用业务校验并阻止两个窗口覆盖彼此修改。

    Args:
        api_client: 回环 API 客户端。

    Returns:
        None  # 有效修改成功，旧版本和只读字段写入均被拒绝
    """
    baseline = api_client.get("/api/v1/configuration", headers=AUTH).json()["data"]
    assert isinstance(baseline["settings"]["database_path"], str)
    changed = api_client.put("/api/v1/configuration", json={
        "settings": {"camera_gain": 2.5}, "revision": baseline["revision"],
    }, headers=AUTH)
    assert changed.json()["success"]
    assert changed.json()["data"]["revision"] != baseline["revision"]
    api_client.get("/api/v1/configuration", headers=AUTH)
    stale = api_client.put("/api/v1/configuration", json={
        "settings": {"camera_gain": 3.5}, "revision": baseline["revision"],
    }, headers=AUTH)
    assert stale.status_code == 409
    assert stale.json()["data"]["field"] == "revision"
    protected = api_client.post("/api/v1/configuration/validate", json={
        "settings": {"database_path": "/tmp/other.sqlite3"},
    }, headers=AUTH)
    assert protected.status_code == 400


def test_cross_process_owner_blocks_configuration_changes(api_client):
    """即使本 API 未监测也不能修改其他实例正在使用的机器配置。

    Args:
        api_client: 回环 API 客户端。

    Returns:
        None  # 操作系统设备锁在 HTTP 写入层生效
    """
    with HardwareOwnershipLock():
        response = api_client.post("/api/v1/machines", json={
            "machine_name": "机", "camera_serial": "CAM1", "frequency_meter_serial": "FREQ1",
        }, headers=AUTH)
    assert response.status_code == 409
    assert "其他监测实例" in response.json()["message"]


def test_record_filters_and_missing_details(api_client):
    """验证记录筛选参数、分页上限和缺失详情结果。

    Args:
        api_client: 回环 API 客户端。

    Returns:
        None  # 空数据库查询不触发 OCR、相机或 Modbus
    """
    response = api_client.get("/api/v1/records?text_length=20&text_query=abc", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["data"]["records"] == []
    assert api_client.get("/api/v1/records?page_size=201", headers=AUTH).status_code == 422
    assert api_client.get("/api/v1/records?text_length=7", headers=AUTH).status_code == 400
    assert api_client.get("/api/v1/records/missing", headers=AUTH).status_code == 404
    assert api_client.get("/api/v1/abnormal-events/123", headers=AUTH).status_code == 404
    assert api_client.get("/api/v1/records/summary", headers=AUTH).json()["data"]["recognition_count"] == 0


def test_authenticated_shutdown_is_explicit(api_client):
    """只有认证退出命令才设置进程关闭通知。

    Args:
        api_client: 回环 API 客户端。

    Returns:
        None  # 普通查询和未认证退出均不改变进程状态
    """
    assert api_client.post("/api/v1/shutdown").status_code == 401
    assert not api_client.app.state.shutdown_requested.is_set()
    assert api_client.post("/api/v1/shutdown", headers=AUTH).json()["data"]["accepted"]
    assert api_client.app.state.shutdown_requested.is_set()


@pytest.mark.parametrize("suffix", [
    "records?page=1000000000000000000000000",
    "records?end_date=9999-12-31",
    "records?end_date=9999-12-31&text_length=7",
    "abnormal-events?end_date=9999-12-31",
    "abnormal-events/999999999999999999999",
])
def test_extreme_query_inputs_fail_validation_without_database_overflow(api_client, suffix):
    """在访问 SQLite 或日期转换前拒绝超界外部输入。

    Args:
        api_client: 回环 API 客户端。
        suffix: 极值查询或主键请求。

    Returns:
        None  # 极值输入返回统一 HTTP 422
    """
    response = api_client.get("/api/v1/" + suffix, headers=AUTH)
    assert response.status_code == 422
    assert response.json()["success"] is False


def test_unexpected_error_keeps_trusted_origin_and_private_cache_headers(configuration_directory):
    """最外层服务器错误响应也允许可信前端读取统一错误信息。

    Args:
        configuration_directory: 测试配置目录。

    Returns:
        None  # HTTP 500 保留准确来源和禁止缓存头
    """
    application = create_app(configuration_directory, token=TOKEN)
    with TestClient(
        application, base_url="http://127.0.0.1", client=("127.0.0.1", 1000), raise_server_exceptions=False,
    ) as client:
        application.state.cycle_record_service.list_records = Mock(side_effect=RuntimeError("隔离未知故障"))
        response = client.get(
            "/api/v1/records",
            headers=dict(AUTH, Origin="http://localhost:1421"),
        )
    assert response.status_code == 500
    assert response.json()["success"] is False
    assert response.headers["access-control-allow-origin"] == "http://localhost:1421"
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    ("yaml_value", "visible_value"),
    [(".nan", "NaN"), (".inf", "Infinity"), ("-.inf", "-Infinity")],
)
def test_invalid_configuration_number_remains_visible_and_repairable(
    configuration_directory,
    yaml_value,
    visible_value,
):
    """非有限 YAML 数字不会使配置页崩溃或被静默转换为设备默认值。

    Args:
        configuration_directory: 测试配置目录。
        yaml_value: YAML 表示的非法数字。
        visible_value: API 使用的可见原始文本。

    Returns:
        None  # 非法值可见、可定位，并能通过正常版本校验修正
    """
    path = configuration_directory / "config.yaml"
    path.write_text(path.read_text().replace("camera_gain: 1.0", f"camera_gain: {yaml_value}"))
    application = create_app(configuration_directory, token=TOKEN)
    with TestClient(application, base_url="http://127.0.0.1", client=("127.0.0.1", 1000)) as client:
        response = client.get("/api/v1/configuration", headers=AUTH)
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["settings"]["camera_gain"] == visible_value
        assert data["invalid_fields"][0]["field"] == "camera_gain"
        saved = client.put("/api/v1/configuration", headers=AUTH, json={
            "settings": {"camera_gain": 2.5}, "revision": data["revision"],
        })
        assert saved.json()["success"]
        assert saved.json()["data"]["invalid_fields"] == []


@pytest.mark.asyncio
async def test_application_lifespan_shares_services_and_waits_for_shutdown(configuration_directory, monkeypatch):
    """验证默认启动仅准备业务服务，退出等待宿主完成清理。

    Args:
        configuration_directory: 临时配置目录。
        monkeypatch: pytest 替换工具。

    Returns:
        None  # 默认服务共享、监测未启动且退出等待已验证
    """
    import asyncio
    from unittest.mock import AsyncMock

    from src.service.abnormal_event_service import AbnormalEventService
    from src.service.configuration_service import ConfigurationService
    from src.service.machine_service import MachineService
    from src.service.cycle_record_service import CycleRecordService

    # 普通应用启动不得创建连接设备和初始化 OCR 的运行时。
    initialize_runtime = Mock(side_effect=AssertionError("普通启动不应创建运行时"))
    monkeypatch.setattr("src.runtime.system_runtime.SystemRuntime.__init__", initialize_runtime)

    # 进入默认生命周期，核对共享服务和未启动状态。
    application = create_app(configuration_directory, token=TOKEN)
    lifecycle = application.router.lifespan_context(application)
    await lifecycle.__aenter__()
    host = application.state.runtime_host
    assert isinstance(application.state.machine_service, MachineService)
    assert isinstance(application.state.cycle_record_service, CycleRecordService)
    assert isinstance(application.state.abnormal_event_service, AbnormalEventService)
    assert isinstance(application.state.configuration_service, ConfigurationService)
    assert host.machine_reader == application.state.machine_service.list_machines
    assert host.runtime is None
    assert host.task is None
    assert host.status == "stopped"
    initialize_runtime.assert_not_called()

    # 暂停退出清理，确认生命周期等待 shutdown 返回。
    shutdown_entered = asyncio.Event()
    release_shutdown = asyncio.Event()
    original_shutdown = host.shutdown

    async def pause_shutdown():
        """暂停宿主退出并继续原始清理。

        Args:
            无外部参数。

        Returns:
            None  # 原始宿主清理已完成
        """
        shutdown_entered.set()
        await release_shutdown.wait()
        await original_shutdown()

    shutdown = AsyncMock(side_effect=pause_shutdown)
    monkeypatch.setattr(host, "shutdown", shutdown)
    exit_task = asyncio.create_task(lifecycle.__aexit__(None, None, None))
    try:
        await asyncio.wait_for(shutdown_entered.wait(), timeout=5)
        assert not exit_task.done()
    finally:
        release_shutdown.set()
        await asyncio.wait_for(exit_task, timeout=5)
    shutdown.assert_awaited_once()
    assert host.closing


def test_evidence_uses_shared_measurement_service_and_authentication(api_client, tmp_path):
    """验证证据接口从应用状态取得测量服务并保留认证边界。

    Args:
        api_client: 回环 API 客户端。
        tmp_path: pytest 临时目录。

    Returns:
        None  # 未认证不查记录，已认证访问共享服务的授权目录
    """
    service = api_client.app.state.cycle_record_service
    service.get_record = Mock(return_value={"record": {"evidence_directory": str(tmp_path)}})
    url = "/api/v1/records/session-one/evidence"
    assert api_client.get(url).status_code == 401
    service.get_record.assert_not_called()

    # 只枚举文件身份，不读取或比较图片内容。
    (tmp_path / "frame.jpg").write_bytes(b"evidence identity only")
    response = api_client.get(url, headers=AUTH)
    assert response.status_code == 200
    assert response.json()["data"]["count"] == 1
    service.get_record.assert_called_with("session-one")
    assert all(request.args == ("session-one",) for request in service.get_record.call_args_list)


def test_review_and_abnormal_handling_remain_available_during_monitoring(api_client):
    """验证运行与设备占用期间仍允许人工复核和异常处理。

    Args:
        api_client: 使用真实服务和临时数据库的回环客户端。

    Returns:
        None  # 两种人工操作真实落库，复核重复和缺失目标保留刷新标记
    """
    # 写入待复核的周期记录。
    record_service = api_client.app.state.cycle_record_service
    database_path = record_service.cycle_record_repo.database_path
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute(
            "INSERT INTO cycle_records "
            "(cycle_id, machine_id, start_time, finish_time, recognized_lines, evidence_directory, needs_review) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("review-session", "1", "2026-10-01T00:00:00+00:00", "2026-10-01T00:01:00+00:00", '["ABC"]', "", 1),
        )

    # 写入待人工处理的异常事件。
    event_service = api_client.app.state.abnormal_event_service
    event_id = event_service.abnormal_event_repo.insert(
        100.0,
        "1",
        "review-session",
        "测试异常",
    )
    host = api_client.app.state.runtime_host
    host.status = "running"

    # 持有设备锁时继续执行人工操作。
    try:
        with HardwareOwnershipLock():
            reviewed = api_client.post("/api/v1/records/%20review-session%20/review", json={}, headers=AUTH)
            handled = api_client.put(
                f"/api/v1/abnormal-events/{event_id}/handling",
                json={"handling_status": "handled"},
                headers=AUTH,
            )
        assert reviewed.status_code == 200
        assert reviewed.json() == {"success": True, "data": None, "message": ""}
        assert handled.status_code == 200
        assert record_service.get_record("review-session")["record"]["reviewed_at"] is not None
        handled_event = event_service.get_event(event_id)["event"]
        assert handled_event["handling_status"] == AbnormalHandlingStatus.HANDLED
        assert handled_event["update_time"] > handled_event["create_time"]

        # 重复复核和缺失记录继续返回原有刷新标记。
        for cycle_id in ("review-session", "missing-session"):
            response = api_client.post(f"/api/v1/records/{cycle_id}/review", json={}, headers=AUTH)
            assert response.status_code == 409
            assert response.json() == {
                "success": False,
                "data": True,
                "message": "该记录已完成复核。",
            }
    finally:
        host.status = "stopped"
