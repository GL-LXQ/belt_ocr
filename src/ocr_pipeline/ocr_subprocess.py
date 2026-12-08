"""管理独立 OCR 进程、请求超时和 Windows Job 资源。"""

import asyncio
import ctypes
import logging
import multiprocessing
import os
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from .ocr_worker import run_ocr_worker
from src.exceptions import ConflictError, ForbiddenError, NotFoundError, OcrAbortedError, OcrProcessError
from src.logging_config import format_exception_traceback

if TYPE_CHECKING:
    from .types import RescanResult


logger = logging.getLogger(__name__)
INITIALIZATION_TIMEOUT_SECONDS = 180.0
CLEANUP_TIMEOUT_SECONDS = 5.0


class RescanImageError(RuntimeError):
    """单个周期的证据图片读取或解码失败。"""


@dataclass
class OcrOperation:
    """保存 OCR 线程的调用参数、结果和完成状态。"""

    callback: object  # 本次实际调用
    arguments: tuple  # OCR 调用参数
    machine_id: str | None  # 所属机器编号
    cycle_id: str | None  # 所属周期编号
    detached: threading.Event  # 清理失败后停止向周期流程返回结果的标志
    finished: threading.Event = field(default_factory=threading.Event)  # 实际调用已结束
    thread: threading.Thread | None = None  # OCR 专属执行线程
    result: object = None  # 尚未返回的结果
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
            # OCR 调用结束后释放函数和输入参数引用。
            self.callback = None
            self.arguments = ()

            # 周期流程已停止等待时丢弃迟到结果。
            if self.detached.is_set():
                self.result = None
                self.error = None

            # 通知等待方实际调用已结束。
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

    # 创建不继承的 Windows Job 句柄。
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # 设置关闭最后一个 Job 句柄时终止其中进程的规则。
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000
        if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())

        # 将 OCR 子进程加入 Job。
        if not kernel.AssignProcessToJobObject(job, process_handle):
            raise ctypes.WinError(ctypes.get_last_error())
        return job
    except BaseException:
        # 设置失败时关闭本次创建的句柄。
        kernel.CloseHandle(job)
        raise


class OcrProcess:
    """管理一个 OCR 子进程和当前正在执行的请求。"""

    def __init__(self, config_path: Path, *, worker=run_ocr_worker, image_batch_size: int = 8):
        """建立尚未启动的进程管理器。

        Args:
            config_path: OCR 配置路径。
            worker: 可 spawn 的入口，测试可注入假 worker。
            image_batch_size: 每次发送给 OCR 引擎的图片数量。

        Returns:
            None  # 尚未创建进程和监督线程
        """
        self.config_path = str(config_path)
        self.worker = worker
        self.image_batch_size = image_batch_size
        self.on_failure = None
        self.failure = None
        self.cleanup_error = None
        self.process_id = None

        # 创建跨线程状态锁和启动、停止、通信完成通知。
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._abort = threading.Event()
        self._transport_ready = threading.Event()
        self._initialized = threading.Event()
        self._closed = threading.Event()
        self._communication_finished = threading.Event()
        self._communication_finished.set()

        # 保存通信连接和监督线程。
        self._connection = None
        self._supervisor = None

        # 初始化 OCR 就绪状态和当前请求信息。
        self._ready = False
        self._deadline = None
        self._phase = "initialization"
        self._request_id = 0
        self._machine_id = None
        self._cycle_id = None
        self._request_active = False

        # 保存 OCR 调用、子进程和 Windows Job 的资源引用。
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
        # 检查前一次调用已结束，再启动本次 OCR 执行线程。
        with self._lock:
            self._raise_if_unavailable()
            if self.operation is not None and not self.operation.finished.is_set():
                raise RuntimeError("OCR 仍有实际调用未结束")
            operation = OcrOperation(callback, arguments, self._machine_id, self._cycle_id, self._detached)
            self.operation = operation
            operation.thread = threading.Thread(target=operation.execute, name="ocr-operation", daemon=True)
            operation.thread.start()

        # 取消后仍等待实际线程结束，避免提前释放线程正在使用的图片。
        cancelled = False
        while not operation.finished.is_set():
            if self._detached.is_set() or self.cleanup_error is not None:
                self._detached.set()
                raise OcrAbortedError("OCR 回收失败，已结束业务等待")
            try:
                await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                cancelled = True

        # 资源清理失败后丢弃迟到结果。
        if self._detached.is_set() or self.cleanup_error is not None:
            operation.result = None
            raise OcrAbortedError("OCR 回收失败，已丢弃迟到结果")

        # 实际调用失败时返回原始异常，并保留此前的取消请求。
        if operation.error is not None:
            error = operation.error
            operation.error = None
            if cancelled:
                asyncio.current_task().cancel()
            raise error

        # 实际调用结束后补抛此前收到的取消。
        if cancelled:
            operation.result = None
            raise asyncio.CancelledError

        # 返回结果并清除线程对象中的结果引用。
        result = operation.result
        operation.result = None
        return result

    def detach_failed_operation(self, error):
        """在 OCR 清理失败后停止业务等待，实际线程继续保留到执行结束。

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

    def has_pending_operation(self, machine_id, cycle_id):
        """检查指定周期的 OCR 实际调用是否尚未结束。

        Args:
            machine_id: 所属机器编号。
            cycle_id: 所属周期编号。

        Returns:
            True  # 对应实际调用尚未结束
        """
        operation = self.operation
        return (
            operation is not None
            and operation.machine_id == machine_id
            and operation.cycle_id == cycle_id
            and not operation.finished.is_set()
        )

    def is_ready_for_next_operation(self) -> bool:
        """判断进程是否可以接收下一次 OCR 操作。

        Args:
            无外部参数。

        Returns:
            True  # 进程没有故障、停止请求或未结束操作
            False  # 进程当前不能接收新的操作
        """
        operation = self.operation
        return (
            self.failure is None
            and self.cleanup_error is None
            and not self._abort.is_set()
            and (operation is None or operation.finished.is_set())
        )

    def initialize(self):
        """启动进程并在有限期限内等待模型就绪。

        Args:
            无外部参数。

        Returns:
            None  # 模型已就绪，重复调用复用已有进程
        """
        # 首次初始化时启动进程监督线程。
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
            # 等待监督线程建立子进程通信连接。
            self._transport_ready.wait(INITIALIZATION_TIMEOUT_SECONDS + CLEANUP_TIMEOUT_SECONDS)

            # 等待消息期间检查停止和故障，不依赖对端关闭才能结束初始化。
            while True:
                message = self._receive_worker_message(request_id=None)
                if isinstance(message, tuple) and len(message) == 2 and message[0] == "initializing":
                    logger.debug("Worker %s：%s", self.process_id, message[1])
                    continue
                break

            # 检查子进程返回的初始化结果。
            self._raise_worker_failure(message, request_id=None, phase="initialization")
            if message != ("ready",):
                raise OcrProcessError(f"OCR 初始化失败：{message}", phase="initialization")

            # 在初始化期限内将 OCR 标记为可用。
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
            # 通知其他调用方初始化等待已结束。
            self._communication_finished.set()
            self._initialized.set()
            self._wake.set()

    @contextmanager
    def request(self, machine_id, cycle_id, timeout_seconds):
        """在执行 OCR 前登记周期编号和初始截止时间。

        Args:
            machine_id: 源机器编号。
            cycle_id: 源周期编号。
            timeout_seconds: 当前请求的初始执行期限。

        Returns:
            None  # 上下文内仅允许提交当前周期的图片
        """
        with self._lock:
            self._raise_if_unavailable()
            self._request_id += 1
            self._machine_id = machine_id
            self._cycle_id = cycle_id
            self._phase = "execution"
            self._request_active = True
            self._deadline = time.monotonic() + timeout_seconds
            self._wake.set()
        try:
            yield
        finally:
            with self._lock:
                # 实际调用结束后才清除请求信息，便于迟到故障对应到原周期。
                if self.operation is None or self.operation.finished.is_set():
                    self._request_active = False
                    self._deadline = None
                    self._phase = "idle"
                    self._machine_id = None
                    self._cycle_id = None

    def recognize_prepared_images(self, images, *, diagnostics_sink: dict | None = None):
        """发送已完成 ROI 裁剪和图像增强的图片及坐标信息并读取整轮结果。

        Args:
            images: 按顺序排列的六元组：帧编号、宽、高、通道数、像素字节和坐标元数据。
            diagnostics_sink: 可选调试字典，记录实际发送帧并请求子进程回传诊断。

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
            # 通知子进程本轮请求编号、图片数量和可选调试开关。
            results = []
            sent_frame_ids = None
            if diagnostics_sink is None:
                request_payload = ("recognize", request_id, self._cycle_id, len(images))
            else:
                sent_frame_ids = []
                diagnostics_sink["sent_frame_ids"] = sent_frame_ids
                request_payload = ("recognize", request_id, self._cycle_id, len(images), True)
            self._connection.send(request_payload)

            # 按配置分批发送图片，每批收齐后继续发送下一批。
            for batch_start in range(0, len(images), self.image_batch_size):
                batch = images[batch_start:batch_start + self.image_batch_size]
                for image in batch:
                    frame_id, width, height, channel_count, pixels, metadata = image
                    header = (
                        "preprocessed",
                        frame_id,
                        width,
                        height,
                        channel_count,
                        metadata,
                    )
                    self._connection.send(header)
                    self._connection.send_bytes(pixels)
                    if sent_frame_ids is not None:
                        sent_frame_ids.append(frame_id)

                # 核对当前请求的累计接收数量。
                message = self._receive_worker_message(request_id=request_id)
                self._raise_worker_failure(
                    message, request_id=request_id, phase="execution"
                )
                batch_end = batch_start + len(batch)
                if message != ("received", request_id, batch_end):
                    raise OcrProcessError(f"OCR 图片接收确认不匹配：{message}")

            # 全部图片发完后按原始帧顺序读取周期结果。
            for image in images:
                frame_id = image[0]
                message = self._receive_worker_message(request_id=request_id)
                self._raise_worker_failure(
                    message, request_id=request_id, phase="execution"
                )
                if not isinstance(message, tuple) or len(message) != 4:
                    raise OcrProcessError(f"OCR 子进程返回失败：{message}")
                kind, returned_id, returned_frame_id, result = message
                expected_identity = ("image", request_id, frame_id)
                if (kind, returned_id, returned_frame_id) != expected_identity:
                    raise OcrProcessError(f"OCR 返回请求或帧身份不匹配：{message}")
                results.append(result)

            # 读取可选周期诊断消息和整轮完成响应。
            message = self._receive_worker_message(request_id=request_id)
            self._raise_worker_failure(message, request_id=request_id, phase="execution")
            if (
                diagnostics_sink is not None
                and isinstance(message, tuple)
                and len(message) == 3
                and message[0] == "diagnostics"
            ):
                if message[1] != request_id or not isinstance(message[2], dict):
                    raise OcrProcessError(f"OCR 诊断返回身份或格式不匹配：{message}")
                diagnostics_sink.update(message[2])
                message = self._receive_worker_message(request_id=request_id)
                self._raise_worker_failure(message, request_id=request_id, phase="execution")

            # 核对整轮结果和原始截止时间，再恢复空闲状态。
            with self._lock:
                self._check_deadline()
                self._raise_if_unavailable()
                if message != ("complete", request_id, len(images)):
                    raise OcrProcessError(f"OCR 整轮结果不完整：{message}")
                self._deadline = None
                self._phase = "idle"
                self._machine_id = None
                self._cycle_id = None
            return results
        except OcrAbortedError:
            raise
        except Exception as error:
            self._report_failure(error)
            self._raise_if_unavailable()
        finally:
            self._communication_finished.set()
            self._wake.set()

    def _receive_worker_message(self, *, request_id):
        """接收协议响应，并将期间的 OCR 日志转给现有日志处理器。"""
        while True:
            with self._lock:
                self._raise_if_unavailable()
                self._check_deadline()
            if not self._connection.poll(0.05):
                continue
            message = self._connection.recv()
            if not isinstance(message, tuple) or not message or message[0] != "log":
                return message

            # 核对日志所属请求，再恢复来源、级别和完整周期身份。
            _, returned_id, logger_name, level, message_text = message
            if returned_id != request_id:
                raise OcrProcessError("OCR 日志请求身份不匹配")
            logging.getLogger(logger_name).log(
                level,
                message_text,
                extra={
                    "machine_id": self._machine_id,
                    "cycle_id": self._cycle_id,
                    "process_id": self.process_id,
                    "request_id": request_id,
                },
            )

    def rescan_cycle(
        self,
        machine_id: str,
        cycle_id: str,
        frame_count: int,
        read_frame: Callable[[int], bytes],
        timeout_seconds: float,
    ) -> "RescanResult | None":
        """共用一个 IPC 请求，按批限时执行双方向重扫。

        Args:
            machine_id: 周期所属机台编号。
            cycle_id: 周期编号。
            frame_count: 按采集顺序排列的皮带原图总数。
            read_frame: 通过授权证据入口按索引读取一张原图字节的函数。
            timeout_seconds: 每批读图、双向处理及末批终选的执行期限。

        Returns:
            胜出方向的正式文字和来源帧索引。同分或结果不完整时返回 None。
        """
        from .types import RescanResult

        with self.request(machine_id, cycle_id, timeout_seconds):
            with self._lock:
                if not self._ready:
                    raise RuntimeError("OCR 必须先初始化")
                request_id = self._request_id
                self._communication_finished.clear()
            try:
                self._connection.send(("rescan", request_id, cycle_id, frame_count))
                for start in range(0, frame_count, self.image_batch_size):
                    end = min(start + self.image_batch_size, frame_count)
                    self._send_rescan_frames(request_id, range(start, end), read_frame)
                    if end < frame_count:
                        if self._read_rescan_reply(request_id, "rescan_batch_done") != end:
                            raise OcrProcessError("OCR 重扫批次确认数量不匹配")

                        # 迟到的确认不能延长已过期的批次，末批沿用期限完成终选。
                        with self._lock:
                            self._raise_if_unavailable()
                            self._check_deadline()
                            self._deadline = time.monotonic() + timeout_seconds
                            self._wake.set()
                selection = self._read_rescan_reply(request_id, "rescan_complete")
                # 来源帧将用于留图，拒绝空清单或超出本轮原图的索引。
                if selection is not None and (
                    not isinstance(selection, RescanResult)
                    or not selection.frame_indices
                    or any(type(index) is not int or not 0 <= index < frame_count for index in selection.frame_indices)
                ):
                    raise OcrProcessError("OCR 重扫返回的来源帧索引无效")
            except RescanImageError:
                self._finish_rescan_request()
                raise
            except OcrAbortedError:
                raise
            except Exception as error:
                self._report_failure(error)
                self._raise_if_unavailable()
                raise
            else:
                self._finish_rescan_request()
                return selection
            finally:
                self._communication_finished.set()
                self._wake.set()

    def _send_rescan_frames(self, request_id: int, indices: Iterable[int], read_frame: Callable[[int], bytes]) -> None:
        """装满一批后再发送，读图失败时通知子进程放弃当前周期。"""
        batch = []
        try:
            for index in indices:
                with self._lock:
                    self._raise_if_unavailable()
                    self._check_deadline()
                batch.append(read_frame(index))
        except (OSError, NotFoundError, ForbiddenError, ConflictError, RescanImageError) as error:
            self._connection.send(None)
            self._read_rescan_reply(request_id, "rescan_cancelled")
            raise RescanImageError(f"第 {index + 1} 张证据图片读取失败：{error}") from error
        self._connection.send(tuple(batch))

    def _read_rescan_reply(self, request_id, expected):
        """区分证据解码错误、正常批次应答和应终止任务的 OCR 故障。"""
        message = self._receive_worker_message(request_id=request_id)
        self._raise_worker_failure(message, request_id=request_id, phase="execution")
        if not isinstance(message, tuple) or len(message) != 3 or message[1] != request_id:
            raise OcrProcessError("OCR 重扫返回请求身份或格式不匹配")
        event, _, payload = message
        if event == "rescan_image_error":
            raise RescanImageError(payload)
        if event != expected:
            raise OcrProcessError(f"OCR 重扫应答阶段不匹配：{event}")
        return payload

    def _finish_rescan_request(self) -> None:
        """子进程确认当前周期结束后恢复空闲状态。"""
        with self._lock:
            self._check_deadline()
            self._raise_if_unavailable()
            self._request_active = False
            self._deadline = None
            self._phase = "idle"
            self._machine_id = None
            self._cycle_id = None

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
            cycle_id=self._cycle_id,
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
        """请求停止 OCR，并在清理期限内等待监督线程结束。

        Args:
            无外部参数。

        Returns:
            None  # 子进程、通信和监督线程已结束，否则抛出清理错误
        """
        # 请求停止 OCR，已有清理错误时直接返回该错误。
        self.request_abort()
        if self.cleanup_error is not None:
            raise self.cleanup_error
        cleanup_deadline = time.monotonic() + CLEANUP_TIMEOUT_SECONDS
        with self._lock:
            supervisor = self._supervisor
        # 没有监督线程时直接等待实际调用线程结束。
        if supervisor is None:
            operation = self.operation
            if operation is not None:
                operation.thread.join(max(0, cleanup_deadline - time.monotonic()))
                if operation.thread.is_alive():
                    self.cleanup_error = RuntimeError("OCR 实际调用未在清理期限内结束")
                    raise self.cleanup_error
            return
        # 等待监督线程退出并检查清理结果。
        supervisor.join(CLEANUP_TIMEOUT_SECONDS + 0.5)
        if self.cleanup_error is not None:
            raise self.cleanup_error
        if supervisor.is_alive():
            raise RuntimeError("OCR 监督线程未在清理期限内退出")

    async def close_async(self):
        """异步等待 OCR 自有线程在清理期限内退出。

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
        """优先抛出已保存的原始故障，再检查主动停止请求。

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
        """检查当前请求是否超过预先记录的截止时间。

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
                cycle_id=self._cycle_id,
                timed_out=True,
            )
            self._report_failure(error)
            raise self.failure or error

    def _report_failure(self, error):
        """保存首次 OCR 故障，并通过回调通知系统运行流程。

        Args:
            error: 原始进程或通信异常。

        Returns:
            None  # 首次故障已保存，重复故障不再通知
        """
        # 保存首次故障的周期编号、阶段和原始堆栈。
        with self._lock:
            if self.failure is not None or self._abort.is_set():
                return
            phase = error.phase if isinstance(error, OcrProcessError) and error.phase else self._phase

            # 将故障原因中的阶段名称转换为中文。
            phase_name = {
                "initialization": "初始化",
                "execution": "执行",
                "idle": "空闲",
            }[phase]

            # 优先保留子进程堆栈，否则记录父进程捕获的异常堆栈。
            traceback_text = error.traceback_text if isinstance(error, OcrProcessError) else None
            if traceback_text is None:
                traceback_text = format_exception_traceback(error)

            # 异常没有文本时使用类型名称作为故障原因。
            reason = str(error) or type(error).__name__
            self.failure = OcrProcessError(
                f"OCR {phase_name}故障：{reason}",
                phase=phase,
                machine_id=self._machine_id,
                cycle_id=self._cycle_id,
                timed_out=isinstance(error, OcrProcessError) and error.timed_out,
                traceback_text=traceback_text,
            )
            failure = self.failure
            callback = self.on_failure

        # 唤醒监督线程并通知系统故障入口。
        self._wake.set()
        if callback is not None:
            try:
                callback(failure)
            except Exception:
                logger.exception("投递 OCR 系统故障失败")

    def _supervise(self):
        """启动 OCR 子进程，检查运行期限，并在退出时释放进程资源。

        Args:
            无外部参数。

        Returns:
            None  # 回收结果保存在 cleanup_error 中
        """
        process = None
        child_connection = None
        job = None
        try:
            # 使用 spawn 创建 OCR 子进程和通信管道。
            self._raise_if_unavailable()
            context = multiprocessing.get_context("spawn")
            self._connection, child_connection = context.Pipe()
            process = context.Process(target=self.worker, args=(child_connection, self.config_path), name="belt-ocr")
            self._process = process
            process.start()
            self.process_id = process.pid
            child_connection.close()
            child_connection = None
            logger.debug("Worker已启动，PID=%s", self.process_id)

            # 先将子进程加入 Windows Job，避免父进程退出后遗留 OCR 进程。
            if os.name == "nt":
                job = create_windows_job(process.sentinel)
                self._job = job

            # 通知子进程开始加载模型。
            self._raise_if_unavailable()
            self._connection.send(("start",))
            self._transport_ready.set()

            # 持续检查请求超时和子进程意外退出。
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
            # 设置本次资源清理的截止时间并唤醒初始化等待。
            cleanup_deadline = time.monotonic() + CLEANUP_TIMEOUT_SECONDS
            self._transport_ready.set()
            try:
                # 关闭 Windows Job，终止其中的 OCR 子进程。
                if job is not None:
                    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
                    if not kernel.CloseHandle(job):
                        self.cleanup_error = ctypes.WinError(ctypes.get_last_error())
                        logger.error("关闭 OCR Job 失败：%s", self.cleanup_error)
                    else:
                        self._job = None

                # 终止仍未退出的子进程，使阻塞的发送和接收结束。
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
                    # 通信超时后仍由当前线程等待结束，避免其他线程提前关闭句柄。
                    self._communication_finished.wait()

                # 等待实际 OCR 调用结束后释放迟到结果。
                operation = self.operation
                if operation is not None and not operation.finished.wait(max(0, cleanup_deadline - time.monotonic())):
                    self.cleanup_error = self.cleanup_error or RuntimeError("OCR 实际调用未在清理期限内结束")
                    operation.finished.wait()
                if operation is not None:
                    operation.thread.join(CLEANUP_TIMEOUT_SECONDS)
                    if operation.thread.is_alive():
                        raise RuntimeError("OCR 实际调用线程尚未退出")
                    operation.result = None

                # 关闭通信管道和已退出进程的句柄。
                if self._connection is not None:
                    self._connection.close()
                if process is not None and process.pid is not None:
                    process.close()
                    self._process = None
            except Exception as error:
                self.cleanup_error = error
                logger.exception("OCR 资源清理失败")
            finally:
                # 关闭启动失败时残留的子进程管道并通知清理结束。
                if child_connection is not None:
                    child_connection.close()
                self._closed.set()
