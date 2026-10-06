"""验证异常处理状态的迁移、持久化、组合筛选和本机接口边界。"""

import json
import sqlite3
import time as system_time
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from src.config_util import AppConfig
from src.database import Database
from src.enums import AbnormalHandlingStatus, EventType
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
        cycle_record_service=Mock(),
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
        AbnormalEventRepo.initialize_schema(connection)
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


def test_runtime_database_initialization_creates_structured_abnormal_table(
    tmp_path: Path,
) -> None:
    """验证正式初始化入口创建的新运行库只包含结构化异常字段。

    Args:
        tmp_path: pytest 提供的临时数据库目录。

    Returns:
        返回示例：
            None  # 新表列名完整，正式写入默认待处理且两个时间相等
    """
    # 通过完整 Database 初始化流程创建临时双库。
    config = AppConfig(
        database_path=tmp_path / "measurements.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
    )
    database = Database(config)
    try:
        database.initialize()

        # 直接检查运行库新表的全部列名。
        with closing(sqlite3.connect(config.recovery_path)) as connection:
            columns = {
                column[1]
                for column in connection.execute("PRAGMA table_info(abnormal_events)")
            }
        assert columns == {
            "abnormal_event_id",
            "create_time",
            "update_time",
            "machine_id",
            "cycle_id",
            "event_type",
            "event_id",
            "reason",
            "detail",
            "frequency_meter_serial",
            "frequency_value_hz",
            "capacity",
            "occupied",
            "handling_status",
            "traceback_text",
        }

        # 使用正式异常写入接口保存明确字段和默认状态。
        event_id = database.save_abnormal_event(
            "相机不可用，本次启动未采集",
            machine_id="1",
            event_type=EventType.MACHINE_STARTED,
            event_id="start-1",
        )
        event = database.abnormal_event_repo.get_event(event_id)
        assert event["handling_status"] == AbnormalHandlingStatus.PENDING
        assert event["create_time"] == event["update_time"]
        assert event["event_type"] == EventType.MACHINE_STARTED.value
        assert event["event_id"] == "start-1"
    finally:
        database.close()


@pytest.mark.parametrize("cycle_column", ["cycle_id", "session_id"])
def test_legacy_payload_migration_extracts_fields_and_preserves_core_data(
    tmp_path: Path,
    cycle_column: str,
) -> None:
    """验证历史频率、积压、OCR 和未知载荷迁移后保留明确字段和核心数据。

    Args:
        tmp_path: pytest 提供的临时目录。
        cycle_column: 旧表使用的周期身份列名。

    Returns:
        返回示例：
            None  # 已知字段已拆出，废弃类型为空，所有旧核心字段保留
    """
    # 准备嵌套运行事件、顶层字段和无法解析的旧载荷。
    legacy_payloads = [
        json.dumps(
            {
                "event_type": "FrequencyMeasured",
                "event_id": "frequency-1",
                "payload": {
                    "frequency_meter_serial": "FM01",
                    "value_hz": 0.0,
                },
            }
        ),
        json.dumps(
            {
                "capacity": 2,
                "occupied": 2,
                "message": "主原因",
                "cycle_errors": ["主原因", "相机丢帧", "相机丢帧", "没有有效频率"],
                "phase": "execution",
            }
        ),
        json.dumps(
            {
                "event_type": "OCRLockWaitTimeout",
                "event_id": "legacy-ocr-1",
                "message": "历史 OCR 等待异常",
            }
        ),
        "not-json",
    ]
    database_path = tmp_path / "legacy-fields.sqlite3"

    # 创建包含全部旧核心列的真实历史数据库。
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute(f"""
            CREATE TABLE abnormal_events (
                abnormal_event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                machine_id TEXT,
                {cycle_column} TEXT,
                reason TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                handled_at REAL,
                traceback_text TEXT
            )
        """)
        for record_number, payload_json in enumerate(legacy_payloads, 7):
            connection.execute(
                "INSERT INTO abnormal_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record_number,
                    123.5,
                    "1",
                    "legacy-cycle",
                    "主原因",
                    payload_json,
                    0.0 if record_number == 7 else None,
                    "旧技术堆栈",
                ),
            )
        AbnormalEventRepo.initialize_schema(connection)

    # 核对原始编号、机器、周期、主要原因和技术堆栈均保留。
    repository = AbnormalEventRepo(database_path)
    records = [repository.get_event(record_number) for record_number in range(7, 11)]
    for record_number, record in enumerate(records, 7):
        assert record["abnormal_event_id"] == record_number
        assert record["machine_id"] == "1"
        assert record["cycle_id"] == "legacy-cycle"
        assert record["reason"] == "主原因"
        assert record["traceback_text"] == "旧技术堆栈"
        assert record["create_time"] == 123.5

    # 嵌套频率直接落入独立列，零处理时间表示已处理。
    assert records[0]["event_type"] == EventType.FREQUENCY_MEASURED.value
    assert records[0]["event_id"] == "frequency-1"
    assert records[0]["frequency_meter_serial"] == "FM01"
    assert records[0]["frequency_value_hz"] == 0.0
    assert records[0]["handling_status"] == AbnormalHandlingStatus.HANDLED
    assert records[0]["update_time"] == 0.0

    # 顶层容量和额外错误转换成字段及不重复的补充文本。
    assert records[1]["capacity"] == records[1]["occupied"] == 2
    assert records[1]["detail"] == "相机丢帧；没有有效频率；OCR 阶段：execution"
    assert records[1]["handling_status"] == AbnormalHandlingStatus.PENDING
    assert records[1]["update_time"] == records[1]["create_time"]

    # 废弃事件类型不加入当前枚举，历史说明保存在补充信息中。
    assert records[2]["event_type"] is None
    assert records[2]["event_id"] == "legacy-ocr-1"
    assert records[2]["detail"] == "历史事件类型：OCRLockWaitTimeout；历史 OCR 等待异常"
    assert records[3]["detail"] is None
    assert all("payload_json" not in record for record in records)


@pytest.mark.parametrize("has_handled_column", [False, True])
def test_old_schema_migration_preserves_rows_and_can_repeat(
    tmp_path: Path,
    has_handled_column: bool,
) -> None:
    """重建旧表并保留编号、核心字段、处理状态和有效索引。

    Args:
        tmp_path: pytest 提供的临时目录。
        has_handled_column: 旧表是否包含已写入处理时间的 handled_at 列。

    Returns:
        返回示例：
            None  # 旧列已删除，历史记录已迁移，重复初始化不改变记录
    """
    # 建立真实旧表并保存具有明确编号的历史事件。
    database_path = tmp_path / "old-events.sqlite3"
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute(
            "CREATE TABLE abnormal_events (abnormal_event_id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "created_at REAL NOT NULL, machine_id TEXT, cycle_id TEXT, "
            "reason TEXT NOT NULL, payload_json TEXT NOT NULL)"
        )
        connection.execute(
            "CREATE INDEX old_event_machine_index ON abnormal_events(machine_id)"
        )
        connection.execute(
            "INSERT INTO abnormal_events VALUES (?, ?, ?, ?, ?, ?)",
            (41, 123.25, None, None, "历史原始原因", RAW_PAYLOAD),
        )
        if has_handled_column:
            connection.execute("ALTER TABLE abnormal_events ADD COLUMN handled_at REAL")
            connection.execute("UPDATE abnormal_events SET handled_at = 200.5")

        # 通过正式迁移入口重建表，并重复初始化。
        AbnormalEventRepo.initialize_schema(connection)
        AbnormalEventRepo.initialize_schema(connection)
        columns = {
            column[1]
            for column in connection.execute("PRAGMA table_info(abnormal_events)")
        }
        assert columns == {
            "abnormal_event_id",
            "create_time",
            "update_time",
            "machine_id",
            "cycle_id",
            "event_type",
            "event_id",
            "reason",
            "detail",
            "frequency_meter_serial",
            "frequency_value_hz",
            "capacity",
            "occupied",
            "handling_status",
            "traceback_text",
        }

        # 有效旧索引继续存在，迁移临时表已经移除。
        assert "old_event_machine_index" in {
            index[1]
            for index in connection.execute("PRAGMA index_list(abnormal_events)")
        }
        assert (
            connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE name = 'abnormal_events_migration'"
            ).fetchall()
            == []
        )

    # 独立连接读取完整迁移结果，未知 JSON 字段不进入新表。
    repository = AbnormalEventRepo(database_path)
    expected_status = (
        AbnormalHandlingStatus.HANDLED
        if has_handled_column
        else AbnormalHandlingStatus.PENDING
    )
    assert repository.get_event(41) == {
        "abnormal_event_id": 41,
        "create_time": 123.25,
        "update_time": 200.5 if has_handled_column else 123.25,
        "machine_id": None,
        "cycle_id": None,
        "event_type": None,
        "event_id": None,
        "reason": "历史原始原因",
        "detail": "相机断开",
        "frequency_meter_serial": None,
        "frequency_value_hz": None,
        "capacity": None,
        "occupied": None,
        "handling_status": expected_status.value,
        "traceback_text": None,
    }

    # 后续写入沿用自增编号，新记录的创建和更新时间相等。
    new_id = repository.insert(150.0, "1", "new-session", "新事件")
    assert new_id == 42
    assert (
        repository.get_event(new_id)["handling_status"]
        == AbnormalHandlingStatus.PENDING
    )
    assert (
        repository.get_event(new_id)["create_time"]
        == repository.get_event(new_id)["update_time"]
    )

    # 重复初始化保留已经修改的人工处理状态和更新时间。
    updated = repository.set_handling_status(41, AbnormalHandlingStatus.HANDLED, 300.0)
    with closing(sqlite3.connect(database_path)) as connection, connection:
        AbnormalEventRepo.initialize_schema(connection)
    assert repository.get_event(41) == updated
    assert len(repository.list_events()) == 2


def test_repo_mark_undo_and_remark_preserve_original_event(
    handling_repo: AbnormalEventRepo,
) -> None:
    """验证状态切换仅修改明确状态和更新时间，保留其他异常字段。

    Args:
        handling_repo: 使用真实临时数据库的异常仓储。

    Returns:
        返回示例：
            None  # 每次状态写入更新时间，撤销和重新标记均持久化
    """
    # 保存目标及相邻记录，准备核对更新范围。
    event_id = handling_repo.insert(
        123.5,
        "1",
        "target-session",
        "原始异常原因",
        detail="相机断开",
        traceback_text="Traceback: 保留技术内容\nValueError: 失败\n",
    )
    neighbor_id = handling_repo.insert(124.5, "2", "neighbor-session", "其他事件")
    original = handling_repo.get_event(event_id)
    neighbor = handling_repo.get_event(neighbor_id)
    assert original["handling_status"] == AbnormalHandlingStatus.PENDING
    assert original["create_time"] == original["update_time"] == 123.5
    assert "traceback_text" not in handling_repo.list_events()[0]
    assert "traceback_text" not in handling_repo.get_event_page()["events"][0]

    # 标记与重复标记均保留异常内容，并写入本次更新时间。
    first = handling_repo.set_handling_status(
        event_id, AbnormalHandlingStatus.HANDLED, 400.25
    )
    repeated = handling_repo.set_handling_status(
        event_id, AbnormalHandlingStatus.HANDLED, 500.25
    )
    assert first == dict(original, handling_status="handled", update_time=400.25)
    assert repeated == dict(first, update_time=500.25)

    # 撤销和重新标记使用明确状态，每次更新时间继续变化。
    undone = handling_repo.set_handling_status(
        event_id, AbnormalHandlingStatus.PENDING, 600.25
    )
    repeated_undo = handling_repo.set_handling_status(
        event_id, AbnormalHandlingStatus.PENDING, 700.25
    )
    remarked = handling_repo.set_handling_status(
        event_id, AbnormalHandlingStatus.HANDLED, 800.25
    )
    assert undone == dict(original, update_time=600.25)
    assert repeated_undo == dict(original, update_time=700.25)
    assert remarked == dict(original, handling_status="handled", update_time=800.25)

    # 独立仓储读取同一持久化结果，相邻记录保持原值。
    reopened = AbnormalEventRepo(handling_repo.database_path)
    assert reopened.get_event(event_id) == remarked
    assert reopened.get_event(neighbor_id) == neighbor
    with closing(sqlite3.connect(handling_repo.database_path)) as connection:
        row = connection.execute(
            "SELECT create_time, machine_id, cycle_id, reason, detail, "
            "handling_status, "
            "update_time FROM abnormal_events WHERE abnormal_event_id = ?",
            (event_id,),
        ).fetchone()
    assert row == (
        123.5,
        "1",
        "target-session",
        "原始异常原因",
        "相机断开",
        "handled",
        800.25,
    )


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
    event_id = handling_repo.insert(
        123.0, "1", "session", "相机异常", detail="相机断开"
    )
    service = AbnormalEventService(handling_repo)
    monkeypatch.setattr(system_time, "time", lambda: 900.5)
    response = service.set_handling_status(event_id, AbnormalHandlingStatus.HANDLED)
    assert set(response) == {"event"}
    assert response["event"] == dict(
        handling_repo.get_event(event_id), update_time=900.5
    )
    assert "payload_summary" not in response["event"]

    # 新建服务通过独立连接读取已提交的标记。
    reopened = AbnormalEventService(AbnormalEventRepo(handling_repo.database_path))
    assert reopened.get_event(event_id) == response
    assert (
        reopened.list_events(handling_status=AbnormalHandlingStatus.PENDING)["events"]
        == []
    )
    assert (
        reopened.list_events(handling_status=AbnormalHandlingStatus.HANDLED)["events"][
            0
        ]["update_time"]
        == 900.5
    )

    # 撤销提交到磁盘后，后续读取恢复待处理状态。
    monkeypatch.setattr(system_time, "time", lambda: 1000.5)
    undone = reopened.set_handling_status(event_id, AbnormalHandlingStatus.PENDING)
    assert undone["event"]["handling_status"] == AbnormalHandlingStatus.PENDING
    assert undone["event"]["update_time"] == 1000.5
    assert service.get_event(event_id) == undone
    assert (
        service.list_events(handling_status=AbnormalHandlingStatus.HANDLED)["events"]
        == []
    )


@pytest.mark.parametrize("handling_status", ["pending", "handled"])
def test_missing_event_is_not_inserted(
    handling_repo: AbnormalEventRepo, handling_status: str
) -> None:
    """更新不存在的编号时不创建新事件。

    Args:
        handling_repo: 使用空临时数据库的异常仓储。
        handling_status: 待写入的有效处理状态。

    Returns:
        None  # 仓储和服务返回缺失结果，数据库行数保持为零
    """
    assert (
        handling_repo.set_handling_status(
            123, AbnormalHandlingStatus(handling_status), 400.0
        )
        is None
    )
    assert AbnormalEventService(handling_repo).set_handling_status(
        123, AbnormalHandlingStatus(handling_status)
    ) == {"event": None}
    assert handling_repo.list_events() == []


def test_composed_filters_apply_before_pagination_in_every_layer(
    handling_repo: AbnormalEventRepo,
) -> None:
    """机器、周期、日期和处理状态共同筛选后再统计与分页。

    Args:
        handling_repo: 使用空临时数据库的异常仓储。

    Returns:
        None  # 各查询层采用同一筛选条件，空页面仍返回正确总数
    """
    # 使用本地自然日边界，覆盖端点、相同时间和其他机器周期。
    selected_date = date(2026, 10, 1)
    start_timestamp = datetime.combine(selected_date, time.min).timestamp()
    end_timestamp = datetime.combine(
        selected_date + timedelta(days=1), time.min
    ).timestamp()
    target_ids = []
    for timestamp in (
        start_timestamp,
        start_timestamp + 3600,
        start_timestamp + 3600,
        end_timestamp - 0.001,
    ):
        target_ids.append(
            handling_repo.insert(
                timestamp, "1", "target-session", "目标事件", detail="相机断开"
            )
        )
    for timestamp, machine_id, cycle_id in (
        (start_timestamp - 0.001, "1", "target-session"),
        (end_timestamp, "1", "target-session"),
        (start_timestamp + 3600, "2", "target-session"),
        (start_timestamp + 3600, "1", "other-session"),
    ):
        event_id = handling_repo.insert(timestamp, machine_id, cycle_id, "排除事件")
        handling_repo.set_handling_status(
            event_id, AbnormalHandlingStatus.HANDLED, 50.0
        )

    # 保留一条待处理记录，其余目标记录设置为已处理。
    for event_id in target_ids[:3]:
        handling_repo.set_handling_status(event_id, AbnormalHandlingStatus.HANDLED, 0.0)
    expected_ids = list(reversed(target_ids[:3]))
    repo_filters = {
        "machine_id": "1",
        "cycle_id": "target-session",
        "start_create_time": start_timestamp,
        "end_create_time": end_timestamp,
        "handling_status": AbnormalHandlingStatus.HANDLED,
    }
    matching = handling_repo.list_events(**repo_filters)
    assert [event["abnormal_event_id"] for event in matching] == expected_ids
    assert all(
        event["update_time"] == 0.0
        and event["handling_status"] == AbnormalHandlingStatus.HANDLED
        for event in matching
    )

    # 分页计数包含相同过滤条件，并在超出末页时保留总数。
    first_page = handling_repo.get_event_page(**repo_filters, limit=2, offset=0)
    second_page = handling_repo.get_event_page(**repo_filters, limit=2, offset=2)
    empty_page = handling_repo.get_event_page(**repo_filters, limit=2, offset=4)
    assert first_page["total"] == second_page["total"] == empty_page["total"] == 3
    assert [
        event["abnormal_event_id"] for event in first_page["events"]
    ] == expected_ids[:2]
    assert [
        event["abnormal_event_id"] for event in second_page["events"]
    ] == expected_ids[2:]
    assert empty_page["events"] == []

    # 服务将日期转换为相同边界，并保留完整查询兼容性。
    service = AbnormalEventService(handling_repo)
    service_filters = {
        "machine_id": "1",
        "cycle_id": "target-session",
        "start_date": selected_date,
        "end_date": selected_date,
    }
    all_events = service.list_events(**service_filters)["events"]
    pending = service.list_events(
        **service_filters, handling_status=AbnormalHandlingStatus.PENDING
    )["events"]
    handled = service.list_events(
        **service_filters, handling_status=AbnormalHandlingStatus.HANDLED
    )["events"]
    assert [event["abnormal_event_id"] for event in all_events] == list(
        reversed(target_ids)
    )
    assert [event["abnormal_event_id"] for event in pending] == target_ids[3:]
    assert [event["abnormal_event_id"] for event in handled] == expected_ids
    assert all(event["detail"] == "相机断开" for event in handled)

    # API 清理机器和周期空白，并传递状态及分页。
    with open_service_client(service) as client:
        response = client.get(
            "/api/v1/abnormal-events",
            params={
                "machine_id": " 1 ",
                "cycle_id": " target-session ",
                "start_date": selected_date.isoformat(),
                "end_date": selected_date.isoformat(),
                "handling_status": "handled",
                "page": 3,
                "page_size": 2,
            },
        )
    assert response.status_code == 200
    assert response.json()["data"] == {
        "events": [],
        "total": 3,
        "page": 3,
        "page_size": 2,
        "total_pages": 2,
    }
    assert (
        service.list_events(
            "1", "target", handling_status=AbnormalHandlingStatus.HANDLED
        )["events"]
        == []
    )


@pytest.mark.parametrize("error_type", [sqlite3.OperationalError, sqlite3.IntegrityError, sqlite3.DatabaseError])
def test_write_errors_are_translated_by_service_and_api(
    error_type: type[sqlite3.Error],
) -> None:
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
    with pytest.raises(
        AbnormalEventServiceError, match="^异常处理状态保存失败。$"
    ) as captured:
        service.set_handling_status(1, AbnormalHandlingStatus.HANDLED)
    assert captured.value.__cause__ is original_error

    # API 返回业务失败，不暴露 SQLite 异常内容。
    with open_service_client(service) as client:
        response = client.put(
            "/api/v1/abnormal-events/1/handling", json={"handling_status": "handled"}
        )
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


def test_api_mark_undo_and_list_filters_return_persisted_rows(
    handling_client: TestClient,
) -> None:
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
        traceback_text="Traceback: 完整技术详情\nValueError: 失败\n",
        detail="相机断开",
    )
    neighbor_id = repository.insert(124.0, "1", "other-session", "其他原因")
    original = repository.get_event(event_id)
    endpoint = f"/api/v1/abnormal-events/{event_id}/handling"
    pending = handling_client.get(
        "/api/v1/abnormal-events?handling_status=pending", headers=AUTH
    )
    assert pending.status_code == 200
    assert pending.json()["data"]["total"] == 2
    assert all(
        event["handling_status"] == AbnormalHandlingStatus.PENDING
        for event in pending.json()["data"]["events"]
    )

    # 标记响应返回明确状态和本次更新时间。
    first = handling_client.put(
        endpoint, json={"handling_status": "handled"}, headers=AUTH
    )
    assert first.status_code == 200
    assert first.json()["success"] is True
    handled_event = first.json()["data"]["event"]
    assert isinstance(handled_event["update_time"], float)
    assert handled_event["update_time"] > 0
    assert (
        handled_event["traceback_text"] == "Traceback: 完整技术详情\nValueError: 失败\n"
    )
    assert handled_event == dict(
        original, handling_status="handled", update_time=handled_event["update_time"]
    )
    repeated = handling_client.put(
        endpoint, json={"handling_status": "handled"}, headers=AUTH
    )
    repeated_event = repeated.json()["data"]["event"]
    assert repeated_event["update_time"] >= handled_event["update_time"]
    assert repeated_event == dict(
        handled_event, update_time=repeated_event["update_time"]
    )
    handled_event = repeated_event

    # 详情及独立服务连接读取同一提交结果，列表保留结构化字段。
    detail = handling_client.get(f"/api/v1/abnormal-events/{event_id}", headers=AUTH)
    assert detail.json()["data"]["event"] == handled_event
    reopened = AbnormalEventService(AbnormalEventRepo(repository.database_path))
    assert reopened.get_event(event_id)["event"] == handled_event
    handled = handling_client.get(
        "/api/v1/abnormal-events?handling_status=handled", headers=AUTH
    ).json()["data"]
    assert handled["total"] == 1
    listed_event = dict(handled_event)
    listed_event.pop("traceback_text")
    assert handled["events"] == [listed_event]
    assert (
        handling_client.get("/api/v1/abnormal-events", headers=AUTH).json()["data"][
            "total"
        ]
        == 2
    )

    # 相同查询的空页面保留筛选后数量。
    empty_page = handling_client.get(
        "/api/v1/abnormal-events?handling_status=handled&page=2&page_size=1",
        headers=AUTH,
    ).json()["data"]
    assert empty_page["events"] == []
    assert empty_page["total"] == 1
    assert empty_page["total_pages"] == 1

    # 撤销后目标回到待处理列表，相邻事件保持原状。
    undone = handling_client.put(
        endpoint, json={"handling_status": "pending"}, headers=AUTH
    )
    assert undone.status_code == 200
    undone_event = undone.json()["data"]["event"]
    assert undone_event == dict(original, update_time=undone_event["update_time"])
    assert undone_event["update_time"] >= handled_event["update_time"]
    assert reopened.get_event(event_id)["event"] == undone_event
    assert (
        repository.get_event(neighbor_id)["handling_status"]
        == AbnormalHandlingStatus.PENDING
    )
    handled = handling_client.get(
        "/api/v1/abnormal-events?handling_status=handled", headers=AUTH
    ).json()["data"]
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
def test_api_rejects_invalid_body_without_mutation(
    handling_client: TestClient, body: object
) -> None:
    """HTTP 写入仅接受包含有效状态的严格请求体。

    Args:
        handling_client: 使用临时数据库的回环客户端。
        body: 缺失、错误类型、非法状态或含未授权字段的请求体。

    Returns:
        None  # 返回统一 422 响应，原始行及处理时间完全不变
    """
    repository = handling_client.app.state.abnormal_event_service.abnormal_event_repo
    event_id = repository.insert(123.0, "1", "session", "原始原因", detail="相机断开")
    original = repository.get_event(event_id)
    response = handling_client.put(
        f"/api/v1/abnormal-events/{event_id}/handling", json=body, headers=AUTH
    )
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
    event_id = repository.insert(123.0, "1", "session", "原始原因", detail="相机断开")
    original = repository.get_event(event_id)
    response = handling_client.put(
        f"/api/v1/abnormal-events/{event_id}/handling",
        json={"handling_status": "handled"},
        headers=headers,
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
    with TestClient(
        application, base_url="http://127.0.0.1", client=("192.0.2.4", 52000)
    ) as client:
        repository = client.app.state.abnormal_event_service.abnormal_event_repo
        event_id = repository.insert(
            123.0, "1", "session", "原始原因", detail="相机断开"
        )
        response = client.put(
            f"/api/v1/abnormal-events/{event_id}/handling",
            json={"handling_status": "handled"},
            headers=AUTH,
        )
        assert response.status_code == 403
        assert response.json()["success"] is False
        assert (
            repository.get_event(event_id)["handling_status"]
            == AbnormalHandlingStatus.PENDING
        )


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
    event_id = repository.insert(123.0, "1", "session", "原始原因", detail="相机断开")
    monkeypatch.setattr(
        repository,
        "set_handling_status",
        Mock(side_effect=sqlite3.OperationalError("disk failure")),
    )
    response = handling_client.put(
        f"/api/v1/abnormal-events/{event_id}/handling",
        json={"handling_status": "handled"},
        headers=AUTH,
    )
    assert 400 <= response.status_code < 600
    assert response.json()["success"] is False
    assert response.json()["message"] == "异常处理状态保存失败。"
    assert "disk failure" not in response.text
    assert (
        repository.get_event(event_id)["handling_status"]
        == AbnormalHandlingStatus.PENDING
    )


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
def test_api_composes_status_machine_cycle_and_date_filters(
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
    end_timestamp = datetime.combine(
        selected_date + timedelta(days=1), time.min
    ).timestamp()
    target_id = repository.insert(
        start_timestamp, "1", "target-session", "目标原因", detail="相机断开"
    )
    all_ids = [target_id]
    for timestamp, machine_id, cycle_id in (
        (start_timestamp - 0.001, "1", "target-session"),
        (end_timestamp, "1", "target-session"),
        (start_timestamp, "2", "target-session"),
        (start_timestamp, "1", "other-session"),
    ):
        all_ids.append(repository.insert(timestamp, machine_id, cycle_id, "排除事件"))

    # 设置目标状态，并加入只在状态上不同的记录。
    if handling_status == "handled":
        for event_id in all_ids:
            repository.set_handling_status(
                event_id, AbnormalHandlingStatus.HANDLED, 100.0
            )
    opposite_id = repository.insert(start_timestamp, "1", "target-session", "不同状态")
    if handling_status == "pending":
        repository.set_handling_status(
            opposite_id, AbnormalHandlingStatus.HANDLED, 100.0
        )

    # 通过实际请求验证所有过滤参数及筛选后的分页数量。
    response = handling_client.get(
        "/api/v1/abnormal-events",
        headers=AUTH,
        params={
            "machine_id": " 1 ",
            "cycle_id": " target-session ",
            "start_date": selected_date.isoformat(),
            "end_date": selected_date.isoformat(),
            "handling_status": handling_status,
            "page_size": 1,
        },
    )
    assert response.status_code == 200
    result = response.json()["data"]
    assert result["total"] == 1
    assert result["total_pages"] == 1
    assert [event["abnormal_event_id"] for event in result["events"]] == [target_id]
