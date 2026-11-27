"""验证正式日志的自然日保留范围、自动清理和写入兼容行为。"""

from datetime import date, datetime, timedelta
import logging
from pathlib import Path
import threading

import pytest

from src import logging_config
from src.logging_config import DailyLogHandler, configure_runtime_logging


@pytest.fixture
def local_clock(monkeypatch):
    """控制日志模块读取的本地日期，保留原有时间戳转换。"""
    class LocalDateTime(datetime):
        current = datetime(2026, 10, 19, 12, 0, 0)

        @classmethod
        def now(cls, timezone=None):
            if timezone is None:
                return cls.current
            return cls.current.astimezone(timezone)

    monkeypatch.setattr(logging_config, "datetime", LocalDateTime)
    return LocalDateTime


@pytest.fixture
def create_log_handler():
    """创建处理器，并在测试结束时释放全部文件流。"""
    handlers = []

    def create_handler(log_directory, retention_days=30):
        handler = DailyLogHandler(log_directory, retention_days=retention_days)
        handlers.append(handler)
        return handler

    yield create_handler
    for handler in handlers:
        handler.close()


@pytest.fixture
def isolated_logging():
    """临时移除根处理器，并恢复配置过程修改的日志级别。"""
    root_logger = logging.getLogger()
    original_handlers = list(root_logger.handlers)
    loggers = [root_logger, logging.getLogger("src"), logging.getLogger("pymodbus")]
    original_levels = [logger.level for logger in loggers]

    # 暂时移除测试进程已有的日志入口。
    for handler in original_handlers:
        root_logger.removeHandler(handler)
    try:
        yield root_logger
    finally:
        # 关闭本次创建的队列，并恢复原有处理器。
        for handler in list(root_logger.handlers):
            runtime_handler = getattr(handler, "runtime_log_handler", None)
            if runtime_handler is not None:
                runtime_handler.close()
            root_logger.removeHandler(handler)
        for handler in original_handlers:
            root_logger.addHandler(handler)

        # 恢复配置过程修改的日志级别。
        for logger, original_level in zip(loggers, original_levels):
            logger.setLevel(original_level)


def create_log_record(produced_at, message="现场运行记录"):
    """生成具有指定本地时间和机器身份的日志记录。"""
    record = logging.LogRecord(
        "src.runtime.machine_runtime", logging.INFO, __file__, 1, message, (), None
    )
    record.created = produced_at.timestamp()
    record.msecs = 0
    record.machine_id = 1
    record.cycle_id = "a7b21c09-full-cycle"
    return record


@pytest.mark.parametrize(
    "current_date",
    [date(2026, 10, 19), date(2024, 3, 1), date(2026, 1, 1)],
)
def test_startup_keeps_exactly_thirty_calendar_dates(
    tmp_path, local_clock, create_log_handler, current_date
):
    # 准备跨月、跨年或闰日的连续历史日志。
    local_clock.current = datetime.combine(current_date, datetime.min.time())
    history_dates = [current_date - timedelta(days=age) for age in range(40)]
    for history_date in history_dates:
        (tmp_path / f"{history_date}.log").write_text("原有日志", encoding="utf-8")
    future_path = tmp_path / f"{current_date + timedelta(days=1)}.log"
    future_path.write_text("未来日志", encoding="utf-8")

    # 初始化时清理超过自然日保留范围的日志。
    handler = create_log_handler(tmp_path)
    for age, history_date in enumerate(history_dates):
        assert (tmp_path / f"{history_date}.log").exists() == (age < 30)
    assert future_path.read_text(encoding="utf-8") == "未来日志"
    assert handler.last_cleanup_date == current_date


def test_cleanup_only_removes_valid_top_level_daily_files(
    tmp_path, local_clock, create_log_handler
):
    # 准备非标准名称、无效日期和业务数据文件。
    untouched_names = [
        "2026-02-30.log",
        "2026-9-01.log",
        "2026-09-1.log",
        "２０２６-０９-０１.log",
        "2026-09-01.log.bak",
        "2026-09-01.txt",
        "runtime.db",
        "evidence.jpg",
    ]
    for filename in untouched_names:
        (tmp_path / filename).write_text("保留内容", encoding="utf-8")

    # 准备日期形式的目录和 DEBUG 子目录中的过期文件。
    (tmp_path / "2026-09-01.log").mkdir()
    debug_directory = tmp_path / "debug"
    debug_directory.mkdir()
    debug_path = debug_directory / "2026-09-01.log"
    debug_path.write_text("调试内容", encoding="utf-8")
    expired_path = tmp_path / "2026-09-19.log"
    expired_path.write_text("过期内容", encoding="utf-8")

    # 清理仅删除正式目录中的有效日期普通文件。
    create_log_handler(tmp_path)
    assert not expired_path.exists()
    assert (tmp_path / "2026-09-01.log").is_dir()
    assert debug_path.read_text(encoding="utf-8") == "调试内容"
    for filename in untouched_names:
        assert (tmp_path / filename).read_text(encoding="utf-8") == "保留内容"


def test_optional_retention_leaves_debug_history_and_record_dates_unchanged(
    tmp_path, local_clock, create_log_handler
):
    # 未启用保留天数时保留既有历史文件。
    expired_path = tmp_path / "2026-09-01.log"
    expired_path.write_text("调试历史\n", encoding="utf-8")
    handler = create_log_handler(tmp_path, retention_days=None)
    old_record = create_log_record(datetime(2026, 9, 1, 8, 30, 0))

    # 旧记录继续写入其原日期文件。
    handler.emit(old_record)
    assert "调试历史" in expired_path.read_text(encoding="utf-8")
    assert "2026-09-01 08:30:00 INFO" in expired_path.read_text(encoding="utf-8")
    assert not (tmp_path / "2026-10-19.log").exists()


def test_custom_retention_uses_requested_number_of_calendar_dates(
    tmp_path, local_clock, create_log_handler
):
    # 准备自定义保留边界两侧的日志。
    preserved_path = tmp_path / "2026-10-17.log"
    expired_path = tmp_path / "2026-10-16.log"
    preserved_path.write_text("保留", encoding="utf-8")
    expired_path.write_text("过期", encoding="utf-8")

    # 三天保留范围包含当天及之前两天。
    create_log_handler(tmp_path, retention_days=3)
    assert preserved_path.exists()
    assert not expired_path.exists()


def test_cleanup_uses_local_date_once_per_day_after_idle_period(
    tmp_path, local_clock, create_log_handler, monkeypatch
):
    # 记录正式目录的实际扫描次数。
    scanned_directories = []
    original_scandir = logging_config.os.scandir

    def record_directory_scan(directory):
        if Path(directory) == tmp_path:
            scanned_directories.append(local_clock.current.date())
        return original_scandir(directory)

    monkeypatch.setattr(logging_config.os, "scandir", record_directory_scan)
    boundary_path = tmp_path / "2026-09-20.log"
    boundary_path.write_text("边界日志", encoding="utf-8")
    handler = create_log_handler(tmp_path)

    # 同日交错写入旧日和未来记录时不重复扫描。
    handler.emit(create_log_record(datetime(2026, 10, 18, 12, 0, 0)))
    handler.emit(create_log_record(datetime(2030, 1, 1, 12, 0, 0)))
    handler.emit(create_log_record(datetime(2026, 10, 19, 12, 0, 0)))
    assert scanned_directories == [date(2026, 10, 19)]

    # 空闲跨过数日时不主动清理。
    local_clock.current = datetime(2026, 10, 22, 1, 0, 0)
    assert boundary_path.exists()
    assert scanned_directories == [date(2026, 10, 19)]

    # 下次写入即使来自旧日，也使用当前本地日期执行一次清理。
    handler.emit(create_log_record(datetime(2026, 10, 19, 12, 0, 0)))
    handler.emit(create_log_record(datetime(2026, 10, 18, 12, 0, 0)))
    assert not boundary_path.exists()
    assert scanned_directories == [date(2026, 10, 19), date(2026, 10, 22)]


def test_expired_delayed_record_uses_current_file_and_original_timestamp(
    tmp_path, local_clock, create_log_handler
):
    # 初始化时删除旧文件，并准备同日期的延迟记录。
    expired_path = tmp_path / "2026-09-19.log"
    expired_path.write_text("旧文件", encoding="utf-8")
    handler = create_log_handler(tmp_path)
    record = create_log_record(datetime(2026, 9, 19, 8, 30, 0), "延迟记录")
    original_created = record.created

    # 延迟记录写入当天文件，正文继续使用产生时间和原有格式。
    handler.emit(record)
    current_text = (tmp_path / "2026-10-19.log").read_text(encoding="utf-8")
    assert not expired_path.exists()
    assert "2026-09-19 08:30:00 INFO machine_runtime" in current_text
    assert "【机1·a7b21c09】延迟记录" in current_text
    assert record.created == original_created


def test_delayed_record_inside_retention_uses_its_original_date(
    tmp_path, local_clock, create_log_handler
):
    # 准备仍在三十天保留范围内的最早记录。
    handler = create_log_handler(tmp_path)
    record = create_log_record(datetime(2026, 9, 20, 8, 30, 0), "边界延迟记录")
    original_created = record.created

    # 保留期内的记录继续按产生日期保存。
    handler.emit(record)
    preserved_text = (tmp_path / "2026-09-20.log").read_text(encoding="utf-8")
    assert "2026-09-20 08:30:00 INFO" in preserved_text
    assert "边界延迟记录" in preserved_text
    assert not (tmp_path / "2026-10-19.log").exists()
    assert record.created == original_created


def test_rollover_closes_expired_active_file_before_cleanup(
    tmp_path, local_clock, create_log_handler
):
    # 将仍在保留期内的最早日期文件作为当前写入流。
    handler = create_log_handler(tmp_path)
    handler.emit(create_log_record(datetime(2026, 9, 20, 12, 0, 0)))
    previous_stream = handler.stream
    previous_path = tmp_path / "2026-09-20.log"
    assert previous_path.exists()

    # 跨天后的旧记录改写当天文件，关闭旧流后清理过期文件。
    local_clock.current = datetime(2026, 10, 20, 1, 0, 0)
    handler.emit(create_log_record(datetime(2026, 9, 20, 12, 0, 0)))
    assert previous_stream.closed
    assert not previous_path.exists()
    assert handler.log_path == tmp_path / "2026-10-20.log"


def test_cleanup_does_not_delete_currently_open_file(
    tmp_path, local_clock, create_log_handler
):
    # 打开保留边界上的旧日文件。
    handler = create_log_handler(tmp_path)
    handler.emit(create_log_record(datetime(2026, 9, 20, 12, 0, 0)))
    active_path = handler.log_path
    active_stream = handler.stream

    # 单独清理时跳过已过期但仍在写入的文件。
    local_clock.current = datetime(2026, 10, 20, 1, 0, 0)
    handler.cleanup_expired_logs(local_clock.current.date())
    assert active_path.exists()
    assert not active_stream.closed
    assert handler.stream is active_stream


def test_failed_file_deletion_does_not_stop_other_cleanup_or_writing(
    tmp_path, local_clock, create_log_handler, monkeypatch, capsys
):
    # 准备一个无法删除和一个可正常删除的过期文件。
    blocked_path = tmp_path / "2026-09-18.log"
    removable_path = tmp_path / "2026-09-19.log"
    blocked_path.write_text("占用日志", encoding="utf-8")
    removable_path.write_text("过期日志", encoding="utf-8")
    original_unlink = Path.unlink

    def reject_blocked_file(log_path, *arguments, **keyword_arguments):
        if log_path == blocked_path:
            raise PermissionError("日志文件被占用")
        return original_unlink(log_path, *arguments, **keyword_arguments)

    # 单个删除失败只输出到标准错误流。
    monkeypatch.setattr(Path, "unlink", reject_blocked_file)
    handler = create_log_handler(tmp_path)
    handler.emit(create_log_record(local_clock.current))
    assert blocked_path.exists()
    assert not removable_path.exists()
    assert "被占用" in capsys.readouterr().err
    assert "现场运行记录" in (tmp_path / "2026-10-19.log").read_text("utf-8")


def test_missing_directory_is_created_on_first_write(
    tmp_path, local_clock, create_log_handler, capsys
):
    # 在尚不存在的日志目录初始化清理。
    log_directory = tmp_path / "missing" / "logs"
    handler = create_log_handler(log_directory)
    assert not log_directory.exists()

    # 首次写入沿用原有目录创建流程。
    handler.emit(create_log_record(local_clock.current))
    log_path = log_directory / "2026-10-19.log"
    assert "现场运行记录" in log_path.read_text(encoding="utf-8")
    assert capsys.readouterr().err == ""


def test_directory_scan_permission_error_does_not_stop_log_writing(
    tmp_path, local_clock, create_log_handler, monkeypatch, capsys
):
    # 模拟目录不可枚举，保持普通文件写入可用。
    original_scandir = logging_config.os.scandir

    def reject_log_directory_scan(directory):
        if Path(directory) == tmp_path:
            raise PermissionError("日志目录不可枚举")
        return original_scandir(directory)

    # 清理错误只输出到标准错误流，正式日志仍然写入。
    monkeypatch.setattr(logging_config.os, "scandir", reject_log_directory_scan)
    handler = create_log_handler(tmp_path)
    handler.emit(create_log_record(local_clock.current))
    assert "不可枚举" in capsys.readouterr().err
    assert "现场运行记录" in (tmp_path / "2026-10-19.log").read_text("utf-8")


def test_write_permission_error_recovers_on_later_record(
    tmp_path, local_clock, create_log_handler, monkeypatch, capsys
):
    # 暂时阻止正式日志文件打开。
    handler = create_log_handler(tmp_path)
    original_open = Path.open

    def reject_log_file_open(log_path, *arguments, **keyword_arguments):
        if log_path == tmp_path / "2026-10-19.log":
            raise PermissionError("日志文件不可写")
        return original_open(log_path, *arguments, **keyword_arguments)

    with monkeypatch.context() as permission_patch:
        permission_patch.setattr(Path, "open", reject_log_file_open)
        handler.emit(create_log_record(local_clock.current, "暂时无法保存"))
    assert "不可写" in capsys.readouterr().err

    # 权限恢复后的下一条日志重新打开文件并正常写入。
    handler.emit(create_log_record(local_clock.current, "恢复写入"))
    assert "恢复写入" in (tmp_path / "2026-10-19.log").read_text("utf-8")


def test_runtime_configuration_applies_retention_to_debug_logs_and_drains_queue(
    tmp_path, local_clock, isolated_logging, monkeypatch
):
    # 准备正式与 DEBUG 目录的过期和保留边界日志。
    monkeypatch.delenv("BELTVISION_LOG_DEBUG", raising=False)
    expired_path = tmp_path / "2026-09-19.log"
    expired_path.write_text("正式历史", encoding="utf-8")
    debug_directory = tmp_path / "debug"
    debug_directory.mkdir()
    expired_debug_path = debug_directory / "2026-09-19.log"
    expired_debug_path.write_text("过期调试历史\n", encoding="utf-8")
    retained_debug_path = debug_directory / "2026-09-20.log"
    retained_debug_path.write_text("边界调试历史\n", encoding="utf-8")

    # 正式与 DEBUG 处理器均启用三十天保留，初始化时同步清理过期文件。
    handler = configure_runtime_logging(tmp_path, log_level="DEBUG")
    detail_handler = handler._managed_file_handlers[1]
    listener_thread = handler._listener._thread
    assert handler.retention_days == 30
    assert detail_handler.retention_days == 30
    assert not expired_path.exists()
    assert not expired_debug_path.exists()
    assert retained_debug_path.read_text(encoding="utf-8") == "边界调试历史\n"

    # 超期记录经现有队列分发后统一写入当天正式文件和当天 DEBUG 文件。
    record = create_log_record(datetime(2026, 9, 19, 8, 30, 0), "队列延迟记录")
    handler.create_queue_handler().emit(record)
    handler.stop()
    assert listener_thread is not None and not listener_thread.is_alive()
    assert handler.stream is None
    assert detail_handler.stream is None

    # 队列退出前完成全部写入，保留原始时间且不重建已过期的 DEBUG 文件。
    formal_text = (tmp_path / "2026-10-19.log").read_text(encoding="utf-8")
    debug_text = (debug_directory / "2026-10-19.log").read_text(encoding="utf-8")
    assert not expired_debug_path.exists()
    assert "2026-09-19 08:30:00 INFO machine_runtime" in formal_text
    assert "【机1·a7b21c09】队列延迟记录" in formal_text
    assert "2026-09-19 08:30:00 INFO src.runtime.machine_runtime:1" in debug_text
    assert "队列延迟记录" in debug_text
    assert record.created == datetime(2026, 9, 19, 8, 30, 0).timestamp()


def test_rollover_deletion_failure_keeps_delayed_and_current_records(
    tmp_path, local_clock, create_log_handler, monkeypatch, capsys
):
    # 打开前一天日志，并保留即将在跨天时过期的边界文件。
    expired_path = tmp_path / "2026-09-20.log"
    expired_path.write_text("边界历史", encoding="utf-8")
    handler = create_log_handler(tmp_path)
    handler.emit(create_log_record(datetime(2026, 10, 19, 23, 59, 59)))
    active_stream = handler.stream

    # 同日清理完成后增加一个跨天时无法删除的旧文件。
    blocked_path = tmp_path / "2026-09-19.log"
    blocked_path.write_text("占用历史", encoding="utf-8")
    original_unlink = Path.unlink
    deletion_attempts = []

    def reject_blocked_file(log_path, *arguments, **keyword_arguments):
        if log_path == blocked_path:
            deletion_attempts.append(log_path)
            raise PermissionError("跨天日志文件被占用")
        return original_unlink(log_path, *arguments, **keyword_arguments)

    # 跨天后的首条延迟日志仍写入原文件，同时尝试清理过期文件。
    monkeypatch.setattr(Path, "unlink", reject_blocked_file)
    local_clock.current = datetime(2026, 10, 20, 0, 0, 1)
    handler.emit(create_log_record(datetime(2026, 10, 19, 23, 59, 59), "跨天延迟"))
    assert handler.stream is active_stream
    assert not active_stream.closed
    assert not expired_path.exists()
    assert blocked_path.read_text(encoding="utf-8") == "占用历史"

    # 后续超期记录和当天记录正常写入当天文件，不重复尝试清理。
    handler.emit(create_log_record(datetime(2026, 9, 20, 8, 0, 0), "超期延迟"))
    handler.emit(create_log_record(local_clock.current, "当天记录"))
    previous_text = (tmp_path / "2026-10-19.log").read_text(encoding="utf-8")
    current_text = (tmp_path / "2026-10-20.log").read_text(encoding="utf-8")
    assert "跨天延迟" in previous_text
    assert "2026-09-20 08:00:00 INFO" in current_text
    assert "超期延迟" in current_text and "当天记录" in current_text
    assert not expired_path.exists()
    assert deletion_attempts == [blocked_path]
    assert "跨天日志文件被占用" in capsys.readouterr().err


def test_queued_records_cross_midnight_without_recreating_expired_formal_file(
    tmp_path, local_clock, isolated_logging
):
    # 保留午夜前仍在三十天范围内的旧日志。
    local_clock.current = datetime(2026, 10, 19, 23, 59, 59)
    expired_path = tmp_path / "2026-09-20.log"
    expired_path.write_text("午夜前历史", encoding="utf-8")
    debug_directory = tmp_path / "debug"
    debug_directory.mkdir()
    expired_debug_path = debug_directory / "2026-09-20.log"
    expired_debug_path.write_text("午夜前调试历史", encoding="utf-8")
    listener_paused = threading.Event()
    release_listener = threading.Event()

    # 在正式处理器写入前暂停后台队列消费。
    class PausedLogHandler(logging.Handler):
        def emit(self, record):
            if record.getMessage() == "等待跨天":
                listener_paused.set()
                assert release_listener.wait(2)

    paused_handler = PausedLogHandler()
    handler = configure_runtime_logging(tmp_path, [paused_handler], log_level="DEBUG")
    detail_handler = handler._managed_file_handlers[1]
    queue_handler = handler.create_queue_handler()
    delayed_record = create_log_record(datetime(2026, 9, 20, 8, 30, 0), "积压旧记录")
    original_created = delayed_record.created

    try:
        # 午夜前排入日志，等待后台队列停在首条业务记录。
        queue_handler.emit(create_log_record(local_clock.current, "等待跨天"))
        assert listener_paused.wait(1)
        queue_handler.emit(delayed_record)
        assert expired_path.exists()
        assert expired_debug_path.exists()

        # 午夜后恢复消费，并通过原有停止流程排空队列。
        local_clock.current = datetime(2026, 10, 20, 0, 0, 1)
        queue_handler.emit(create_log_record(local_clock.current, "午夜后记录"))
    finally:
        release_listener.set()
        handler.stop()
        paused_handler.close()

    # 正式与 DEBUG 旧文件均不重建，延迟和当日日志统一保存到当天文件并保留原始时间。
    assert not expired_path.exists()
    assert not expired_debug_path.exists()
    current_text = (tmp_path / "2026-10-20.log").read_text(encoding="utf-8")
    assert "2026-09-20 08:30:00 INFO" in current_text
    assert "积压旧记录" in current_text and "午夜后记录" in current_text
    assert delayed_record.created == original_created
    assert handler.last_cleanup_date == date(2026, 10, 20)
    assert detail_handler.last_cleanup_date == date(2026, 10, 20)

    debug_text = (debug_directory / "2026-10-20.log").read_text(encoding="utf-8")
    assert "2026-09-20 08:30:00 INFO" in debug_text
    assert "积压旧记录" in debug_text and "午夜后记录" in debug_text
