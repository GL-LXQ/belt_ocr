"""验证 OCR 子进程日志转发的正文、级别和完整周期身份。"""

from contextlib import ExitStack
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.exceptions import OcrProcessError
from src.logging_config import RuntimeLogFormatter
from src.ocr_pipeline.ocr_subprocess import OcrProcess


BACKEND_LOGGER_NAME = "src.ocr_pipeline.backends.paddle_ocr_backend"


@pytest.mark.parametrize("direction", ["0°", "180°", "无法确定"])
def test_direction_forwarding_keeps_event_and_full_cycle_identity(caplog, direction):
    # 为真实 OCR 请求登记机器、完整周期和实际 Worker 进程编号。
    worker = OcrProcess(Path("test-ocr.yaml"))
    worker.process_id = 15320
    cycle_id = "07e3da17-31aa-4a0e-a632-165e83e40d1d"
    message_text = f"OCR文字方向判断，方向：{direction}，分类调用：1次，耗时：28.6ms"
    response = ("received", 1, 2)

    # 使用现有日志协议，在普通响应之前转发方向日志。
    messages = iter([
        ("log", 1, BACKEND_LOGGER_NAME, logging.DEBUG, message_text),
        response,
    ])
    worker._connection = SimpleNamespace(
        poll=lambda timeout: True,
        recv=lambda: next(messages),
    )
    caplog.set_level(logging.DEBUG, logger=BACKEND_LOGGER_NAME)
    with worker.request("1", cycle_id, 30):
        assert worker._receive_worker_message(request_id=1) == response

    # 消息正文只保留事件，身份和调度信息保留在原日志字段中。
    assert caplog.messages == [message_text]
    record = caplog.records[0]
    assert record.machine_id == "1"
    assert record.cycle_id == cycle_id
    assert record.process_id == 15320
    assert record.request_id == 1
    assert record.name == BACKEND_LOGGER_NAME
    assert record.levelno == logging.DEBUG

    # 两种现有格式器均保留事件名称，详细格式附带完整周期编号。
    summary = RuntimeLogFormatter().format(record)
    detailed = RuntimeLogFormatter(detailed=True).format(record)
    assert f"【机1·07e3da17】{message_text}" in summary
    assert summary.count("【机1·07e3da17】") == 1
    assert f"【机1·07e3da17】{message_text}" in detailed
    assert f"machine_id=1 cycle_id={cycle_id}" in detailed


def test_interleaved_worker_logs_keep_machine_and_cycle_fields(caplog):
    # 两个 Worker 分别保留独立请求，交错读取各自的方向日志。
    first_worker = OcrProcess(Path("test-ocr.yaml"))
    second_worker = OcrProcess(Path("test-ocr.yaml"))
    workers = [first_worker, second_worker]
    caplog.set_level(logging.DEBUG, logger=BACKEND_LOGGER_NAME)
    expected_identities = []
    for cycle_number in (1, 2):
        with ExitStack() as requests:
            for machine_number, worker in enumerate(workers, 1):
                machine_id = str(machine_number)
                cycle_id = f"complete-cycle-{machine_number}-{cycle_number}"
                requests.enter_context(worker.request(machine_id, cycle_id, 30))
                expected_identities.append((machine_id, cycle_id))

                # 准备本周期的方向消息和结束响应。
                message_text = "OCR文字方向判断，方向：0°，分类调用：1次，耗时：1.0ms"
                messages = iter([
                    (
                        "log", cycle_number, BACKEND_LOGGER_NAME,
                        logging.DEBUG, message_text,
                    ),
                    ("complete", cycle_number, 2),
                ])

                # 为本 Worker 注入本周期通信响应。
                worker._connection = SimpleNamespace(
                    poll=lambda timeout: True,
                    recv=lambda messages=messages: next(messages),
                )

            # 每个 Worker 只恢复自己当前请求的机器和周期。
            for worker in workers:
                assert worker._receive_worker_message(request_id=cycle_number) == (
                    "complete", cycle_number, 2
                )

    assert [
        (record.machine_id, record.cycle_id) for record in caplog.records
    ] == expected_identities
    assert [record.request_id for record in caplog.records] == [1, 1, 2, 2]


@pytest.mark.parametrize("level", [logging.DEBUG, logging.WARNING, logging.ERROR])
def test_forwarding_keeps_log_level_and_info_filtering(caplog, level):
    # 由现有日志级别过滤转发内容，普通 INFO 模式跳过 DEBUG。
    worker = OcrProcess(Path("test-ocr.yaml"))
    message_text = "OCR文字方向判断，方向：无法确定，分类调用：0次，耗时：0.0ms"
    messages = iter([
        ("log", 1, BACKEND_LOGGER_NAME, level, message_text),
        ("complete", 1, 2),
    ])
    worker._connection = SimpleNamespace(
        poll=lambda timeout: True,
        recv=lambda: next(messages),
    )
    caplog.set_level(logging.INFO, logger=BACKEND_LOGGER_NAME)
    with worker.request("2", "complete-review-cycle", 30):
        worker._receive_worker_message(request_id=1)

    assert caplog.messages == ([] if level == logging.DEBUG else [message_text])
    if level != logging.DEBUG:
        assert caplog.records[0].levelno == level
        assert caplog.records[0].machine_id == "2"
        assert caplog.records[0].cycle_id == "complete-review-cycle"


def test_forwarding_rejects_logs_from_another_request(caplog):
    # 保留原有请求校验，禁止迟到日志关联到新周期。
    worker = OcrProcess(Path("test-ocr.yaml"))
    message = ("log", 1, BACKEND_LOGGER_NAME, logging.DEBUG, "迟到的方向判断")
    worker._connection = SimpleNamespace(
        poll=lambda timeout: True,
        recv=lambda: message,
    )
    with worker.request("1", "new-complete-cycle", 30):
        with pytest.raises(OcrProcessError, match="OCR 日志请求身份不匹配"):
            worker._receive_worker_message(request_id=2)
    assert caplog.records == []
