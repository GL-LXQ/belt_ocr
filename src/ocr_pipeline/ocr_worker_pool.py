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
WORKER_WAIT_TIMEOUT_SECONDS = 30.0
RECOVERY_RETRY_SECONDS = (1.0, 5.0, 15.0, 30.0)
RECOVERY_ALERT_FAILURE_COUNT = 5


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

        # 保存健康进程、恢复任务和恢复期间的停止通知。
        self._healthy_workers = set()
        self._recovery_tasks = {}
        self._recovery_stopping = False
        self._recovery_stop = asyncio.Event()
        self._initialized = False
        self._availability_handler = None
        self._recovery_failure_handler = None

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

    def set_recovery_handlers(self, availability_handler, recovery_failure_handler):
        """绑定可用数量通知和持续恢复失败的异步告警入口。

        Args:
            availability_handler: 接收健康 Worker 数量的同步函数。
            recovery_failure_handler: 保存或更新告警并返回记录编号的异步函数。

        Returns:
            None  # 恢复通知入口已绑定
        """
        self._availability_handler = availability_handler
        self._recovery_failure_handler = recovery_failure_handler

    def _handle_worker_failure(self, worker, error):
        """隔离故障进程，并将周期失败和恢复安排到运行循环。"""
        with self._lock:
            if self._stopping:
                return
            self._healthy_workers.discard(worker)
            if worker in self._available:
                self._available.remove(worker)
            loop = self._loop
            initialized = self._initialized

        # 首次启动失败时沿用整池停止流程。
        if not initialized:
            self.failure = error
            if self._failure_handler is not None:
                self._failure_handler(error)
            self.request_abort()
            return

        # 仅中止当前进程，恢复任务在所属事件循环创建。
        worker.request_abort()
        loop.call_soon_threadsafe(self._schedule_worker_recovery, worker, error)

    def _schedule_worker_recovery(self, worker, error):
        """通知源周期失败，并为故障位置安排一次恢复。"""
        if self._stopping or worker not in self.workers:
            return
        worker_index = self.workers.index(worker)
        if worker_index in self._recovery_tasks:
            return

        # 发布容量变化和源周期异常。
        if self._availability_handler is not None:
            self._availability_handler(len(self._healthy_workers))
        if self._failure_handler is not None:
            self._failure_handler(error)

        # 每个位置只保留一个恢复任务，停止期间不再重建。
        if not self._recovery_stopping:
            recovery_task = asyncio.create_task(
                self.recover_worker(worker_index, error)
            )
            self._recovery_tasks[worker_index] = recovery_task

    async def recover_worker(self, worker_index, original_error):
        """回收故障进程、重建模型并在连续失败后合并告警。

        Args:
            worker_index: 故障进程在池中的位置。
            original_error: 最初触发恢复的进程故障。

        Returns:
            None  # 进程已恢复，或监测已要求停止恢复
        """
        failure_count = 0
        alert_event_id = None
        try:
            # 空闲进程故障没有周期记录，单独保存一次异常。
            if original_error.cycle_id is None and self._recovery_failure_handler:
                alert_event_id = await self._recovery_failure_handler(
                    worker_index, failure_count, original_error, alert_event_id
                )

            while not self._recovery_stopping:
                worker = self.workers[worker_index]
                cleanup_failed = False
                try:
                    # 完整回收旧进程，未确认释放前保留原位置和资源引用。
                    try:
                        await worker.close_async()
                    except Exception:
                        cleanup_failed = True
                        raise
                    if self._recovery_stopping:
                        return

                    # 创建独立管理器，初始化期间不向它分配周期。
                    replacement = OcrProcess(
                        Path(worker.config_path),
                        image_batch_size=worker.image_batch_size,
                    )
                    with self._lock:
                        if self._recovery_stopping:
                            return
                        self.workers[worker_index] = replacement
                    await replacement.run_operation(replacement.initialize)

                    # 模型就绪后绑定故障入口并恢复分配。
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
                        self._changed.set()

                    # 恢复成功只发布容量变化并记录日志。
                    logger.info(
                        "OCR Worker %s 已恢复，PID=%s",
                        worker_index + 1, replacement.process_id,
                    )
                    if self._availability_handler is not None:
                        self._availability_handler(len(self._healthy_workers))
                    return
                except Exception as error:
                    if self._recovery_stopping:
                        return
                    failure_count += 1
                    logger.warning(
                        "OCR Worker %s 恢复失败，第 %s 次：%s",
                        worker_index + 1, failure_count, error,
                    )

                    # 清理失败立即告警，连续重建失败五次后更新同一条告警。
                    if self._recovery_failure_handler is not None and (
                        cleanup_failed or failure_count >= RECOVERY_ALERT_FAILURE_COUNT
                        or alert_event_id is not None
                    ):
                        alert_event_id = await self._recovery_failure_handler(
                            worker_index, failure_count, error, alert_event_id
                        )

                    # 逐步延长重试间隔，停止通知会立即结束等待。
                    retry_seconds = RECOVERY_RETRY_SECONDS[
                        min(failure_count - 1, len(RECOVERY_RETRY_SECONDS) - 1)
                    ]
                    try:
                        await asyncio.wait_for(
                            self._recovery_stop.wait(), timeout=retry_seconds
                        )
                    except TimeoutError:
                        pass
        finally:
            self._recovery_tasks.pop(worker_index, None)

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
        deadline = asyncio.get_running_loop().time() + WORKER_WAIT_TIMEOUT_SECONDS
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
                self._changed.clear()
            try:
                await asyncio.wait_for(
                    self._changed.wait(),
                    timeout=max(0, deadline - self._loop.time()),
                )
            except TimeoutError as error:
                raise OCRProcessingError("等待 OCR Worker 超过 30 秒，本轮失败") from error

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
        """禁止创建替代进程，并唤醒正在等待重试的恢复任务。"""
        with self._lock:
            self._recovery_stopping = True
            loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._recovery_stop.set)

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

        # 外层取消后仍等待恢复任务退出，再关闭它们持有的进程。
        recovery_cleanup = asyncio.gather(
            *tuple(self._recovery_tasks.values()), return_exceptions=True
        )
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
