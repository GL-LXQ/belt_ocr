"""验证周期记录写入时的 SQLite 写锁重试边界。"""

import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

import src.database as database_module
from src.config_util import AppConfig
from src.database import Database
from src.repo.cycle_record_repo import CommitIntegrityConflictError, CycleRecord, CycleRecordRepo
from src.service.cycle_record_service import CycleRecordService


def create_database_and_record(
    temporary_directory: Path,
) -> tuple[Database, CycleRecord]:
    """创建已初始化的结果库和一条周期记录。

    Args:
        temporary_directory: 测试数据库所在目录。

    Returns:
        返回示例：
            (
                Database(...),  # 已初始化的结果库
                CycleRecord(
                    machine_id="1",  # 机器编号
                    cycle_id="session-1",  # 周期编号
                    start_time="2026-09-24T00:00:00+00:00",  # 开始时间
                    finish_time="2026-09-24T00:00:01+00:00",  # 结束时间
                    recognized_lines=("2926215C", "003"),  # 正式识别文字
                    final_frequency_hz=50.0,  # 最终频率
                    measurement_frequencies=(),  # 频率明细
                    evidence_directory=Path("evidence"),  # 证据目录
                    needs_review=False,  # 是否需要复核
                    review_reason=None,  # 复核原因
                ),
            )
    """
    # 初始化测试结果库。
    config = AppConfig(
        database_path=temporary_directory / "measurements.sqlite3",
        evidence_directory=temporary_directory / "evidence",
        mvs_development_directory=temporary_directory,
    )
    database = Database(config)
    database.initialize_result_database()

    # 建立用于测试写入的周期记录。
    record = CycleRecord(
        machine_id="1",
        cycle_id="session-1",
        start_time="2026-09-24T00:00:00+00:00",
        finish_time="2026-09-24T00:00:01+00:00",
        recognized_lines=("2926215C", "003"),
        final_frequency_hz=50.0,
        measurement_frequencies=(),
        evidence_directory=config.evidence_directory,
        needs_review=False,
        review_reason=None,
    )
    return database, record


@pytest.mark.parametrize("existing_database", [False, True])
def test_result_database_initialization_enables_wal(tmp_path, existing_database):
    """验证新业务库和已有 DELETE 模式业务库在初始化后启用 WAL。

    Args:
        tmp_path: pytest 提供的临时目录。
        existing_database: 是否先创建使用 DELETE 日志模式的数据库。

    Returns:
        返回示例：
            None  # 初始化连接关闭后，新连接读取到 WAL 日志模式
    """
    # 按场景准备已有的 DELETE 模式数据库。
    database_path = tmp_path / "measurements.sqlite3"
    if existing_database:
        with closing(sqlite3.connect(database_path)) as connection:
            journal_mode = connection.execute("PRAGMA journal_mode=DELETE").fetchone()
            assert journal_mode == ("delete",)

    # 通过正式初始化入口设置业务库日志模式。
    database, record = create_database_and_record(tmp_path)
    with closing(sqlite3.connect(database.config.database_path)) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)

    # 正常写入仍通过周期记录入口完成。
    database.write_cycle_record(record)
    repository = CycleRecordRepo(database.config.database_path)
    assert repository.get_record(record.cycle_id)["final_frequency_hz"] == 50.0


@pytest.mark.parametrize("error_name", [None, "SQLITE_BUSY", "SQLITE_BUSY_SNAPSHOT"])
def test_busy_write_succeeds_on_second_attempt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error_name: str | None,
) -> None:
    """确认首次写锁竞争后重新连接并成功写入一次。

    Args:
        tmp_path: pytest 提供的临时目录。
        monkeypatch: pytest 提供的属性替换工具。
        caplog: pytest 捕获的日志。
        error_name: SQLite 错误名，None 表示使用错误文本识别锁竞争。

    Returns:
        返回示例：
            None  # 第二次写入成功且只保存一条记录
    """
    caplog.set_level("DEBUG", logger="src.database")
    database, record = create_database_and_record(tmp_path)
    successful_connection = sqlite3.connect(database.config.database_path)
    busy_error = sqlite3.OperationalError("database is locked")
    if error_name is not None:
        busy_error.sqlite_errorname = error_name
    connect_mock = Mock(side_effect=[
        busy_error,
        successful_connection,
    ])
    sleep_mock = Mock()

    # 首次连接报告写锁竞争，第二次使用真实连接完成事务。
    try:
        with monkeypatch.context() as patch:
            patch.setattr(database_module.sqlite3, "connect", connect_mock)
            patch.setattr(database_module.time, "sleep", sleep_mock)
            database.write_cycle_record(record)
    finally:
        successful_connection.close()

    # 核对重试次数。
    assert connect_mock.call_count == 2
    sleep_mock.assert_called_once_with(0.1)

    # 核对重试前只记录一条写锁竞争调试日志。
    retry_logs = [
        log_record
        for log_record in caplog.records
        if "周期记录写锁竞争" in log_record.getMessage()
    ]
    assert len(retry_logs) == 1
    assert retry_logs[0].levelname == "DEBUG"
    assert retry_logs[0].getMessage() == "周期记录写锁竞争，准备重试 cycle_id=session-1"

    # 核对最终写入内容。
    with sqlite3.connect(database.config.database_path) as connection:
        record_count = connection.execute(
            "SELECT COUNT(*) FROM cycle_records WHERE cycle_id = ?",
            (record.cycle_id,),
        ).fetchone()[0]
        recognized_lines = connection.execute(
            "SELECT recognized_lines FROM cycle_records WHERE cycle_id = ?",
            (record.cycle_id,),
        ).fetchone()[0]
    assert record_count == 1
    assert recognized_lines == '["2926215C", "003"]'


def test_recognized_lines_participate_in_idempotent_write(tmp_path: Path) -> None:
    """验证新库正式文字字段参与重复写入和内容冲突比较。

    Args:
        tmp_path: pytest 提供的临时目录。

    Returns:
        返回示例：
            None  # 正式文字已保存，相同内容只写一次，不同文字产生冲突
    """
    # 重复写入同一周期的相同正式文字。
    database, record = create_database_and_record(tmp_path)
    database.write_cycle_record(record)
    database.write_cycle_record(record)

    # 读取新库的字段。
    with sqlite3.connect(database.config.database_path) as connection:
        columns = {
            column[1]
            for column in connection.execute("PRAGMA table_info(cycle_records)")
        }

        # 读取已保存的正式文字 JSON。
        saved_records = connection.execute(
            "SELECT recognized_lines FROM cycle_records"
        ).fetchall()
    # 核对新库的完整字段。
    assert columns == {
        "cycle_id",
        "machine_id",
        "start_time",
        "finish_time",
        "recognized_lines",
        "final_frequency_hz",
        "evidence_directory",
        "measurement_frequencies",
        "needs_review",
        "review_reason",
        "reviewed_at",
        "reviewed_lines",
    }
    # 核对同一周期只保留一条标准化文字。
    assert saved_records == [('["2926215C", "003"]',)]

    # 同一周期改用不同正式文字时报告提交冲突。
    conflicting_record = replace(record, recognized_lines=("2926215D", "003"))
    with pytest.raises(CommitIntegrityConflictError, match="提交内容不一致"):
        database.write_cycle_record(conflicting_record)


@pytest.mark.parametrize("error_name", [None, "SQLITE_BUSY"])
def test_persistent_busy_stops_after_second_attempt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_name: str | None,
) -> None:
    """确认持续写锁竞争达到重试上限后原样抛出。

    Args:
        tmp_path: pytest 提供的临时目录。
        monkeypatch: pytest 提供的属性替换工具。
        error_name: SQLite 错误名，None 表示使用错误文本识别锁竞争。

    Returns:
        返回示例：
            None  # 两次写入尝试和最终异常已核对
    """
    database, record = create_database_and_record(tmp_path)
    busy_error = sqlite3.OperationalError("database is locked")
    if error_name is not None:
        busy_error.sqlite_errorname = error_name
    connect_mock = Mock(side_effect=busy_error)
    sleep_mock = Mock()

    # 连续两次报告写锁竞争。
    with monkeypatch.context() as patch:
        patch.setattr(database_module.sqlite3, "connect", connect_mock)
        patch.setattr(database_module.time, "sleep", sleep_mock)
        with pytest.raises(sqlite3.OperationalError) as captured_error:
            database.write_cycle_record(record)
        assert captured_error.value is busy_error

    # 核对达到上限后没有继续等待或写入。
    assert connect_mock.call_count == 2
    sleep_mock.assert_called_once_with(0.1)


@pytest.mark.parametrize(
    ("error_type", "error_name", "error_message"),
    [
        (sqlite3.OperationalError, None, "unable to open database file"),
        (sqlite3.OperationalError, "SQLITE_FULL", "database or disk is full"),
        (
            sqlite3.OperationalError,
            "SQLITE_READONLY",
            "attempt to write a readonly database",
        ),
        (sqlite3.DatabaseError, "SQLITE_CORRUPT", "database disk image is malformed"),
        (sqlite3.OperationalError, "SQLITE_ERROR", "no such table: cycle_records"),
        (sqlite3.OperationalError, "SQLITE_LOCKED", "database table is locked"),
    ],
)
def test_other_database_error_is_not_retried(
    tmp_path,
    monkeypatch,
    caplog,
    error_type,
    error_name,
    error_message,
) -> None:
    """确认非写锁错误不进入重试。

    Args:
        tmp_path: pytest 提供的临时目录。
        monkeypatch: pytest 提供的属性替换工具。
        caplog: pytest 捕获的日志。
        error_type: 本次注入的 SQLite 异常类型。
        error_name: SQLite 错误名，None 表示仅提供错误文本。
        error_message: 本次数据库错误信息。

    Returns:
        返回示例：
            None  # 非写锁错误立即上抛
    """
    database, record = create_database_and_record(tmp_path)
    database_error = error_type(error_message)
    if error_name is not None:
        database_error.sqlite_errorname = error_name
    connect_mock = Mock(side_effect=database_error)
    sleep_mock = Mock()

    # 抛出与写锁竞争无关的 SQLite 操作错误。
    with monkeypatch.context() as patch:
        patch.setattr(database_module.sqlite3, "connect", connect_mock)
        patch.setattr(database_module.time, "sleep", sleep_mock)
        with pytest.raises(error_type) as captured_error:
            database.write_cycle_record(record)
        assert captured_error.value is database_error

    # 核对没有进行第二次尝试。
    assert connect_mock.call_count == 1
    sleep_mock.assert_not_called()

    # 核对非写锁错误没有记录重试告警。
    assert "周期记录写锁竞争" not in caplog.text


@pytest.mark.parametrize("retry_busy", [True, False])
def test_error_after_insert_rolls_back_and_closes_before_retry(tmp_path, monkeypatch, retry_busy):
    """验证 INSERT 后异常回滚并关闭连接，仅 BUSY 在原写锁内重试。

    Args:
        tmp_path: pytest 提供的临时目录。
        monkeypatch: pytest 提供的属性替换工具。
        retry_busy: 是否注入允许重试的 SQLite BUSY 异常。

    Returns:
        返回示例：
            None  # 事务未提前提交，BUSY 重试一次，未知异常原样传播
    """
    # 保留真实连接与 Repo 写入方法，准备第一次 INSERT 后的异常。
    database, record = create_database_and_record(tmp_path)
    original_connect = sqlite3.connect
    original_insert = CycleRecordRepo.insert_or_verify_record
    opened_connections = []
    attempted_values = []
    injected_error = sqlite3.OperationalError("database is locked") if retry_busy else RuntimeError("写入后未知异常")
    if retry_busy:
        injected_error.sqlite_errorname = "SQLITE_BUSY"

    # 记录字段转换次数，所有尝试共用同一份列值。
    serialize_mock = Mock(wraps=CycleRecordRepo.serialize_record_values)

    def open_write_connection(database_path, timeout):
        """在共享锁持有期间打开并记录真实写入连接。

        Args:
            database_path: 本次连接的临时数据库路径。
            timeout: SQLite 等待锁的秒数。

        Returns:
            返回示例：
                connection  # 已记录的真实 SQLite 连接
        """
        assert database._cycle_record_write_lock.locked()
        serialize_mock.assert_called_once_with(record)
        connection = original_connect(database_path, timeout=timeout)
        assert connection.execute("PRAGMA busy_timeout").fetchone() == (3000,)
        opened_connections.append(connection)
        return connection

    def insert_then_fail(connection, cycle_id, record_values):
        """执行真实 INSERT 后在首次尝试抛出指定异常。

        Args:
            connection: Database 当前事务的真实连接。
            cycle_id: 本次写入的周期编号。
            record_values: 已转换的九项原始测量列值。

        Returns:
            返回示例：
                True  # 第二次尝试已插入，事务尚未提交
        """
        # 核对 Repo 在原事务中执行 SQL 且未更改查询行类型。
        assert connection.in_transaction
        assert connection.row_factory is None
        inserted = original_insert(connection, cycle_id, record_values)
        assert inserted
        assert connection.in_transaction

        # 首次 SQL 已执行后抛错，后续尝试保留同一份字段值。
        attempted_values.append(record_values)
        assert record_values is attempted_values[0]
        if len(attempted_values) == 1:
            raise injected_error
        return inserted

    def verify_rollback_before_retry(delay):
        """在重试等待处核对回滚、连接关闭及共享锁状态。

        Args:
            delay: 原重试流程要求等待的秒数。

        Returns:
            返回示例：
                None  # 原连接已关闭且数据库没有未提交记录
        """
        # 核对等待时仍持有写锁，首次连接已关闭。
        assert delay == 0.1
        assert database._cycle_record_write_lock.locked()
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            opened_connections[0].execute("SELECT 1")

        # 通过独立连接确认首次 INSERT 已回滚。
        with closing(original_connect(database.config.database_path)) as connection:
            assert connection.execute("SELECT COUNT(*) FROM cycle_records").fetchone()[0] == 0

    # 通过正式 Database 入口执行事务，注入 SQL 后异常和重试等待检查。
    connect_mock = Mock(side_effect=open_write_connection)
    sleep_mock = Mock(side_effect=verify_rollback_before_retry)
    with monkeypatch.context() as patch:
        patch.setattr(database_module.sqlite3, "connect", connect_mock)
        patch.setattr(database_module.time, "sleep", sleep_mock)
        patch.setattr(CycleRecordRepo, "serialize_record_values", serialize_mock)
        patch.setattr(CycleRecordRepo, "insert_or_verify_record", insert_then_fail)
        if retry_busy:
            database.write_cycle_record(record)
        else:
            with pytest.raises(RuntimeError) as captured_error:
                database.write_cycle_record(record)
            assert captured_error.value is injected_error

    # 核对转换只执行一次、尝试次数和原连接参数。
    serialize_mock.assert_called_once_with(record)
    expected_attempts = 2 if retry_busy else 1
    assert connect_mock.call_count == expected_attempts
    assert len(attempted_values) == expected_attempts
    for connection_call in connect_mock.call_args_list:
        assert connection_call.args == (database.config.database_path,)
        assert connection_call.kwargs == {"timeout": 3}
    assert sleep_mock.call_count == int(retry_busy)

    # 核对最终退出已释放共享锁并关闭全部写入连接。
    assert not database._cycle_record_write_lock.locked()
    for connection in opened_connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            connection.execute("SELECT 1")

    # BUSY 完整重试后仅保存一条记录，未知异常不保存记录。
    with closing(original_connect(database.config.database_path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM cycle_records").fetchone()[0] == int(retry_busy)


def test_original_record_resubmission_preserves_manual_review(tmp_path: Path) -> None:
    """验证人工复核后重复提交原始结果不覆盖复核，内容冲突仍被拒绝。

    Args:
        tmp_path: pytest 提供的临时目录。

    Returns:
        返回示例：
            None  # 原始周期和人工复核分别保留，同一周期仅有一条记录
    """
    # 正式写入待复核结果，并从原有查询入口读取。
    database, record = create_database_and_record(tmp_path)
    record = replace(record, needs_review=True, review_reason="需要人工复核")
    database.write_cycle_record(record)
    repository = CycleRecordRepo(database.config.database_path)
    original_record = repository.get_record(record.cycle_id)
    assert original_record["reviewed_at"] is None
    assert original_record["reviewed_lines"] is None

    # 通过现有业务入口提交人工文字。
    service = CycleRecordService(repository)
    service.complete_review(record.cycle_id, "2926217c\n004")
    reviewed_record = repository.get_record(record.cycle_id)
    assert reviewed_record["reviewed_at"] is not None
    assert reviewed_record["reviewed_lines"] == '["2926217C", "004"]'

    # 再次提交同一份原始记录，人工复核与原始测量均保持不变。
    database.write_cycle_record(record)
    assert repository.count_records() == 1
    assert repository.get_record(record.cycle_id) == reviewed_record
    assert reviewed_record["recognized_lines"] == original_record["recognized_lines"]
    assert reviewed_record["evidence_directory"] == original_record["evidence_directory"]

    # 不同的原始内容仍触发原冲突异常，已存结果不被覆盖。
    conflicting_record = replace(record, recognized_lines=("2926215D", "003"))
    with pytest.raises(CommitIntegrityConflictError, match="同一周期的提交内容不一致。"):
        database.write_cycle_record(conflicting_record)
    assert repository.count_records() == 1
    assert repository.get_record(record.cycle_id) == reviewed_record
