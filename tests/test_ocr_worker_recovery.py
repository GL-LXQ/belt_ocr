"""验证 OCR 进程故障隔离、恢复重试和停止期间的资源回收。"""

import asyncio
import logging
import os
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from src.exceptions import OcrAbortedError, OcrProcessError, OCRProcessingError
from src.ocr_pipeline import ocr_worker_pool as pool_module
from src.ocr_pipeline.ocr_subprocess import OcrProcess


def serve_test_worker(connection, config_path, *, behavior):
    """运行可启动真实子进程的受控协议对端。"""
    try:
        # 完成启动握手并等待一轮图片。
        assert connection.recv() == ("start",)
        connection.send(("ready",))
        while True:
            kind, request_id, cycle_id, image_count = connection.recv()
            assert kind == "recognize"
            frames = []
            for frame_number in range(image_count):
                header = connection.recv()
                connection.recv_bytes()
                frames.append(header[1])
            connection.send(("received", request_id, image_count))

            # 按测试参数制造超时、模型异常或进程意外退出。
            if behavior == "timeout":
                connection.recv()
            elif behavior == "exception":
                connection.send(("error", request_id, "RuntimeError: 模型推理失败\n"))
                connection.recv()
            elif behavior == "exit":
                os._exit(3)
            else:
                for frame_id in frames:
                    connection.send(("image", request_id, frame_id, {"blocks": []}))
                connection.send(("complete", request_id, image_count))
    except (EOFError, BrokenPipeError):
        pass
    finally:
        connection.close()


async def wait_until(predicate):
    """在有限时间内等待后台恢复达到测试要求的状态。"""
    async with asyncio.timeout(10):
        while not predicate():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("behavior", ["timeout", "exception", "exit"])
async def test_real_process_failure_preserves_peers_and_replaces_worker(
    monkeypatch, behavior, caplog
):
    """一个真实进程故障后，另两个正常完成，替代进程能处理下一轮。"""
    created_workers = []

    # 仅首个进程模拟故障，其余进程和替代进程正常响应。
    def create_worker(config_path, **arguments):
        worker_behavior = behavior if not created_workers else "healthy"
        worker = OcrProcess(
            config_path,
            worker=partial(serve_test_worker, behavior=worker_behavior),
            **arguments,
        )
        created_workers.append(worker)
        return worker

    monkeypatch.setattr(pool_module, "OcrProcess", create_worker)
    worker_pool = pool_module.OcrWorkerPool(Path("unused.yaml"), 3)
    failures = []
    availability = []
    recovery_alert = AsyncMock()
    worker_pool.set_failure_handler(failures.append)
    worker_pool.set_recovery_handlers(availability.append, recovery_alert)
    caplog.set_level(logging.INFO, logger=pool_module.__name__)

    async def recognize_cycle(machine_id):
        async with worker_pool.acquire() as worker:
            with worker.request(machine_id, f"cycle-{machine_id}", 0.3):
                return await worker.run_operation(
                    worker.recognize_prepared_images,
                    [("frame-1", 1, 1, 1, b"\x00", {})],
                )

    try:
        await worker_pool.initialize_async()
        failed_process_id = created_workers[0].process_id
        results = await asyncio.gather(
            recognize_cycle("1"), recognize_cycle("2"), recognize_cycle("3"),
            return_exceptions=True,
        )

        # 故障只属于第一轮，健康进程完成后仍可参与分配。
        assert isinstance(results[0], OcrProcessError)
        assert results[0].timed_out is (behavior == "timeout")
        assert results[1:] == [[{"blocks": []}], [{"blocks": []}]]
        await wait_until(lambda: len(worker_pool._healthy_workers) == 3)
        assert len(failures) == 1
        assert failures[0].machine_id == "1"
        assert failures[0].cycle_id == "cycle-1"
        assert not worker_pool._stopping
        assert availability == [2, 3]
        recovery_alert.assert_not_awaited()

        # 下一轮实际交给替代进程，确认新进程已能执行完整协议。
        replacement = worker_pool.workers[0]
        assert replacement.process_id != failed_process_id
        assert created_workers[0]._process is None
        with replacement.request("1", "next-cycle", 2):
            result = await replacement.run_operation(
                replacement.recognize_prepared_images,
                [("next-frame", 1, 1, 1, b"\x00", {})],
            )
        assert result == [{"blocks": []}]
        assert "已恢复" in caplog.text
    finally:
        await worker_pool.close_async()
    assert all(worker._process is None for worker in created_workers)


class ControlledWorker:
    """提供可控制初始化和回收结果的进程管理器替身。"""

    def __init__(self, config_path, image_batch_size=8):
        self.config_path = str(config_path)
        self.image_batch_size = image_batch_size
        self.failure = None
        self.on_failure = None
        self.process_id = 100
        self.aborted = False
        self.initialize_error = None
        self.cleanup_blocked = False
        self.initialize_entered = asyncio.Event()
        self.allow_initialization = asyncio.Event()
        self.allow_initialization.set()

    def initialize(self):
        if self.initialize_error is not None:
            raise self.initialize_error

    async def run_operation(self, operation):
        self.initialize_entered.set()
        await self.allow_initialization.wait()
        if self.aborted:
            raise OcrAbortedError("已停止")
        operation()

    def request_abort(self):
        self.aborted = True
        self.allow_initialization.set()

    async def close_async(self):
        self.request_abort()
        if self.cleanup_blocked:
            raise RuntimeError("旧进程尚未回收")

    def is_ready_for_next_operation(self):
        return not self.aborted and self.failure is None

    def has_pending_operation(self, machine_id, cycle_id):
        return False

    def fail(self):
        self.failure = OcrProcessError(
            "模拟进程故障", machine_id="1", cycle_id="cycle-1"
        )
        self.on_failure(self.failure)


@pytest.mark.asyncio
async def test_five_recovery_failures_merge_alert_and_success_only_logs(monkeypatch):
    """第五次失败开始合并告警，恢复成功不再写入异常。"""
    workers = []
    allow_success = asyncio.Event()

    def create_worker(config_path, **arguments):
        worker = ControlledWorker(config_path, **arguments)
        if 1 <= len(workers) <= 6:
            worker.initialize_error = RuntimeError("模型初始化失败")
        if len(workers) == 7:
            worker.allow_initialization = allow_success
        workers.append(worker)
        return worker

    # 缩短测试中的重试间隔，保留生产间隔和告警阈值断言。
    assert pool_module.RECOVERY_RETRY_SECONDS == (1, 5, 15, 30)
    assert pool_module.RECOVERY_ALERT_FAILURE_COUNT == 5
    monkeypatch.setattr(pool_module, "RECOVERY_RETRY_SECONDS", (0.001,))
    monkeypatch.setattr(pool_module, "OcrProcess", create_worker)
    worker_pool = pool_module.OcrWorkerPool(Path("unused.yaml"), 1)
    alert = AsyncMock(return_value=72)
    availability = []
    failure_callback = Mock()
    worker_pool.set_failure_handler(failure_callback)
    worker_pool.set_recovery_handlers(availability.append, alert)
    await worker_pool.initialize_async()
    try:
        workers[0].fail()
        workers[0].on_failure(workers[0].failure)
        await wait_until(lambda: len(workers) == 8)
        assert failure_callback.call_count == 1
        assert availability == [0]
        assert [call.args[1] for call in alert.await_args_list] == [5, 6]
        assert [call.args[3] for call in alert.await_args_list] == [None, 72]

        # 恢复后重新参与调度，告警仍保持原来的记录数量。
        allow_success.set()
        await wait_until(lambda: len(worker_pool._healthy_workers) == 1)
        assert availability == [0, 1]
        assert alert.await_count == 2
        async with worker_pool.acquire() as worker:
            assert worker is workers[-1]
    finally:
        await worker_pool.close_async()


@pytest.mark.asyncio
@pytest.mark.parametrize("during_initialization", [False, True])
async def test_stop_prevents_recovery_and_closes_replacement(
    monkeypatch, during_initialization
):
    """重试等待或初始化期间停止后，不再创建新的进程。"""
    workers = []

    def create_worker(config_path, **arguments):
        worker = ControlledWorker(config_path, **arguments)
        if workers:
            if during_initialization:
                worker.allow_initialization.clear()
            else:
                worker.initialize_error = RuntimeError("初始化失败")
        workers.append(worker)
        return worker

    monkeypatch.setattr(pool_module, "OcrProcess", create_worker)
    worker_pool = pool_module.OcrWorkerPool(Path("unused.yaml"), 1)
    await worker_pool.initialize_async()
    workers[0].fail()
    await wait_until(lambda: len(workers) == 2)
    await asyncio.wait_for(worker_pool.close_async(), 1)
    assert len(workers) == 2
    assert all(worker.aborted for worker in workers)
    assert worker_pool._recovery_tasks == {}


@pytest.mark.asyncio
async def test_cleanup_failure_quarantines_worker_until_release(monkeypatch):
    """旧资源未回收时不创建替代进程，回收确认后再恢复。"""
    monkeypatch.setattr(pool_module, "OcrProcess", ControlledWorker)
    monkeypatch.setattr(pool_module, "RECOVERY_RETRY_SECONDS", (0.01,))
    worker_pool = pool_module.OcrWorkerPool(Path("unused.yaml"), 1)
    alert = AsyncMock(return_value=8)
    worker_pool.set_recovery_handlers(Mock(), alert)
    await worker_pool.initialize_async()
    original_worker = worker_pool.workers[0]
    original_worker.cleanup_blocked = True
    try:
        original_worker.fail()
        await wait_until(lambda: alert.await_count >= 2)
        assert worker_pool.workers == [original_worker]
        assert alert.await_args_list[1].args[3] == 8
        original_worker.cleanup_blocked = False
        await wait_until(lambda: len(worker_pool._healthy_workers) == 1)
        assert worker_pool.workers[0] is not original_worker
    finally:
        await worker_pool.close_async()


@pytest.mark.asyncio
async def test_waiting_cycle_timeout_does_not_stop_pool(monkeypatch):
    """等待空闲进程到期只结束排队周期，池仍可继续使用。"""
    monkeypatch.setattr(pool_module, "OcrProcess", ControlledWorker)
    monkeypatch.setattr(pool_module, "WORKER_WAIT_TIMEOUT_SECONDS", 0.01)
    worker_pool = pool_module.OcrWorkerPool(Path("unused.yaml"), 1)
    await worker_pool.initialize_async()
    try:
        async with worker_pool.acquire():
            with pytest.raises(OCRProcessingError, match="等待 OCR Worker"):
                async with worker_pool.acquire():
                    pytest.fail("不应分配正在使用的进程")
        assert worker_pool.failure is None
        async with worker_pool.acquire() as worker:
            assert worker is worker_pool.workers[0]
    finally:
        await worker_pool.close_async()


@pytest.mark.asyncio
async def test_startup_failure_still_aborts_all_workers(monkeypatch):
    """首次初始化失败时不启动监测，也不安排运行期重建。"""
    monkeypatch.setattr(pool_module, "OcrProcess", ControlledWorker)
    worker_pool = pool_module.OcrWorkerPool(Path("unused.yaml"), 3)
    worker_pool.workers[1].initialize_error = RuntimeError("首次模型加载失败")
    with pytest.raises(RuntimeError, match="首次模型加载失败"):
        await worker_pool.initialize_async()
    assert worker_pool._stopping
    assert all(worker.aborted for worker in worker_pool.workers)
    assert not worker_pool._recovery_tasks
    await worker_pool.close_async()


@pytest.mark.asyncio
async def test_idle_failure_records_one_alert_and_recovers(monkeypatch):
    """空闲进程退出只记录一条独立异常，成功恢复不再追加。"""
    monkeypatch.setattr(pool_module, "OcrProcess", ControlledWorker)
    worker_pool = pool_module.OcrWorkerPool(Path("unused.yaml"), 1)
    alert = AsyncMock(return_value=19)
    worker_pool.set_recovery_handlers(Mock(), alert)
    await worker_pool.initialize_async()
    original_worker = worker_pool.workers[0]
    original_worker.failure = OcrProcessError("空闲进程退出", phase="idle")
    try:
        original_worker.on_failure(original_worker.failure)
        await wait_until(lambda: worker_pool.workers[0] is not original_worker)
        await wait_until(lambda: len(worker_pool._healthy_workers) == 1)
        alert.assert_awaited_once_with(0, 0, original_worker.failure, None)
    finally:
        await worker_pool.close_async()


@pytest.mark.asyncio
async def test_stopping_recovery_keeps_healthy_work_in_progress(monkeypatch):
    """正常停止重建时，健康 Worker 仍能排空已经接收的周期。"""
    monkeypatch.setattr(pool_module, "OcrProcess", ControlledWorker)
    worker_pool = pool_module.OcrWorkerPool(Path("unused.yaml"), 2)
    await worker_pool.initialize_async()
    try:
        async with worker_pool.acquire() as active_worker:
            worker_pool.stop_recovery()
            assert not active_worker.aborted
        async with worker_pool.acquire() as remaining_worker:
            assert not remaining_worker.aborted
    finally:
        await worker_pool.close_async()
