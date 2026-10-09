"""分配独立 OCR 进程并统一处理初始化、故障和资源回收。"""

import asyncio
import logging
import threading
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path

from .process import OcrAbortedError, OcrProcess


logger = logging.getLogger(__name__)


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

        # 将全部 Worker 的故障汇入同一个入口。
        for worker in self.workers:
            worker.on_failure = self._handle_worker_failure

    def set_failure_handler(self, callback):
        """设置全部 Worker 共用的系统故障入口。

        Args:
            callback: 接收首次原始 OCR 故障的线程安全函数。

        Returns:
            None  # 故障入口已绑定
        """
        self._failure_handler = callback

    def _handle_worker_failure(self, error):
        """上报首次 Worker 故障并中止整个进程池。

        Args:
            error: 带有源机器、周期和堆栈的进程故障。

        Returns:
            None  # 原始故障已上报，全部 Worker 已收到中止请求
        """
        with self._lock:
            if self.failure is not None:
                return
            self.failure = error
            self._stopping = True

        # 先提交原始故障，再唤醒停止等待者。
        try:
            if self._failure_handler is not None:
                self._failure_handler(error)
        finally:
            self.request_abort()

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

        # 输出已就绪的 Worker 数量和进程编号。
        logger.info("OCR Worker 已全部就绪，数量=%s，PID=%s", len(self.workers), [worker.process_id for worker in self.workers])

    async def initialize_async(self):
        """通过各 Worker 的实际操作入口依次等待全部模型就绪。

        Args:
            无外部参数。

        Returns:
            None  # 所有模型已就绪
        """
        try:
            for worker in self.workers:
                await worker.run_operation(worker.initialize)
        except BaseException:
            self.request_abort()
            raise

        # 输出已就绪的 Worker 数量和进程编号。
        logger.info("OCR Worker 已全部就绪，数量=%s，PID=%s", len(self.workers), [worker.process_id for worker in self.workers])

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
                    if worker.failure is not None or worker.cleanup_error is not None or worker._abort.is_set():
                        continue
                    break
                self._changed.clear()
            await self._changed.wait()

        try:
            yield worker
        finally:
            # 仅归还未停止、未故障且实际调用已结束的 Worker。
            with self._lock:
                operation = worker.operation
                if (
                    not self._stopping
                    and worker.failure is None
                    and worker.cleanup_error is None
                    and not worker._abort.is_set()
                    and (operation is None or operation.finished.is_set())
                ):
                    self._available.append(worker)
                    self._changed.set()

    def request_abort(self):
        """向全部 Worker 广播停止，并跨线程唤醒排队任务。

        Args:
            无外部参数。

        Returns:
            None  # 停止意图已登记，不等待资源回收
        """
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

        # 外层取消后继续等待全部关闭操作结束。
        cleanup = asyncio.gather(*(worker.close_async() for worker in self.workers), return_exceptions=True)
        cancelled = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled = True

        # 优先报告清理错误，再传播等待期间收到的取消。
        results = cleanup.result()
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
