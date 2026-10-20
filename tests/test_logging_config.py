"""验证正式日志队列、顺序和停止生命周期。"""

import asyncio
from datetime import datetime
import logging
from types import SimpleNamespace
import threading
import time

import pytest

from src.logging_config import (
    DailyLogHandler,
    RuntimeQueueHandler,
    RuntimeLogFormatter,
    close_runtime_logging,
    format_log_prefix,
    configure_ocr_frame_debug,
    configure_runtime_logging,
)
from src.enums import EventType
from src.runtime.system_runtime import SystemRuntime


@pytest.fixture
def isolated_root_logger():
    # 保存日志配置函数会修改的命名日志器级别。
    logger_names = ("src", "src.text_recognizer", "pymodbus")
    original_logger_levels = {
        logger_name: logging.getLogger(logger_name).level for logger_name in logger_names
    }

    root_logger = logging.getLogger()
    original_handlers = list(root_logger.handlers)
    original_level = root_logger.level
    for handler in original_handlers:
        root_logger.removeHandler(handler)
    root_logger.setLevel(logging.INFO)
    try:
        yield root_logger
    finally:
        for handler in list(root_logger.handlers):
            root_logger.removeHandler(handler)
        for handler in original_handlers:
            root_logger.addHandler(handler)
        root_logger.setLevel(original_level)

        # 恢复业务、OCR 和 Modbus 日志器的原始级别。
        for logger_name, logger_level in original_logger_levels.items():
            logging.getLogger(logger_name).setLevel(logger_level)


def test_format_log_prefix_uses_short_cycle_identifier():
    assert format_log_prefix(1, "07e3da173ed140bb80d2a76b3bce3e3f") == "【机1·07e3da17】"
    assert format_log_prefix(2) == "【机2】"
    assert format_log_prefix(scope="OCR") == "【OCR】"


def test_runtime_formatter_preserves_full_cycle_id_once():
    record = logging.LogRecord(
        "src.runtime.machine_runtime",
        logging.INFO,
        __file__,
        1,
        "周期开始，完整周期ID=%s machine_id=%s cycle_id=%s",
        ("07e3da173ed140bb80d2a76b3bce3e3f", 1, "07e3da173ed140bb80d2a76b3bce3e3f"),
        None,
    )

    message = RuntimeLogFormatter().format(record)

    assert "【机1·07e3da17】" in message
    assert "完整周期ID=07e3da173ed140bb80d2a76b3bce3e3f" in message
    assert "machine_id=1" not in message
    assert "cycle_id=07e3da173ed140bb80d2a76b3bce3e3f" not in message


def test_runtime_formatter_extracts_cycle_without_machine_and_cleans_punctuation():
    record = logging.LogRecord(
        "src.text_recognizer",
        logging.INFO,
        __file__,
        1,
        "图片准备失败，cycle_id=%s，原因：ROI裁剪失败",
        ("07e3da173ed140bb80d2a76b3bce3e3f",),
        None,
    )

    message = RuntimeLogFormatter().format(record)

    assert "【周期07e3da17】" in message
    assert "图片准备失败，原因：ROI裁剪失败" in message
    assert "，，" not in message


def test_runtime_formatter_extracts_machine_after_chinese_comma():
    record = logging.LogRecord(
        "src.runtime.machine_runtime",
        logging.WARNING,
        __file__,
        1,
        "未结束周期数量已达上限 8/8，machine_id=%s，请暂停换带",
        (1,),
        None,
    )

    message = RuntimeLogFormatter().format(record)

    assert "【机1】" in message
    assert "未结束周期数量已达上限 8/8，请暂停换带" in message
    assert "，，" not in message


def test_runtime_formatter_removes_adjacent_identity_fields_once():
    record = logging.LogRecord(
        "src.runtime.machine_runtime",
        logging.INFO,
        __file__,
        1,
        "周期失败，machine_id=%s，cycle_id=%s，原因：超时",
        (1, "cycle-4"),
        None,
    )

    message = RuntimeLogFormatter().format(record)

    assert "【机1·cycle-4】" in message
    assert "周期失败，原因：超时" in message
    assert "，，" not in message


@pytest.mark.parametrize(
    "message, expected_body",
    [
        (
            "解析失败：原始值 A,,B，machine_id=1，原因：格式异常",
            "解析失败：原始值 A,,B，原因：格式异常",
        ),
        (
            "解析失败：原始值 A，，B，machine_id=1，原因：格式异常",
            "解析失败：原始值 A，，B，原因：格式异常",
        ),
        ("machine_id=1，周期开始", "周期开始"),
        ("周期开始，machine_id=1", "周期开始"),
    ],
)
def test_runtime_formatter_preserves_body_punctuation(message, expected_body):
    record = logging.LogRecord("src.runtime.machine_runtime", logging.INFO, __file__, 1, message, (), None)

    formatted_message = RuntimeLogFormatter().format(record)

    assert expected_body in formatted_message


def test_runtime_formatter_keeps_extra_identity_and_original_record():
    message = "周期开始，原始值 A,,B"
    record = logging.LogRecord("src.runtime.machine_runtime", logging.INFO, __file__, 1, message, (), None)
    record.machine_id = 1
    record.cycle_id = "07e3da173ed140bb80d2a76b3bce3e3f"

    formatted_message = RuntimeLogFormatter().format(record)

    assert "【机1·07e3da17】" in formatted_message
    assert "周期开始，原始值 A,,B" in formatted_message
    detailed_message = RuntimeLogFormatter(detailed=True).format(record)
    assert "[machine_id=1 cycle_id=07e3da173ed140bb80d2a76b3bce3e3f]" in detailed_message
    assert record.msg == message
    assert record.args == ()
    assert record.machine_id == 1
    assert record.cycle_id == "07e3da173ed140bb80d2a76b3bce3e3f"


def test_runtime_formatter_preserves_exception_traceback_in_detail_file(
    isolated_root_logger, tmp_path, monkeypatch
):
    monkeypatch.delenv("BELTVISION_LOG_DEBUG", raising=False)
    logger = logging.getLogger("src.runtime.machine_runtime")
    configure_runtime_logging(tmp_path)
    try:
        try:
            raise RuntimeError("测试异常")
        except RuntimeError:
            logger.exception("周期失败 machine_id=%s cycle_id=%s", 1, "cycle-3")
    finally:
        close_runtime_logging(tmp_path)

    log_date = datetime.now().strftime("%Y-%m-%d")
    detail_text = (tmp_path / "debug" / f"{log_date}.log").read_text(encoding="utf-8")

    assert "RuntimeError: 测试异常" in detail_text
    assert "Traceback (most recent call last)" in detail_text


def test_debug_file_is_separate_from_formal_file(isolated_root_logger, tmp_path, monkeypatch):
    monkeypatch.delenv("BELTVISION_LOG_DEBUG", raising=False)
    logger = logging.getLogger("src.runtime.machine_runtime")
    handler = configure_runtime_logging(tmp_path)
    logger.info("周期开始 machine_id=%s cycle_id=%s", 1, "cycle-1")
    logger.debug("内部细节 machine_id=%s cycle_id=%s", 1, "cycle-1")
    logger.error("周期失败 machine_id=%s cycle_id=%s", 1, "cycle-1")
    close_runtime_logging(tmp_path)

    log_date = datetime.now().strftime("%Y-%m-%d")
    formal_text = (tmp_path / f"{log_date}.log").read_text(encoding="utf-8")
    detail_text = (tmp_path / "debug" / f"{log_date}.log").read_text(encoding="utf-8")

    assert "周期开始" in formal_text
    assert "内部细节" not in formal_text
    assert "周期失败" in formal_text
    assert "周期失败" in detail_text
    assert "内部细节" not in detail_text
    assert handler.log_directory == tmp_path.resolve()


def test_ocr_frame_debug_does_not_change_formal_handler_level(isolated_root_logger, tmp_path):
    handler = configure_runtime_logging(tmp_path)
    configure_ocr_frame_debug(True)
    assert handler.level == logging.INFO
    handler.close()


def test_ordinary_debug_writes_only_to_detail_file(
    isolated_root_logger, tmp_path, monkeypatch
):
    monkeypatch.setenv("BELTVISION_LOG_DEBUG", "1")
    logger = logging.getLogger("src.runtime.machine_runtime")
    configure_runtime_logging(tmp_path)
    logger.debug("后台队列细节 machine_id=%s cycle_id=%s", 1, "cycle-2")
    close_runtime_logging(tmp_path)

    log_date = datetime.now().strftime("%Y-%m-%d")
    formal_text = (tmp_path / f"{log_date}.log").read_text(encoding="utf-8")
    detail_text = (tmp_path / "debug" / f"{log_date}.log").read_text(encoding="utf-8")

    assert "后台队列细节" not in formal_text
    assert "后台队列细节" in detail_text


@pytest.mark.parametrize("log_level", ["DEBUG", "INFO"])
@pytest.mark.parametrize("reuse_logging", [False, True])
def test_startup_stage_debug_separators_follow_log_level_and_file_filter(
    isolated_root_logger, tmp_path, monkeypatch, capsys, log_level, reuse_logging
):
    """验证四个启动阶段分隔符只进入 DEBUG 控制台和详细日志。"""
    # 清除环境变量，并保存本次使用的业务日志器级别。
    monkeypatch.delenv("BELTVISION_LOG_LEVEL", raising=False)
    monkeypatch.delenv("BELTVISION_LOG_DEBUG", raising=False)
    logger_names = ("src", "src.runtime", "src.runtime.system_runtime")
    loggers = {name: logging.getLogger(name) for name in logger_names}
    original_levels = {name: logger.level for name, logger in loggers.items()}

    # 准备四个阶段及真实控制台输出。
    stage_messages = (
        ("系统", "──────── 系统初始化 ────────"),
        ("系统", "──────── 相机连接 ────────"),
        ("OCR", "──────── OCR 模型初始化 ────────"),
        ("IO", "──────── IO 初始化与监测就绪 ────────"),
    )
    isolated_root_logger.addHandler(logging.StreamHandler())
    for logger in loggers.values():
        logger.setLevel(logging.NOTSET)

    try:
        # 配置真实日志处理器，并覆盖同目录复用的启动方式。
        runtime_handler = configure_runtime_logging(tmp_path, log_level=log_level)
        if reuse_logging:
            reused_handler = configure_runtime_logging(tmp_path, log_level=log_level)
            assert reused_handler is runtime_handler

        # 按实际阶段顺序输出 DEBUG 分隔符和启动完成信息。
        logger = loggers["src.runtime.system_runtime"]
        for log_scope, message in stage_messages:
            logger.debug(message, extra={"log_scope": log_scope})
        logger.info("监测系统启动完成")
    finally:
        # 排空日志队列并恢复业务日志器级别。
        close_runtime_logging(tmp_path)
        for logger_name, original_level in original_levels.items():
            loggers[logger_name].setLevel(original_level)

    # 读取正式、详细日志和控制台的最终输出。
    log_name = f"{datetime.now().strftime('%Y-%m-%d')}.log"
    formal_text = (tmp_path / log_name).read_text(encoding="utf-8")
    detail_path = tmp_path / "debug" / log_name
    detail_text = (
        detail_path.read_text(encoding="utf-8") if detail_path.exists() else ""
    )
    console_output = capsys.readouterr().err

    # 逐条核对分隔符的范围、次数和 INFO 文件过滤结果。
    for log_scope, message in stage_messages:
        expected_message = f"【{log_scope}】{message}"
        assert message not in formal_text
        assert detail_text.count(expected_message) == int(log_level == "DEBUG")
        assert console_output.count(expected_message) == int(log_level == "DEBUG")
    assert "监测系统启动完成" in formal_text
    assert console_output.count("监测系统启动完成") == 1


def test_frame_debug_is_independent_from_ordinary_debug(
    isolated_root_logger, tmp_path, monkeypatch
):
    monkeypatch.delenv("BELTVISION_LOG_DEBUG", raising=False)
    configure_runtime_logging(tmp_path)
    configure_ocr_frame_debug(True)
    logging.getLogger("src.text_recognizer").debug(
        "第001张图片 frame_id=frame-1",
        extra={"frame_debug": True, "cycle_id": "cycle-frame"},
    )
    configure_ocr_frame_debug(False)
    close_runtime_logging(tmp_path)

    log_date = datetime.now().strftime("%Y-%m-%d")
    formal_text = (tmp_path / f"{log_date}.log").read_text(encoding="utf-8")
    detail_text = (tmp_path / "debug" / f"{log_date}.log").read_text(encoding="utf-8")

    assert "第001张图片" not in formal_text
    assert "第001张图片" in detail_text
    assert "【周期cycle-fr】" in detail_text


@pytest.mark.asyncio
async def test_slow_log_listener_does_not_block_di_event_loop(isolated_root_logger, tmp_path, monkeypatch):
    listener_started = threading.Event()
    release_listener = threading.Event()
    original_emit = DailyLogHandler.emit
    event_loop = asyncio.get_running_loop()

    class FakeMachine:
        def __init__(self):
            self.machine_config = SimpleNamespace(machine_id="machine-1")

        def apply_io_baseline(self, current_state):
            pass

    class FakeSystemRuntime(SystemRuntime):
        def __init__(self):
            self.config = SimpleNamespace(io_machine_channels={"machine-1": 0}, di_debounce_ms=0)
            self.machines = {"machine-1": FakeMachine()}
            self.io_previous_states = {}
            self.io_candidate_states = {}
            self.io_candidate_since = {}
            self.received_event_types = []

        async def enqueue_machine_signal(self, event_type, machine_id):
            self.received_event_types.append((event_type, machine_id))

    def slow_emit(handler, record):
        if record.getMessage().startswith("等待现场停止复位"):
            event_loop.call_soon_threadsafe(listener_started.set)
            release_listener.wait(1)
        original_emit(handler, record)

    monkeypatch.setattr(DailyLogHandler, "emit", slow_emit)
    runtime_handler = configure_runtime_logging(tmp_path)
    system_runtime = FakeSystemRuntime()
    started_at = time.monotonic()
    await asyncio.wait_for(system_runtime.handle_io_states([True]), timeout=0.2)
    assert time.monotonic() - started_at < 0.2
    await asyncio.wait_for(asyncio.to_thread(listener_started.wait, 1), 1)

    started_at = time.monotonic()
    await system_runtime.handle_io_states([False])
    await system_runtime.handle_io_states([False])
    await system_runtime.handle_io_states([True])
    await system_runtime.handle_io_states([True])
    await system_runtime.handle_io_states([False])
    await system_runtime.handle_io_states([False])
    elapsed_seconds = time.monotonic() - started_at

    assert elapsed_seconds < 0.2
    assert system_runtime.received_event_types == [
        (EventType.MACHINE_CLOSED, "machine-1"),
        (EventType.MACHINE_STARTED, "machine-1"),
        (EventType.MACHINE_CLOSED, "machine-1"),
    ]
    stop_task = asyncio.create_task(asyncio.to_thread(runtime_handler.close))
    await asyncio.sleep(0.05)
    assert not stop_task.done()
    release_listener.set()
    await stop_task


def test_burst_logs_are_complete_and_ordered(isolated_root_logger, tmp_path):
    runtime_handler = configure_runtime_logging(tmp_path)
    assert configure_runtime_logging(tmp_path) is runtime_handler
    assert sum(
        isinstance(handler, RuntimeQueueHandler) for handler in isolated_root_logger.handlers
    ) == 1
    logger = logging.getLogger("tests.machine")
    expected_messages = [
        f"START machine-{machine_id}" if index % 2 == 0 else f"CLOSE machine-{machine_id}"
        for index, machine_id in enumerate([1, 2, 1, 2, 1, 2])
    ]

    for message in expected_messages:
        logger.info(message)

    runtime_handler.close()
    log_path = tmp_path / f"{datetime.now().strftime('%Y-%m-%d')}.log"
    log_lines = log_path.read_text(encoding="utf-8").splitlines()
    actual_messages = [line.split("】", 1)[1] for line in log_lines if "machine-" in line]

    assert actual_messages == expected_messages


def test_reused_runtime_logging_refreshes_debug_switch(isolated_root_logger, tmp_path, monkeypatch):
    logger = logging.getLogger("src.runtime.machine_runtime")
    monkeypatch.delenv("BELTVISION_LOG_DEBUG", raising=False)
    runtime_handler = configure_runtime_logging(tmp_path)
    queue_handler = runtime_handler._queue_handler
    detail_filter = next(
        log_filter
        for log_filter in runtime_handler._managed_file_handlers[1].filters
        if hasattr(log_filter, "debug_enabled")
    )

    monkeypatch.setenv("BELTVISION_LOG_DEBUG", "1")
    assert configure_runtime_logging(tmp_path) is runtime_handler
    assert detail_filter.debug_enabled is True
    assert queue_handler.level == logging.DEBUG
    logger.debug("开启调试")

    monkeypatch.delenv("BELTVISION_LOG_DEBUG", raising=False)
    assert configure_runtime_logging(tmp_path) is runtime_handler
    assert detail_filter.debug_enabled is False
    assert queue_handler.level == logging.INFO
    logger.debug("关闭调试")
    runtime_handler.close()


def test_runtime_logging_records_queue_metrics(isolated_root_logger, tmp_path):
    runtime_handler = configure_runtime_logging(tmp_path)
    logging.getLogger("tests.metrics").info("队列指标")
    runtime_handler.close()

    assert runtime_handler.max_queue_depth >= 1
    assert runtime_handler.processed_record_count >= 1
    assert runtime_handler.max_queue_delay_seconds >= 0


def test_stop_drains_queue_is_idempotent_and_reports_late_records(isolated_root_logger, tmp_path, capsys):
    runtime_handler = configure_runtime_logging(tmp_path)
    queue_handler = runtime_handler.create_queue_handler()
    listener_thread = runtime_handler._listener._thread
    detail_handler = runtime_handler._managed_file_handlers[1]
    logger = logging.getLogger("tests.shutdown")

    for index in range(20):
        logger.info("queued message=%s", index)

    runtime_handler.stop()
    runtime_handler.stop()
    queue_handler.emit(logging.LogRecord("tests.shutdown", logging.INFO, __file__, 1, "late", (), None))

    log_path = tmp_path / f"{datetime.now().strftime('%Y-%m-%d')}.log"
    log_text = log_path.read_text(encoding="utf-8")
    assert all(f"queued message={index}" in log_text for index in range(20))
    assert runtime_handler.stream is None
    assert detail_handler.stream is None
    assert detail_handler._closed
    assert listener_thread is not None and not listener_thread.is_alive()
    assert not any(isinstance(handler, RuntimeQueueHandler) for handler in isolated_root_logger.handlers)
    assert "监听器已停止" in capsys.readouterr().err


def test_reconfigure_directory_stops_old_context_and_writes_only_current_directory(
    isolated_root_logger, tmp_path
):
    first_directory = tmp_path / "first"
    second_directory = tmp_path / "second"
    logger = logging.getLogger("tests.reconfigure")
    first_handler = configure_runtime_logging(first_directory)
    first_listener_thread = first_handler._listener._thread
    logger.info("first directory message")

    second_handler = configure_runtime_logging(second_directory)
    logger.info("second directory message")
    second_handler.close()

    log_name = f"{datetime.now().strftime('%Y-%m-%d')}.log"
    first_text = (first_directory / log_name).read_text(encoding="utf-8")
    second_text = (second_directory / log_name).read_text(encoding="utf-8")
    assert "first directory message" in first_text
    assert "second directory message" not in first_text
    assert "second directory message" in second_text
    assert "first directory message" not in second_text
    assert first_listener_thread is not None and not first_listener_thread.is_alive()
    assert not any(isinstance(handler, RuntimeQueueHandler) for handler in isolated_root_logger.handlers)


def test_stop_then_reconfigure_creates_new_context(isolated_root_logger, tmp_path):
    first_directory = tmp_path / "first"
    second_directory = tmp_path / "second"
    first_handler = configure_runtime_logging(first_directory)
    first_listener_thread = first_handler._listener._thread
    first_handler.stop()
    first_handler.stop()

    second_handler = configure_runtime_logging(second_directory)
    logging.getLogger("tests.reconfigure_after_stop").info("new context message")
    second_handler.close()

    log_name = f"{datetime.now().strftime('%Y-%m-%d')}.log"
    assert "new context message" in (second_directory / log_name).read_text(encoding="utf-8")
    assert first_listener_thread is not None and not first_listener_thread.is_alive()
    assert not any(isinstance(handler, RuntimeQueueHandler) for handler in isolated_root_logger.handlers)


def test_close_runtime_logging_removes_queue_and_file_handlers(isolated_root_logger, tmp_path):
    runtime_handler = configure_runtime_logging(tmp_path)
    listener_thread = runtime_handler._listener._thread

    close_runtime_logging(tmp_path)
    close_runtime_logging(tmp_path)

    assert listener_thread is not None and not listener_thread.is_alive()
    assert not any(isinstance(handler, RuntimeQueueHandler) for handler in isolated_root_logger.handlers)
    assert not any(isinstance(handler, DailyLogHandler) for handler in isolated_root_logger.handlers)


def test_diagnostic_timing_records_are_separate_from_formal_log(isolated_root_logger, tmp_path):
    diagnostic_path = tmp_path / "diagnostic.log"
    diagnostic_handler = logging.FileHandler(diagnostic_path, encoding="utf-8")
    diagnostic_handler.setFormatter(logging.Formatter("%(message)s"))
    diagnostic_handler.addFilter(
        lambda record: record.levelno >= logging.INFO or record.name == "cycle.timing"
    )
    diagnostic_handler._runtime_accept_timing = True
    timing_logger = logging.getLogger("cycle.timing")
    previous_handlers = list(timing_logger.handlers)
    previous_level = timing_logger.level
    previous_propagation = timing_logger.propagate
    runtime_handler = configure_runtime_logging(tmp_path, [diagnostic_handler])
    timing_queue_handler = runtime_handler.create_queue_handler(diagnostic_only=True)
    try:
        for handler in previous_handlers:
            timing_logger.removeHandler(handler)
        timing_logger.setLevel(logging.DEBUG)
        timing_logger.propagate = False
        timing_logger.addHandler(timing_queue_handler)
        logging.getLogger("tests.normal").info("normal message")
        timing_logger.debug("timing message")
    finally:
        timing_logger.removeHandler(timing_queue_handler)
        for handler in previous_handlers:
            timing_logger.addHandler(handler)
        timing_logger.setLevel(previous_level)
        timing_logger.propagate = previous_propagation
        runtime_handler.close()
        diagnostic_handler.close()

    formal_log = (tmp_path / f"{datetime.now().strftime('%Y-%m-%d')}.log").read_text(encoding="utf-8")
    diagnostic_log = diagnostic_path.read_text(encoding="utf-8")
    assert "normal message" in formal_log
    assert "timing message" not in formal_log
    assert "normal message" in diagnostic_log
    assert "timing message" in diagnostic_log


def test_formatter_level_date_rollover_and_file_names_are_preserved(isolated_root_logger, tmp_path):
    runtime_handler = configure_runtime_logging(tmp_path)
    queue_handler = runtime_handler.create_queue_handler()
    first_record = logging.LogRecord("tests.format", logging.INFO, __file__, 1, "first value=%s", (1,), None)
    first_record.created = datetime(2030, 1, 1, 12, 0, 0).timestamp()
    first_record.msecs = 0
    second_record = logging.LogRecord("tests.format", logging.INFO, __file__, 1, "second", (), None)
    second_record.created = datetime(2030, 1, 2, 12, 0, 0).timestamp()
    second_record.msecs = 0
    debug_record = logging.LogRecord("tests.format", logging.DEBUG, __file__, 1, "debug", (), None)
    debug_record.created = second_record.created
    debug_record.msecs = 0

    queue_handler.emit(first_record)
    queue_handler.emit(second_record)
    runtime_handler.setLevel(logging.DEBUG)
    queue_handler.emit(debug_record)
    runtime_handler.close()

    first_log = (tmp_path / "2030-01-01.log").read_text(encoding="utf-8")
    second_log = (tmp_path / "2030-01-02.log").read_text(encoding="utf-8")
    assert "INFO format 【系统】first value=1" in first_log
    assert "INFO format 【系统】second" in second_log
    assert "DEBUG format 【系统】debug" in second_log


def test_ocr_debug_level_updates_queue_handler(isolated_root_logger, tmp_path):
    runtime_handler = configure_runtime_logging(tmp_path)
    queue_handler = next(
        handler for handler in isolated_root_logger.handlers if isinstance(handler, RuntimeQueueHandler)
    )
    ocr_logger = logging.getLogger("src.text_recognizer")
    previous_level = ocr_logger.level
    try:
        configure_ocr_frame_debug(True)
        assert runtime_handler.level == logging.INFO
        assert queue_handler.level == logging.DEBUG
        configure_ocr_frame_debug(False)
        assert queue_handler.level == logging.INFO
    finally:
        ocr_logger.setLevel(previous_level)
        runtime_handler.close()


@pytest.mark.parametrize(
    "command_level, environment_level, configuration_level, expected_level",
    [
        ("ERROR", "WARNING", "debug", logging.ERROR),
        (None, "WARNING", "debug", logging.WARNING),
        (None, None, "debug", logging.DEBUG),
        (None, None, None, logging.INFO),
    ],
)
def test_log_level_priority(
    command_level,
    environment_level,
    configuration_level,
    expected_level,
    isolated_root_logger,
    tmp_path,
    monkeypatch,
):
    """验证命令行、环境变量、配置文件和默认值的日志级别优先级。"""
    if environment_level is None:
        monkeypatch.delenv("BELTVISION_LOG_LEVEL", raising=False)
    else:
        monkeypatch.setenv("BELTVISION_LOG_LEVEL", environment_level)
    monkeypatch.delenv("BELTVISION_LOG_DEBUG", raising=False)
    src_logger = logging.getLogger("src")
    original_level = src_logger.level
    try:
        configure_runtime_logging(
            tmp_path,
            log_level=command_level,
            configuration_log_level=configuration_level,
        )
        assert src_logger.level == expected_level
        assert isolated_root_logger.level == expected_level
    finally:
        close_runtime_logging(tmp_path)
        src_logger.setLevel(original_level)


def test_configuration_log_level_enables_business_debug(isolated_root_logger, tmp_path, monkeypatch):
    """验证配置文件 DEBUG 级别让普通业务 DEBUG 进入详细日志。"""
    monkeypatch.delenv("BELTVISION_LOG_LEVEL", raising=False)
    monkeypatch.delenv("BELTVISION_LOG_DEBUG", raising=False)
    src_logger = logging.getLogger("src")
    original_level = src_logger.level
    logger = logging.getLogger("src.runtime.machine_runtime")
    try:
        configure_runtime_logging(tmp_path, configuration_log_level="DEBUG")
        logger.debug("配置调试 machine_id=%s", 1)
        logger.info("配置信息 machine_id=%s", 1)
    finally:
        close_runtime_logging(tmp_path)
        src_logger.setLevel(original_level)

    log_date = datetime.now().strftime("%Y-%m-%d")
    formal_text = (tmp_path / f"{log_date}.log").read_text(encoding="utf-8")
    detail_text = (tmp_path / "debug" / f"{log_date}.log").read_text(encoding="utf-8")
    assert "配置调试" not in formal_text
    assert "配置信息" in formal_text
    assert "配置调试" in detail_text
    assert "配置信息" in detail_text


def test_ocr_frame_debug_off_keeps_configuration_debug(isolated_root_logger, tmp_path, monkeypatch):
    """验证启动监测关闭逐帧调试后，配置文件开启的业务 DEBUG 仍然生效。"""
    monkeypatch.delenv("BELTVISION_LOG_LEVEL", raising=False)
    monkeypatch.delenv("BELTVISION_LOG_DEBUG", raising=False)
    src_logger = logging.getLogger("src")
    ocr_logger = logging.getLogger("src.text_recognizer")
    original_src_level = src_logger.level
    original_ocr_level = ocr_logger.level
    logger = logging.getLogger("src.runtime.machine_runtime")
    try:
        configure_runtime_logging(tmp_path, configuration_log_level="DEBUG")
        # 模拟启动监测时 TextRecognizer 关闭逐帧调试。
        configure_ocr_frame_debug(False)
        queue_handler = next(
            handler for handler in isolated_root_logger.handlers if isinstance(handler, RuntimeQueueHandler)
        )
        assert queue_handler.level == logging.DEBUG
        logger.debug("监测中调试 machine_id=%s", 1)
    finally:
        close_runtime_logging(tmp_path)
        src_logger.setLevel(original_src_level)
        ocr_logger.setLevel(original_ocr_level)

    log_date = datetime.now().strftime("%Y-%m-%d")
    formal_text = (tmp_path / f"{log_date}.log").read_text(encoding="utf-8")
    detail_text = (tmp_path / "debug" / f"{log_date}.log").read_text(encoding="utf-8")
    assert "监测中调试" not in formal_text
    assert "监测中调试" in detail_text


@pytest.mark.parametrize("invalid_level", ["VERBOSE", "NOTSET", "WARN", "FATAL", "", False, 0])
def test_invalid_configuration_log_level_raises(isolated_root_logger, tmp_path, monkeypatch, invalid_level):
    """验证非法的配置文件日志级别明确报错。"""
    monkeypatch.delenv("BELTVISION_LOG_LEVEL", raising=False)
    with pytest.raises(ValueError, match="不支持的日志级别"):
        configure_runtime_logging(tmp_path, configuration_log_level=invalid_level)


@pytest.mark.parametrize("log_level", ["DEBUG", "INFO"])
def test_pymodbus_warning_level_preserves_business_logs_and_handler_reuse(
    isolated_root_logger,
    tmp_path,
    monkeypatch,
    capsys,
    log_level,
):
    """第三方通信日志仅保留告警，业务日志及重复配置保持原行为。"""
    monkeypatch.delenv("BELTVISION_LOG_DEBUG", raising=False)
    logger_names = (
        "pymodbus",
        "pymodbus.client",
        "src",
        "src.modbus_client",
        "src.runtime",
        "src.runtime.system_runtime",
    )
    loggers = {name: logging.getLogger(name) for name in logger_names}
    original_levels = {name: logger.level for name, logger in loggers.items()}

    # 让子日志器继承级别，并准备真实控制台输出。
    for logger in loggers.values():
        logger.setLevel(logging.NOTSET)
    isolated_root_logger.addHandler(logging.StreamHandler())
    try:
        runtime_handler = configure_runtime_logging(tmp_path, log_level=log_level)
        assert loggers["pymodbus"].level == logging.WARNING
        assert loggers["pymodbus.client"].getEffectiveLevel() == logging.WARNING

        # 同目录复用时重新应用第三方级别，保持处理器集合不变。
        original_handlers = tuple(isolated_root_logger.handlers)
        loggers["pymodbus"].setLevel(logging.DEBUG)
        reused_handler = configure_runtime_logging(tmp_path, log_level=log_level)
        assert reused_handler is runtime_handler
        assert loggers["pymodbus"].level == logging.WARNING
        assert tuple(isolated_root_logger.handlers) == original_handlers

        # 向第三方父子日志器发送全部标准级别。
        for logger_name in ("pymodbus", "pymodbus.client"):
            for message_level in (
                logging.DEBUG,
                logging.INFO,
                logging.WARNING,
                logging.ERROR,
                logging.CRITICAL,
            ):
                loggers[logger_name].log(
                    message_level,
                    "通信消息 %s %s",
                    logger_name,
                    logging.getLevelName(message_level),
                )

        # 发送项目自身的 Modbus 和系统运行日志。
        for logger_name in ("src.modbus_client", "src.runtime.system_runtime"):
            loggers[logger_name].debug("业务消息 %s DEBUG", logger_name)
            loggers[logger_name].info("业务消息 %s INFO", logger_name)
    finally:
        # 排空日志队列后恢复本次修改的日志器级别。
        close_runtime_logging(tmp_path)
        for logger_name, original_level in original_levels.items():
            loggers[logger_name].setLevel(original_level)

    # 逐条核对过滤结果，并确认复用配置不会产生重复输出。
    console_output = capsys.readouterr().err
    for logger_name in ("pymodbus", "pymodbus.client"):
        for message_level in ("DEBUG", "INFO"):
            assert f"通信消息 {logger_name} {message_level}" not in console_output
        for message_level in ("WARNING", "ERROR", "CRITICAL"):
            assert console_output.count(f"通信消息 {logger_name} {message_level}") == 1
    for logger_name in ("src.modbus_client", "src.runtime.system_runtime"):
        assert console_output.count(f"业务消息 {logger_name} INFO") == 1
        assert console_output.count(f"业务消息 {logger_name} DEBUG") == int(
            log_level == "DEBUG"
        )
