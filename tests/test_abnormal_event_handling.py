"""验证异常处理状态的迁移、持久化、组合筛选和本机接口边界。"""

import sqlite3
import time as system_time
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from src.repo.abnormal_event_repo import AbnormalEventRepo
from src.api.app import create_app
from src.runtime.runtime_host import RuntimeHost
from src.service.abnormal_event_service import AbnormalEventService, AbnormalEventServiceError


TOKEN = "abnormal-handling-test-token-0000000000000000"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
RAW_PAYLOAD = '{\n  "message": "相机断开",\n  "unknown": [0, false, null]\n}'


@contextmanager
def open_service_client(service: AbnormalEventService):
    """注入异常服务并提供带生命周期的回环客户端。

    Args:
        service: 当前测试使用的异常事件服务。

    Returns:
        TestClient(...)  # 已认证的临时 API 客户端
    """
    directory = Path("unused-test-config")
    application = create_app(
        directory,
        token=TOKEN,
        machine_service=Mock(),
        measurement_record_service=Mock(),
        abnormal_event_service=service,
        runtime_host=RuntimeHost(directory, lambda: {"machines": []}),
    )
    with TestClient(
        application,
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 51003),
        headers=AUTH,
    ) as client:
        yield client


@pytest.fixture
def handling_repo(tmp_path: Path) -> AbnormalEventRepo:
    """建立仅供当前测试使用的空异常事件数据库。

    Args:
        tmp_path: pytest 提供的临时目录。

    Returns:
        AbnormalEventRepo(...)  # 已初始化临时数据库的仓储
    """
    database_path = tmp_path / "handling.sqlite3"
    with closing(sqlite3.connect(database_path)) as connection, connection:
        AbnormalEventRepo.create_table(connection)
    return AbnormalEventRepo(database_path)


@pytest.fixture
def handling_configuration(tmp_path: Path) -> Path:
    """准备不会连接真实设备的临时 API 配置。

    Args:
        tmp_path: pytest 提供的临时目录。

    Returns:
        Path(...)  # 所有数据均写入临时目录的配置位置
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
def handling_client(handling_configuration: Path):
    """建立只初始化表结构而不启动监测的 API 客户端。

    Args:
        handling_configuration: 使用临时数据库的配置目录。

    Returns:
        TestClient(...)  # 真实服务及仓储支持的回环测试客户端
    """
    application = create_app(handling_configuration, token=TOKEN)
    with TestClient(application, base_url="http://127.0.0.1", client=("127.0.0.1", 52000)) as client:
        yield client


@pytest.mark.parametrize("has_handled_column", [False, True])
def test_old_schema_migration_preserves_rows_and_can_repeat(tmp_path: Path, has_handled_column: bool) -> None:
    """迁移旧表时保留历史数据，并允许重复初始化。

    Args:
        tmp_path: pytest 提供的临时目录。
        has_handled_column: 旧数据库是否已经具备处理时间字段。

    Returns:
        None  # 历史记录、已有索引和自增编号保留，新增字段可为空
    """
    # 按历史字段建立表，并保存带显式编号的原始事件。
    database_path = tmp_path / "old-events.sqlite3"
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute(
            "CREATE TABLE abnormal_events (abnormal_event_id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "created_at REAL NOT NULL, machine_id TEXT, session_id TEXT, "
            "reason TEXT NOT NULL, payload_json TEXT NOT NULL)"
        )
        connection.execute("CREATE INDEX old_event_machine_index ON abnormal_events(machine_id)")
        connection.execute(
            "INSERT INTO abnormal_events VALUES (?, ?, ?, ?, ?, ?)",
            (41, 123.25, None, None, "历史原始原因", RAW_PAYLOAD),
        )
        if has_handled_column:
            connection.execute("ALTER TABLE abnormal_events ADD COLUMN handled_at REAL")
        AbnormalEventRepo.create_table(connection)
        AbnormalEventRepo.create_table(connection)

        # 核对新增字段的类型、空值约束以及原有索引。
        columns = connection.execute("PRAGMA table_info(abnormal_events)").fetchall()
        handled_columns = [column for column in columns if column[1] == "handled_at"]
        assert len(handled_columns) == 1
        assert handled_columns[0][2].upper() == "REAL"
        assert handled_columns[0][3] == 0
        assert handled_columns[0][4] is None
        traceback_columns = [column for column in columns if column[1] == "traceback_text"]
        assert len(traceback_columns) == 1
        assert traceback_columns[0][2].upper() == "TEXT"
        assert traceback_columns[0][3] == 0
        assert traceback_columns[0][4] is None
        assert "old_event_machine_index" in {
            index[1] for index in connection.execute("PRAGMA index_list(abnormal_events)").fetchall()
        }

    # 历史记录默认待处理，后续插入继续沿用原有自增编号。
    repository = AbnormalEventRepo(database_path)
    assert repository.get_event(41) == {
        "abnormal_event_id": 41,
        "created_at": 123.25,
        "machine_id": None,
        "session_id": None,
        "reason": "历史原始原因",
        "payload_json": RAW_PAYLOAD,
        "handled_at": None,
        "traceback_text": None,
    }
    new_id = repository.insert(150.0, "1", "new-session", "新事件", "{}")
    assert new_id == 42
    assert repository.get_event(new_id)["handled_at"] is None

    # 再次初始化不能清除已完成的人工处理标记。
    repository.set_handling_status(41, "handled", 200.0)
    with closing(sqlite3.connect(database_path)) as connection, connection:
        AbnormalEventRepo.create_table(connection)
    assert repository.get_event(41)["handled_at"] == 200.0
    assert len(repository.list_events()) == 2


def test_repo_mark_undo_and_remark_preserve_original_event(handling_repo: AbnormalEventRepo) -> None:
    """标记和撤销只改变处理时间，并保留本次首次标记时间。

    Args:
        handling_repo: 使用空临时数据库的异常仓储。

    Returns:
        None  # 重复标记幂等，撤销后重新标记使用新时间，原始字段保持不变
    """
    # 保存目标事件及相邻事件，以核对更新范围。
    event_id = handling_repo.insert(
        123.5,
        "1",
        "target-session",
        "原始异常原因",
        RAW_PAYLOAD,
        traceback_text="Traceback: 保留技术内容\nValueError: 失败\n",
    )
    neighbor_id = handling_repo.insert(124.5, "2", "neighbor-session", "其他事件", "{}")
    original = handling_repo.get_event(event_id)
    neighbor = handling_repo.get_event(neighbor_id)
    assert original["handled_at"] is None
    assert original["traceback_text"] == "Traceback: 保留技术内容\nValueError: 失败\n"
    assert "traceback_text" not in handling_repo.list_events()[0]
    assert "traceback_text" not in handling_repo.get_event_page()["events"][0]

    # 首次标记和重复标记始终返回原始事件加首次处理时间。
    first = handling_repo.set_handling_status(event_id, "handled", 400.25)
    repeated = handling_repo.set_handling_status(event_id, "handled", 500.25)
    assert first == dict(original, handled_at=400.25)
    assert repeated == first
    assert AbnormalEventRepo(handling_repo.database_path).get_event(event_id) == first

    # 撤销可重复执行，重新标记建立新的处理时间。
    undone = handling_repo.set_handling_status(event_id, "pending", 600.25)
    repeated_undo = handling_repo.set_handling_status(event_id, "pending", 700.25)
    remarked = handling_repo.set_handling_status(event_id, "handled", 800.25)
    assert undone == original
    assert repeated_undo == original
    assert remarked == dict(original, handled_at=800.25)

    # 新仓储连接与数据库原始列均看到相同结果。
    reopened = AbnormalEventRepo(handling_repo.database_path)
    assert reopened.get_event(event_id) == remarked
    assert reopened.get_event(neighbor_id) == neighbor
    with closing(sqlite3.connect(handling_repo.database_path)) as connection:
        row = connection.execute(
            "SELECT created_at, machine_id, session_id, reason, payload_json, handled_at "
            "FROM abnormal_events WHERE abnormal_event_id = ?",
            (event_id,),
        ).fetchone()
    assert row == (123.5, "1", "target-session", "原始异常原因", RAW_PAYLOAD, 800.25)


def test_service_generates_timestamp_and_reads_persisted_state(
    handling_repo: AbnormalEventRepo,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """服务生成处理时间，并在重建服务后读取持久化状态。

    Args:
        handling_repo: 使用空临时数据库的异常仓储。
        monkeypatch: pytest 提供的时间替换工具。

    Returns:
        None  # 服务返回完整事件，独立服务连接可读取标记和撤销结果
    """
    # 将系统时间固定为可验证值，不依赖测试执行速度。
    event_id = handling_repo.insert(123.0, "1", "session", "相机异常", RAW_PAYLOAD)
    service = AbnormalEventService(handling_repo)
    monkeypatch.setattr(system_time, "time", lambda: 900.5)
    response = service.set_handling_status(event_id, "handled")
    assert set(response) == {"event"}
    assert response["event"] == dict(handling_repo.get_event(event_id), handled_at=900.5)
    assert "payload_summary" not in response["event"]

    # 新建服务通过独立连接读取已提交的标记。
    reopened = AbnormalEventService(AbnormalEventRepo(handling_repo.database_path))
    assert reopened.get_event(event_id) == response
    assert reopened.list_events(handling_status="pending")["events"] == []
    assert reopened.list_events(handling_status="handled")["events"][0]["handled_at"] == 900.5

    # 撤销提交到磁盘后，后续读取恢复待处理状态。
    monkeypatch.setattr(system_time, "time", lambda: 1000.5)
    undone = reopened.set_handling_status(event_id, "pending")
    assert undone["event"]["handled_at"] is None
    assert service.get_event(event_id) == undone
    assert service.list_events(handling_status="handled")["events"] == []


@pytest.mark.parametrize("handling_status", ["pending", "handled"])
def test_missing_event_is_not_inserted(handling_repo: AbnormalEventRepo, handling_status: str) -> None:
    """更新不存在的编号时不创建新事件。

    Args:
        handling_repo: 使用空临时数据库的异常仓储。
        handling_status: 待写入的有效处理状态。

    Returns:
        None  # 仓储和服务返回缺失结果，数据库行数保持为零
    """
    assert handling_repo.set_handling_status(123, handling_status, 400.0) is None
    assert AbnormalEventService(handling_repo).set_handling_status(123, handling_status) == {"event": None}
    assert handling_repo.list_events() == []


def test_composed_filters_apply_before_pagination_in_every_layer(handling_repo: AbnormalEventRepo) -> None:
    """机器、周期、日期和处理状态共同筛选后再统计与分页。

    Args:
        handling_repo: 使用空临时数据库的异常仓储。

    Returns:
        None  # 各查询层采用同一筛选条件，空页面仍返回正确总数
    """
    # 使用本地自然日边界，覆盖端点、相同时间和其他机器周期。
    selected_date = date(2026, 10, 1)
    start_timestamp = datetime.combine(selected_date, time.min).timestamp()
    end_timestamp = datetime.combine(selected_date + timedelta(days=1), time.min).timestamp()
    target_ids = []
    for timestamp in (start_timestamp, start_timestamp + 3600, start_timestamp + 3600, end_timestamp - 0.001):
        target_ids.append(handling_repo.insert(timestamp, "1", "target-session", "目标事件", RAW_PAYLOAD))
    for timestamp, machine_id, session_id in (
        (start_timestamp - 0.001, "1", "target-session"),
        (end_timestamp, "1", "target-session"),
        (start_timestamp + 3600, "2", "target-session"),
        (start_timestamp + 3600, "1", "other-session"),
    ):
        event_id = handling_repo.insert(timestamp, machine_id, session_id, "排除事件", "{}")
        handling_repo.set_handling_status(event_id, "handled", 50.0)

    # 保留一条待处理记录，其余目标记录设置为已处理。
    for event_id in target_ids[:3]:
        handling_repo.set_handling_status(event_id, "handled", 0.0)
    expected_ids = list(reversed(target_ids[:3]))
    repo_filters = {
        "machine_id": "1",
        "session_id": "target-session",
        "start_created_at": start_timestamp,
        "end_created_at": end_timestamp,
        "handling_status": "handled",
    }
    matching = handling_repo.list_events(**repo_filters)
    assert [event["abnormal_event_id"] for event in matching] == expected_ids
    assert all(event["handled_at"] == 0.0 for event in matching)

    # 分页计数包含相同过滤条件，并在超出末页时保留总数。
    first_page = handling_repo.get_event_page(**repo_filters, limit=2, offset=0)
    second_page = handling_repo.get_event_page(**repo_filters, limit=2, offset=2)
    empty_page = handling_repo.get_event_page(**repo_filters, limit=2, offset=4)
    assert first_page["total"] == second_page["total"] == empty_page["total"] == 3
    assert [event["abnormal_event_id"] for event in first_page["events"]] == expected_ids[:2]
    assert [event["abnormal_event_id"] for event in second_page["events"]] == expected_ids[2:]
    assert empty_page["events"] == []

    # 服务将日期转换为相同边界，并保留完整查询兼容性。
    service = AbnormalEventService(handling_repo)
    service_filters = {
        "machine_id": "1",
        "session_id": "target-session",
        "start_date": selected_date,
        "end_date": selected_date,
    }
    all_events = service.list_events(**service_filters)["events"]
    pending = service.list_events(**service_filters, handling_status="pending")["events"]
    handled = service.list_events(**service_filters, handling_status="handled")["events"]
    assert [event["abnormal_event_id"] for event in all_events] == list(reversed(target_ids))
    assert [event["abnormal_event_id"] for event in pending] == target_ids[3:]
    assert [event["abnormal_event_id"] for event in handled] == expected_ids
    assert all(event["payload_summary"] == "相机断开" for event in handled)

    # API 清理机器和周期空白，并传递状态及分页。
    with open_service_client(service) as client:
        response = client.get("/api/v1/abnormal-events", params={
            "machine_id": " 1 ",
            "session_id": " target-session ",
            "start_date": selected_date.isoformat(),
            "end_date": selected_date.isoformat(),
            "handling_status": "handled",
            "page": 3,
            "page_size": 2,
        })
    assert response.status_code == 200
    assert response.json()["data"] == {
        "events": [],
        "total": 3,
        "page": 3,
        "page_size": 2,
        "total_pages": 2,
    }
    assert service.list_events("1", "target", handling_status="handled")["events"] == []


@pytest.mark.parametrize("error_type", [sqlite3.OperationalError, sqlite3.IntegrityError, sqlite3.DatabaseError])
def test_write_errors_are_translated_by_service_and_api(error_type: type[sqlite3.Error]) -> None:
    """将 SQLite 写入错误转换为可展示的中文失败信息。

    Args:
        error_type: 仓储在写入时抛出的数据库异常类型。

    Returns:
        None  # 服务保留异常链，API 返回失败结果且不暴露底层数据库信息
    """
    # 仓储写入失败时，服务使用固定业务提示并保留原始异常。
    repository = Mock(spec=AbnormalEventRepo)
    original_error = error_type("internal database path must not leak")
    repository.set_handling_status.side_effect = original_error
    service = AbnormalEventService(repository)
    with pytest.raises(AbnormalEventServiceError, match="^异常处理状态保存失败。$") as captured:
        service.set_handling_status(1, "handled")
    assert captured.value.__cause__ is original_error

    # API 返回业务失败，不暴露 SQLite 异常内容。
    with open_service_client(service) as client:
        response = client.put("/api/v1/abnormal-events/1/handling", json={"handling_status": "handled"})
    assert response.status_code == 400
    assert response.json()["message"] == "异常处理状态保存失败。"
    assert "internal" not in response.text


@pytest.mark.parametrize("handling_status", ["", "all", "HANDLED", " handled ", "invalid", None, True, 1])
def test_api_rejects_invalid_write_status_without_calling_service(handling_status: object) -> None:
    """API 拒绝非法写入状态，不调用持久化服务。

    Args:
        handling_status: 不属于待处理或已处理的状态值。

    Returns:
        None  # 返回失败结果，异常事件服务未执行任何写入
    """
    service = Mock(spec=AbnormalEventService)
    with open_service_client(service) as client:
        response = client.put("/api/v1/abnormal-events/1/handling", json={"handling_status": handling_status})
    assert response.status_code == 422
    assert response.json()["success"] is False
    assert response.json()["message"]
    service.set_handling_status.assert_not_called()


def test_api_mark_undo_and_list_filters_return_persisted_rows(handling_client: TestClient) -> None:
    """HTTP 标记、撤销和状态筛选返回一致的完整持久化事件。

    Args:
        handling_client: 使用真实服务及临时数据库的回环客户端。

    Returns:
        None  # 接口可重复标记和撤销，分页总数随状态变化且原始内容不变
    """
    # 写入两条原始事件，默认状态均为待处理。
    repository = handling_client.app.state.abnormal_event_service.abnormal_event_repo
    event_id = repository.insert(
        123.0,
        "1",
        "target-session",
        "原始原因",
        RAW_PAYLOAD,
        traceback_text="Traceback: 完整技术详情\nValueError: 失败\n",
    )
    neighbor_id = repository.insert(124.0, "1", "other-session", "其他原因", "{}")
    original = repository.get_event(event_id)
    endpoint = f"/api/v1/abnormal-events/{event_id}/handling"
    pending = handling_client.get("/api/v1/abnormal-events?handling_status=pending", headers=AUTH)
    assert pending.status_code == 200
    assert pending.json()["data"]["total"] == 2
    assert all(event["handled_at"] is None for event in pending.json()["data"]["events"])

    # 标记响应返回完整原始行，重复标记不覆盖首次时间。
    first = handling_client.put(endpoint, json={"handling_status": "handled"}, headers=AUTH)
    assert first.status_code == 200
    assert first.json()["success"] is True
    handled_event = first.json()["data"]["event"]
    assert isinstance(handled_event["handled_at"], float)
    assert handled_event["handled_at"] > 0
    assert handled_event["traceback_text"] == "Traceback: 完整技术详情\nValueError: 失败\n"
    assert handled_event == dict(original, handled_at=handled_event["handled_at"])
    repeated = handling_client.put(endpoint, json={"handling_status": "handled"}, headers=AUTH)
    assert repeated.json()["data"]["event"] == handled_event

    # 详情及独立服务连接读取同一提交结果，列表保留摘要。
    detail = handling_client.get(f"/api/v1/abnormal-events/{event_id}", headers=AUTH)
    assert detail.json()["data"]["event"] == handled_event
    reopened = AbnormalEventService(AbnormalEventRepo(repository.database_path))
    assert reopened.get_event(event_id)["event"] == handled_event
    handled = handling_client.get("/api/v1/abnormal-events?handling_status=handled", headers=AUTH).json()["data"]
    assert handled["total"] == 1
    listed_event = dict(handled_event, payload_summary="相机断开")
    listed_event.pop("traceback_text")
    assert handled["events"] == [listed_event]
    assert handling_client.get("/api/v1/abnormal-events", headers=AUTH).json()["data"]["total"] == 2

    # 相同查询的空页面保留筛选后数量。
    empty_page = handling_client.get(
        "/api/v1/abnormal-events?handling_status=handled&page=2&page_size=1", headers=AUTH,
    ).json()["data"]
    assert empty_page["events"] == []
    assert empty_page["total"] == 1
    assert empty_page["total_pages"] == 1

    # 撤销后目标回到待处理列表，相邻事件保持原状。
    undone = handling_client.put(endpoint, json={"handling_status": "pending"}, headers=AUTH)
    assert undone.status_code == 200
    assert undone.json()["data"]["event"] == original
    assert reopened.get_event(event_id)["event"] == original
    assert repository.get_event(neighbor_id)["handled_at"] is None
    handled = handling_client.get("/api/v1/abnormal-events?handling_status=handled", headers=AUTH).json()["data"]
    assert handled["events"] == []
    assert handled["total"] == 0
    assert handled["total_pages"] == 1


@pytest.mark.parametrize("handling_status", ["pending", "handled"])
def test_api_missing_event_returns_404_without_inserting(handling_client: TestClient, handling_status: str) -> None:
    """有效状态写入缺失事件时返回 404，数据库保持为空。

    Args:
        handling_client: 使用临时数据库的回环客户端。
        handling_status: 待写入的有效处理状态。

    Returns:
        None  # 接口返回统一失败格式，缺失编号没有被创建
    """
    response = handling_client.put(
        "/api/v1/abnormal-events/123/handling", json={"handling_status": handling_status}, headers=AUTH,
    )
    assert response.status_code == 404
    assert response.json()["success"] is False
    assert set(response.json()) == {"success", "data", "message"}
    assert handling_client.get("/api/v1/abnormal-events", headers=AUTH).json()["data"]["total"] == 0


@pytest.mark.parametrize("body", [
    {},
    None,
    [],
    "handled",
    {"handling_status": "all"},
    {"handling_status": "HANDLED"},
    {"handling_status": " handled "},
    {"handling_status": None},
    {"handling_status": True},
    {"handling_status": 1},
    {"handling_status": ["handled"]},
    {"handling_status": "handled", "handled_at": 100.0},
    {"handling_status": "handled", "reason": "改写原始原因"},
    {"handled_at": 100.0},
])
def test_api_rejects_invalid_body_without_mutation(handling_client: TestClient, body: object) -> None:
    """HTTP 写入仅接受包含有效状态的严格请求体。

    Args:
        handling_client: 使用临时数据库的回环客户端。
        body: 缺失、错误类型、非法状态或含未授权字段的请求体。

    Returns:
        None  # 返回统一 422 响应，原始行及处理时间完全不变
    """
    repository = handling_client.app.state.abnormal_event_service.abnormal_event_repo
    event_id = repository.insert(123.0, "1", "session", "原始原因", RAW_PAYLOAD)
    original = repository.get_event(event_id)
    response = handling_client.put(f"/api/v1/abnormal-events/{event_id}/handling", json=body, headers=AUTH)
    assert response.status_code == 422
    assert response.json()["success"] is False
    assert set(response.json()) == {"success", "data", "message"}
    assert repository.get_event(event_id) == original


@pytest.mark.parametrize("event_id", ["0", "-1", "1.5", "true", "abc", str(2**63), "999999999999999999999"])
def test_api_rejects_invalid_event_id(handling_client: TestClient, event_id: str) -> None:
    """在访问 SQLite 前拒绝非法或越界异常编号。

    Args:
        handling_client: 使用临时数据库的回环客户端。
        event_id: 非正整数或超出 SQLite 范围的路径参数。

    Returns:
        None  # 请求返回统一 422，数据库没有创建事件
    """
    response = handling_client.put(
        f"/api/v1/abnormal-events/{event_id}/handling", json={"handling_status": "handled"}, headers=AUTH,
    )
    assert response.status_code == 422
    assert response.json()["success"] is False
    assert handling_client.get("/api/v1/abnormal-events", headers=AUTH).json()["data"]["total"] == 0


@pytest.mark.parametrize("handling_status", ["", "all", "HANDLED", " handled ", "null", "1", "' OR 1=1 --"])
def test_api_rejects_invalid_status_filter(handling_client: TestClient, handling_status: str) -> None:
    """列表状态筛选只接受精确的待处理或已处理值。

    Args:
        handling_client: 使用临时数据库的回环客户端。
        handling_status: 非法的状态查询参数。

    Returns:
        None  # 无效筛选返回统一 422，不被解释为默认查询
    """
    response = handling_client.get(
        "/api/v1/abnormal-events", params={"handling_status": handling_status}, headers=AUTH,
    )
    assert response.status_code == 422
    assert response.json()["success"] is False
    assert set(response.json()) == {"success", "data", "message"}


@pytest.mark.parametrize(("headers", "expected_status"), [
    ({}, 401),
    ({"Authorization": "Bearer expired-token"}, 401),
    (dict(AUTH, Origin="https://attacker.example"), 403),
    (dict(AUTH, Host="127.0.0.1.attacker.example"), 403),
])
def test_api_handling_requires_authentication_and_local_trusted_origin(
    handling_client: TestClient,
    headers: dict,
    expected_status: int,
) -> None:
    """写入处理状态前校验认证、可信来源和本机主机名。

    Args:
        handling_client: 使用临时数据库的回环客户端。
        headers: 缺失认证、无效令牌或不可信来源的请求头。
        expected_status: 对应的认证或来源失败状态码。

    Returns:
        None  # 请求在安全边界被拒绝，数据库记录保持不变
    """
    repository = handling_client.app.state.abnormal_event_service.abnormal_event_repo
    event_id = repository.insert(123.0, "1", "session", "原始原因", RAW_PAYLOAD)
    original = repository.get_event(event_id)
    response = handling_client.put(
        f"/api/v1/abnormal-events/{event_id}/handling", json={"handling_status": "handled"}, headers=headers,
    )
    assert response.status_code == expected_status
    assert response.json()["success"] is False
    assert repository.get_event(event_id) == original
    assert response.headers["cache-control"] == "no-store"


def test_api_handling_rejects_remote_peer(handling_configuration: Path) -> None:
    """持有有效令牌的非回环连接也不能修改处理状态。

    Args:
        handling_configuration: 使用临时数据库的 API 配置目录。

    Returns:
        None  # 远程连接收到 403，事件处理时间保持为空
    """
    application = create_app(handling_configuration, token=TOKEN)
    with TestClient(application, base_url="http://127.0.0.1", client=("192.0.2.4", 52000)) as client:
        repository = client.app.state.abnormal_event_service.abnormal_event_repo
        event_id = repository.insert(123.0, "1", "session", "原始原因", RAW_PAYLOAD)
        response = client.put(
            f"/api/v1/abnormal-events/{event_id}/handling", json={"handling_status": "handled"}, headers=AUTH,
        )
        assert response.status_code == 403
        assert response.json()["success"] is False
        assert repository.get_event(event_id)["handled_at"] is None


def test_api_handling_write_error_does_not_claim_success(
    handling_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """持久化失败通过 HTTP 返回业务失败且不展示内部错误。

    Args:
        handling_client: 使用临时数据库的回环客户端。
        monkeypatch: pytest 提供的故障注入工具。

    Returns:
        None  # 失败响应保留中文提示，原事件没有产生处理标记
    """
    repository = handling_client.app.state.abnormal_event_service.abnormal_event_repo
    event_id = repository.insert(123.0, "1", "session", "原始原因", RAW_PAYLOAD)
    monkeypatch.setattr(repository, "set_handling_status", Mock(side_effect=sqlite3.OperationalError("disk failure")))
    response = handling_client.put(
        f"/api/v1/abnormal-events/{event_id}/handling", json={"handling_status": "handled"}, headers=AUTH,
    )
    assert 400 <= response.status_code < 600
    assert response.json()["success"] is False
    assert response.json()["message"] == "异常处理状态保存失败。"
    assert "disk failure" not in response.text
    assert repository.get_event(event_id)["handled_at"] is None


@pytest.mark.parametrize("handling_status", ["", "all", "HANDLED", " handled ", True, 1])
def test_api_rejects_invalid_list_status_without_querying(handling_status: object) -> None:
    """API 拒绝非法筛选状态，不调用查询服务。

    Args:
        handling_status: 不属于有效筛选状态的外部值。

    Returns:
        None  # API 返回失败且未查询数据库
    """
    service = Mock(spec=AbnormalEventService)
    with open_service_client(service) as client:
        response = client.get("/api/v1/abnormal-events", params={"handling_status": handling_status})
    assert response.status_code == 422
    assert response.json()["success"] is False
    assert response.json()["message"]
    service.list_events.assert_not_called()


@pytest.mark.parametrize("handling_status", ["pending", "handled"])
def test_api_composes_status_machine_session_and_date_filters(
    handling_client: TestClient,
    handling_status: str,
) -> None:
    """HTTP 列表将状态和原有筛选条件共同传递到分页查询。

    Args:
        handling_client: 使用临时数据库的回环客户端。
        handling_status: 当前查询的待处理或已处理状态。

    Returns:
        None  # 只返回同机器、同周期、指定日期和状态匹配的目标事件
    """
    # 保存目标记录，并加入日期端点、其他机器和其他周期。
    repository = handling_client.app.state.abnormal_event_service.abnormal_event_repo
    selected_date = date(2026, 10, 1)
    start_timestamp = datetime.combine(selected_date, time.min).timestamp()
    end_timestamp = datetime.combine(selected_date + timedelta(days=1), time.min).timestamp()
    target_id = repository.insert(start_timestamp, "1", "target-session", "目标原因", RAW_PAYLOAD)
    all_ids = [target_id]
    for timestamp, machine_id, session_id in (
        (start_timestamp - 0.001, "1", "target-session"),
        (end_timestamp, "1", "target-session"),
        (start_timestamp, "2", "target-session"),
        (start_timestamp, "1", "other-session"),
    ):
        all_ids.append(repository.insert(timestamp, machine_id, session_id, "排除事件", "{}"))

    # 设置目标状态，并加入只在状态上不同的记录。
    if handling_status == "handled":
        for event_id in all_ids:
            repository.set_handling_status(event_id, "handled", 100.0)
    opposite_id = repository.insert(start_timestamp, "1", "target-session", "不同状态", "{}")
    if handling_status == "pending":
        repository.set_handling_status(opposite_id, "handled", 100.0)

    # 通过实际请求验证所有过滤参数及筛选后的分页数量。
    response = handling_client.get("/api/v1/abnormal-events", headers=AUTH, params={
        "machine_id": " 1 ",
        "session_id": " target-session ",
        "start_date": selected_date.isoformat(),
        "end_date": selected_date.isoformat(),
        "handling_status": handling_status,
        "page_size": 1,
    })
    assert response.status_code == 200
    result = response.json()["data"]
    assert result["total"] == 1
    assert result["total_pages"] == 1
    assert [event["abnormal_event_id"] for event in result["events"]] == [target_id]
