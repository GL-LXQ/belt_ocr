"""验证 OCR 初始化日志、进程顺序和故障回传。"""

import asyncio
from collections import deque
import logging
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from src.exceptions import OcrProcessError
import src.ocr_pipeline.ocr_subprocess as subprocess_module
import src.ocr_pipeline.ocr_worker_pool as pool_module


class SimulatedConnection:
    """提供初始化消息和可追踪的通信操作。"""

    def __init__(self, messages, operations):
        self.messages = deque(messages)
        self.operations = operations

    def poll(self, timeout):
        if not self.messages:
            threading.Event().wait(timeout)
        return bool(self.messages)

    def recv(self):
        message = self.messages.popleft()
        self.operations.append(("receive", message))
        return message

    def send(self, message):
        self.operations.append(("send", message))

    def close(self):
        self.operations.append("close_connection")


class SimulatedProcess:
    """记录进程管理操作，支持模拟异常退出。"""

    def __init__(self, operations, exit_code):
        self.operations = operations
        self.exitcode = exit_code
        self.pid = None
        self.sentinel = 4321
        self.alive = False

    def start(self):
        self.pid = 15320
        self.alive = self.exitcode is None
        self.operations.append("start_process")

    def is_alive(self):
        return self.alive

    def terminate(self):
        self.alive = False
        self.operations.append("terminate_process")

    def join(self, timeout):
        self.operations.append("join_process")

    def close(self):
        self.operations.append("close_process")


@pytest.fixture
def create_simulated_worker(monkeypatch):
    """创建使用受控通信和进程对象的真实 OCR 管理器。"""

    def create_worker(messages, *, exit_code=None):
        # 记录子进程启动、通信和清理操作。
        operations = []
        failures = []
        connection = SimulatedConnection(messages, operations)
        child_connection = SimulatedConnection([], operations)
        process = SimulatedProcess(operations, exit_code)

        # 替换外部进程和 Windows Job，保留管理器的真实线程流程。
        context = SimpleNamespace(
            Pipe=lambda: (connection, child_connection),
            Process=lambda **arguments: process,
        )
        monkeypatch.setattr(
            subprocess_module.multiprocessing, "get_context", lambda method: context
        )
        monkeypatch.setattr(
            subprocess_module, "create_windows_job", lambda handle: None
        )

        # 保存真实故障回调，供测试检查原始异常内容。
        worker = subprocess_module.OcrProcess(Path("test-ocr.yaml"))
        worker.on_failure = failures.append
        return worker, operations, failures

    return create_worker


def test_worker_logs_actual_process_and_initialization_stages(
    create_simulated_worker, caplog
):
    # 按真实 Worker 协议提供两个初始化阶段和就绪通知。
    messages = [
        ("initializing", "导入推理依赖"),
        ("initializing", "初始化推理模型"),
        ("ready",),
    ]
    worker, operations, failures = create_simulated_worker(messages)
    caplog.set_level(logging.DEBUG, logger=subprocess_module.__name__)

    # 重复初始化复用已就绪进程，关闭后核对日志与操作顺序。
    try:
        worker.initialize()
        worker.initialize()
    finally:
        worker.close()

    assert caplog.messages == [
        "Worker已启动，PID=15320",
        "Worker 15320：导入推理依赖",
        "Worker 15320：初始化推理模型",
    ]
    assert failures == []
    assert operations == [
        "start_process",
        "close_connection",
        ("send", ("start",)),
        *[("receive", message) for message in messages],
        "terminate_process",
        "join_process",
        "close_connection",
        "close_process",
    ]


@pytest.mark.parametrize("failure_kind", ["model", "timeout", "exit"])
def test_worker_initialization_preserves_failure_details(
    create_simulated_worker, monkeypatch, failure_kind
):
    # 分别模拟模型异常、初始化超时和子进程异常退出。
    traceback_text = "Traceback (most recent call last):\nValueError: 模拟模型失败\n"
    messages = [("error", None, traceback_text)] if failure_kind == "model" else []
    exit_code = 17 if failure_kind == "exit" else None
    worker, operations, failures = create_simulated_worker(
        messages, exit_code=exit_code
    )
    if failure_kind == "timeout":
        monkeypatch.setattr(subprocess_module, "INITIALIZATION_TIMEOUT_SECONDS", 0.01)

    # 通过真实初始化入口接收故障并等待原有资源回收。
    try:
        with pytest.raises(OcrProcessError) as error_information:
            worker.initialize()
    finally:
        worker.close()

    assert failures == [error_information.value]
    assert failures[0].phase == "initialization"
    assert str(failures[0]).startswith("OCR 初始化故障：")
    assert "close_process" in operations
    if failure_kind == "model":
        assert failures[0].traceback_text == traceback_text
        assert "ValueError: 模拟模型失败" in str(failures[0])
    elif failure_kind == "timeout":
        assert failures[0].timed_out is True
        assert "OCR 超过硬执行期限" in str(failures[0])
    else:
        assert "OCR 子进程异常退出，exitcode=17" in str(failures[0])


def test_idle_worker_exit_reports_once_and_reclaims_process(create_simulated_worker):
    """空闲子进程退出时保留系统级身份，并回收监督线程。"""
    worker, operations, failures = create_simulated_worker([("ready",)])
    failure_received = threading.Event()

    # 保留原有通知内容，并等待监督线程发现空闲进程退出。
    def receive_failure(error):
        failures.append(error)
        failure_received.set()

    worker.on_failure = receive_failure
    try:
        worker.initialize()
        worker._process.exitcode = 17
        worker._process.alive = False
        worker._wake.set()
        assert failure_received.wait(2)
    finally:
        worker.close()

    # 同一次故障只回调一次，不继承机器或周期身份。
    assert len(failures) == 1
    assert failures[0].phase == "idle"
    assert str(failures[0]) == "OCR 空闲故障：OCR 子进程异常退出，exitcode=17"
    assert failures[0].machine_id is None and failures[0].cycle_id is None
    assert "exitcode=17" in str(failures[0])
    assert "_supervise" in failures[0].traceback_text
    assert not worker._supervisor.is_alive()
    assert "close_process" in operations


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("worker_count", [2, 3])
def test_pool_logs_ready_count_without_repeating_processes(
    monkeypatch, caplog, asynchronous, worker_count
):
    operations = []

    class SimulatedWorker:
        """记录同步和异步入口中的实际初始化顺序。"""

        def __init__(self, config_path):
            self.process_id = 15320 + len(workers)
            workers.append(self)

        def initialize(self):
            operations.append(self.process_id)

        async def run_operation(self, operation):
            operation()

    # 替换各 Worker，使用真实进程池组织初始化和输出汇总。
    workers = []
    monkeypatch.setattr(pool_module, "OcrProcess", SimulatedWorker)
    pool = pool_module.OcrWorkerPool(Path("test-ocr.yaml"), worker_count)
    caplog.set_level(logging.DEBUG, logger=pool_module.__name__)
    if asynchronous:
        asyncio.run(pool.initialize_async())
    else:
        pool.initialize()

    assert operations == [worker.process_id for worker in workers]
    assert caplog.messages == [f"模型已就绪，Worker数量{worker_count}"]
    assert caplog.records[0].levelno == logging.INFO
