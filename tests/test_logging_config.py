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
    configure_ocr_frame_debug,
    configure_runtime_logging,
)
from src.enums import EventType
from src.runtime.system_runtime import SystemRuntime


@pytest.fixture
def isolated_root_logger():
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
        if record.getMessage().startswith("DI初始状态已确认"):
            event_loop.call_soon_threadsafe(listener_started.set)
            release_listener.wait(1)
        original_emit(handler, record)

    monkeypatch.setattr(DailyLogHandler, "emit", slow_emit)
    runtime_handler = configure_runtime_logging(tmp_path)
    system_runtime = FakeSystemRuntime()
    await system_runtime.handle_io_states([False])
    await asyncio.wait_for(asyncio.to_thread(listener_started.wait, 1), 1)

    started_at = time.monotonic()
    await system_runtime.handle_io_states([True])
    await system_runtime.handle_io_states([True])
    await system_runtime.handle_io_states([False])
    await system_runtime.handle_io_states([False])
    elapsed_seconds = time.monotonic() - started_at

    assert elapsed_seconds < 0.2
    assert system_runtime.received_event_types == [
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
        f"START machine_id={machine_id}" if index % 2 == 0 else f"CLOSE machine_id={machine_id}"
        for index, machine_id in enumerate([1, 2, 1, 2, 1, 2])
    ]

    for message in expected_messages:
        logger.info(message)

    runtime_handler.close()
    log_path = tmp_path / f"{datetime.now().strftime('%Y-%m-%d')}.log"
    log_lines = log_path.read_text(encoding="utf-8").splitlines()
    actual_messages = [" ".join(line.split(" ")[4:]) for line in log_lines if "machine_id=" in line]

    assert actual_messages == expected_messages


def test_stop_drains_queue_is_idempotent_and_reports_late_records(isolated_root_logger, tmp_path, capsys):
    runtime_handler = configure_runtime_logging(tmp_path)
    queue_handler = runtime_handler.create_queue_handler()
    listener_thread = runtime_handler._listener._thread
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
    assert listener_thread is not None and not listener_thread.is_alive()
    assert not any(isinstance(handler, RuntimeQueueHandler) for handler in isolated_root_logger.handlers)
    assert "监听器已停止" in capsys.readouterr().err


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
    assert "INFO tests.format first value=1" in first_log
    assert "INFO tests.format second" in second_log
    assert "DEBUG tests.format debug" in second_log


def test_ocr_debug_level_updates_queue_handler(isolated_root_logger, tmp_path):
    runtime_handler = configure_runtime_logging(tmp_path)
    queue_handler = next(
        handler for handler in isolated_root_logger.handlers if isinstance(handler, RuntimeQueueHandler)
    )
    ocr_logger = logging.getLogger("src.text_recognizer")
    previous_level = ocr_logger.level
    try:
        configure_ocr_frame_debug(True)
        assert runtime_handler.level == logging.DEBUG
        assert queue_handler.level == logging.DEBUG
        configure_ocr_frame_debug(False)
        assert runtime_handler.level == logging.INFO
        assert queue_handler.level == logging.INFO
    finally:
        ocr_logger.setLevel(previous_level)
        runtime_handler.close()
