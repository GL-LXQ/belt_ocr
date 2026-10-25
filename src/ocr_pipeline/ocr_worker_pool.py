"""分配独立 OCR 进程并统一处理初始化、故障和资源回收。"""

import asyncio
import logging
import threading
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from functools import partial

from .ocr_subprocess import OcrAbortedError, OcrProcess
from src.exceptions import OCRProcessingError


logger = logging.getLogger(__name__)
AVAILABILITY_RETRY_SECONDS = (1.0, 5.0, 15.0, 30.0)


class OcrWorkerPool:
    """让每个周期独占一个 OCR 进程，空闲不足时异步等待。"""

    def __init__(self, config_path: Path, worker_count: int, image_batch_size: int = 8):
        """创建指定数量的 OCR 管理器，暂不启动子进程。

        Args:
            config_path: 所有 Worker 共用的模型配置路径。
            worker_count: 已通过配置校验的 Worker 数量。
            image_batch_size: 每次发送给 OCR 引擎的图片数量。

        Returns:
            None  # 进程列表和分配状态已建立
        """
        # 创建独立进程管理器及空闲队列。
        if image_batch_size == 8:
            self.workers = [OcrProcess(config_path) for _ in range(worker_count)]
        else:
            self.workers = [
                OcrProcess(config_path, image_batch_size=image_batch_size)
                for _ in range(worker_count)
            ]
        self._available = deque(self.workers)
        self._changed = asyncio.Event()
        self._loop = None

        # 保护跨线程停止和首次故障登记。
        self._lock = threading.RLock()
        self._stopping = False
        self.failure = None
        self._failure_handler = None

        # 保存健康进程和单次重建任务，None 表示已登记但尚未调度。
        self._healthy_workers = set()
        self._recovery_tasks = {}
        self._recovery_stopping = False
        self._initialized = False
        self._availability_handler = None
        self._worker_failure_handler = None

        # 单独保存状态通知失败次数、重试任务和唤醒通知。
        self._availability_failure_count = 0
        self._availability_retry_task = None
        self._availability_retry_event = asyncio.Event()

        # 将全部 Worker 的故障汇入同一个入口。
        for worker in self.workers:
            worker.on_failure = partial(self._handle_worker_failure, worker)

    def set_failure_handler(self, callback):
        """设置 Worker 故障通知入口。

        Args:
            callback: 接收每个 Worker 原始故障的线程安全函数。

        Returns:
            None  # 故障入口已绑定
        """
        self._failure_handler = callback

    def set_recovery_handlers(self, availability_handler, worker_failure_handler):
        """绑定可用数量通知和 Worker 故障的异步告警入口。

        Args:
            availability_handler: 接收健康 Worker 数量的同步函数。
            worker_failure_handler: 按 Worker 编号、故障阶段和异常保存告警。

        Returns:
            None  # 恢复通知入口已绑定
        """
        self._availability_handler = availability_handler
        self._worker_failure_handler = worker_failure_handler

    def _handle_worker_failure(self, worker, error):
        """隔离故障进程，并将周期失败和恢复安排到运行循环。"""
        with self._lock:
            if self._stopping:
                return
            initialized = self._initialized
            if initialized and worker not in self._healthy_workers:
                return
            self._healthy_workers.discard(worker)
            if worker in self._available:
                self._available.remove(worker)
            loop = self._loop
            # 在故障线程中登记待重建位置，排队任务继续等待本次重建。
            worker_index = self.workers.index(worker)
            if initialized:
                self._recovery_tasks[worker_index] = None

        # 首次启动失败时沿用整池停止流程。
        if not initialized:
            self.failure = error
            if self._failure_handler is not None:
                self._failure_handler(error)
            self.request_abort()
            return

        # 仅中止当前进程，恢复任务在所属事件循环创建。
        worker.request_abort()
        loop.call_soon_threadsafe(self._schedule_worker_recovery, worker_index, error)

    def _schedule_worker_recovery(self, worker_index, error):
        """通知源周期失败，并为故障位置安排一次恢复。"""
        # 每个位置只保留一个恢复任务，停止期间不再重建。
        with self._lock:
            if self._recovery_stopping:
                self._recovery_tasks.pop(worker_index, None)
            else:
                self._recovery_tasks[worker_index] = asyncio.create_task(
                    self.recover_worker(worker_index, error)
                )

        # 分别通知源周期失败和可用数量。
        try:
            if not self._stopping and self._failure_handler is not None:
                self._failure_handler(error)
        finally:
            self._changed.set()
            self._notify_worker_availability()

    def _notify_worker_availability(self):
        """通知最新健康数量，通知异常单独记录并安排状态重试。"""
        if self._recovery_stopping or self._availability_handler is None:
            return

        # 在锁内读取健康数量，回调在锁外执行。
        with self._lock:
            healthy_worker_count = len(self._healthy_workers)
        try:
            self._availability_handler(healthy_worker_count)
        except Exception:
            # 只累计状态通知失败，不修改进程集合或进程恢复次数。
            self._availability_failure_count += 1
            logger.exception(
                "OCR 状态通知失败，第 %s 次，健康 Worker 数量：%s，将重试状态同步",
                self._availability_failure_count,
                healthy_worker_count,
            )

            # 所有 Worker 共用一个状态重试任务。
            if self._availability_retry_task is None:
                self._availability_retry_task = asyncio.create_task(
                    self._retry_worker_availability()
                )
        else:
            # 同步成功后清零计数，并唤醒尚在等待的重试任务。
            self._availability_failure_count = 0
            self._availability_retry_event.set()

    async def _retry_worker_availability(self):
        """按退避间隔重试最新状态，同步成功或停止监测后退出。"""
        try:
            while self._availability_failure_count and not self._recovery_stopping:
                # 按状态通知的连续失败次数选择重试间隔。
                self._availability_retry_event.clear()
                retry_seconds = AVAILABILITY_RETRY_SECONDS[
                    min(
                        self._availability_failure_count - 1,
                        len(AVAILABILITY_RETRY_SECONDS) - 1,
                    )
                ]

                # 新通知成功或监测停止时立即结束等待。
                try:
                    await asyncio.wait_for(
                        self._availability_retry_event.wait(),
                        timeout=retry_seconds,
                    )
                except TimeoutError:
                    self._notify_worker_availability()
        finally:
            self._availability_retry_task = None

    async def recover_worker(self, worker_index, original_error):
        """安全回收故障进程并重建一次，失败后告警并保留不可用状态。

        Args:
            worker_index: 故障进程在池中的位置。
            original_error: 最初触发恢复的进程故障。

        Returns:
            None  # 本次重建结束，不再为同一次故障安排重建
        """
        replacement = None
        try:
            # 空闲进程故障没有周期记录，单独保存一次异常。
            if original_error.cycle_id is None and self._worker_failure_handler:
                await self._worker_failure_handler(
                    worker_index, "进程故障", original_error
                )

            try:
                # 确认旧进程退出后，才允许创建替代进程。
                worker = self.workers[worker_index]
                await worker.close_async()
                with self._lock:
                    if self._recovery_stopping:
                        return
                    replacement = OcrProcess(
                        Path(worker.config_path),
                        image_batch_size=worker.image_batch_size,
                    )
                    self.workers[worker_index] = replacement
                await replacement.run_operation(replacement.initialize)

                # 模型就绪后恢复分配，停止期间仅请求退出。
                with self._lock:
                    if self._recovery_stopping:
                        replacement.request_abort()
                        return
                    replacement.on_failure = partial(
                        self._handle_worker_failure, replacement
                    )
                    if replacement.failure is not None:
                        raise replacement.failure
                    self._healthy_workers.add(replacement)
                    self._available.append(replacement)
            except Exception as error:
                # 初始化失败后回收新进程，清理错误与原始错误一起告警。
                if replacement is not None:
                    try:
                        await replacement.close_async()
                    except Exception as cleanup_error:
                        error = ExceptionGroup(
                            f"OCR 重建失败：{error}；新进程回收失败：{cleanup_error}",
                            [error, cleanup_error],
                        )
                if self._recovery_stopping:
                    return

                # 本次故障只重建一次，告警后等待人工处理。
                logger.error(
                    "OCR Worker %s 重建失败，不再自动重试：%s",
                    worker_index + 1, error,
                )
                if self._worker_failure_handler is not None:
                    await self._worker_failure_handler(
                        worker_index, "重建失败", error
                    )
            else:
                logger.info(
                    "OCR Worker %s 已恢复，PID=%s",
                    worker_index + 1, replacement.process_id,
                )
        finally:
            # 仅移除本次任务，保留新故障已登记的重建。
            with self._lock:
                if self._recovery_tasks.get(worker_index) is asyncio.current_task():
                    self._recovery_tasks.pop(worker_index)

            # 重建结束后唤醒排队周期，独立发布当前可用状态。
            self._changed.set()
            self._notify_worker_availability()

    def initialize(self):
        """逐个初始化所有 Worker，失败时中止整个进程池。

        Args:
            无外部参数。

        Returns:
            None  # 所有模型已就绪
        """
        try:
            for worker in self.workers:
                worker.initialize()
        except BaseException:
            self.request_abort()
            raise

        # 全部初始化成功后允许分配，并开启运行期恢复。
        self._healthy_workers = set(self.workers)
        self._initialized = True

        # 输出所有模型的就绪状态和 Worker 数量。
        logger.info("模型已就绪，Worker数量%s", len(self.workers), extra={"log_scope": "OCR"})

    async def initialize_async(self):
        """通过各 Worker 的实际操作入口依次等待全部模型就绪。

        Args:
            无外部参数。

        Returns:
            None  # 所有模型已就绪
        """
        self._loop = asyncio.get_running_loop()
        try:
            for worker in self.workers:
                await worker.run_operation(worker.initialize)
        except BaseException:
            self.request_abort()
            raise

        # 全部初始化成功后允许分配，并开启运行期恢复。
        self._healthy_workers = set(self.workers)
        self._initialized = True

        # 输出所有模型的就绪状态和 Worker 数量。
        logger.info("模型已就绪，Worker数量%s", len(self.workers), extra={"log_scope": "OCR"})

    @asynccontextmanager
    async def acquire(self):
        """等待并独占一个 Worker，实际操作结束后归还。

        Args:
            无外部参数。

        Returns:
            OcrProcess(...)  # 上下文内专供当前周期使用的 Worker
        """
        # 在所属事件循环登记等待，并与跨线程停止同步分配状态。
        while True:
            with self._lock:
                self._loop = asyncio.get_running_loop()
                if self._stopping:
                    raise OcrAbortedError("OCR Worker 池已停止分配")
                if self._available:
                    worker = self._available.popleft()
                    if (
                        worker not in self._healthy_workers
                        or not worker.is_ready_for_next_operation()
                    ):
                        continue
                    break
                if not self._healthy_workers and not self._recovery_tasks:
                    raise OCRProcessingError(
                        "全部 OCR Worker 不可用，且没有待完成的重建，本轮失败，请人工处理"
                    )
                self._changed.clear()
            await self._changed.wait()

        try:
            yield worker
        finally:
            # 仅归还未停止、未故障且实际调用已结束的 Worker。
            with self._lock:
                if (
                    not self._stopping and worker in self._healthy_workers
                    and worker.is_ready_for_next_operation()
                ):
                    self._available.append(worker)
                    self._changed.set()

    def stop_recovery(self):
        """禁止创建替代进程，健康 Worker 继续完成已接收任务。"""
        with self._lock:
            self._recovery_stopping = True
            # 取消尚未调度的重建登记，已启动任务继续收尾。
            for worker_index, task in tuple(self._recovery_tasks.items()):
                if task is None:
                    self._recovery_tasks.pop(worker_index)
            loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._changed.set)
            loop.call_soon_threadsafe(self._availability_retry_event.set)

        # 中止尚未就绪的替代进程，健康进程仍可完成当前周期。
        for worker in tuple(self.workers):
            if worker not in self._healthy_workers:
                worker.request_abort()

    def request_abort(self):
        """向全部 Worker 广播停止，并跨线程唤醒排队任务。

        Args:
            无外部参数。

        Returns:
            None  # 停止意图已登记，不等待资源回收
        """
        self.stop_recovery()
        with self._lock:
            self._stopping = True
            loop = self._loop

        # 通知所有子进程停止初始化或识别。
        for worker in self.workers:
            worker.request_abort()

        # 通过事件循环的线程安全入口通知排队者。
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self._changed.set)
            except RuntimeError:
                # 事件循环已关闭时保留停止状态。
                pass

    def has_pending_operation(self, machine_id, cycle_id):
        """查询指定周期在任意 Worker 上是否仍有实际操作。

        Args:
            machine_id: 所属机器编号。
            cycle_id: 所属周期编号。

        Returns:
            True  # 对应实际操作仍未结束
        """
        return any(worker.has_pending_operation(machine_id, cycle_id) for worker in self.workers)

    def detach_failed_operation(self, error):
        """停止全部 Worker 的业务等待，保留未结束的实际操作。

        Args:
            error: 系统退出流程捕获的清理错误。

        Returns:
            None  # 残留操作继续由各 Worker 持有
        """
        self.request_abort()
        for worker in self.workers:
            worker.detach_failed_operation(error)

    async def close_async(self):
        """尝试关闭全部 Worker，并报告所有清理错误。

        Args:
            无外部参数。

        Returns:
            None  # 全部资源已回收，否则抛出清理错误组
        """
        self.request_abort()

        # 外层取消后仍等待进程恢复和状态重试退出，再关闭进程。
        recovery_tasks = [
            task for task in self._recovery_tasks.values() if task is not None
        ]
        if self._availability_retry_task is not None:
            recovery_tasks.append(self._availability_retry_task)
        recovery_cleanup = asyncio.gather(*recovery_tasks, return_exceptions=True)
        cancelled = False
        while not recovery_cleanup.done():
            try:
                await asyncio.shield(recovery_cleanup)
            except asyncio.CancelledError:
                cancelled = True

        # 外层取消后继续等待全部关闭操作结束。
        cleanup = asyncio.gather(*(worker.close_async() for worker in self.workers), return_exceptions=True)
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled = True

        # 优先报告清理错误，再传播等待期间收到的取消。
        results = recovery_cleanup.result() + cleanup.result()
        errors = [result for result in results if isinstance(result, BaseException)]
        if errors:
            raise BaseExceptionGroup("OCR Worker 资源回收失败", errors)
        if cancelled:
            raise asyncio.CancelledError

    def close(self):
        """逐个尝试关闭全部 Worker，并报告所有清理错误。

        Args:
            无外部参数。

        Returns:
            None  # 全部资源已回收，否则抛出清理错误组
        """
        self.request_abort()
        errors = []
        for worker in self.workers:
            try:
                worker.close()
            except Exception as error:
                errors.append(error)
        if errors:
            raise ExceptionGroup("OCR Worker 资源回收失败", errors)
