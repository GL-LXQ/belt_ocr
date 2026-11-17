"""验证单机区域迁移、默认值、接口保护及备份恢复。"""

from tests.machine_schedule_helpers import read_machine, save_machine_schedule

import asyncio
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from unittest.mock import Mock

import httpx
import pytest
import yaml

from scripts.backup_cycles import create_backup, restore_backup
from src.api.app import create_app
from src.config_util import DEFAULT_CAMERA_REGION, MACHINE_ROI_FIELDS
from src.database import initialize_database_schema
from src import database as database_module
from src.exceptions import MachineServiceError, MachineValidationError
from src.repo.machine_repo import MachineRepo
from src.runtime import runtime_host as host_module
from src.runtime.runtime_host import RuntimeHost
from src.service.machine_service import MachineService
from src.capture_schedule import clean_capture_schedule_json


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

    # 重复初始化后，全部旧机器获得固定迁移默认值。
    for _ in range(3):
        initialize_database_schema(legacy_database)
    with closing(sqlite3.connect(legacy_database)) as connection:
        rows = connection.execute("SELECT * FROM machine ORDER BY id").fetchall()
        assert [row[:9] for row in rows] == original_rows
        assert [row[9:13] for row in rows] == [DEFAULT_CAMERA_REGION] * 3
        assert [json.loads(row[13]) for row in rows] == [[{
            "after_ms": 0,
            "fps": 20.0,
        }], [], []]
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'machine_frame_rate_schedule'"
        ).fetchone() is None
        for index in indexes:
            preserved_index = connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE name=?", (index[0],)
            ).fetchone()
            assert preserved_index == index
        columns = {row[1]: row for row in connection.execute("PRAGMA table_info(machine)")}
        assert [columns[name][4] for name in MACHINE_ROI_FIELDS] == ["0", "436", "1280", "192"]
        assert all(columns[name][2:4] == ("INTEGER", 1) for name in MACHINE_ROI_FIELDS)
        assert columns["capture_schedule_json"][2:5] == ("TEXT", 1, "'[]'")


@pytest.mark.parametrize("legacy_json", ["not json", "{}", "null", '[{"after_ms":1,"fps":5,"exposure_time_us":1000}]'])
def test_migration_retains_invalid_legacy_schedule_for_validation(legacy_database, legacy_json):
    with closing(sqlite3.connect(legacy_database)) as connection, connection:
        connection.execute("UPDATE machine_frame_rate_schedule SET steps_json = ? WHERE machine_id = 1", (legacy_json,))
    initialize_database_schema(legacy_database)
    with closing(sqlite3.connect(legacy_database)) as connection:
        assert connection.execute("SELECT capture_schedule_json FROM machine WHERE id = 1").fetchone()[0] == legacy_json


def test_migration_cleans_exposure_without_modifying_legacy_source_text(legacy_database):
    legacy_json = '[{"after_ms":0,"fps":5,"exposure_time_us":1000},{"after_ms":1000,"fps":30,"exposure_time_us":80}]'
    with closing(sqlite3.connect(legacy_database)) as connection, connection:
        connection.execute("UPDATE machine_frame_rate_schedule SET steps_json = ? WHERE machine_id = 1", (legacy_json,))
    initialize_database_schema(legacy_database)
    initialize_database_schema(legacy_database)
    with closing(sqlite3.connect(legacy_database)) as connection:
        migrated_json = connection.execute("SELECT capture_schedule_json FROM machine WHERE id = 1").fetchone()[0]
    assert json.loads(migrated_json) == [{
        "after_ms": 0,
        "fps": 5,
    }, {
        "after_ms": 1000,
        "fps": 30,
    }]
    assert "exposure_time_us" not in migrated_json
    assert clean_capture_schedule_json(migrated_json) == migrated_json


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


def test_migration_preserves_existing_rois_and_all_machine_schedules(legacy_database):
    # 模拟已经完成单机 ROI 改造的旧库。
    with closing(sqlite3.connect(legacy_database)) as connection, connection:
        for name, default in zip(MACHINE_ROI_FIELDS, DEFAULT_CAMERA_REGION):
            connection.execute(f"ALTER TABLE machine ADD COLUMN {name} INTEGER NOT NULL DEFAULT {default}")
        connection.execute("UPDATE machine SET roi_x = 16, roi_y = 200, roi_width = 640, roi_height = 400 WHERE id = 1")

        # 软删除机器和停用机器的时间表也原样迁移。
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
        migrated_schedules = connection.execute("SELECT id, capture_schedule_json FROM machine ORDER BY id").fetchall()
        expected = [
            (machine_id, [{key: value for key, value in step.items() if key != "exposure_time_us"}
                          for step in json.loads(schedule_json)])
            for machine_id, schedule_json in expected_schedules
        ]
        assert [(machine_id, json.loads(schedule_json)) for machine_id, schedule_json in migrated_schedules] == expected


@pytest.mark.parametrize("existing_schedule", ["[]", '[{"after_ms": 0, "fps": 20.0, "exposure_time_us": 1000}]'])
def test_migration_accepts_empty_or_identical_existing_schedule_column(legacy_database, existing_schedule):
    # 保留已有的新列及没有旧时间表的机器配置。
    second_schedule = '[{"after_ms":0,"fps":7}]'
    with closing(sqlite3.connect(legacy_database)) as connection, connection:
        connection.execute("ALTER TABLE machine ADD COLUMN capture_schedule_json TEXT NOT NULL DEFAULT '[]'")
        connection.execute("UPDATE machine SET capture_schedule_json = ? WHERE id = 1", (existing_schedule,))
        connection.execute("UPDATE machine SET capture_schedule_json = ? WHERE id = 2", (second_schedule,))

    initialize_database_schema(legacy_database)
    with closing(sqlite3.connect(legacy_database)) as connection:
        first_json = connection.execute("SELECT capture_schedule_json FROM machine WHERE id = 1").fetchone()[0]
        second_json = connection.execute("SELECT capture_schedule_json FROM machine WHERE id = 2").fetchone()[0]
        assert json.loads(first_json) == [{
            "after_ms": 0,
            "fps": 20.0,
        }]
        assert json.loads(second_json) == json.loads(second_schedule)


@pytest.mark.parametrize("failure", ["orphan", "conflict", "mismatch"])
def test_schedule_migration_failure_preserves_old_table_and_rolls_back_columns(legacy_database, failure):
    # 构造孤立旧记录、新旧冲突或复制后校验失败。
    with closing(sqlite3.connect(legacy_database)) as connection, connection:
        if failure == "orphan":
            connection.execute(
                "INSERT INTO machine_frame_rate_schedule (machine_id, steps_json) VALUES (99, '[]')"
            )
        else:
            connection.execute("ALTER TABLE machine ADD COLUMN capture_schedule_json TEXT NOT NULL DEFAULT '[]'")
            if failure == "conflict":
                connection.execute(
                    "UPDATE machine SET capture_schedule_json = '[{\"after_ms\":0,\"fps\":7}]' WHERE id = 1"
                )
            else:
                connection.execute(
                    "CREATE TRIGGER alter_schedule AFTER UPDATE OF capture_schedule_json ON machine "
                    "BEGIN UPDATE machine SET capture_schedule_json = '[]' WHERE id = NEW.id; END"
                )
        original_columns = connection.execute("PRAGMA table_info(machine)").fetchall()
        original_machines = connection.execute("SELECT * FROM machine ORDER BY id").fetchall()
        original_schedules = connection.execute(
            "SELECT * FROM machine_frame_rate_schedule ORDER BY machine_id"
        ).fetchall()

    # 初始化失败时，旧表和机器记录均留在原事务状态。
    with pytest.raises(RuntimeError, match="拍摄时间表.*迁移已回滚"):
        initialize_database_schema(legacy_database)
    with closing(sqlite3.connect(legacy_database)) as connection:
        assert connection.execute("PRAGMA table_info(machine)").fetchall() == original_columns
        assert connection.execute("SELECT * FROM machine ORDER BY id").fetchall() == original_machines
        assert connection.execute("SELECT * FROM machine_frame_rate_schedule ORDER BY machine_id").fetchall() == (
            original_schedules
        )


def test_empty_legacy_schedule_table_is_removed_without_inventing_defaults(legacy_database):
    with closing(sqlite3.connect(legacy_database)) as connection, connection:
        connection.execute("DELETE FROM machine_frame_rate_schedule")
    initialize_database_schema(legacy_database)
    with closing(sqlite3.connect(legacy_database)) as connection:
        assert connection.execute("SELECT capture_schedule_json FROM machine").fetchall() == [("[]",)] * 3
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'machine_frame_rate_schedule'"
        ).fetchone() is None


def test_reinitialization_preserves_machine_schedule_edits(legacy_database):
    initialize_database_schema(legacy_database)
    repository = MachineRepo(legacy_database)
    save_machine_schedule(repository, 1, [{
        "after_ms": 0,
        "fps": 35,
    }])
    for _ in range(3):
        initialize_database_schema(legacy_database)
    assert read_machine(repository, 1)["schedule"] == [{
        "after_ms": 0,
        "fps": 35,
    }]


def test_migration_failure_rolls_back_added_columns(legacy_database, monkeypatch):
    # 模拟机器表升级后出现的同事务初始化错误。
    create_table = MachineRepo.create_table

    def fail_after_roi_upgrade(connection):
        create_table(connection)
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
        assert len(connection.execute("PRAGMA table_info(machine)").fetchall()) == 14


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
        assert len(connection.execute("PRAGMA table_info(machine)").fetchall()) == 14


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
    (tmp_path / "config.yaml").write_text("roi:\n  x: 12\n  y: 24\n  w: 640\n  h: 400\n", encoding="utf-8")
    database_path = tmp_path / "machines.sqlite3"
    initialize_database_schema(database_path)
    return MachineService(MachineRepo(database_path), tmp_path)


def test_creation_reads_current_yaml_and_updates_preserve_independent_roi(roi_service):
    # 首台机器显式保存 YAML 默认值。
    first_id = roi_service.create_machine("甲", "CAM1", "FREQ1")["machine_id"]
    assert first_id == 1
    first_roi = roi_service.get_machine_defaults()
    assert tuple(first_roi.values()) == (12, 24, 640, 400)

    # 修改默认值只影响以后创建的机器。
    path = roi_service.configuration_directory / "config.yaml"
    path.write_text("roi:\n  x: 0\n  y: 100\n  w: 800\n  h: 200\n", encoding="utf-8")
    roi_service.create_machine("乙", "CAM2", "FREQ2")
    with closing(sqlite3.connect(roi_service.machine_repo.database_path)) as connection, connection:
        connection.execute("UPDATE machine SET updated_at='2000-01-01 00:00:00' WHERE id=1")

    # 显式修改本机区域，并验证修改时间刷新。
    changed_roi = dict(zip(MACHINE_ROI_FIELDS, (16, 200, 640, 400)))
    roi_service.update_machine(1, "甲", "CAM1", "FREQ1", roi_settings=changed_roi)
    rows = roi_service.list_machines()["machines"]
    assert rows[0]["updated_at"] != "2000-01-01 00:00:00"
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
    roi_service.create_machine("甲", "CAM1", "FREQ1")
    original = roi_service.list_machines()
    settings = roi_service.get_machine_defaults()
    settings[field] = value
    with pytest.raises(MachineValidationError) as error:
        roi_service.update_machine(1, "甲", "CAM1", "FREQ1", roi_settings=settings)
    assert error.value.field == field
    assert roi_service.list_machines() == original
    with pytest.raises(MachineValidationError):
        roi_service.create_machine("乙", "CAM2", "FREQ2", roi_settings=settings)
    assert roi_service.list_machines() == original


@pytest.mark.parametrize("field", MACHINE_ROI_FIELDS)
def test_partial_roi_is_rejected(roi_service, field):
    settings = roi_service.get_machine_defaults()
    del settings[field]
    with pytest.raises(MachineValidationError) as error:
        roi_service.create_machine("甲", "CAM1", "FREQ1", roi_settings=settings)
    assert error.value.field == field
    assert roi_service.list_machines()["machines"] == []


def test_missing_yaml_defaults_does_not_break_editing_existing_machine(roi_service):
    roi_service.create_machine("甲", "CAM1", "FREQ1")
    (roi_service.configuration_directory / "config.yaml").unlink()
    roi_service.update_machine(1, "甲", "CAM1", "FREQ1", enabled=False)
    with pytest.raises(MachineServiceError, match="默认 ROI"):
        roi_service.create_machine("乙", "CAM2", "FREQ2")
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
            **defaults,
        }
        assert (await client.post("/api/v1/machines", json=payload)).json()["success"]

        # 类型错误通过统一请求错误列表定位到区域字段。
        response = await client.put("/api/v1/machines/1", json={**payload, "roi_x": True})
        assert response.status_code == 422
        assert response.json()["data"]["errors"][0]["field"] == "body.roi_x"

        # 基本范围错误保留业务字段名且不替换旧值。
        response = await client.put("/api/v1/machines/1", json={**payload, "roi_width": 0})
        assert response.json()["data"]["field"] == "roi_width"
        assert roi_service.list_machines()["machines"][0]["roi_width"] == defaults["roi_width"]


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
    roi_service.create_machine("甲", "CAM1", "FREQ1")
    roi_service.create_machine("乙", "CAM2", "FREQ2")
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
    roi_service.create_machine("甲", "CAM1", "FREQ1")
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
            schedule=[{
                "after_ms": 0,
                "fps": 25,
            }],
        )
        from src.result import Result
        return Result.ok()

    async def observe_monitoring():
        observed.append((
            roi_service.list_machines()["machines"][0]["roi_height"],
            read_machine(roi_service, 1)["schedule"][0]["fps"],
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
    roi_service.create_machine("甲", "CAM1", "FREQ1")
    roi_service.create_machine("乙", "CAM2", "FREQ2", roi_settings=dict(zip(MACHINE_ROI_FIELDS, (0, 100, 800, 200))))
    save_machine_schedule(roi_service, 1, [{
        "after_ms": 0,
        "fps": 5,
    }])
    save_machine_schedule(roi_service, 2, [{
        "after_ms": 0,
        "fps": 20,
    }])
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


def test_restored_legacy_backup_migrates_machine_schedule_and_preserves_roi(tmp_path):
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
        connection.execute("ALTER TABLE machine DROP COLUMN capture_schedule_json")

    # 旧格式备份恢复后，在首次初始化时执行同样的合表迁移。
    evidence_root = tmp_path / "evidence"
    evidence_root.mkdir()
    backup = create_backup(database_path, evidence_root, tmp_path / "backup")
    restored_database = restore_backup(backup, tmp_path / "restored") / "measurements.sqlite3"
    initialize_database_schema(restored_database)
    initialize_database_schema(restored_database)
    with closing(sqlite3.connect(restored_database)) as connection:
        assert connection.execute(
            "SELECT roi_x, roi_y, roi_width, roi_height, capture_schedule_json FROM machine WHERE id = 1"
        ).fetchone() == (16, 200, 640, 400, '[{"after_ms": 0, "fps": 5.0}]')
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'machine_frame_rate_schedule'"
        ).fetchone() is None
