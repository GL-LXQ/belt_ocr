"""验证单机区域迁移、默认值、接口保护及备份恢复。"""

import asyncio
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
import yaml

from scripts.backup_cycles import create_backup, restore_backup
from src.api.app import create_app
from src.config_util import DEFAULT_CAMERA_REGION, DEFAULT_MOTION_BAND, MACHINE_ROI_FIELDS, load_config
from src.database import Database, initialize_database_schema
from src import database as database_module
from src.exceptions import ValidationError
from src.repo.machine_repo import MachineRepo
from src.runtime import runtime_host as host_module
from src.runtime.runtime_host import RuntimeHost
from src.service.machine_service import MachineService
from tests.machine_fps_helpers import read_machine, save_machine_fps


@pytest.fixture
def legacy_database(tmp_path):
    """创建只有旧九列和已有时间表的数据库。"""
    database_path = tmp_path / "legacy.sqlite3"
    with closing(sqlite3.connect(database_path)) as connection, connection:
        # 创建旧版九列机器表。
        connection.execute("""
            CREATE TABLE machine (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                machine_name TEXT NOT NULL,
                camera_serial TEXT NOT NULL,
                frequency_meter_serial TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
                is_deleted INTEGER NOT NULL DEFAULT 0 CHECK (is_deleted IN (0, 1)),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                remark TEXT
            )
        """)

        # 创建保留旧曝光字段的时间表。
        connection.execute("""
            CREATE TABLE machine_frame_rate_schedule (
                machine_id INTEGER PRIMARY KEY REFERENCES machine(id),
                steps_json TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # 保留启用、停用和软删除三类机器的原始字段。
        for machine_id, enabled, deleted in ((1, 1, 0), (2, 0, 0), (3, 1, 1)):
            connection.execute(
                "INSERT INTO machine VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (machine_id, f"机器{machine_id}", f"CAM{machine_id}", f"FREQ{machine_id}", enabled, deleted,
                 "2026-01-01 00:00:00", "2026-02-01 00:00:00", "原备注"),
            )
        connection.execute(
            "INSERT INTO machine_frame_rate_schedule VALUES (1, ?, ?)",
            ('[{"after_ms": 0, "fps": 20.0, "exposure_time_us": 1000}]', "2026-02-01 01:00:00"),
        )

        # 为未删除机器创建原有的三项唯一索引。
        for field, index in (
            ("machine_name", "machine_name_active"),
            ("camera_serial", "machine_camera_serial_active"),
            ("frequency_meter_serial", "machine_frequency_meter_serial_active"),
        ):
            connection.execute(f"CREATE UNIQUE INDEX {index} ON machine({field}) WHERE is_deleted = 0")
    return database_path


def test_migration_preserves_old_fields_schedules_indexes_and_is_idempotent(legacy_database):
    # 保存迁移前的记录、索引和时间表。
    with closing(sqlite3.connect(legacy_database)) as connection:
        original_rows = connection.execute("SELECT * FROM machine ORDER BY id").fetchall()
        schedules = connection.execute("SELECT * FROM machine_frame_rate_schedule").fetchall()
        indexes = connection.execute("SELECT name, sql FROM sqlite_master WHERE type='index'").fetchall()

    # 重复初始化后，旧机器获得初始区域和已有的首档帧率。
    for _ in range(3):
        initialize_database_schema(legacy_database)
    with closing(sqlite3.connect(legacy_database)) as connection:
        rows = connection.execute("SELECT * FROM machine ORDER BY id").fetchall()
        assert [row[:9] for row in rows] == original_rows
        assert [row[9:13] for row in rows] == [DEFAULT_CAMERA_REGION] * 3
        assert [row[13] for row in rows] == [20.0, None, None]
        assert connection.execute(
            "SELECT cold_start_duration_ms, cold_start_interval_ms FROM machine ORDER BY id"
        ).fetchall() == [(1500, 50)] * 3
        assert connection.execute("SELECT * FROM machine_frame_rate_schedule").fetchall() == schedules
        for index in indexes:
            preserved_index = connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE name=?", (index[0],)
            ).fetchone()
            assert preserved_index == index
        columns = {row[1]: row for row in connection.execute("PRAGMA table_info(machine)")}
        assert [columns[name][4] for name in MACHINE_ROI_FIELDS] == ["0", "436", "1280", "192"]
        assert all(columns[name][2:4] == ("INTEGER", 1) for name in MACHINE_ROI_FIELDS)
        assert columns["capture_fps"][2:5] == ("REAL", 0, None)
        assert columns["di_channel"][2:5] == ("INTEGER", 0, None)
        assert connection.execute("SELECT di_channel FROM machine").fetchall() == [(None,)] * 3


def test_migrated_di_channel_constraints(legacy_database):
    initialize_database_schema(legacy_database)
    with closing(sqlite3.connect(legacy_database)) as connection, connection:
        # 停用机台继续占用通道，软删除后可重新绑定。
        connection.execute("UPDATE machine SET di_channel = 0 WHERE id = 2")
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            connection.execute("UPDATE machine SET di_channel = 0 WHERE id = 1")
        connection.execute("UPDATE machine SET is_deleted = 1 WHERE id = 2")
        connection.execute("UPDATE machine SET di_channel = 0 WHERE id = 1")
        for channel in (-1, 2000, 1.5, "坏通道"):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                connection.execute("UPDATE machine SET di_channel = ? WHERE id = 1", (channel,))

    # 再次初始化不会清空已有绑定。
    initialize_database_schema(legacy_database)
    assert MachineRepo(legacy_database).list_enabled()[0]["di_channel"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["api", "runtime"])
@pytest.mark.parametrize("yaml_band", [None, (140, 172), (140, 171)])
async def test_upgrade_initializes_motion_band_per_machine(tmp_path, legacy_database, entry, yaml_band):
    """验证旧机台完整包含、仅重叠两行以及完全分离时的条带迁移。"""
    top, bottom = yaml_band or DEFAULT_MOTION_BAND
    document = {
        "application": {
            "database_path": legacy_database.name,
            "evidence_directory": "evidence",
        },
        "camera": {
            "mvs_development_directory": "sdk",
        },
    }
    if yaml_band:
        document["camera"]["displacement_filter"] = {
            "motion_roi_top": top,
            "motion_roi_bottom": bottom,
        }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")

    # 给启用、停用和软删除的旧机台设置不同的采集区域。
    regions = [(top - 10, bottom + 10), (bottom - 2, bottom + 64), (bottom + 100, bottom + 124)]
    with closing(sqlite3.connect(legacy_database)) as connection, connection:
        connection.execute("ALTER TABLE machine ADD COLUMN roi_y INTEGER")
        connection.execute("ALTER TABLE machine ADD COLUMN roi_height INTEGER")
        for machine_id, (start, end) in enumerate(regions, start=1):
            connection.execute(
                "UPDATE machine SET roi_y = ?, roi_height = ? WHERE id = ?",
                (start, end - start, machine_id),
            )

    # 桌面启动与直接运行监测都必须传入这份 YAML 的默认值。
    if entry == "api":
        application = create_app(tmp_path, token="r" * 32)
        async with application.router.lifespan_context(application):
            assert len(application.state.machine_service.list_machines()["machines"]) == 2
    else:
        with closing(Database(load_config(tmp_path))) as database:
            database.initialize()

    # 重开数据库时不再回填，保留首次迁移的条带和原修改时间。
    initialize_database_schema(legacy_database, default_motion_band=(10, 98))
    with closing(sqlite3.connect(legacy_database)) as connection:
        rows = connection.execute("SELECT motion_roi_top, motion_roi_bottom, updated_at FROM machine ORDER BY id")
        first_band = (top, bottom) if bottom - top >= 32 else regions[0]
        assert rows.fetchall() == [(*band, "2026-02-01 00:00:00") for band in (first_band, *regions[1:])]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bottom,shift,expected_band",
    [(545, 0, (490, 545)), (480, 100, (436, 628))],
)
async def test_upgrade_checks_default_band_independently(tmp_path, legacy_database, bottom, shift, expected_band):
    """旧库仅按默认条带补列，系统配置页仍可打开以处理错误配置。"""
    configuration_path = tmp_path / "config.yaml"
    configuration_path.write_text(
        f"application: {{database_path: {legacy_database.name}, evidence_directory: evidence}}\n"
        "camera:\n"
        "  mvs_development_directory: sdk\n"
        f"  displacement_filter: {{motion_roi_top: 490, motion_roi_bottom: {bottom}, min_shift_px: {shift}}}\n",
        encoding="utf-8",
    )
    application = create_app(tmp_path, token="r" * 32)
    async with application.router.lifespan_context(application):
        machine = read_machine(application.state.machine_service, 1)
        assert (machine["motion_roi_top"], machine["motion_roi_bottom"]) == expected_band
    with pytest.raises(ValueError, match="displacement_filter"):
        load_config(tmp_path)


@pytest.mark.parametrize("legacy_json", [
    "not json",
    "{}",
    "null",
    '[{"after_ms":1,"fps":5,"exposure_time_us":1000}]',
    '[{"after_ms":0,"fps":0}]',
    '[{"after_ms":0,"fps":true}]',
    '[{"after_ms":0,"fps":1e400}]',
])
def test_migration_preserves_invalid_source_and_leaves_fixed_fps_unset(legacy_database, legacy_json):
    with closing(sqlite3.connect(legacy_database)) as connection, connection:
        connection.execute("UPDATE machine_frame_rate_schedule SET steps_json = ? WHERE machine_id = 1", (legacy_json,))
    initialize_database_schema(legacy_database)
    with closing(sqlite3.connect(legacy_database)) as connection:
        assert connection.execute("SELECT capture_fps FROM machine WHERE id = 1").fetchone() == (None,)
        assert connection.execute("SELECT steps_json FROM machine_frame_rate_schedule").fetchone() == (legacy_json,)


def test_migration_uses_only_the_first_step_and_preserves_legacy_text(legacy_database):
    legacy_json = '[{"after_ms":0,"fps":5,"exposure_time_us":1000},{"after_ms":1000,"fps":30,"exposure_time_us":80}]'
    with closing(sqlite3.connect(legacy_database)) as connection, connection:
        connection.execute("UPDATE machine_frame_rate_schedule SET steps_json = ? WHERE machine_id = 1", (legacy_json,))
    initialize_database_schema(legacy_database)
    initialize_database_schema(legacy_database)
    with closing(sqlite3.connect(legacy_database)) as connection:
        assert connection.execute("SELECT capture_fps FROM machine WHERE id = 1").fetchone() == (5.0,)
        assert connection.execute("SELECT steps_json FROM machine_frame_rate_schedule").fetchone() == (legacy_json,)


def test_migration_preserves_existing_partial_columns_and_custom_machine_roi(legacy_database):
    # 人工已有列只补齐其余列，不重置已有值。
    with closing(sqlite3.connect(legacy_database)) as connection, connection:
        connection.execute("ALTER TABLE machine ADD COLUMN roi_x INTEGER NOT NULL DEFAULT 12 CHECK (roi_x >= 0)")
    initialize_database_schema(legacy_database)
    repository = MachineRepo(legacy_database)
    repository.update(1, "机器1", "CAM1", "FREQ1", True, "原备注", camera_region=(16, 200, 640, 400))
    initialize_database_schema(legacy_database)
    rows = repository.list_all()
    assert tuple(rows[0][name] for name in MACHINE_ROI_FIELDS) == (16, 200, 640, 400)
    assert tuple(rows[1][name] for name in MACHINE_ROI_FIELDS) == (12, 436, 1280, 192)


def test_migration_preserves_existing_rois_and_converts_all_machine_fps(legacy_database):
    # 模拟已经完成单机 ROI 改造的旧库。
    with closing(sqlite3.connect(legacy_database)) as connection, connection:
        for name, default in zip(MACHINE_ROI_FIELDS, DEFAULT_CAMERA_REGION):
            connection.execute(f"ALTER TABLE machine ADD COLUMN {name} INTEGER NOT NULL DEFAULT {default}")
        connection.execute("UPDATE machine SET roi_x = 16, roi_y = 200, roi_width = 640, roi_height = 400 WHERE id = 1")

        # 为停用和软删除的机器写入旧时间表。
        schedules = {
            2: "[]",
            3: '[{"after_ms":0,"fps":5},{"after_ms":2000,"fps":20}]',
        }
        for machine_id, schedule_json in schedules.items():
            connection.execute(
                "INSERT INTO machine_frame_rate_schedule (machine_id, steps_json) VALUES (?, ?)",
                (machine_id, schedule_json),
            )
        original_rows = connection.execute("SELECT * FROM machine ORDER BY id").fetchall()
        expected_schedules = connection.execute(
            "SELECT machine_id, steps_json FROM machine_frame_rate_schedule ORDER BY machine_id"
        ).fetchall()

    initialize_database_schema(legacy_database)
    with closing(sqlite3.connect(legacy_database)) as connection:
        migrated_rows = connection.execute("SELECT * FROM machine ORDER BY id").fetchall()
        assert [row[:13] for row in migrated_rows] == original_rows
        assert [row[13] for row in migrated_rows] == [20.0, None, 5.0]
        assert connection.execute(
            "SELECT machine_id, steps_json FROM machine_frame_rate_schedule ORDER BY machine_id"
        ).fetchall() == expected_schedules


@pytest.mark.parametrize("existing_schedule,expected_fps", [
    ("[]", 20.0),
    ('[{"after_ms": 0, "fps": 15.5}, {"after_ms": 1000, "fps": 40}]', 15.5),
])
def test_migration_prefers_valid_machine_schedule_column(legacy_database, existing_schedule, expected_fps):
    # 两种存储结构并存时记录有值的机器列和空机器列。
    second_schedule = '[{"after_ms":0,"fps":7}]'
    with closing(sqlite3.connect(legacy_database)) as connection, connection:
        connection.execute("ALTER TABLE machine ADD COLUMN capture_schedule_json TEXT NOT NULL DEFAULT '[]'")
        connection.execute("UPDATE machine SET capture_schedule_json = ? WHERE id = 1", (existing_schedule,))
        connection.execute("UPDATE machine SET capture_schedule_json = ? WHERE id = 2", (second_schedule,))

    initialize_database_schema(legacy_database)
    with closing(sqlite3.connect(legacy_database)) as connection:
        assert connection.execute(
            "SELECT capture_schedule_json, capture_fps FROM machine WHERE id IN (1, 2) ORDER BY id"
        ).fetchall() == [(existing_schedule, expected_fps), (second_schedule, 7.0)]


def test_migration_reads_schedule_column_without_older_table(legacy_database):
    # 模拟时间表已经存入机器表的业务库。
    schedule_json = '[{"after_ms":0,"fps":12.5},{"after_ms":500,"fps":80}]'
    with closing(sqlite3.connect(legacy_database)) as connection, connection:
        connection.execute("DROP TABLE machine_frame_rate_schedule")
        connection.execute("ALTER TABLE machine ADD COLUMN capture_schedule_json TEXT NOT NULL DEFAULT '[]'")
        connection.execute("UPDATE machine SET capture_schedule_json = ? WHERE id = 1", (schedule_json,))

    # 确认可读取小数首档并保留旧配置内容。
    initialize_database_schema(legacy_database)
    with closing(sqlite3.connect(legacy_database)) as connection:
        assert connection.execute(
            "SELECT capture_schedule_json, capture_fps FROM machine ORDER BY id"
        ).fetchall() == [(schedule_json, 12.5), ("[]", None), ("[]", None)]


def test_fps_migration_failure_preserves_old_table_and_rolls_back_columns(legacy_database):
    # 模拟固定帧率写入失败。
    with closing(sqlite3.connect(legacy_database)) as connection, connection:
        connection.execute("ALTER TABLE machine ADD COLUMN capture_fps REAL")
        connection.execute(
            "CREATE TRIGGER refuse_capture_fps AFTER UPDATE OF capture_fps ON machine "
            "BEGIN SELECT RAISE(ABORT, 'fps migration failed'); END"
        )
        original_columns = connection.execute("PRAGMA table_info(machine)").fetchall()
        original_machines = connection.execute("SELECT * FROM machine ORDER BY id").fetchall()
        original_schedules = connection.execute(
            "SELECT * FROM machine_frame_rate_schedule ORDER BY machine_id"
        ).fetchall()

    # 初始化失败时，旧表和机器记录均留在原事务状态。
    with pytest.raises(sqlite3.IntegrityError, match="fps migration failed"):
        initialize_database_schema(legacy_database)
    with closing(sqlite3.connect(legacy_database)) as connection:
        assert connection.execute("PRAGMA table_info(machine)").fetchall() == original_columns
        assert connection.execute("SELECT * FROM machine ORDER BY id").fetchall() == original_machines
        assert connection.execute("SELECT * FROM machine_frame_rate_schedule ORDER BY machine_id").fetchall() == (
            original_schedules
        )


def test_empty_legacy_schedule_table_leaves_machine_fps_unset(legacy_database):
    with closing(sqlite3.connect(legacy_database)) as connection, connection:
        connection.execute("DELETE FROM machine_frame_rate_schedule")
    initialize_database_schema(legacy_database)
    with closing(sqlite3.connect(legacy_database)) as connection:
        assert connection.execute("SELECT capture_fps FROM machine").fetchall() == [(None,)] * 3
        assert connection.execute("SELECT * FROM machine_frame_rate_schedule").fetchall() == []


def test_reinitialization_preserves_machine_fps_edits(legacy_database):
    initialize_database_schema(legacy_database)
    repository = MachineRepo(legacy_database)
    save_machine_fps(repository, 1, 35)
    for _ in range(3):
        initialize_database_schema(legacy_database)
    assert read_machine(repository, 1)["capture_fps"] == 35


def test_migration_failure_rolls_back_added_columns(legacy_database, monkeypatch):
    # 模拟机器表升级后出现的同事务初始化错误。
    create_table = MachineRepo.create_table

    def fail_after_roi_upgrade(connection, **defaults):
        create_table(connection, **defaults)
        raise RuntimeError("迁移中断")

    monkeypatch.setattr(MachineRepo, "create_table", staticmethod(fail_after_roi_upgrade))
    with pytest.raises(RuntimeError, match="迁移中断"):
        initialize_database_schema(legacy_database)
    with closing(sqlite3.connect(legacy_database)) as connection:
        assert len(connection.execute("PRAGMA table_info(machine)").fetchall()) == 9
        assert connection.execute("SELECT COUNT(*) FROM machine").fetchone()[0] == 3
        assert connection.execute("SELECT COUNT(*) FROM machine_frame_rate_schedule").fetchone()[0] == 1


def test_concurrent_initialization_adds_columns_once(legacy_database):
    # 两个启动入口同时初始化同一个旧库。
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(initialize_database_schema, legacy_database) for _ in range(2)]
        for future in futures:
            future.result()
    with closing(sqlite3.connect(legacy_database)) as connection:
        assert len(connection.execute("PRAGMA table_info(machine)").fetchall()) == 24


def test_initialization_retries_wal_lock_with_a_new_connection(legacy_database, monkeypatch):
    original_connect = sqlite3.connect
    connections = []

    # 第一次切换 WAL 明确返回锁冲突。
    class BusyConnection(sqlite3.Connection):
        def execute(self, statement, parameters=()):
            if statement == "PRAGMA journal_mode=WAL" and len(connections) == 1:
                raise sqlite3.OperationalError("database is locked")
            return super().execute(statement, parameters)

    def connect_database(*arguments, **options):
        connection = original_connect(*arguments, factory=BusyConnection, **options)
        connections.append(connection)
        return connection

    monkeypatch.setattr(database_module.sqlite3, "connect", connect_database)
    initialize_database_schema(legacy_database)
    assert len(connections) == 2
    with closing(original_connect(legacy_database)) as connection:
        assert len(connection.execute("PRAGMA table_info(machine)").fetchall()) == 24


def test_initialization_does_not_retry_non_lock_errors(legacy_database, monkeypatch):
    # 普通结构错误直接回滚并抛出，不进入锁重试。
    sleep = Mock()
    monkeypatch.setattr(database_module.time, "sleep", sleep)
    monkeypatch.setattr(
        MachineRepo,
        "create_table",
        Mock(side_effect=sqlite3.OperationalError("结构错误")),
    )
    with pytest.raises(sqlite3.OperationalError, match="结构错误"):
        initialize_database_schema(legacy_database)
    sleep.assert_not_called()


def test_initialization_stops_retry_when_lock_deadline_expires(legacy_database, monkeypatch):
    # 已达到期限的锁冲突直接抛出。
    monkeypatch.setattr(database_module.time, "monotonic", Mock(side_effect=[0, 3]))
    sleep = Mock()
    monkeypatch.setattr(database_module.time, "sleep", sleep)
    monkeypatch.setattr(
        MachineRepo,
        "create_table",
        Mock(side_effect=sqlite3.OperationalError("database is locked")),
    )
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        initialize_database_schema(legacy_database)
    sleep.assert_not_called()


@pytest.fixture
def roi_service(tmp_path):
    """创建使用独立 YAML 默认值的机器服务。"""
    (tmp_path / "config.yaml").write_text(
        "roi: {x: 12, y: 24, w: 640, h: 400}\n"
        "camera: {displacement_filter: {motion_roi_top: 220, motion_roi_bottom: 270}}\n",
        encoding="utf-8",
    )
    database_path = tmp_path / "machines.sqlite3"
    initialize_database_schema(database_path)
    return MachineService(MachineRepo(database_path), tmp_path)


def test_creation_reads_current_yaml_and_updates_preserve_independent_roi(roi_service):
    # 首台机器显式保存 YAML 默认值。
    first_id = roi_service.create_machine("甲", "CAM1", "FREQ1", di_channel=0)["machine_id"]
    assert first_id == 1
    first_roi = roi_service.get_machine_defaults()
    assert tuple(first_roi[name] for name in MACHINE_ROI_FIELDS) == (12, 24, 640, 400)

    # 修改默认值只影响以后创建的机器。
    path = roi_service.configuration_directory / "config.yaml"
    path.write_text(
        "roi: {x: 0, y: 100, w: 800, h: 200}\n"
        "camera: {displacement_filter: {motion_roi_top: 140, motion_roi_bottom: 180}}\n",
        encoding="utf-8",
    )
    roi_service.create_machine("乙", "CAM2", "FREQ2", di_channel=1)
    with closing(sqlite3.connect(roi_service.machine_repo.database_path)) as connection, connection:
        connection.execute("UPDATE machine SET updated_at='2000-01-01 00:00:00' WHERE id=1")

    # 显式修改本机区域，并验证修改时间刷新。
    changed_roi = dict(zip(MACHINE_ROI_FIELDS, (16, 200, 640, 400)))
    roi_service.update_machine(1, "甲", "CAM1", "FREQ1", roi_settings=changed_roi)
    rows = roi_service.list_machines()["machines"]
    assert rows[0]["updated_at"] != "2000-01-01 00:00:00"
    assert [(row["motion_roi_top"], row["motion_roi_bottom"]) for row in rows] == [(220, 270), (140, 180)]
    assert tuple(rows[0][name] for name in MACHINE_ROI_FIELDS) == (16, 200, 640, 400)
    assert tuple(rows[1][name] for name in MACHINE_ROI_FIELDS) == (0, 100, 800, 200)

    # 仅切换启用状态后，重开仓储仍保留已保存的区域。
    roi_service.update_machine(1, "甲", "CAM1", "FREQ1", enabled=False)
    initialize_database_schema(roi_service.machine_repo.database_path)
    reread = MachineRepo(roi_service.machine_repo.database_path).list_all()[0]
    assert tuple(reread[name] for name in MACHINE_ROI_FIELDS) == (16, 200, 640, 400)
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["roi"]["y"] == 100


@pytest.mark.parametrize(
    ("field", "value"),
    [("roi_x", -1), ("roi_y", -1), ("roi_width", 0), ("roi_height", 0), ("roi_x", True),
     ("roi_y", "24"), ("roi_width", 1.5), ("roi_height", None)],
)
def test_service_rejects_invalid_roi_without_changing_machine(roi_service, field, value):
    roi_service.create_machine("甲", "CAM1", "FREQ1", di_channel=0)
    original = roi_service.list_machines()
    settings = roi_service.get_machine_defaults()
    settings[field] = value
    with pytest.raises(ValidationError) as error:
        roi_service.update_machine(1, "甲", "CAM1", "FREQ1", roi_settings=settings)
    assert error.value.field == field
    assert roi_service.list_machines() == original
    with pytest.raises(ValidationError):
        roi_service.create_machine("乙", "CAM2", "FREQ2", di_channel=1, roi_settings=settings)
    assert roi_service.list_machines() == original


@pytest.mark.parametrize("field", MACHINE_ROI_FIELDS)
def test_partial_roi_is_rejected(roi_service, field):
    settings = roi_service.get_machine_defaults()
    del settings[field]
    with pytest.raises(ValidationError) as error:
        roi_service.create_machine("甲", "CAM1", "FREQ1", di_channel=0, roi_settings=settings)
    assert error.value.field == field
    assert roi_service.list_machines()["machines"] == []


def test_missing_yaml_defaults_does_not_break_editing_existing_machine(roi_service):
    roi_service.create_machine("甲", "CAM1", "FREQ1", di_channel=0)
    (roi_service.configuration_directory / "config.yaml").unlink()
    roi_service.update_machine(1, "甲", "CAM1", "FREQ1", enabled=False)
    with pytest.raises(ValidationError, match="默认 ROI"):
        roi_service.create_machine("乙", "CAM2", "FREQ2", di_channel=1)
    assert len(roi_service.list_machines()["machines"]) == 1


@pytest.fixture
def roi_api(roi_service, monkeypatch):
    """保留真实路由与命令锁，只替换跨进程设备锁。"""
    monkeypatch.setattr(host_module, "HardwareOwnershipLock", nullcontext)
    host = RuntimeHost(roi_service.configuration_directory, roi_service.list_machines)
    application = create_app(roi_service.configuration_directory, token="r" * 32)
    application.state.machine_service = roi_service
    application.state.runtime_host = host
    return application, host


@pytest.mark.asyncio
async def test_defaults_and_machine_api_use_current_configuration_directory(roi_api, roi_service):
    application, host = roi_api
    transport = httpx.ASGITransport(app=application, client=("127.0.0.1", 1))
    async with httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1", headers={"Authorization": "Bearer " + "r" * 32}
    ) as client:
        defaults = (await client.get("/api/v1/machines/defaults")).json()["data"]
        assert defaults == roi_service.get_machine_defaults()
        payload = {
            "machine_name": "甲",
            "camera_serial": "CAM1",
            "frequency_meter_serial": "FREQ1",
            "di_channel": 0,
            **defaults,
        }
        assert (await client.post("/api/v1/machines", json=payload)).json()["success"]

        # 类型错误通过统一请求错误列表定位到区域字段。
        response = await client.put("/api/v1/machines/1", json={**payload, "roi_x": True})
        assert response.status_code == 422
        assert response.json()["data"]["errors"][0]["field"] == "body.roi_x"

        # 基本范围错误保留业务字段名且不替换旧值。
        response = await client.put("/api/v1/machines/1", json={**payload, "roi_width": 0})
        assert response.status_code == 400
        assert response.json()["data"]["field"] == "roi_width"
        assert roi_service.list_machines()["machines"][0]["roi_width"] == defaults["roi_width"]


@pytest.mark.asyncio
async def test_machine_api_preserves_and_validates_motion_band(roi_api, roi_service):
    """新增、部分编辑和启停共用单机条带，非法保存保留原记录。"""
    application, _ = roi_api
    transport = httpx.ASGITransport(app=application, client=("127.0.0.1", 1))
    headers = {"Authorization": "Bearer " + "r" * 32}
    identity = {
        "machine_name": "甲",
        "camera_serial": "CAM1",
        "frequency_meter_serial": "FREQ1",
    }
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1", headers=headers) as client:
        # 新建接口按当前 YAML 返回并使用条带默认值。
        defaults = (await client.get("/api/v1/machines/defaults")).json()["data"]
        assert (defaults["motion_roi_top"], defaults["motion_roi_bottom"]) == (220, 270)
        assert (await client.post("/api/v1/machines", json={**identity, "di_channel": 0})).is_success
        saved = read_machine(roi_service, 1)
        assert (saved["motion_roi_top"], saved["motion_roi_bottom"]) == (220, 270)

        # 缩小 ROI 后上沿合法、下沿越界，不能用裁剪后的条带保存。
        smaller_region = dict(zip(MACHINE_ROI_FIELDS, (12, 24, 640, 240)))
        response = await client.put("/api/v1/machines/1", json=identity | smaller_region)
        assert response.status_code == 400
        assert response.json()["data"]["field"] == "motion_roi_bottom"
        assert "252 到 264 px，条带高度至少 32 px" in response.json()["message"]
        assert read_machine(roi_service, 1) == saved

        # 整体修改 ROI 和条带，允许贴住两端的 32 行条带。
        region = dict(zip(MACHINE_ROI_FIELDS, (0, 800, 640, 32)))
        payload = {
            **identity,
            **region,
            "motion_roi_top": 800,
            "motion_roi_bottom": 832,
        }
        assert (await client.put("/api/v1/machines/1", json=payload)).is_success
        original = read_machine(roi_service, 1)

        # 单独移动 ROI 后原条带超界，接口返回具体输入框和合法范围。
        for changes, field, hint in (
            ({"roi_y": 801}, "motion_roi_top", "801 到 801 px"),
            ({"roi_height": 31}, "roi_height", "至少为 32 px"),
        ):
            response = await client.put("/api/v1/machines/1", json=identity | region | changes)
            assert response.status_code == 400
            assert response.json()["data"]["field"] == field
            assert hint in response.json()["message"]
            assert read_machine(roi_service, 1) == original

        # 只切换启停时不使用 YAML 默认条带。
        assert (await client.put("/api/v1/machines/1", json=identity | {"enabled": False})).is_success
        saved = read_machine(roi_service, 1)
        assert saved["enabled"] is False
        assert (saved["motion_roi_top"], saved["motion_roi_bottom"]) == (800, 832)


@pytest.mark.parametrize("editing", [False, True])
@pytest.mark.parametrize(
    "field,value,status",
    [
        ("motion_roi_top", True, 422),
        ("motion_roi_top", 25.0, 422),
        ("motion_roi_top", "25", 422),
        ("motion_roi_bottom", 280.5, 422),
        ("motion_roi_bottom", None, 400),
        ("motion_roi_top", 23, 400),
        ("motion_roi_top", 424, 400),
        ("motion_roi_bottom", 425, 400),
        ("motion_roi_bottom", 219, 400),
        ("motion_roi_bottom", 220, 400),
        ("motion_roi_bottom", 251, 400),
    ],
)
@pytest.mark.asyncio
async def test_machine_motion_field_errors(roi_api, roi_service, editing, field, value, status):
    """检查单个行号提交时的类型、ROI 边界及上下沿间距。"""
    application, _ = roi_api
    transport = httpx.ASGITransport(app=application, client=("127.0.0.1", 1))
    headers = {"Authorization": "Bearer " + "r" * 32}
    payload = {
        "machine_name": "甲",
        "camera_serial": "CAM1",
        "frequency_meter_serial": "FREQ1",
        "di_channel": 0,
        field: value,
    }

    # 新增使用默认条带补齐另一端，编辑使用该机已保存的一端。
    if editing:
        roi_service.create_machine("甲", "CAM1", "FREQ1", di_channel=0)
    original = roi_service.list_machines()
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1", headers=headers) as client:
        if editing:
            response = await client.put("/api/v1/machines/1", json=payload)
        else:
            response = await client.post("/api/v1/machines", json=payload)

    # 模型类型错误与业务范围错误均携带出错的行号字段。
    assert response.status_code == status
    details = response.json()["data"]
    assert (details["errors"][0]["field"].removeprefix("body.") if status == 422 else details["field"]) == field
    assert roi_service.list_machines() == original


@pytest.mark.asyncio
async def test_machine_api_reports_conflict_missing_machine_and_database_failure(roi_api, roi_service, caplog):
    application, _ = roi_api
    roi_service.create_machine("甲", "CAM1", "FREQ1", di_channel=0)
    transport = httpx.ASGITransport(app=application, client=("127.0.0.1", 1), raise_app_exceptions=False)
    headers = {"Authorization": "Bearer " + "r" * 32}
    payload = {
        "machine_name": "乙",
        "camera_serial": "CAM2",
        "frequency_meter_serial": "FREQ2",
        "di_channel": 1,
    }
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1", headers=headers) as client:
        # 重复字段返回可定位的冲突响应。
        duplicate = await client.post("/api/v1/machines", json={**payload, "camera_serial": "CAM1"})
        assert duplicate.status_code == 409
        assert duplicate.json()["data"] == {"field": "camera_serial"}

        # 修改不存在的机器返回 404，删除仍可重复执行。
        assert (await client.put("/api/v1/machines/99", json=payload)).status_code == 404
        assert (await client.delete("/api/v1/machines/99")).status_code == 200

        # 数据库拒绝写入后返回通用提示，日志记录原始原因。
        with sqlite3.connect(roi_service.machine_repo.database_path) as connection:
            connection.execute("CREATE TRIGGER fail_machine BEFORE INSERT ON machine "
                               "BEGIN SELECT RAISE(ABORT, 'machine insert failure'); END")
        failure = await client.post("/api/v1/machines", json=payload)
        assert failure.status_code == 500
        assert failure.json()["message"] == "服务处理失败，请查看本机日志后重试。"
        assert "machine insert failure" in caplog.text
        assert len(roi_service.list_machines()["machines"]) == 1


@pytest.mark.asyncio
async def test_monitoring_machine_read_failure_preserves_operator_message(tmp_path, monkeypatch, caplog):
    def read_machines():
        raise sqlite3.OperationalError("internal machine database failure")

    ownership_lock = SimpleNamespace(acquire=lambda: None, release=lambda: None)
    memory_monitor = SimpleNamespace(start_sampling=lambda: None, stop_sampling=lambda: None)
    monkeypatch.setattr(host_module, "HardwareOwnershipLock", lambda: ownership_lock)
    host = RuntimeHost(tmp_path, read_machines, gpu_memory_monitor=memory_monitor)

    # 启动失败保留面向操作员的提示，并记录数据库原始错误。
    assert (await host.start()).success
    await host.task
    assert host.status == "failed"
    assert host.failure_summary == "机器列表读取失败。"
    assert "internal machine database failure" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("status,cleanup_failed", [("starting", False), ("running", False), ("stopping", False),
                                                  ("stopped", True)])
async def test_monitoring_guard_rejects_roi_writes_without_changing_other_machines(
    roi_api,
    roi_service,
    status,
    cleanup_failed,
):
    application, host = roi_api
    roi_service.create_machine("甲", "CAM1", "FREQ1", di_channel=0)
    roi_service.create_machine("乙", "CAM2", "FREQ2", di_channel=1)
    original = roi_service.list_machines()
    host.status = status
    host.cleanup_failed = cleanup_failed
    transport = httpx.ASGITransport(app=application, client=("127.0.0.1", 1))
    async with httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1", headers={"Authorization": "Bearer " + "r" * 32}
    ) as client:
        response = await client.put("/api/v1/machines/1", json={
            "machine_name": "甲",
            "camera_serial": "CAM1",
            "frequency_meter_serial": "FREQ1",
            **dict(zip(MACHINE_ROI_FIELDS, (0, 0, 1280, 1024))),
            "motion_roi_top": 35,
            "motion_roi_bottom": 95,
        })
    assert response.status_code == 409
    assert roi_service.list_machines() == original


@pytest.mark.asyncio
async def test_start_winning_command_lock_rejects_waiting_roi_save(roi_api):
    _, host = roi_api
    operation = Mock()
    async with host.command_lock:
        pending = asyncio.create_task(host.run_mutation(operation))
        await asyncio.sleep(0)
        host.status = "starting"
    assert not (await pending).success
    operation.assert_not_called()


@pytest.mark.asyncio
async def test_combined_save_winning_lock_commits_before_monitoring_start(roi_api, roi_service, monkeypatch):
    _, host = roi_api
    roi_service.create_machine("甲", "CAM1", "FREQ1", di_channel=0)
    entered = threading.Event()
    release = threading.Event()
    observed = []

    def save_region():
        entered.set()
        assert release.wait(5)
        settings = dict(zip(MACHINE_ROI_FIELDS, (0, 0, 800, 400)))
        roi_service.update_machine(
            1,
            "甲",
            "CAM1",
            "FREQ1",
            roi_settings=settings,
            capture_fps=25,
        )
        from src.result import Result
        return Result.ok()

    async def observe_monitoring():
        observed.append((
            roi_service.list_machines()["machines"][0]["roi_height"],
            read_machine(roi_service, 1)["capture_fps"],
        ))

    monkeypatch.setattr(host, "run_monitoring", observe_monitoring)
    save_task = asyncio.create_task(host.run_mutation(save_region))
    assert await asyncio.to_thread(entered.wait, 5)
    start_task = asyncio.create_task(host.start())
    await asyncio.sleep(0)
    assert not start_task.done()
    release.set()
    assert (await save_task).success
    assert (await start_task).success
    await host.task
    assert observed == [(400, 25)]


def test_backup_and_restore_preserve_distinct_machine_rois(roi_service, tmp_path):
    # 使用空周期库验证整库快照保留两台机器的不同区域。
    roi_service.create_machine("甲", "CAM1", "FREQ1", di_channel=0)
    roi_service.create_machine(
        "乙", "CAM2", "FREQ2", di_channel=1, roi_settings=dict(zip(MACHINE_ROI_FIELDS, (0, 100, 800, 200))),
    )
    save_machine_fps(roi_service, 1, 5)
    save_machine_fps(roi_service, 2, 20)
    evidence_root = tmp_path / "evidence"
    evidence_root.mkdir()
    backup = create_backup(roi_service.machine_repo.database_path, evidence_root, tmp_path / "backup")
    restored = restore_backup(backup, tmp_path / "restored")
    restored_database = restored / "measurements.sqlite3"
    initialize_database_schema(restored_database)
    assert MachineRepo(restored_database).list_all() == roi_service.list_machines()["machines"]
    for machine_id in (1, 2):
        assert read_machine(MachineRepo(restored_database), machine_id) == (
            read_machine(roi_service, machine_id)
        )


def test_restored_legacy_backup_migrates_machine_fps_and_preserves_roi(tmp_path):
    # 构造具有独立时间表的旧版完整业务库。
    database_path = tmp_path / "legacy.sqlite3"
    initialize_database_schema(database_path)
    repository = MachineRepo(database_path)
    repository.insert("甲", "CAM1", "FREQ1", camera_region=(16, 200, 640, 400))
    schedule_json = '[{"after_ms":0,"fps":5,"exposure_time_us":1000}]'
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute(
            "CREATE TABLE machine_frame_rate_schedule (machine_id INTEGER PRIMARY KEY REFERENCES machine(id), "
            "steps_json TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        connection.execute(
            "INSERT INTO machine_frame_rate_schedule (machine_id, steps_json) VALUES (1, ?)",
            (schedule_json,),
        )
        connection.execute("ALTER TABLE machine DROP COLUMN capture_fps")

    # 旧格式备份恢复后，在首次初始化时迁移固定帧率。
    evidence_root = tmp_path / "evidence"
    evidence_root.mkdir()
    backup = create_backup(database_path, evidence_root, tmp_path / "backup")
    restored_database = restore_backup(backup, tmp_path / "restored") / "measurements.sqlite3"
    initialize_database_schema(restored_database)
    initialize_database_schema(restored_database)
    with closing(sqlite3.connect(restored_database)) as connection:
        assert connection.execute(
            "SELECT roi_x, roi_y, roi_width, roi_height, capture_fps FROM machine WHERE id = 1"
        ).fetchone() == (16, 200, 640, 400, 5.0)
        assert connection.execute("SELECT steps_json FROM machine_frame_rate_schedule").fetchone() == (schedule_json,)
