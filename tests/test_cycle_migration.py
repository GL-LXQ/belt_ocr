"""使用真实旧结构和隔离文件验证周期迁移及历史备份命令。"""

from contextlib import closing
from pathlib import Path
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tracemalloc

from fastapi.testclient import TestClient
import pytest

from scripts.backup_cycles import describe_file, verify_backup
from src.api.app import create_app
from src.config_util import AppConfig
from src.database import Database
from src.repo.abnormal_event_repo import AbnormalEventRepo
from src.repo.cycle_record_repo import CycleRecordRepo
from src.repo.machine_repo import MachineRepo


class MigrationReadConnection(sqlite3.Connection):
    """检查历史载荷更新前，上一条查询已读完或关闭。"""

    history_cursor = None

    def execute(self, statement, parameters=()):
        """执行迁移 SQL，并检查读写语句的执行边界。

        Args:
            statement: 当前 SQL 语句。
            parameters: 当前语句的绑定参数。

        Returns:
            返回示例：
                sqlite3.Cursor(...)  # 当前语句的查询或更新结果
        """
        # 更新历史载荷前确认上一条查询没有剩余结果。
        if statement.startswith("UPDATE") and self.history_cursor is not None:
            try:
                remaining_record = self.history_cursor.fetchone()
            except sqlite3.ProgrammingError:
                remaining_record = None
            assert remaining_record is None, "历史载荷查询尚未读完就开始更新"

        # 保存历史载荷查询的游标，其他语句正常执行。
        cursor = super().execute(statement, parameters)
        if statement.startswith("SELECT") and (
            "measurement_frequencies" in statement or "payload_json" in statement
        ):
            self.history_cursor = cursor
        return cursor


@pytest.mark.parametrize("database_kind", ["cycles", "events"])
def test_migration_keeps_history_payload_memory_bounded(
    legacy_databases, database_kind
):
    """分批迁移历史 JSON，覆盖非正数编号与分页间隙并限制内存。

    Args:
        legacy_databases: 含旧表的隔离双库。
        database_kind: 本次检查业务周期库或异常事件库。

    Returns:
        None  # 全部载荷完成迁移，Python 峰值内存不随历史总大小增长
    """
    # 为旧表补充超过内存断言上限的大批历史载荷。
    row_count = 400
    padding = "x" * 32768
    if database_kind == "cycles":
        database_path = legacy_databases.database_path
        payload = json.dumps([{"session_id": "memory", "diagnostic": padding}])
        insert_sql = (
            "INSERT INTO measurement_records "
            "(rowid, session_id, machine_id, start_time, finish_time, "
            "recognized_lines, "
            "measurement_frequencies, evidence_directory) "
            "VALUES (?, ?, '1', 'start', 'finish', '[]', ?, 'evidence')"
        )
        migrate = CycleRecordRepo.initialize_schema
        query_sql = "SELECT measurement_frequencies FROM cycle_records WHERE cycle_id LIKE 'memory-%'"
        expected_payload = [{"cycle_id": "memory", "diagnostic": padding}]
    else:
        database_path = legacy_databases.recovery_path
        payload = json.dumps({"session_errors": [padding]})
        insert_sql = (
            "INSERT INTO abnormal_events "
            "(abnormal_event_id, session_id, created_at, machine_id, "
            "reason, payload_json) "
            "VALUES (?, ?, 0, '1', 'memory', ?)"
        )
        migrate = AbnormalEventRepo.initialize_schema
        query_sql = "SELECT detail FROM abnormal_events WHERE cycle_id LIKE 'memory-%'"
        expected_payload = padding

    # 单独提交样例数据，只统计正式迁移阶段的 Python 内存。
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.executemany(
            insert_sql,
            (
                (record_number * 10 - 2000, f"memory-{record_number}", payload)
                for record_number in range(row_count)
            ),
        )
    with (
        closing(
            sqlite3.connect(database_path, factory=MigrationReadConnection)
        ) as connection,
        connection,
    ):
        tracemalloc.start()
        try:
            migrate(connection)
            peak_memory = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

        # 逐条核对迁移结果和原始附加字段，避免漏改后面的历史记录。
        migrated_count = 0
        for row in connection.execute(query_sql):
            saved_content = json.loads(row[0]) if database_kind == "cycles" else row[0]
            assert saved_content == expected_payload
            migrated_count += 1
        assert migrated_count == row_count
        assert peak_memory < 2 * 1024 * 1024


@pytest.mark.parametrize("database_kind", ["cycles", "events"])
def test_later_payload_conflict_rolls_back_all_batches(legacy_databases, database_kind):
    """后续批次出现字段冲突时回滚先前批次和结构迁移。

    Args:
        legacy_databases: 含旧表的隔离双库。
        database_kind: 本次检查业务周期库或异常事件库。

    Returns:
        返回示例：
            None  # 数据及表结构均恢复为迁移前状态
    """
    # 为两种旧表准备多批有效记录和末尾冲突记录。
    if database_kind == "cycles":
        database_path = legacy_databases.database_path
        insert_sql = (
            "INSERT INTO measurement_records "
            "(session_id, machine_id, start_time, finish_time, recognized_lines, "
            "measurement_frequencies, evidence_directory) "
            "VALUES (?, '1', 'start', 'finish', '[]', ?, 'evidence')"
        )
        valid_payload = '[{"session_id": "history"}]'
        conflict_payload = '[{"session_id": "history", "cycle_id": "conflict"}]'
        initialize_schema = CycleRecordRepo.initialize_schema
    else:
        database_path = legacy_databases.recovery_path
        insert_sql = (
            "INSERT INTO abnormal_events "
            "(session_id, created_at, machine_id, reason, payload_json) "
            "VALUES (?, 0, '1', 'history', ?)"
        )
        valid_payload = '{"session_errors": ["history"]}'
        conflict_payload = '{"session_errors": [], "cycle_errors": []}'
        initialize_schema = AbnormalEventRepo.initialize_schema

    # 提交测试数据并保存迁移前的完整 SQL 快照。
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.executemany(
            insert_sql,
            (
                (f"history-{record_number}", valid_payload)
                for record_number in range(48)
            ),
        )
        connection.execute(insert_sql, ("conflict", conflict_payload))
    with closing(sqlite3.connect(database_path)) as connection:
        original_database = list(connection.iterdump())

        # 整个迁移事务失败后，核对先前批次没有被单独提交。
        with pytest.raises(ValueError, match="冲突"), connection:
            initialize_schema(connection)
        assert list(connection.iterdump()) == original_database


@pytest.fixture
def legacy_databases(tmp_path: Path) -> AppConfig:
    """建立含复核、频率、异常和证据的旧格式双库。

    Args:
        tmp_path: 隔离数据目录。

    Returns:
        AppConfig(...)  # 仅引用临时数据库和证据
    """
    configuration = AppConfig(tmp_path / "data.sqlite3", tmp_path / "evidence", tmp_path / "sdk")
    evidence = configuration.evidence_directory / "20261001" / "1" / "session-1"
    evidence.mkdir(parents=True)
    (evidence / "1.jpg").write_bytes(b"original-evidence-session_id")

    # 直接建立历史表，保存原始文字和三种复核状态。
    with closing(sqlite3.connect(configuration.database_path)) as connection, connection:
        MachineRepo.create_table(connection)
        connection.execute(
            "INSERT INTO machine (machine_name, camera_serial, frequency_meter_serial) VALUES ('机器', 'C', 'F')"
        )
        connection.executescript("""
            CREATE TABLE measurement_records (
                session_id TEXT PRIMARY KEY, machine_id TEXT NOT NULL,
                start_time TEXT NOT NULL, finish_time TEXT NOT NULL, recognized_lines TEXT NOT NULL,
                final_frequency_hz REAL, measurement_frequencies TEXT NOT NULL DEFAULT '[]',
                evidence_directory TEXT NOT NULL, needs_review INTEGER NOT NULL DEFAULT 0,
                review_reason TEXT, reviewed_at TEXT, reviewed_lines TEXT
            );
            CREATE INDEX idx_measurement_records_finish_session
                ON measurement_records (finish_time DESC, session_id DESC);
            CREATE INDEX idx_measurement_records_machine_finish_session
                ON measurement_records (machine_id, finish_time DESC, session_id DESC);
        """)
        for record_number in range(3):
            identity = f"session-{record_number + 1}"
            frequencies = [{"session_id": identity, "frequency_meter_serial": "F", "value_hz": 50.0}]
            connection.execute(
                "INSERT INTO measurement_records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    identity, "1", "2026-10-01T00:00:00+00:00", "2026-10-01T00:00:01+00:00",
                    '["原始session_id文字"]', 50.0, json.dumps(frequencies), str(evidence),
                    int(record_number > 0), "session_errors 原因" if record_number else None,
                    "2026-10-02T00:00:00+00:00" if record_number == 2 else None,
                    '["人工修改"]' if record_number == 2 else None,
                ),
            )

    # 建立历史异常关联，包含已知结构、未知结构和非 JSON 内容。
    payloads = [
        {"session_errors": ["session_id 原始错误"]},
        {
            "event_type": "FrequencyMeasured",
            "machine_id": "1",
            "event_id": "event-1",
            "session_id": "session-1",
            "payload": {"session_id": "session-1", "frequency_meter_serial": "F", "value_hz": 50.0},
        },
        {"unrelated": {"session_id": "保持原样"}},
        "session_id 原始字符串",
    ]
    with closing(sqlite3.connect(configuration.recovery_path)) as connection, connection:
        connection.execute("""
            CREATE TABLE abnormal_events (
                abnormal_event_id INTEGER PRIMARY KEY AUTOINCREMENT, created_at REAL NOT NULL,
                machine_id TEXT, session_id TEXT, reason TEXT NOT NULL, payload_json TEXT NOT NULL,
                handled_at REAL, traceback_text TEXT
            )
        """)
        for payload in [*(json.dumps(value, ensure_ascii=False) for value in payloads), "not-json-session_id"]:
            connection.execute(
                "INSERT INTO abnormal_events VALUES (NULL, ?, ?, ?, ?, ?, ?, ?)",
                (12.5, "1", "session-1", "原始 session_id 原因", payload, 20.0, "traceback session_errors"),
            )

    # API 入口只读取同目录中的隔离配置。
    (tmp_path / "config.yaml").write_text(
        "application:\n  database_path: data.sqlite3\n  evidence_directory: evidence\n"
        "camera:\n  mvs_development_directory: sdk\nocr: {}\nfrequency: {}\nmachine: {}\n"
        "io:\n  modbus_serial_port: COM8\n  io_machine_channels: {}\n",
        encoding="utf-8",
    )
    return configuration


@pytest.mark.parametrize("entry", ["database", "api"])
def test_nonempty_dual_database_migration_and_restart(legacy_databases, entry):
    """通过两个正式初始化入口核对迁移和重复启动。

    Args:
        legacy_databases: 含历史数据的隔离配置。
        entry: 数据库或 API 初始化入口。

    Returns:
        None  # 旧字段已迁移，其余业务值、异常和证据保持不变
    """
    configuration = legacy_databases
    with closing(sqlite3.connect(configuration.database_path)) as connection:
        original = connection.execute(
            "SELECT * FROM measurement_records ORDER BY session_id"
        ).fetchall()
    with closing(sqlite3.connect(configuration.recovery_path)) as connection:
        original_events = connection.execute("SELECT * FROM abnormal_events").fetchall()
    evidence_bytes = {
        path: path.read_bytes()
        for path in configuration.evidence_directory.rglob("*.jpg")
    }

    # 两次启动都完成双库初始化，不启动监测。
    for attempt in range(2):
        if entry == "database":
            database = Database(configuration)
            try:
                database.initialize()
            finally:
                database.close()
        else:
            with TestClient(create_app(configuration.database_path.parent)) as client:
                assert client.app.state.cycle_record_service.get_record("session-1")[
                    "record"
                ]

    # 只允许频率对象的归属键发生变化。
    with closing(sqlite3.connect(configuration.database_path)) as connection:
        records = connection.execute(
            "SELECT * FROM cycle_records ORDER BY cycle_id"
        ).fetchall()
        assert len(records) == len(original) == 3
        for before, after in zip(original, records):
            assert before[:6] == after[:6]
            assert before[7:] == after[7:]
            frequencies = json.loads(before[6])
            for measurement in frequencies:
                measurement["cycle_id"] = measurement.pop("session_id")
            assert after[6] == json.dumps(
                frequencies, ensure_ascii=False, sort_keys=True
            )
        indexes = {
            row[1] for row in connection.execute("PRAGMA index_list(cycle_records)")
        }
        assert "idx_cycle_records_finish_cycle" in indexes
        assert "idx_cycle_records_machine_finish_cycle" in indexes
        assert not any("measurement" in name for name in indexes)
        assert not connection.execute(
            "SELECT name FROM sqlite_master WHERE name='measurement_records'"
        ).fetchall()
        for index_name, expected_columns in {
            "idx_cycle_records_finish_cycle": [("finish_time", 1), ("cycle_id", 1)],
            "idx_cycle_records_machine_finish_cycle": [
                ("machine_id", 0),
                ("finish_time", 1),
                ("cycle_id", 1),
            ],
        }.items():
            columns = connection.execute(f"PRAGMA index_xinfo({index_name})")
            assert [(row[2], row[3]) for row in columns if row[5]] == expected_columns

    # 异常的原始身份、时间、处理状态、原因和技术堆栈保持不变。
    with closing(sqlite3.connect(configuration.recovery_path)) as connection:
        connection.row_factory = sqlite3.Row
        events = [
            dict(row) for row in connection.execute("SELECT * FROM abnormal_events")
        ]
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(abnormal_events)")
        }
        assert not {"created_at", "handled_at", "payload_json"} & columns
    assert len(events) == len(original_events)
    for before, after in zip(original_events, events):
        assert before[0] == after["abnormal_event_id"]
        assert before[1] == after["create_time"]
        assert before[2] == after["machine_id"]
        assert before[3] == after["cycle_id"]
        assert before[4] == after["reason"]
        assert before[6] == after["update_time"]
        assert before[7] == after["traceback_text"]
        assert after["handling_status"] == "handled"

    # 已知载荷转换为明确字段，未知结构不保留 JSON。
    assert events[0]["detail"] == "session_id 原始错误"
    assert events[1]["event_type"] == "FrequencyMeasured"
    assert events[1]["event_id"] == "event-1"
    assert events[1]["frequency_meter_serial"] == "F"
    assert events[1]["frequency_value_hz"] == 50.0
    assert events[2]["detail"] is None
    assert events[3]["detail"] == "session_id 原始字符串"
    assert events[4]["detail"] is None
    assert {path: path.read_bytes() for path in evidence_bytes} == evidence_bytes


@pytest.mark.parametrize("failure_point", ["RENAME COLUMN", "UPDATE cycle_records", "CREATE INDEX"])
def test_business_migration_rolls_back_each_stage(legacy_databases, failure_point):
    """在结构、JSON 和索引阶段拒绝 SQL 并核对事务回滚。

    Args:
        legacy_databases: 含旧业务表的隔离配置。
        failure_point: 注入失败的 SQL 阶段。

    Returns:
        None  # 旧表和完整数据恢复，关闭重开后可以迁移
    """
    database_path = legacy_databases.database_path
    with closing(sqlite3.connect(database_path)) as connection:
        original = connection.execute("SELECT * FROM measurement_records").fetchall()

    # 使用连接子类仅拒绝选定迁移语句。
    class FailingConnection(sqlite3.Connection):
        def execute(self, statement, parameters=()):
            """执行 SQL，并在指定阶段注入数据库异常。

            Args:
                statement: 当前 SQL。
                parameters: 绑定参数。

            Returns:
                sqlite3.Cursor(...)  # 未被拒绝的语句结果
            """
            if failure_point in statement:
                raise sqlite3.OperationalError("迁移测试故障")
            return super().execute(statement, parameters)

    with pytest.raises(sqlite3.OperationalError):
        with closing(sqlite3.connect(database_path, factory=FailingConnection)) as connection, connection:
            CycleRecordRepo.initialize_schema(connection)
    with closing(sqlite3.connect(database_path)) as connection, connection:
        assert connection.execute("SELECT * FROM measurement_records").fetchall() == original
        assert not connection.execute("SELECT name FROM sqlite_master WHERE name='cycle_records'").fetchall()
        CycleRecordRepo.initialize_schema(connection)


@pytest.mark.parametrize("entry", ["database", "api"])
def test_partial_dual_database_upgrade_stops_and_recovers(legacy_databases, entry):
    """验证双库部分成功时停止初始化并在修复后重启。

    Args:
        legacy_databases: 旧格式双库配置。
        entry: 决定先迁移异常库或业务库的正式入口。

    Returns:
        None  # 失败库回滚，成功库保留，重启后两库均为最终结构
    """
    configuration = legacy_databases
    failed_path = configuration.database_path if entry == "database" else configuration.recovery_path
    with closing(sqlite3.connect(failed_path)) as connection, connection:
        if entry == "database":
            connection.execute("UPDATE measurement_records SET measurement_frequencies='invalid'")
        else:
            payload = json.dumps({"session_errors": ["旧错误"], "cycle_errors": ["冲突"]})
            connection.execute("UPDATE abnormal_events SET payload_json=? WHERE abnormal_event_id=2", (payload,))
        failed_table = "measurement_records" if entry == "database" else "abnormal_events"
        original = connection.execute(f"SELECT * FROM {failed_table}").fetchall()

    # 正式初始化失败后不发布 API 宿主或完成数据库初始化。
    if entry == "database":
        database = Database(configuration)
        try:
            with pytest.raises(ValueError, match="频率明细"):
                database.initialize()
            assert not database.lock_acquired
            assert database.anchor_connection is None
        finally:
            database.close()
    else:
        application = create_app(configuration.database_path.parent)
        with pytest.raises(ValueError, match="字段冲突"):
            with TestClient(application):
                pytest.fail("迁移失败后不应进入业务服务")
        assert not hasattr(application.state, "runtime_host")

    # 先成功的数据库保留新结构，不尝试跨库自动撤销。
    successful_path = configuration.recovery_path if entry == "database" else configuration.database_path
    with closing(sqlite3.connect(successful_path)) as connection:
        successful_table = "abnormal_events" if entry == "database" else "cycle_records"
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info({successful_table})")}
        assert "cycle_id" in columns and "session_id" not in columns

    # 核对失败库仍是旧结构，再修复测试中损坏的字段。
    with closing(sqlite3.connect(failed_path)) as connection, connection:
        assert connection.execute(f"SELECT * FROM {failed_table}").fetchall() == original
        if entry == "database":
            connection.execute("UPDATE measurement_records SET measurement_frequencies='[]'")
        else:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(abnormal_events)")}
            assert "session_id" in columns and "cycle_id" not in columns
            connection.execute("UPDATE abnormal_events SET payload_json='{}' WHERE abnormal_event_id=2")

    # 修复后重用失败过的入口，再次启动仍保持幂等。
    if entry == "api":
        with TestClient(application):
            assert application.state.runtime_host.status == "stopped"
        database = Database(configuration)
    try:
        database.initialize()
        database.initialize()
    finally:
        database.close()
    with closing(sqlite3.connect(configuration.database_path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM cycle_records").fetchone()[0] == 3
    with closing(sqlite3.connect(configuration.recovery_path)) as connection:
        assert connection.execute("SELECT cycle_id FROM abnormal_events").fetchone()[0] == "session-1"


@pytest.mark.parametrize("conflict", ["tables", "business_columns", "abnormal_columns"])
def test_conflicting_structures_are_not_merged(legacy_databases, conflict):
    """验证新旧表或身份列同时存在时拒绝迁移并保留原结构。

    Args:
        legacy_databases: 历史双库配置。
        conflict: 新旧表、业务列或异常列冲突。

    Returns:
        None  # 冲突结构和完整数据不变，没有合并或清空
    """
    abnormal = conflict == "abnormal_columns"
    database_path = legacy_databases.recovery_path if abnormal else legacy_databases.database_path
    with closing(sqlite3.connect(database_path)) as connection, connection:
        if conflict == "tables":
            connection.execute("CREATE TABLE cycle_records (cycle_id TEXT PRIMARY KEY)")
            connection.execute("INSERT INTO cycle_records VALUES ('conflicting-cycle')")
        else:
            table_name = "abnormal_events" if abnormal else "measurement_records"
            connection.execute(f"ALTER TABLE {table_name} ADD COLUMN cycle_id TEXT")

    # 保存冲突后的 SQL 快照，通过正式建表方法触发拒绝。
    with closing(sqlite3.connect(database_path)) as connection:
        original = list(connection.iterdump())
        with pytest.raises(ValueError, match="同时存在|身份列冲突"), connection:
            repository = AbnormalEventRepo if abnormal else CycleRecordRepo
            repository.initialize_schema(connection)
        assert list(connection.iterdump()) == original


def test_v1_backup_cli_verify_restore_and_explicit_source(legacy_databases, tmp_path):
    """通过真实命令入口校验 v1、迁移恢复副本并备份显式旧库。

    Args:
        legacy_databases: 含证据的历史双库。
        tmp_path: 隔离命令输出目录。

    Returns:
        None  # 三个命令分支成功，旧备份和源库没有被修改
    """
    configuration = legacy_databases
    backup = tmp_path / "v1-backup"
    backup.mkdir()
    shutil.copyfile(configuration.database_path, backup / "measurements.sqlite3")
    shutil.copytree(configuration.evidence_directory, backup / "evidence")
    with closing(sqlite3.connect(configuration.database_path)) as connection:
        records = connection.execute(
            "SELECT session_id, evidence_directory FROM measurement_records ORDER BY session_id"
        )
        mappings = [
            {
                "session_id": identity,
                "source_directory": directory,
                "backup_directory": (
                    Path("evidence") / Path(directory).relative_to(configuration.evidence_directory)
                ).as_posix(),
            }
            for identity, directory in records
        ]
    manifest = {
        "format_version": 1,
        "created_at_utc": "2026-10-01T00:00:00+00:00",
        "source_database": str(configuration.database_path),
        "source_evidence_root": str(configuration.evidence_directory),
        "measurement_count": 3,
        "machine_count": 1,
        "image_count": 1,
        "records": mappings,
        "files": [describe_file(path, backup) for path in backup.rglob("*") if path.is_file()],
    }
    (backup / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    original = {path: path.read_bytes() for path in backup.rglob("*") if path.is_file()}
    original_database = configuration.database_path.read_bytes()

    # 从仓库之外启动三个真实 CLI 分支，不依赖测试导入路径。
    script = Path(__file__).resolve().parents[1] / "scripts" / "backup_cycles.py"
    restored = tmp_path / "restored"
    created = tmp_path / "new-backup"
    commands = [
        ["--verify", str(backup)],
        ["--restore", str(backup), str(restored)],
        ["--verify", str(restored)],
        ["--database", str(configuration.database_path), "--evidence-root", str(configuration.evidence_directory),
         "--destination", str(created)],
    ]
    for arguments in commands:
        result = subprocess.run(
            [sys.executable, str(script), *arguments],
            cwd=tmp_path,
            env=dict(os.environ, PYTHONIOENCODING="utf-8"),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    # 新备份和恢复副本只发布 v2，原备份仍可只读校验。
    for directory in (created, restored):
        updated = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        assert updated["format_version"] == 2
        assert updated["cycle_count"] == 3
        assert "session_id" not in updated["records"][0]
        assert verify_backup(directory)["cycle_count"] == 3
    assert verify_backup(backup)["cycle_count"] == 3
    assert {path: path.read_bytes() for path in original} == original
    assert configuration.database_path.read_bytes() == original_database
