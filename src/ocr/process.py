"""管理独立 OCR 进程、整轮期限和 Windows 进程所有权。"""

import asyncio
import ctypes
import logging
import multiprocessing
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .worker import run_ocr_worker


logger = logging.getLogger(__name__)
INITIALIZATION_TIMEOUT_SECONDS = 180.0
CLEANUP_TIMEOUT_SECONDS = 5.0


class OcrProcessError(RuntimeError):
    """携带共享 OCR 故障及所属请求。"""

    def __init__(
        self,
        message,
        *,
        phase=None,
        machine_id=None,
        session_id=None,
        timed_out=False,
        traceback_text: str | None = None,
    ):
        """保存故障身份。

        Args:
            message: 可读故障说明。
            phase: 初始化、执行或空闲阶段。
            machine_id: 源机器编号。
            session_id: 源周期编号。
            timed_out: 是否超过硬期限。
            traceback_text: worker 返回的真实 Python 堆栈，没有时为空。

        Returns:
            None  # 故障信息已保存
        """
        super().__init__(message)
        self.phase = phase
        self.machine_id = machine_id
        self.session_id = session_id
        self.timed_out = timed_out
        self.traceback_text = traceback_text


class OcrAbortedError(RuntimeError):
    """表示运行生命周期主动结束 OCR。"""


@dataclass
class OcrOperation:
    """保存实际 OCR 调用及其载荷，不持有事件循环对象。"""

    callback: object  # 本次实际调用
    arguments: tuple  # 实际调用持有的载荷
    machine_id: str | None  # 所属机器编号
    session_id: str | None  # 所属周期编号
    detached: threading.Event  # 全局清理失败后的业务脱离通知
    finished: threading.Event = field(default_factory=threading.Event)  # 实际调用已结束
    thread: threading.Thread | None = None  # OCR 专属执行线程
    result: object = None  # 尚未交付的结果
    error: BaseException | None = None  # 实际调用异常

    def execute(self):
        """执行一次 OCR 调用并保存真实完成状态。

        Args:
            无外部参数。

        Returns:
            None  # 结果或异常已保存，载荷已释放
        """
        try:
            self.result = self.callback(*self.arguments)
        except BaseException as error:
            self.error = error
        finally:
            # 真实调用结束后释放函数及输入载荷。
            self.callback = None
            self.arguments = ()
            if self.detached.is_set():
                self.result = None
                self.error = None
            self.finished.set()


def create_windows_job(process_handle):
    """将 OCR 进程加入由父进程独占的 Windows Job。

    Args:
        process_handle: multiprocessing 创建的进程句柄。

    Returns:
        123  # 需要由父进程关闭的 Job 句柄
    """
    from ctypes import wintypes

    # 定义 Windows Job 限制与资源计数结构。
    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("process_time", ctypes.c_longlong),
            ("job_time", ctypes.c_longlong),
            ("flags", wintypes.DWORD),
            ("minimum_working_set", ctypes.c_size_t),
            ("maximum_working_set", ctypes.c_size_t),
            ("active_processes", wintypes.DWORD),
            ("affinity", ctypes.c_size_t),
            ("priority", wintypes.DWORD),
            ("scheduling", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("basic", BasicLimits),
            ("io_counters", ctypes.c_ulonglong * 6),
            ("process_memory", ctypes.c_size_t),
            ("job_memory", ctypes.c_size_t),
            ("peak_process_memory", ctypes.c_size_t),
            ("peak_job_memory", ctypes.c_size_t),
        ]

    # 配置句柄宽度和 Windows API 参数。
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]

    # 创建不继承的 Job，关闭最后一个句柄时终止所属进程。
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000
        if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not kernel.AssignProcessToJobObject(job, process_handle):
            raise ctypes.WinError(ctypes.get_last_error())
        return job
    except BaseException:
        kernel.CloseHandle(job)
        raise


class OcrProcess:
    """持有一个子进程和一个在途请求，不管理业务排队或审计。"""

    def __init__(self, config_path: Path, *, worker=run_ocr_worker):
        """建立尚未启动的进程管理器。

        Args:
            config_path: OCR 配置路径。
            worker: 可 spawn 的入口，测试可注入假 worker。

        Returns:
            None  # 尚未创建进程和监督线程
        """
        self.config_path = str(config_path)
        self.worker = worker
        self.on_failure = None
        self.failure = None
        self.cleanup_error = None
        self.process_id = None

        # 保存生命周期通知与短暂状态锁。
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._abort = threading.Event()
        self._transport_ready = threading.Event()
        self._initialized = threading.Event()
        self._closed = threading.Event()
        self._communication_finished = threading.Event()
        self._communication_finished.set()

        # 保存唯一通信端点、监督线程和当前请求。
        self._connection = None
        self._supervisor = None
        self._ready = False
        self._deadline = None
        self._phase = "initialization"
        self._request_id = 0
        self._machine_id = None
        self._session_id = None
        self._request_active = False

        # 保留实际调用和未关闭的进程所有权资源。
        self.operation = None
        self._process = None
        self._job = None
        self._detached = threading.Event()

    async def run_operation(self, callback, *arguments):
        """使用 OCR 专属线程执行调用，普通取消等待真实操作结束。

        Args:
            callback: OCR 初始化或整轮识别函数。
            arguments: 传给 OCR 函数的参数。

        Returns:
            None  # 初始化调用完成
            []  # 识别调用返回的结果示例
        """
        with self._lock:
            self._raise_if_unavailable()
            if self.operation is not None and not self.operation.finished.is_set():
                raise RuntimeError("OCR 仍有实际调用未结束")
            operation = OcrOperation(callback, arguments, self._machine_id, self._session_id, self._detached)
            self.operation = operation
            operation.thread = threading.Thread(target=operation.execute, name="ocr-operation", daemon=True)
            operation.thread.start()

        # 仅在所属事件循环中读取结果，通信线程不投递异步回调。
        cancelled = False
        while not operation.finished.is_set():
            if self._detached.is_set() or self.cleanup_error is not None:
                self._detached.set()
                raise OcrAbortedError("OCR 回收失败，已结束业务等待")
            try:
                await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                cancelled = True

        # 已脱离业务的结果不再返回给周期处理流程。
        if self._detached.is_set() or self.cleanup_error is not None:
            operation.result = None
            raise OcrAbortedError("OCR 回收失败，已丢弃迟到结果")
        if operation.error is not None:
            if cancelled:
                asyncio.current_task().cancel()
            raise operation.error
        if cancelled:
            operation.result = None
            raise asyncio.CancelledError
        result = operation.result
        operation.result = None
        return result

    def detach_failed_operation(self, error):
        """在全局 OCR 回收失败后解除业务等待并保留实际操作。

        Args:
            error: 已确认的 OCR 资源回收错误。

        Returns:
            None  # 禁止新请求，实际调用及资源仍由管理器持有
        """
        self.request_abort()
        with self._lock:
            if self.cleanup_error is None:
                self.cleanup_error = error
            self._detached.set()

    def has_pending_operation(self, machine_id, session_id):
        """查询所属周期是否仍有真实 OCR 调用占用载荷。

        Args:
            machine_id: 所属机器编号。
            session_id: 所属周期编号。

        Returns:
            True  # 对应实际调用尚未结束
        """
        operation = self.operation
        return (
            operation is not None
            and operation.machine_id == machine_id
            and operation.session_id == session_id
            and not operation.finished.is_set()
        )

    def initialize(self):
        """启动进程并在有限期限内等待模型就绪。

        Args:
            无外部参数。

        Returns:
            None  # 模型已就绪，重复调用复用已有进程
        """
        with self._lock:
            self._raise_if_unavailable()
            if self._ready:
                return
            first_caller = self._supervisor is None
            if first_caller:
                self._deadline = time.monotonic() + INITIALIZATION_TIMEOUT_SECONDS
                self._communication_finished.clear()
                self._supervisor = threading.Thread(target=self._supervise, name="ocr-process-supervisor", daemon=True)
                self._supervisor.start()

        # 仅首次调用读取就绪消息，其他调用等待同一次初始化。
        if not first_caller:
            self._initialized.wait(INITIALIZATION_TIMEOUT_SECONDS + CLEANUP_TIMEOUT_SECONDS)
            with self._lock:
                self._raise_if_unavailable()
                if not self._ready:
                    raise OcrProcessError("OCR 初始化尚未完成", phase="initialization")
            return
        try:
            self._transport_ready.wait(INITIALIZATION_TIMEOUT_SECONDS + CLEANUP_TIMEOUT_SECONDS)

            # 等待消息期间检查停止和故障，不依赖对端关闭才能结束初始化。
            while True:
                with self._lock:
                    self._raise_if_unavailable()
                if not self._connection.poll(0.05):
                    continue
                message = self._connection.recv()
                if isinstance(message, tuple) and len(message) == 2 and message[0] == "initializing":
                    logger.debug("OCR 子进程初始化阶段 process_id=%s stage=%s", self.process_id, message[1])
                    continue
                break

            # 完整收到就绪消息后确认初始化仍在原期限内。
            self._raise_worker_failure(message, request_id=None, phase="initialization")
            if message != ("ready",):
                raise OcrProcessError(f"OCR 初始化失败：{message}", phase="initialization")
            with self._lock:
                self._check_deadline()
                self._raise_if_unavailable()
                self._ready = True
                self._phase = "idle"
                self._deadline = None
        except OcrAbortedError:
            raise
        except Exception as error:
            self._report_failure(error)
            self._raise_if_unavailable()
        finally:
            self._communication_finished.set()
            self._initialized.set()
            self._wake.set()

    @contextmanager
    def request(self, machine_id, session_id, timeout_seconds):
        """在提交工作线程前登记整轮硬期限，并保留当前请求身份。

        Args:
            machine_id: 源机器编号。
            session_id: 源周期编号。
            timeout_seconds: 整轮执行期限。

        Returns:
            None  # 上下文内仅允许提交当前周期的图片
        """
        with self._lock:
            self._raise_if_unavailable()
            self._request_id += 1
            self._machine_id = machine_id
            self._session_id = session_id
            self._phase = "execution"
            self._request_active = True
            self._deadline = time.monotonic() + timeout_seconds
            self._wake.set()
        try:
            yield
        finally:
            with self._lock:
                # 脱离业务后仍保留实际调用的请求身份。
                if self.operation is None or self.operation.finished.is_set():
                    self._request_active = False
                    self._deadline = None
                    self._phase = "idle"
                    self._machine_id = None
                    self._session_id = None

    def recognize_images(self, images):
        """逐帧发送纯图像数据并读取整轮有序结果。

        Args:
            images: 按顺序排列的 frame_id、宽、高和像素字节四元组。

        Returns:
            [{"blocks": []}]  # 每个输入帧对应一个 Engine 结果
        """
        with self._lock:
            self._raise_if_unavailable()
            if not self._ready or not self._request_active:
                raise RuntimeError("OCR 必须先初始化并登记当前请求")
            request_id = self._request_id
            self._communication_finished.clear()
        try:
            # 顺序发送并接收单帧结果，不在两端堆积整轮图像副本。
            results = []
            self._connection.send(("recognize", request_id, self._session_id, len(images)))
            for frame_id, width, height, pixels in images:
                self._connection.send((frame_id, width, height))
                self._connection.send_bytes(pixels)
                message = self._connection.recv()
                self._raise_worker_failure(message, request_id=request_id, phase="execution")
                if not isinstance(message, tuple) or len(message) != 4:
                    raise OcrProcessError(f"OCR 子进程返回失败：{message}")
                kind, returned_id, returned_frame_id, result = message
                if (kind, returned_id, returned_frame_id) != ("image", request_id, frame_id):
                    raise OcrProcessError(f"OCR 返回请求或帧身份不匹配：{message}")
                results.append(result)

            # 整轮结束标记完整返回后检查同一个绝对期限。
            message = self._connection.recv()
            self._raise_worker_failure(message, request_id=request_id, phase="execution")
            with self._lock:
                self._check_deadline()
                self._raise_if_unavailable()
                if message != ("complete", request_id, len(images)):
                    raise OcrProcessError(f"OCR 整轮结果不完整：{message}")
                self._deadline = None
                self._phase = "idle"
                self._machine_id = None
                self._session_id = None
            return results
        except OcrAbortedError:
            raise
        except Exception as error:
            self._report_failure(error)
            self._raise_if_unavailable()
        finally:
            self._communication_finished.set()
            self._wake.set()

    def _raise_worker_failure(self, message, *, request_id, phase):
        """校验 worker 错误响应并分离简短异常说明和完整堆栈。

        Args:
            message: worker 返回的协议消息。
            request_id: 当前等待的请求编号，初始化时为空。
            phase: 当前接收消息的初始化或执行阶段。

        Returns:
            None  # 不是错误响应；错误响应会抛出 OcrProcessError
        """
        if not isinstance(message, tuple) or len(message) != 3 or message[0] != "error":
            return

        # 拒绝不属于当前请求的错误响应。
        if message[1] != request_id:
            raise OcrProcessError("OCR 返回请求身份不匹配", phase=phase)

        # 将远端堆栈与最后一条异常说明分别保存。
        traceback_text = message[2]
        exception_message = traceback_text.rstrip().splitlines()[-1].strip()
        raise OcrProcessError(
            exception_message,
            phase=phase,
            machine_id=self._machine_id,
            session_id=self._session_id,
            traceback_text=traceback_text,
        )

    def request_abort(self):
        """线程安全地登记主动中止，不等待识别或通信锁。

        Args:
            无外部参数。

        Returns:
            None  # 中止意图持续有效
        """
        self._abort.set()
        self._wake.set()

    def close(self):
        """请求回收并在内部预算内确认同一次清理完成。

        Args:
            无外部参数。

        Returns:
            None  # 子进程、通信和监督线程已结束，否则抛出清理错误
        """
        self.request_abort()
        if self.cleanup_error is not None:
            raise self.cleanup_error
        cleanup_deadline = time.monotonic() + CLEANUP_TIMEOUT_SECONDS
        with self._lock:
            supervisor = self._supervisor
        if supervisor is None:
            operation = self.operation
            if operation is not None:
                operation.thread.join(max(0, cleanup_deadline - time.monotonic()))
                if operation.thread.is_alive():
                    self.cleanup_error = RuntimeError("OCR 实际调用未在清理期限内结束")
                    raise self.cleanup_error
            return
        supervisor.join(CLEANUP_TIMEOUT_SECONDS + 0.5)
        if self.cleanup_error is not None:
            raise self.cleanup_error
        if supervisor.is_alive():
            raise RuntimeError("OCR 监督线程未在清理期限内退出")

    async def close_async(self):
        """在回收预算内等待 OCR 自有线程，不占用默认执行器。

        Args:
            无外部参数。

        Returns:
            None  # 已确认实际线程退出，否则报告清理失败
        """
        self.request_abort()
        cleanup_deadline = time.monotonic() + CLEANUP_TIMEOUT_SECONDS + 0.5
        with self._lock:
            thread = self._supervisor
            if thread is None and self.operation is not None:
                thread = self.operation.thread

        # 监督线程执行资源回收，当前循环只等待其状态。
        cancelled = False
        while thread is not None and thread.is_alive():
            if self.cleanup_error is not None:
                raise self.cleanup_error
            if time.monotonic() >= cleanup_deadline:
                self.cleanup_error = RuntimeError("OCR 实际线程未在清理期限内退出")
                raise self.cleanup_error
            try:
                await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                cancelled = True

        # 线程退出后读取同一次清理结果，再处理外部取消。
        if self.cleanup_error is not None:
            raise self.cleanup_error
        if cancelled:
            raise asyncio.CancelledError

    def _raise_if_unavailable(self):
        """优先抛出已经固定的故障，再检查主动中止。

        Args:
            无外部参数。

        Returns:
            None  # 当前仍可继续操作
        """
        if self.failure is not None:
            raise self.failure
        if self._abort.is_set():
            raise OcrAbortedError("OCR 已按停止请求中止")

    def _check_deadline(self):
        """在完成边界检查同一个绝对截止时间。

        Args:
            无外部参数。

        Returns:
            None  # 未超过期限
        """
        if self._deadline is not None and time.monotonic() >= self._deadline:
            error = OcrProcessError(
                "OCR 超过硬执行期限",
                phase=self._phase,
                machine_id=self._machine_id,
                session_id=self._session_id,
                timed_out=True,
            )
            self._report_failure(error)
            raise self.failure or error

    def _report_failure(self, error):
        """固定首次故障并从监督线程安全通知所属 Runtime。

        Args:
            error: 原始进程或通信异常。

        Returns:
            None  # 首因已固定，重复故障不再通知
        """
        with self._lock:
            if self.failure is not None or self._abort.is_set():
                return
            phase = error.phase if isinstance(error, OcrProcessError) and error.phase else self._phase
            self.failure = OcrProcessError(
                f"OCR {phase} 故障：{error}",
                phase=phase,
                machine_id=self._machine_id,
                session_id=self._session_id,
                timed_out=isinstance(error, OcrProcessError) and error.timed_out,
                traceback_text=error.traceback_text if isinstance(error, OcrProcessError) else None,
            )
            failure = self.failure
            callback = self.on_failure
        self._wake.set()
        if callback is not None:
            try:
                callback(failure)
            except Exception:
                logger.exception("投递 OCR 系统故障失败")

    def _supervise(self):
        """完成进程启动、持续监督和唯一资源回收闭环。

        Args:
            无外部参数。

        Returns:
            None  # 回收结果保存在 cleanup_error 中
        """
        process = None
        child_connection = None
        job = None
        try:
            # 使用私有 spawn 上下文创建子进程与通信端点。
            self._raise_if_unavailable()
            context = multiprocessing.get_context("spawn")
            self._connection, child_connection = context.Pipe()
            process = context.Process(target=self.worker, args=(child_connection, self.config_path), name="belt-ocr")
            self._process = process
            logger.debug("开始创建 OCR 子进程 config_path=%s", self.config_path)
            process.start()
            self.process_id = process.pid
            child_connection.close()
            child_connection = None
            logger.debug("OCR 子进程已启动 process_id=%s", self.process_id)

            # 先建立 Windows 所有权，再允许 worker 加载模型。
            if os.name == "nt":
                job = create_windows_job(process.sentinel)
                self._job = job
            self._raise_if_unavailable()
            self._connection.send(("start",))
            self._transport_ready.set()
            logger.debug("OCR 子进程已放行模型初始化 process_id=%s", self.process_id)

            # 持续监督硬期限与空闲期进程退出。
            while not self._abort.is_set() and self.failure is None:
                if not process.is_alive():
                    raise OcrProcessError(f"OCR 子进程异常退出，exitcode={process.exitcode}")
                with self._lock:
                    self._check_deadline()
                self._wake.wait(0.02)
                self._wake.clear()
        except OcrAbortedError:
            pass
        except Exception as error:
            self._report_failure(error)
        finally:
            # 先终止子进程，使阻塞的发送和接收结束。
            cleanup_deadline = time.monotonic() + CLEANUP_TIMEOUT_SECONDS
            self._transport_ready.set()
            try:
                if job is not None:
                    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
                    if not kernel.CloseHandle(job):
                        self.cleanup_error = ctypes.WinError(ctypes.get_last_error())
                        logger.error("关闭 OCR Job 失败：%s", self.cleanup_error)
                    else:
                        self._job = None
                if process is not None and process.pid is not None:
                    if process.is_alive():
                        process.terminate()
                    process.join(max(0, min(2, cleanup_deadline - time.monotonic())))
                    if process.is_alive():
                        process.kill()
                        process.join(max(0, cleanup_deadline - time.monotonic()))
                    if process.is_alive():
                        raise RuntimeError("无法确认 OCR 子进程已经退出")

                # 通信调用结束后才关闭本端，避免重用仍在操作的句柄。
                if not self._communication_finished.wait(max(0, cleanup_deadline - time.monotonic())):
                    self.cleanup_error = RuntimeError("OCR 通信线程未在清理期限内结束")
                    logger.error("%s", self.cleanup_error)
                    # 保留唯一收尾线程，在迟到通信结束后关闭端点。
                    self._communication_finished.wait()
                operation = self.operation
                if operation is not None and not operation.finished.wait(max(0, cleanup_deadline - time.monotonic())):
                    self.cleanup_error = self.cleanup_error or RuntimeError("OCR 实际调用未在清理期限内结束")
                    operation.finished.wait()
                if operation is not None:
                    operation.thread.join(CLEANUP_TIMEOUT_SECONDS)
                    if operation.thread.is_alive():
                        raise RuntimeError("OCR 实际调用线程尚未退出")
                    operation.result = None
                if self._connection is not None:
                    self._connection.close()
                if process is not None and process.pid is not None:
                    process.close()
                    self._process = None
            except Exception as error:
                self.cleanup_error = error
                logger.exception("OCR 资源清理失败")
            finally:
                if child_connection is not None:
                    child_connection.close()
                self._closed.set()
