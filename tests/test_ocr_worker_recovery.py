"""验证 OCR 故障隔离、单次重建、状态同步和停止期间的资源回收。"""

import asyncio
import logging
import os
from contextlib import AsyncExitStack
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
        if behavior == "initialization_wait":
            connection.recv()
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


@pytest.mark.asyncio
async def test_stop_closes_real_process_during_replacement_initialization(monkeypatch):
    """真实替代进程初始化期间停止，子进程和专属线程全部退出。"""
    workers = []

    def create_worker(config_path, **arguments):
        behavior = "initialization_wait" if workers else "healthy"
        worker = OcrProcess(
            config_path,
            worker=partial(serve_test_worker, behavior=behavior),
            **arguments,
        )
        workers.append(worker)
        return worker

    monkeypatch.setattr(pool_module, "OcrProcess", create_worker)
    worker_pool = pool_module.OcrWorkerPool(Path("unused.yaml"), 1)
    await worker_pool.initialize_async()
    try:
        workers[0]._process.terminate()
        await wait_until(lambda: len(workers) == 2 and workers[1]._process is not None)
        await asyncio.wait_for(worker_pool.close_async(), 10)
        assert len(workers) == 2
        assert not worker_pool._recovery_tasks
        assert all(worker._process is None for worker in workers)
        assert all(not worker._supervisor.is_alive() for worker in workers)
        assert all(worker.operation.finished.is_set() for worker in workers)
    finally:
        await worker_pool.close_async()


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
async def test_failed_status_notification_still_starts_worker_recovery(monkeypatch):
    """首次状态通知抛异常时，源周期仍收到故障且重建正常启动。"""
    assert pool_module.AVAILABILITY_RETRY_SECONDS == (1, 5, 15, 30)
    workers = []
    allow_initialization = asyncio.Event()

    def create_worker(config_path, **arguments):
        worker = ControlledWorker(config_path, **arguments)
        if workers:
            worker.allow_initialization = allow_initialization
        workers.append(worker)
        return worker

    monkeypatch.setattr(pool_module, "OcrProcess", create_worker)
    monkeypatch.setattr(pool_module, "AVAILABILITY_RETRY_SECONDS", (0.001,))
    worker_pool = pool_module.OcrWorkerPool(Path("unused.yaml"), 1)
    failure_callback = Mock()
    availability = Mock(side_effect=[RuntimeError("状态通知失败"), None, None])
    alert = AsyncMock()
    worker_pool.set_failure_handler(failure_callback)
    worker_pool.set_recovery_handlers(availability, alert)
    await worker_pool.initialize_async()
    try:
        # 通知失败不能阻止源周期收尾，也不能阻止创建恢复任务。
        workers[0].fail()
        await asyncio.sleep(0)
        failure_callback.assert_called_once_with(workers[0].failure)
        assert len(worker_pool._recovery_tasks) == 1
        await wait_until(lambda: availability.call_count == 2)
        assert not worker_pool._healthy_workers
        assert not worker_pool._available

        # 重试同步当前的零容量，随后正常发布恢复状态。
        allow_initialization.set()
        await wait_until(lambda: not worker_pool._recovery_tasks)
        assert [call.args[0] for call in availability.call_args_list] == [0, 0, 1]
        assert worker_pool._healthy_workers == {workers[1]}
        assert list(worker_pool._available) == [workers[1]]
        alert.assert_not_awaited()
    finally:
        await worker_pool.close_async()


@pytest.mark.asyncio
async def test_recovered_worker_survives_repeated_status_failures(monkeypatch, caplog):
    """恢复后的状态通知连续失败，不关闭已分配进程或重复增加健康数量。"""
    workers = []
    notification_failures = 0
    synchronized = asyncio.Event()

    def create_worker(config_path, **arguments):
        worker = ControlledWorker(config_path, **arguments)
        workers.append(worker)
        return worker

    def notify_availability(healthy_worker_count):
        nonlocal notification_failures
        if healthy_worker_count == 0:
            return
        if notification_failures < 6:
            notification_failures += 1
            raise RuntimeError("恢复状态通知失败")
        synchronized.set()

    monkeypatch.setattr(pool_module, "OcrProcess", create_worker)
    monkeypatch.setattr(pool_module, "AVAILABILITY_RETRY_SECONDS", (0.01,))
    worker_pool = pool_module.OcrWorkerPool(Path("unused.yaml"), 1)
    alert = AsyncMock()
    worker_pool.set_recovery_handlers(notify_availability, alert)
    await worker_pool.initialize_async()
    try:
        workers[0].fail()
        await wait_until(lambda: notification_failures >= 1)

        # 在状态重试期间占用新 Worker，等待六次通知失败后恢复同步。
        async with worker_pool.acquire() as assigned_worker:
            await asyncio.wait_for(synchronized.wait(), 1)
            assert assigned_worker is workers[1]
            assert not assigned_worker.aborted
            assert len(workers) == 2
            assert worker_pool._healthy_workers == {assigned_worker}
            assert not worker_pool._available
            assert not worker_pool._recovery_tasks

        # 归还后仅保留一个可用进程，通知错误不计入进程恢复告警。
        assert list(worker_pool._available) == [workers[1]]
        alert.assert_not_awaited()
        assert "状态通知失败" in caplog.text
        assert "OCR Worker 1 恢复失败" not in caplog.text
    finally:
        await worker_pool.close_async()


@pytest.mark.asyncio
async def test_status_retry_uses_latest_health_after_another_worker_fails(monkeypatch):
    """恢复通知失败后又有进程故障，重试同步最新数量而不是旧数量。"""
    workers = []
    allow_second_recovery = asyncio.Event()
    notifications = []
    fail_notifications = False

    def create_worker(config_path, **arguments):
        worker = ControlledWorker(config_path, **arguments)
        if len(workers) >= 3:
            worker.allow_initialization = allow_second_recovery
        workers.append(worker)
        return worker

    def notify_availability(healthy_worker_count):
        notifications.append(healthy_worker_count)
        if fail_notifications:
            raise RuntimeError("状态通知暂时不可用")

    monkeypatch.setattr(pool_module, "OcrProcess", create_worker)
    monkeypatch.setattr(pool_module, "AVAILABILITY_RETRY_SECONDS", (0.01,))
    worker_pool = pool_module.OcrWorkerPool(Path("unused.yaml"), 2)
    worker_pool.set_recovery_handlers(notify_availability, AsyncMock())
    await worker_pool.initialize_async()
    try:
        fail_notifications = True
        workers[0].fail()
        await wait_until(lambda: len(workers) == 3 and not worker_pool._recovery_tasks)

        # 新故障将健康数量从二降到一，旧通知重试不能重新报告二。
        workers[1].fail()
        await wait_until(lambda: len(workers) == 4)
        fail_notifications = False
        notification_count = len(notifications)
        await wait_until(lambda: len(notifications) > notification_count)
        assert notifications[notification_count:] == [1]
        assert worker_pool._healthy_workers == {workers[2]}
        assert list(worker_pool._available) == [workers[2]]

        # 第二个进程恢复后同步二，健康集合与实际进程保持一致。
        allow_second_recovery.set()
        await wait_until(lambda: not worker_pool._recovery_tasks)
        assert notifications[-1] == 2
        assert worker_pool._healthy_workers == set(worker_pool.workers)
        assert set(worker_pool._available) == set(worker_pool.workers)
        assert len(worker_pool._available) == 2
    finally:
        await worker_pool.close_async()


@pytest.mark.asyncio
async def test_stop_wakes_status_retry_without_aborting_healthy_worker(monkeypatch):
    """停止监测立即结束状态重试，健康进程仍能完成当前工作。"""
    monkeypatch.setattr(pool_module, "OcrProcess", ControlledWorker)
    monkeypatch.setattr(pool_module, "AVAILABILITY_RETRY_SECONDS", (30,))
    worker_pool = pool_module.OcrWorkerPool(Path("unused.yaml"), 1)
    availability = Mock(side_effect=RuntimeError("状态通知持续失败"))
    worker_pool.set_recovery_handlers(availability, AsyncMock())
    await worker_pool.initialize_async()
    try:
        original_worker = worker_pool.workers[0]
        original_worker.fail()
        await wait_until(lambda: worker_pool.workers[0] is not original_worker)
        await wait_until(lambda: not worker_pool._recovery_tasks)
        retry_task = worker_pool._availability_retry_task
        assert retry_task is not None
        notification_count = availability.call_count

        # 从其他线程请求停止，重试无需等满三十秒。
        async with worker_pool.acquire() as worker:
            await asyncio.to_thread(worker_pool.stop_recovery)
            await asyncio.wait_for(asyncio.shield(retry_task), 1)
            assert not worker.aborted
            assert availability.call_count == notification_count
        assert worker_pool._availability_retry_task is None
    finally:
        await worker_pool.close_async()


@pytest.mark.asyncio
async def test_rebuild_failure_attempts_once_and_preserves_healthy_peer(monkeypatch):
    """重建失败只告警一次，健康进程继续处理，重复旧故障不再重建。"""
    workers = []
    initialization_error = RuntimeError("模型初始化失败")

    def create_worker(config_path, **arguments):
        worker = ControlledWorker(config_path, **arguments)
        if len(workers) >= 2:
            worker.initialize_error = initialization_error
        workers.append(worker)
        return worker

    monkeypatch.setattr(pool_module, "OcrProcess", create_worker)
    worker_pool = pool_module.OcrWorkerPool(Path("unused.yaml"), 2)
    alert = AsyncMock()
    failure_callback = Mock()
    worker_pool.set_failure_handler(failure_callback)
    worker_pool.set_recovery_handlers(Mock(), alert)
    await worker_pool.initialize_async()
    try:
        workers[0].fail()
        await wait_until(lambda: not worker_pool._recovery_tasks)
        assert len(workers) == 3
        assert workers[2].aborted
        alert.assert_awaited_once_with(0, "重建失败", initialization_error)
        failure_callback.assert_called_once_with(workers[0].failure)

        # 重复旧故障不会创建新任务，健康进程仍可分配。
        workers[0].on_failure(workers[0].failure)
        await asyncio.sleep(0)
        assert not worker_pool._recovery_tasks
        assert len(workers) == 3
        async with worker_pool.acquire() as worker:
            assert worker is workers[1]
        assert worker_pool._healthy_workers == {workers[1]}
    finally:
        await worker_pool.close_async()


@pytest.mark.asyncio
@pytest.mark.parametrize("during_initialization", [False, True])
async def test_stop_prevents_recovery_and_closes_replacement(
    monkeypatch, during_initialization
):
    """调度前或模型初始化期间停止，不继续创建进程，已创建进程全部回收。"""
    workers = []

    def create_worker(config_path, **arguments):
        worker = ControlledWorker(config_path, **arguments)
        if workers:
            worker.allow_initialization.clear()
        workers.append(worker)
        return worker

    monkeypatch.setattr(pool_module, "OcrProcess", create_worker)
    worker_pool = pool_module.OcrWorkerPool(Path("unused.yaml"), 1)
    await worker_pool.initialize_async()
    workers[0].fail()
    if during_initialization:
        await wait_until(lambda: len(workers) == 2)
    else:
        worker_pool.stop_recovery()
    await asyncio.wait_for(worker_pool.close_async(), 1)
    assert len(workers) == (2 if during_initialization else 1)
    assert all(worker.aborted for worker in workers)
    assert not worker_pool._recovery_tasks


@pytest.mark.asyncio
async def test_cleanup_failure_prevents_rebuild_and_fails_waiters(monkeypatch):
    """旧资源无法确认退出时只告警，不创建替代进程或继续等待。"""
    monkeypatch.setattr(pool_module, "OcrProcess", ControlledWorker)
    worker_pool = pool_module.OcrWorkerPool(Path("unused.yaml"), 1)
    alert = AsyncMock()
    worker_pool.set_recovery_handlers(Mock(), alert)
    await worker_pool.initialize_async()
    original_worker = worker_pool.workers[0]
    original_worker.cleanup_blocked = True
    try:
        original_worker.fail()
        await wait_until(lambda: not worker_pool._recovery_tasks)
        assert worker_pool.workers == [original_worker]
        assert alert.await_count == 1
        assert alert.await_args.args[:2] == (0, "重建失败")
        assert "旧进程尚未回收" in str(alert.await_args.args[2])
        with pytest.raises(OCRProcessingError, match="全部 OCR Worker 不可用"):
            async with worker_pool.acquire():
                pytest.fail("不可用进程不能参与分配")
    finally:
        original_worker.cleanup_blocked = False
        await worker_pool.close_async()


@pytest.mark.asyncio
@pytest.mark.parametrize("rebuild_succeeds", [False, True])
async def test_waiter_ends_after_last_rebuild_finishes(monkeypatch, rebuild_succeeds):
    """已排队和故障后到达的周期都等待本次重建，成功后执行或失败后结束。"""
    workers = []
    allow_initialization = asyncio.Event()

    def create_worker(config_path, **arguments):
        worker = ControlledWorker(config_path, **arguments)
        if workers:
            worker.allow_initialization = allow_initialization
            if not rebuild_succeeds:
                worker.initialize_error = RuntimeError("模型加载失败")
        workers.append(worker)
        return worker

    async def acquire_waiting_worker():
        async with worker_pool.acquire() as worker:
            return worker

    monkeypatch.setattr(pool_module, "OcrProcess", create_worker)
    worker_pool = pool_module.OcrWorkerPool(Path("unused.yaml"), 1)
    await worker_pool.initialize_async()
    try:
        async with worker_pool.acquire() as original_worker:
            waiting_task = asyncio.create_task(acquire_waiting_worker())
            await asyncio.sleep(0)

            # 在故障已登记、重建尚未调度时开始等待，不应提前失败。
            async def fail_then_wait():
                original_worker.fail()
                return await acquire_waiting_worker()

            late_waiter = asyncio.create_task(fail_then_wait())
            await wait_until(lambda: len(workers) == 2)
            assert not waiting_task.done()
            assert not late_waiter.done()
            allow_initialization.set()
            results = await asyncio.wait_for(
                asyncio.gather(waiting_task, late_waiter, return_exceptions=True), 1
            )

        # 最后一次重建结束后唤醒所有排队周期。
        if rebuild_succeeds:
            assert results == [workers[1], workers[1]]
        else:
            assert all(isinstance(error, OCRProcessingError) for error in results)
            assert all("全部 OCR Worker 不可用" in str(error) for error in results)
        assert len(workers) == 2
        assert not worker_pool._recovery_tasks
    finally:
        await worker_pool.close_async()


@pytest.mark.asyncio
async def test_recovered_worker_new_failure_gets_one_new_attempt(monkeypatch):
    """恢复后的进程发生独立故障时，允许为新故障再重建一次。"""
    monkeypatch.setattr(pool_module, "OcrProcess", ControlledWorker)
    worker_pool = pool_module.OcrWorkerPool(Path("unused.yaml"), 1)
    await worker_pool.initialize_async()
    try:
        for failure_number in range(2):
            previous_worker = worker_pool.workers[0]
            previous_worker.fail()
            await wait_until(lambda: not worker_pool._recovery_tasks)
            assert worker_pool.workers[0] is not previous_worker
            assert previous_worker.aborted
            assert worker_pool._healthy_workers == {worker_pool.workers[0]}
            assert list(worker_pool._available) == worker_pool.workers
    finally:
        await worker_pool.close_async()


@pytest.mark.asyncio
async def test_new_fault_during_recovery_finish_keeps_waiting_cycle(monkeypatch):
    """新进程刚恢复又故障时，排队周期继续等待新故障的单次重建。"""
    monkeypatch.setattr(pool_module, "OcrProcess", ControlledWorker)
    worker_pool = pool_module.OcrWorkerPool(Path("unused.yaml"), 1)
    await worker_pool.initialize_async()
    waiting_task = None

    async def acquire_waiting_worker():
        async with worker_pool.acquire() as worker:
            return worker

    def fail_first_replacement(*arguments):
        nonlocal waiting_task
        if waiting_task is None:
            # 在首次重建收尾前登记排队周期，并让新进程立即故障。
            waiting_task = asyncio.create_task(acquire_waiting_worker())
            worker_pool.workers[0].fail()

    monkeypatch.setattr(pool_module.logger, "info", fail_first_replacement)
    try:
        worker_pool.workers[0].fail()
        await wait_until(lambda: waiting_task is not None and waiting_task.done())

        # 排队周期取得第二次重建的进程，不被上一轮收尾提前判为失败。
        assert await waiting_task is worker_pool.workers[0]
        assert worker_pool._healthy_workers == {worker_pool.workers[0]}
        assert not worker_pool._recovery_tasks
    finally:
        await worker_pool.close_async()


@pytest.mark.asyncio
async def test_all_workers_busy_keeps_pool_available_and_waiter_resumes(monkeypatch):
    """四个 Worker 都忙时不发布暂停，归还任意一个后继续排队任务。"""
    monkeypatch.setattr(pool_module, "OcrProcess", ControlledWorker)
    worker_pool = pool_module.OcrWorkerPool(Path("unused.yaml"), 4)
    availability = Mock()
    alert = AsyncMock()
    worker_pool.set_recovery_handlers(availability, alert)
    await worker_pool.initialize_async()

    async def acquire_waiting_worker():
        async with worker_pool.acquire() as worker:
            return worker

    # 占满全部 Worker 后提交下一轮，确认仅等待空位。
    try:
        async with AsyncExitStack() as acquired_workers:
            for worker_index in range(4):
                await acquired_workers.enter_async_context(worker_pool.acquire())
            waiting_task = asyncio.create_task(acquire_waiting_worker())
            await asyncio.sleep(0)
            assert not waiting_task.done()
            assert len(worker_pool._healthy_workers) == 4
            availability.assert_not_called()
            alert.assert_not_awaited()

        # Worker 归还后，原等待任务正常取得进程。
        worker = await asyncio.wait_for(waiting_task, 1)
        assert worker in worker_pool.workers
        assert worker_pool.failure is None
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
        alert.assert_awaited_once_with(0, "进程故障", original_worker.failure)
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
