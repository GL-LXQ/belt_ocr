"""验证月库边界、跨月历史查询和已移走照片的现场操作。"""

import errno
import os
import shutil
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from scripts import backup_cycles, import_demo_data, upgrade_cycle_months
from src.api.app import create_app
from src.config_util import AppConfig, read_configuration_settings
from src.database import Database, initialize_database_schema
from src.exceptions import HistoryReadError, MonthSchemaError
from src.repo import cycle_record_repo
from src.repo.cycle_record_repo import CycleRecord, CycleRecordRepo
from src.repo.sqlite_config import DATABASE_WRITE_LOCK
from src.runtime import system_runtime
from src.service import cycle_record_service
from src.service.cycle_record_service import CycleRecordService
from src.service.evidence_service import EvidenceService
from test_camera_connection_audit import FakeTextRecognizer


@pytest.fixture
def installation(tmp_path):
    """建立配置、主库和照片根目录分离的安装目录。"""
    config_dir = tmp_path / "settings"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text(
        "application:\n  database_path: ../database/beltvision.sqlite3\n  evidence_directory: ../photos\n"
        "camera:\n  mvs_development_directory: ../sdk\n",
        encoding="utf-8",
    )
    database = Database(AppConfig(**read_configuration_settings(config_dir)))
    initialize_database_schema(database.config.database_path)
    return (
        database,
        config_dir,
    )


@pytest.fixture
def history_client(installation):
    """通过正式接口读取隔离安装目录中的历史数据。"""
    _, config_dir = installation
    token = "m" * 32
    with TestClient(
        create_app(config_dir, token=token), base_url="http://127.0.0.1/api/v1/",
        client=("127.0.0.1", 50001), headers={"Authorization": f"Bearer {token}"},
    ) as client:
        yield client


def write_cycle(database, cycle_id, finish_time, *, pending=False, machine_id="1"):
    """按完成日创建记录与两张临时证据图。"""
    day = datetime.fromisoformat(finish_time).astimezone().strftime("%Y/%m/%d")
    directory = database.config.evidence_directory / day / machine_id / cycle_id
    directory.mkdir(parents=True)
    for filename in ("1.jpg", "2.jpg"):
        (directory / filename).write_bytes(b"photo")

    record = CycleRecord(
        machine_id=machine_id,
        cycle_id=cycle_id,
        start_time=finish_time,
        finish_time=finish_time,
        recognized_lines=("BATCHBELT2025", "1234567A", "832", "14"),
        final_frequency_hz=123.0,
        measurement_frequencies=(),
        evidence_directory=directory,
        needs_review=pending,
        review_reason="请复核" if pending else None,
    )
    database.write_cycle_record(record)
    return record


def read_table_names(database_path):
    """读取数据库中实际存在的表。"""
    with closing(sqlite3.connect(database_path)) as connection:
        return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


@pytest.mark.asyncio
@pytest.mark.parametrize(("fault", "error_type", "reason"), [
    ("readonly", RuntimeError, "readonly"),
    ("index", RuntimeError, "完整性检查失败"),
    ("version", MonthSchemaError, "结构已变更"),
])
async def test_bad_current_month_blocks_monitoring(installation, monkeypatch, fault, error_type, reason):
    database, config_dir = installation
    finish_time = datetime.now().astimezone().isoformat()
    write_cycle(database, "saved", finish_time)
    month_path, = database.cycle_record_repo.list_month_databases()

    if fault == "readonly":
        # 用 SQLite 自身的只读模式复现写入被拒，兼容管理员运行测试的环境。
        connect = sqlite3.connect

        def readonly_month(target, **options):
            if target == month_path.as_uri() + "?mode=rw":
                target = month_path.as_uri() + "?mode=ro"
            return connect(target, **options)

        monkeypatch.setattr(sqlite3, "connect", readonly_month)
    elif fault == "index":
        # 损坏真实的完成时间索引页，保留版本号及周期表。
        with closing(sqlite3.connect(month_path)) as connection:
            page_size = connection.execute("PRAGMA page_size").fetchone()[0]
            page = connection.execute(
                "SELECT rootpage FROM sqlite_schema WHERE name = 'idx_cycle_records_finish_cycle'"
            ).fetchone()[0]
        with month_path.open("r+b") as month_file:
            month_file.seek((page - 1) * page_size)
            month_file.write(b"\x00")
    else:
        with closing(sqlite3.connect(month_path)) as connection:
            connection.execute("PRAGMA user_version = 2")

    # 经正式启动入口检查，故障应发生在发布运行库和初始化机台之前。
    monkeypatch.setattr(system_runtime, "TextRecognizer", FakeTextRecognizer)
    hardware_lock = Mock()
    runtime = system_runtime.SystemRuntime(database.config, hardware_lock, config_dir)
    ready = Mock()
    initialize_machines = Mock()
    monkeypatch.setattr(runtime, "initialize_machines", initialize_machines)
    with pytest.raises(error_type, match=rf"{month_path.stem}.*{reason}") as failure:
        await runtime.start(notify_runtime_ready=ready)
    if fault == "readonly":
        assert failure.value.__cause__.sqlite_errorcode == sqlite3.SQLITE_READONLY
    ready.assert_not_called()
    initialize_machines.assert_not_called()
    assert not runtime.accepting_signals and not runtime.has_started
    assert runtime.database.anchor_connection is None and runtime.database.lock_file is None
    assert not runtime.database.lock_acquired
    hardware_lock.release.assert_called_once()

    # 离线初始化可以重新取得同一实例锁，也不会检查损坏的当月库。
    try:
        database.initialize()
        assert database.lock_acquired
    finally:
        database.close()


def test_month_probe_locks_only_the_write(installation, monkeypatch):
    database, _ = installation
    record = write_cycle(database, "kept", "2026-08-12T12:00:00+00:00", pending=True)
    repo = database.cycle_record_repo
    open_month = repo.open_month_database
    original_row = repo.get_record(record.cycle_id)
    statements = []

    @contextmanager
    def trace_month(month_path):
        with open_month(month_path) as connection:
            connection.set_trace_callback(lambda sql: statements.append((sql, DATABASE_WRITE_LOCK.locked())))
            yield connection
            assert not connection.in_transaction

    with monkeypatch.context() as patch:
        patch.setattr(repo, "open_month_database", trace_month)
        repo.check_month_database(date(2026, 8, 12))
    # SQLite 可能为 FTS5 执行额外的内部读取，这些读取同样无需写锁。
    assert ("PRAGMA quick_check(1)", False) in statements[:-3]
    assert not any(locked for _, locked in statements[:-3])
    assert statements[-3:] == [
        ("BEGIN IMMEDIATE", True),
        ("UPDATE cycle_records SET machine_name = machine_name WHERE 0", True),
        ("ROLLBACK", True),
    ]
    assert repo.get_record(record.cycle_id) == original_row


def test_precheck_does_not_recreate_removed_month(installation, monkeypatch):
    database, _ = installation
    repo = database.cycle_record_repo
    month = repo.ensure_month_database("2026-09-12T12:00:00+00:00")
    open_month = repo.open_month_database

    def move_before_open(path):
        path.rename(path.with_suffix(".moved"))
        return open_month(path)

    monkeypatch.setattr(repo, "open_month_database", move_before_open)
    with pytest.raises(RuntimeError, match="2026-09.*启动检查失败"):
        repo.check_month_database(date(2026, 9, 12))
    assert not month.exists()


@pytest.mark.parametrize("existing_directory", [False, True])
def test_empty_months_allow_startup_queries_and_backup(installation, tmp_path, existing_directory):
    database, _ = installation
    repo = database.cycle_record_repo
    if existing_directory:
        repo.month_directory.mkdir()
    database.config.evidence_directory.mkdir()
    try:
        database.initialize(check_current_month=True)
        assert database.lock_acquired
    finally:
        database.close()
    service = CycleRecordService(repo)
    assert service.list_records()["total"] == 0
    assert service.get_daily_summary(date.today()) == {"recognition_count": 0, "pending_review_count": 0}

    backup = backup_cycles.create_backup(
        database.config.database_path, database.config.evidence_directory, tmp_path / "backup",
    )
    assert backup_cycles.verify_backup(backup)["cycle_count"] == 0
    assert repo.month_directory.exists() == existing_directory
    assert not repo.list_month_entries()


def test_startup_checks_only_the_current_month(installation):
    database, _ = installation
    repo = database.cycle_record_repo
    repo.month_directory.mkdir()
    old_month = repo.month_directory / "2000-01.sqlite3"
    old_month.write_bytes(b"damaged history")

    try:
        database.initialize(check_current_month=True)
        assert repo.list_month_databases() == [old_month]
    finally:
        database.close()


@pytest.mark.parametrize("directory_error", [PermissionError, NotADirectoryError])
def test_month_directory_errors_reach_all_callers(installation, tmp_path, monkeypatch, directory_error):
    database, config_dir = installation
    repo = database.cycle_record_repo
    directory = repo.month_directory
    if directory_error is PermissionError:
        # 只禁止枚举，已知文件名仍然可读。
        write_cycle(database, "exists", datetime.now().astimezone().isoformat())
        scandir = os.scandir

        def deny_month_listing(path):
            if path == directory:
                raise PermissionError(errno.EACCES, "月库目录无列出权限", str(directory))
            return scandir(path)

        monkeypatch.setattr(os, "scandir", deny_month_listing)
    else:
        directory.write_text("文件占用了目录路径", encoding="utf-8")
        database.config.evidence_directory.mkdir()

    with pytest.raises(directory_error):
        repo.list_month_databases()
    with pytest.raises(RuntimeError, match=date.today().isoformat()[:7]) as failure:
        database.initialize(check_current_month=True)
    assert isinstance(failure.value.__cause__, directory_error)

    # 正式历史、统计与总览接口必须返回错误。
    token = "m" * 32
    with TestClient(
        create_app(config_dir, token=token), raise_server_exceptions=False, base_url="http://127.0.0.1/api/v1/",
        client=("127.0.0.1", 50001), headers={"Authorization": f"Bearer {token}"},
    ) as client:
        for path in ("records?text_query=BELT", "records/summary", "records/machines", "records/unknown", "overview"):
            response = client.get(path)
            assert response.status_code == 500 and response.json()["success"] is False

    # 备份失败时只允许保留暂存目录，演示导入在发布文件前终止。
    destination = tmp_path / "backup"
    with pytest.raises(directory_error):
        backup_cycles.create_backup(database.config.database_path, database.config.evidence_directory, destination)
    assert not destination.exists()
    monkeypatch.setenv("BELTVISION_CONFIG_DIR", str(config_dir))
    with pytest.raises(directory_error):
        import_demo_data.import_demo()


def test_empty_installation_exposes_only_global_tables_and_empty_history(installation):
    database, config_dir = installation
    assert {"machine", "abnormal_events"} <= read_table_names(database.config.database_path)
    assert not any(name.startswith("cycle_") for name in read_table_names(database.config.database_path))
    service = CycleRecordService(database.cycle_record_repo)
    assert service.list_record_machines() == {"machines": []}
    assert service.list_records()["total"] == 0
    empty_page = service.list_records()
    assert empty_page["records"] == empty_page["unavailable_months"] == []
    assert service.get_daily_summary(date.today()) == {"recognition_count": 0, "pending_review_count": 0}
    assert not database.cycle_record_repo.month_directory.exists()

    # 正式接口和快照均已移除旧任务。
    token = "m" * 32
    with TestClient(
        create_app(config_dir, token=token),
        base_url="http://127.0.0.1/api/v1/",
        client=("127.0.0.1", 50001),
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        state = client.get("state").json()["data"]
        assert "archiving" not in state and "last_archive" not in state
        assert client.post("archive/start").status_code == 404
        assert client.get("configuration/archive-directory").status_code == 404
        paths = client.app.openapi()["paths"]
        assert not paths["/api/v1/monitoring/start"]["post"].get("parameters")


@pytest.mark.parametrize("old_table", ["cycle_records", "measurement_records"])
def test_old_main_database_stops_startup_and_preserves_original_file(tmp_path, old_table):
    database_path = tmp_path / "beltvision.sqlite3"
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute(f"CREATE TABLE {old_table} (original TEXT)")
        connection.execute(f"INSERT INTO {old_table} VALUES ('保留旧记录')")
    original = database_path.read_bytes()

    # 接口启动和监测初始化都拒绝旧库，原库文件逐字节保留。
    with pytest.raises(ValueError, match=rf"{old_table}.*重建新库"):
        initialize_database_schema(database_path)
    database = Database(AppConfig(database_path, tmp_path / "photos", tmp_path / "sdk"))
    with pytest.raises(ValueError, match="重建新库"):
        database.initialize()
    assert not database.lock_acquired
    assert database_path.read_bytes() == original
    assert not (tmp_path / "cycles").exists()


def test_old_uncheckpointed_database_keeps_main_and_wal(tmp_path):
    # 复制旧软件意外退出时尚未合并的主库和 WAL。
    running_path = tmp_path / "beltvision.sqlite3"
    installation_dir = tmp_path / "installation"
    installation_dir.mkdir()
    with closing(sqlite3.connect(running_path)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE cycle_records (original TEXT)")
        connection.execute("INSERT INTO cycle_records VALUES ('未合并的记录')")
        connection.commit()
        for path in tmp_path.glob("beltvision.sqlite3*"):
            shutil.copyfile(path, installation_dir / path.name)

    # 两种启动入口均应识别仅写在 WAL 中的旧周期表。
    main_path = installation_dir / running_path.name
    wal_path = installation_dir / "beltvision.sqlite3-wal"
    original_main = main_path.read_bytes()
    original_wal = wal_path.read_bytes()
    with pytest.raises(ValueError, match="cycle_records.*重建新库"):
        initialize_database_schema(main_path)
    database = Database(AppConfig(main_path, tmp_path / "photos", tmp_path / "sdk"))
    with pytest.raises(ValueError, match="cycle_records.*重建新库"):
        database.initialize()

    # 旧主库和已提交的 WAL 内容逐字节保留。
    assert main_path.read_bytes() == original_main
    assert wal_path.read_bytes() == original_wal
    assert (installation_dir / "beltvision.sqlite3-shm").is_file()


@pytest.mark.parametrize("offset_hours", [8, -5])
def test_local_month_clipping_and_daily_summary(installation, monkeypatch, offset_hours):
    database, _ = installation
    local_zone = timezone(timedelta(hours=offset_hours))

    class LocalDateTime(datetime):
        def astimezone(self, target=None):
            local_time = self if self.tzinfo else self.replace(tzinfo=local_zone)
            return datetime.astimezone(local_time, target or local_zone)

    # 固定现场时区，在本地午夜的前后各写入一条记录。
    monkeypatch.setattr(cycle_record_repo, "datetime", LocalDateTime)
    monkeypatch.setattr(cycle_record_service, "datetime", LocalDateTime)
    midnight = datetime(2026, 1, 1, tzinfo=local_zone)
    before = (midnight - timedelta(microseconds=1)).astimezone(timezone.utc)
    write_cycle(database, "prior-year", before.isoformat())
    write_cycle(database, "new-year", midnight.astimezone(timezone.utc).isoformat(), pending=True)
    repo = database.cycle_record_repo
    assert repo.find_record_month("prior-year").name == "2025-12.sqlite3"
    assert repo.find_record_month("new-year").name == "2026-01.sqlite3"

    # 记录实际打开的文件，检查单月、单年和今日统计只访问命中的月库。
    service = CycleRecordService(repo)
    open_month = Mock(wraps=repo.open_month_database)
    monkeypatch.setattr(repo, "open_month_database", open_month)
    for start, end in [(date(2025, 12, 1), date(2025, 12, 31)), (None, date(2025, 12, 31))]:
        open_month.reset_mock()
        rows = service.list_records(start_date=start, end_date=end)["records"]
        assert [row["cycle_id"] for row in rows] == ["prior-year"]
        open_month.assert_called_once_with(repo.month_directory / "2025-12.sqlite3", read_only=True)

    open_month.reset_mock()
    page = service.list_records(start_date=date(2026, 1, 1), end_date=date(2026, 12, 31))
    assert [record["cycle_id"] for record in page["records"]] == ["new-year"]
    open_month.assert_called_once_with(repo.month_directory / "2026-01.sqlite3", read_only=True)
    open_month.reset_mock()
    assert service.get_daily_summary(midnight.date()) == {"recognition_count": 1, "pending_review_count": 1}
    open_month.assert_called_once_with(repo.month_directory / "2026-01.sqlite3", read_only=True)


def test_month_page_order_cap_and_short_circuit(installation, monkeypatch):
    database, _ = installation
    repo = database.cycle_record_repo
    for cycle_id, month in [("old", 1), ("middle-a", 4), ("middle-b", 4), ("recent", 8)]:
        write_cycle(database, cycle_id, f"2025-{month:02}-15T12:00:00+00:00")

    # 四类文字组合跨月分页，同一时刻按周期编号倒序。
    service = CycleRecordService(repo)
    filters = {
        "text_query": "BELT",
        "text_length": "long",
        "additional_text_conditions": [
            {"length": "8", "text": "1234"},
            {"length": "3", "text": "832"},
            {"length": "2", "text": "14"},
        ],
    }
    pages = [service.list_records(page=index, page_size=2, **filters) for index in (1, 2)]
    assert [row["cycle_id"] for page in pages for row in page["records"]] == ["recent", "middle-b", "middle-a", "old"]
    assert all(page["total"] == 4 and page["total_pages"] == 2 and not page["total_capped"] for page in pages)

    # 总数达到封顶就停止访问更老月库，并截断末页。
    service = CycleRecordService(repo, max_total_count=3)
    open_month = Mock(wraps=repo.open_month_database)
    monkeypatch.setattr(repo, "open_month_database", open_month)
    second = service.list_records(page=2, page_size=2, **filters)
    assert second["total"] == 3 and second["total_capped"]
    assert [record["cycle_id"] for record in second["records"]] == ["middle-a"]
    assert service.list_records(page=3, page_size=2, **filters)["records"] == []
    january = database.cycle_record_repo.month_directory / "2025-01.sqlite3"
    assert january not in [call.args[0] for call in open_month.call_args_list]


def test_simultaneous_first_cycles_publish_one_complete_month(installation, monkeypatch):
    database, _ = installation
    repo = database.cycle_record_repo
    finish_time = "2026-05-01T12:00:00+00:00"
    initialize = Mock(wraps=CycleRecordRepo.initialize_schema)
    monkeypatch.setattr(CycleRecordRepo, "initialize_schema", staticmethod(initialize))
    barrier = threading.Barrier(6)

    def save_first_cycle(index):
        barrier.wait(timeout=5)
        month_path = CycleRecordRepo(database.config.database_path).ensure_month_database(finish_time)
        write_cycle(database, f"session-{index}", finish_time, machine_id=str(index))
        return month_path

    with ThreadPoolExecutor(max_workers=6) as workers:
        paths = set(workers.map(save_first_cycle, range(6)))
    assert paths == {repo.month_directory / "2026-05.sqlite3"}
    assert initialize.call_count == 1
    assert repo.get_record_page(text_query="BELT")["total"] == 6

    # 月库独立持有周期、索引和 WAL 配置。
    month_path = paths.pop()
    assert {"cycle_records", "cycle_text_index", "cycle_text_fts"} <= read_table_names(month_path)
    assert not {"machine", "abnormal_events", "cycle_archive_state"} & read_table_names(month_path)
    with closing(sqlite3.connect(month_path)) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def test_first_cycle_retries_temporary_month_publish_lock(installation, monkeypatch):
    database, _ = installation
    repo = database.cycle_record_repo
    replace_path = Path.replace
    publish_attempts = []
    sleep = Mock()

    def replace_month(staged_path, month_path):
        publish_attempts.append((staged_path, month_path))
        assert not month_path.exists()
        if len(publish_attempts) <= 2:
            raise PermissionError("月库文件暂被占用")
        return replace_path(staged_path, month_path)

    monkeypatch.setattr(Path, "replace", replace_month)
    monkeypatch.setattr(cycle_record_repo.time, "sleep", sleep)
    record = write_cycle(database, "first", "2026-06-15T12:00:00+00:00")

    assert len(publish_attempts) == 3 and len(set(publish_attempts)) == 1
    assert [call.args[0] for call in sleep.call_args_list] == [0.05, 0.05]
    assert repo.get_record(record.cycle_id)["cycle_id"] == record.cycle_id


@pytest.mark.parametrize("error, attempt_count", [
    (PermissionError("月库文件持续被占用"), 3),
    (OSError(errno.ENOSPC, "磁盘空间不足"), 1),
])
def test_month_publish_reraises_after_bounded_retries(installation, monkeypatch, error, attempt_count):
    database, _ = installation
    repo = database.cycle_record_repo
    replace_month = Mock(side_effect=error)
    sleep = Mock()
    monkeypatch.setattr(Path, "replace", replace_month)
    monkeypatch.setattr(cycle_record_repo.time, "sleep", sleep)

    with pytest.raises(type(error)) as raised:
        repo.ensure_month_database("2026-06-15T12:00:00+00:00")

    assert raised.value is error
    assert replace_month.call_count == attempt_count
    assert sleep.call_count == attempt_count - 1
    assert list(repo.month_directory.iterdir()) == []


def test_locked_staging_directory_does_not_block_first_record(installation, monkeypatch):
    database, _ = installation
    repo = database.cycle_record_repo
    replace_path = Path.replace
    locked_directories = []

    def replace_month(staged_path, month_path):
        published = replace_path(staged_path, month_path)
        locked_directories.append(str(staged_path.parent))
        return published

    def deny_staging_cleanup(operation):
        def remove(path, *args, **kwargs):
            if path in locked_directories:
                raise PermissionError("新月库已发布，临时目录仍被占用")
            return operation(path, *args, **kwargs)

        return remove

    monkeypatch.setattr(Path, "replace", replace_month)
    # 复现 Windows 同时拒绝 rmdir 和 unlink 的目录占用。
    monkeypatch.setattr(os, "rmdir", deny_staging_cleanup(os.rmdir))
    monkeypatch.setattr(os, "unlink", deny_staging_cleanup(os.unlink))
    record = write_cycle(database, "first", "2026-06-15T12:00:00+00:00")

    locked_directory, = map(Path, locked_directories)
    assert locked_directory.is_dir() and list(locked_directory.iterdir()) == []
    assert repo.list_month_databases() == [repo.month_directory / "2026-06.sqlite3"]
    assert repo.get_record(record.cycle_id)["cycle_id"] == record.cycle_id


@pytest.mark.parametrize("damaged_month", [False, True])
def test_old_month_review_edit_and_missing_evidence(installation, damaged_month):
    database, config_dir = installation
    machine_id = str(database.machine_repo.insert("一号机", "CAM1", "METER1"))
    old = write_cycle(database, "session-1", "2025-04-18T12:00:00+00:00", pending=True, machine_id=machine_id)
    pending = write_cycle(database, "session-2", old.finish_time, pending=True, machine_id=machine_id)
    retained_id = EvidenceService.build_image_id(old.cycle_id, "1.jpg")

    # 改名后写入新月记录，旧月仍展示在册机台的最新名称。
    with closing(sqlite3.connect(database.config.database_path)) as connection, connection:
        connection.execute("UPDATE machine SET machine_name = '检测机' WHERE id = ?", (machine_id,))
    write_cycle(database, "newer", "2026-08-05T12:00:00+00:00", machine_id=machine_id)
    repo = database.cycle_record_repo
    if damaged_month:
        (repo.month_directory / "2026-02.sqlite3").write_bytes(b"damaged month")
    assert repo.get_record(old.cycle_id)["machine_name"] == "检测机"
    assert {row["machine_name"] for row in repo.get_record_page()["records"]} == {"检测机"}
    assert repo.list_record_machines() == [{"machine_id": machine_id, "machine_name": "检测机"}]

    # 删除机台后，各月详情回退到各自快照，下拉显示最近记录的快照。
    database.machine_repo.soft_delete(int(machine_id))
    assert repo.get_record(old.cycle_id)["machine_name"] == "一号机"
    assert repo.get_record("newer")["machine_name"] == "检测机"
    assert repo.list_record_machines() == [{"machine_id": machine_id, "machine_name": "检测机"}]

    token = "m" * 32
    with TestClient(
        create_app(config_dir, token=token),
        base_url="http://127.0.0.1/api/v1/",
        client=("127.0.0.1", 50001),
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        with Image.new("RGB", (8, 8)) as image:
            image.save(old.evidence_directory / "1.jpg")
        evidence = client.get("records/session-1/evidence").json()["data"]
        assert evidence["count"] == 2
        retained = next(image for image in evidence["images"] if image["image_id"] == retained_id)
        origin = "http://127.0.0.1"
        assert client.get(origin + retained["url"]).content == (old.evidence_directory / "1.jpg").read_bytes()
        assert client.get(origin + retained["thumbnail_url"]).headers["Content-Type"] == "image/jpeg"
        assert client.get("records/session-1/evidence-directory").status_code == 200

        # 旧月复核和重试清理都只作用于该周期。
        assert client.post("records/session-1/review", json={"selected_image_ids": [retained_id]}).status_code == 200
        assert [file.name for file in old.evidence_directory.iterdir()] == ["1.jpg"]
        (old.evidence_directory / "2.jpg").write_bytes(b"retry")
        assert client.post("records/session-1/review/cleanup").status_code == 200
        assert not (old.evidence_directory / "2.jpg").exists()
        assert (pending.evidence_directory / "2.jpg").is_file()

        # 移走旧月照片后仍可编辑、查询原值和生效值。
        month_directory = old.evidence_directory.parents[2]
        shutil.rmtree(month_directory)
        edited = client.put("records/session-1", json={"reviewed_items": [{"category": "3", "text": "777"}]})
        assert edited.status_code == 200
        assert client.put("records/session-1/frequency", json={"reviewed_frequency_hz": "124.25"}).status_code == 200
        detail = client.get("records/session-1").json()["data"]["record"]
        assert detail["recognized_lines"] == list(old.recognized_lines) and detail["reviewed_lines"] == ["777"]
        assert detail["original_frequency_hz"] == 123.0 and detail["final_frequency_hz"] == 124.25
        matches = client.get("records", params={"text_query": "777", "text_length": "3"}).json()["data"]
        assert [row["cycle_id"] for row in matches["records"]] == ["session-1"]

        # 路径按配置目录解析，待复核记录仍受缺图拦截。
        evidence = client.get("records/session-1/evidence").json()["data"]
        assert evidence["state"] == "missing_directory"
        relative_directory = old.evidence_directory.relative_to(database.config.evidence_directory)
        assert evidence["relative_directory"] == relative_directory.as_posix()
        blocked = client.post("records/session-2/review", json={
            "selected_image_ids": [EvidenceService.build_image_id(pending.cycle_id, "1.jpg")],
        })
        assert blocked.status_code == 404
        assert "证据目录不存在" in blocked.json()["message"]
        assert repo.get_record(pending.cycle_id)["reviewed_at"] is None


def test_partial_history_pages_and_filters(installation, history_client):
    database, _ = installation
    repo = database.cycle_record_repo
    write_cycle(database, "recent", "2026-09-15T12:00:00+00:00", machine_id="2")
    write_cycle(database, "earlier", "2026-06-15T12:00:00+00:00", machine_id="1")
    months = ["2026-11", "2026-10", "2026-07"]
    for month in months:
        (repo.month_directory / f"{month}.sqlite3").write_bytes(b"damaged month")

    # 无词分页和文字搜索均按健康月份计数，经过的坏月按时间倒序披露。
    for filters in ({}, {"text_query": "BELT"}):
        for page_number, expected_id in enumerate(("recent", "earlier"), start=1):
            result = history_client.get("records", params={**filters, "page": page_number, "page_size": 1})
            assert result.status_code == 200
            page = result.json()["data"]
            assert page["total"] == page["total_pages"] == 2 and not page["total_capped"]
            assert [row["cycle_id"] for row in page["records"]] == [expected_id]
            assert page["unavailable_months"] == months

    empty = history_client.get("records", params={"text_query": "NOMATCH"}).json()["data"]
    assert empty["records"] == [] and empty["total"] == 0 and empty["unavailable_months"] == months
    clipped = history_client.get("records", params={"end_date": "2026-06-30"}).json()["data"]
    assert clipped["total"] == 1 and clipped["unavailable_months"] == []
    machines = history_client.get("records/machines").json()["data"]["machines"]
    assert [row["machine_id"] for row in machines] == ["1", "2"]
    missing = history_client.get("records/unknown")
    assert missing.status_code == 503 and "、".join(months) in missing.json()["message"]
    with pytest.raises(HistoryReadError, match="、".join(months)):
        repo.list_records()

    # 单坏月和多个全坏月都报错，封顶查询则只披露实际读过的月份。
    for start, expected_months in (("2026-11-01", months[:1]), ("2026-10-01", months[:2])):
        result = history_client.get("records", params={"start_date": start})
        assert result.status_code == 503
        assert result.json()["message"] == f"历史查询不完整，未能读取的月份为 {'、'.join(expected_months)}。"
    capped = repo.get_record_page(max_total_count=1)
    assert capped["total"] == 1 and capped["total_capped"] and capped["unavailable_months"] == months[:2]


def test_month_detail_read_failure_keeps_page_offset(installation, monkeypatch, caplog):
    database, _ = installation
    repo = database.cycle_record_repo
    for month, count in [(11, 1), (10, 2), (9, 2)]:
        for number in range(count):
            write_cycle(database, f"{month}-{number}", f"2026-{month:02}-15T12:00:00+00:00")
    read_rows = repo._read_record_rows

    def fail_october_rows(connection, *args):
        path = Path(connection.execute("PRAGMA database_list").fetchone()[2])
        if path.stem == "2026-10":
            raise OSError("明细读取中断")
        return read_rows(connection, *args)

    monkeypatch.setattr(repo, "_read_record_rows", fail_october_rows)
    page = repo.get_record_page(limit=1, offset=2)
    assert page["total"] == 3 and page["unavailable_months"] == ["2026-10"]
    assert [row["cycle_id"] for row in page["records"]] == ["9-0"]
    assert "2026-10.sqlite3" in caplog.text and "明细读取中断" in caplog.text


def test_incomplete_record_lookup_reaches_all_routes(installation, history_client):
    database, _ = installation
    repo = database.cycle_record_repo
    write_cycle(database, "known", "2026-10-15T12:00:00+00:00")
    assert history_client.get("records/known").status_code == 200
    assert history_client.get("records/missing").status_code == 404
    month_path = repo.find_record_month("known")
    month_path.write_bytes(b"damaged after lookup")
    (repo.month_directory / "2026-11.sqlite3").write_bytes(b"another damaged month")

    # 缓存命中仍需实际读到行，找不到记录时所有单条操作都须报告未查全。
    with pytest.raises(HistoryReadError, match="2026-11、2026-10"):
        repo.find_record_month("known")
    for method, path, body in (
        ("GET", "records/known", None),
        ("GET", "records/missing/evidence", None),
        ("GET", "records/missing/images/image", None),
        ("GET", "records/missing/images/image?thumbnail=true", None),
        ("GET", "records/missing/evidence-directory", None),
        ("POST", "records/missing/review", {"selected_image_ids": ["photo"]}),
        ("PUT", "records/missing", {"reviewed_items": []}),
        ("PUT", "records/missing/frequency", {"reviewed_frequency_hz": "124"}),
        ("POST", "records/missing/review/cleanup", None),
        ("GET", "records/machines", None),
    ):
        result = history_client.request(method, path, json=body)
        assert result.status_code == 503, (path, result.text)
        assert "历史查询不完整" in result.json()["message"] and "2026-11、2026-10" in result.json()["message"]


def test_damaged_month_remains_fatal_for_statistics(installation):
    database, _ = installation
    machine_id = str(database.machine_repo.insert("一号机", "CAM1", "METER1"))
    write_cycle(database, "earlier", "2026-09-15T12:00:00+00:00", machine_id=machine_id)
    repo = database.cycle_record_repo
    (repo.month_directory / "2026-10.sqlite3").write_bytes(b"damaged month")
    service = CycleRecordService(repo)

    assert service.list_records()["unavailable_months"] == ["2026-10"]
    with pytest.raises(sqlite3.DatabaseError):
        service.get_daily_summary(date(2026, 10, 15))
    with pytest.raises(sqlite3.DatabaseError):
        service.get_overview_summary("today", datetime(2026, 10, 15, 12))


def test_backup_matches_share_cross_month_pagination_and_counts(installation):
    database, _ = installation
    repo = database.cycle_record_repo
    for cycle_id, month in [("old", 1), ("other", 1), ("new", 8)]:
        record = write_cycle(database, cycle_id, f"2026-{month:02}-15T12:00:00+00:00", pending=cycle_id == "other")
        with closing(sqlite3.connect(repo.find_record_month(cycle_id))) as connection, connection:
            connection.execute(
                "UPDATE cycle_records SET backup_lines = ? WHERE cycle_id = ?",
                ('["BATCHKEY01"]', record.cycle_id),
            )
    service = CycleRecordService(repo)
    filters = {
        "review_status": "normal",
        "machine_id": "1",
        "start_date": date(2026, 1, 1),
        "end_date": date(2026, 8, 31),
        "text_length": "long",
        "text_query": "key",
        "additional_text_conditions": [{"length": "3", "text": "832"}],
    }
    assert service.list_records(**filters)["total"] == 0
    pages = [service.list_records(page=page, page_size=1, include_backup_text=True, **filters) for page in (1, 2)]
    rows = [page["records"][0] for page in pages]
    assert [row["cycle_id"] for row in rows] == ["new", "old"]
    assert all(row["matched_backup_lines"] == ["BATCHKEY01"] for row in rows)
    assert all(page["total"] == page["total_pages"] == 2 for page in pages)


def test_incompatible_month_is_rejected_before_query_or_write(installation):
    database, config_dir = installation
    repo = database.cycle_record_repo
    repo.month_directory.mkdir()
    month_path = repo.month_directory / "2026-10.sqlite3"

    # 建立旧版月库，保存原数据和版本供事后核对。
    with closing(sqlite3.connect(month_path)) as connection, connection:
        connection.execute("PRAGMA user_version = 2")
        connection.execute("CREATE TABLE cycle_records (cycle_id TEXT, recognized_lines TEXT)")
        connection.execute("INSERT INTO cycle_records VALUES ('old', '[\"HISTORY\"]')")
    write_cycle(database, "earlier", "2026-09-15T12:00:00+00:00")
    (repo.month_directory / "2026-11.sqlite3").write_bytes(b"damaged month")
    original_data = month_path.read_bytes()
    with pytest.raises(ValueError, match=r"2026-10.*请确认后使用新开发数据库"):
        repo.ensure_month_database("2026-10-15T12:00:00+00:00")
    with pytest.raises(ValueError, match="请确认后使用新开发数据库"):
        with closing(sqlite3.connect(month_path)) as connection, connection:
            repo.initialize_schema(connection)

    # 正式历史 API 应把具体问题月份返回给桌面端。
    token = "r" * 32
    with TestClient(
        create_app(config_dir, token=token),
        base_url="http://127.0.0.1/api/v1/",
        headers={"Authorization": f"Bearer {token}"},
        client=("127.0.0.1", 50001),
    ) as client:
        for path in ("records", "records/old", "records/earlier", "records/machines"):
            response = client.get(path)
            assert response.status_code == 409
            assert "2026-10" in response.json()["message"]
        response = client.put("records/earlier/frequency", json={"reviewed_frequency_hz": "120"})
        assert response.status_code == 409 and "2026-10" in response.json()["message"]
    assert month_path.read_bytes() == original_data


def test_upgrade_v3_month_keeps_records_evidence_and_fts(installation):
    database, _ = installation
    repo = database.cycle_record_repo
    record = write_cycle(database, "v3-pending", "2026-09-15T12:00:00+00:00", pending=True)
    month_path = repo.find_record_month(record.cycle_id)

    # 还原升级前的表结构，保留真实采集记录和 FTS 触发器。
    with closing(sqlite3.connect(month_path)) as connection, connection:
        connection.execute("DROP INDEX idx_cycle_records_model_review_finish_cycle")
        connection.execute("ALTER TABLE cycle_records DROP COLUMN model_review_error")
        connection.execute("ALTER TABLE cycle_records DROP COLUMN model_review_suggestion")
        connection.execute("PRAGMA user_version = 3")
    with pytest.raises(MonthSchemaError):
        repo.get_record(record.cycle_id)

    assert upgrade_cycle_months.upgrade_cycle_month(month_path)
    assert not upgrade_cycle_months.upgrade_cycle_month(month_path)
    service = CycleRecordService(repo)
    assert service.list_records(text_query="1234567A")["total"] == 1
    pending = service.get_record(record.cycle_id)["record"]
    assert pending["model_review_suggestion"] is pending["model_review_error"] is None
    assert {path.name for path in record.evidence_directory.iterdir()} == {"1.jpg", "2.jpg"}
    write_cycle(database, "v4-new", "2026-09-16T12:00:00+00:00")
    assert service.list_records(text_query="1234567A")["total"] == 2


def test_upgrade_rolls_back_a_month_when_index_creation_fails(tmp_path, monkeypatch):
    month_path = tmp_path / "2026-09.sqlite3"
    with closing(sqlite3.connect(month_path)) as connection, connection:
        connection.execute("CREATE TABLE cycle_records (cycle_id TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO cycle_records VALUES ('kept')")
        connection.execute("PRAGMA user_version = 3")

    def fail_index(_connection):
        raise sqlite3.OperationalError("simulated index error")

    monkeypatch.setattr(CycleRecordRepo, "create_model_review_index", staticmethod(fail_index))
    with pytest.raises(sqlite3.OperationalError, match="simulated index error"):
        upgrade_cycle_months.upgrade_cycle_month(month_path)
    with closing(sqlite3.connect(month_path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (3,)
        assert connection.execute("SELECT * FROM cycle_records").fetchall() == [("kept",)]
