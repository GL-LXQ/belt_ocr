"""在线程安全队列中执行各周期图片初筛，并限制保留图片的内存。"""

import asyncio
import logging
import queue
import threading
import time
from collections.abc import Callable

from src.camera.hikrobot_sdk import CameraFrame
from src.config_util import DEFAULT_CAMERA_REGION, DEFAULT_QUALIFIED_FRAME_COUNT, DisplacementFilterConfig
from src.exceptions import OCRProcessingError, OcrAbortedError
from src.models import Cycle, CycleFrame
from src.ocr_pipeline.displacement_filter import CycleDisplacementFilter
from src.ocr_pipeline.types import PreparedROIFrame
from src.text_recognizer import FrameProcessingStats, TextRecognizer


logger = logging.getLogger(__name__)


class FrameMemoryBudget:
    """按字节统计各机器尚未释放的相机图片，初筛引用共用这份预算。"""

    def __init__(self, limit_bytes: int) -> None:
        self.limit_bytes = limit_bytes
        self._used_bytes = 0
        self._lock = threading.Lock()

    @property
    def used_bytes(self) -> int:
        """读取当前已登记的图片字节数。"""
        with self._lock:
            return self._used_bytes

    def reserve(self, byte_count: int) -> None:
        """登记图片内存，超过总预算时报告图片处理错误。"""
        with self._lock:
            if self._used_bytes + byte_count > self.limit_bytes:
                raise OCRProcessingError(
                    "图片内存预算不足，"
                    f"已使用{self._used_bytes}字节，新增{byte_count}字节，"
                    f"上限{self.limit_bytes}字节"
                )
            self._used_bytes += byte_count

    def release(self, byte_count: int) -> None:
        """归还已释放图片的内存计数。"""
        with self._lock:
            self._used_bytes -= byte_count


class FrameScreeningContext:
    """保存一轮采集的图片、初筛状态和线程完成通知。"""

    def __init__(
        self,
        cycle: Cycle,
        on_failure: Callable,
        on_qualified_limit: Callable | None = None,
        qualified_frame_count: int = DEFAULT_QUALIFIED_FRAME_COUNT,
        sensor_roi_y: int = DEFAULT_CAMERA_REGION[1],
        *,
        collect_debug: bool = False,
    ) -> None:
        # 固定本轮身份和所属事件循环。
        self.cycle_id = cycle.cycle_id
        self.capture_id = cycle.capture_id
        self.camera_serial = cycle.camera_serial
        self._loop = asyncio.get_running_loop()
        self.completion = self._loop.create_future()

        # 固定本轮用于停拍的目标主力图数、传感器行偏移和调试采集开关。
        self.qualified_frame_count = qualified_frame_count
        self.sensor_roi_y = sensor_roi_y
        self.collect_debug = collect_debug
        self._displacement_filter: CycleDisplacementFilter | None = None

        # 保存本轮统计、错误和采集结束时的积压数量。
        self.stats = FrameProcessingStats(raw_frame_count=0)
        self.error: OCRProcessingError | None = None
        self.cancelled = False
        self.pending_at_capture_end = 0
        self.screening_elapsed_ms = 0.0
        self.capture_finished_at: float | None = None
        self.screening_finished_at: float | None = None

        # 按采集序号保留图片、初筛结果和可选调试明细。
        self._raw_frames: dict[int, CameraFrame] = {}
        self._cycle_frames: dict[int, CycleFrame] = {}
        self._qualified_roi_frames: dict[int, PreparedROIFrame] = {}
        self._frame_debug_records: dict[int, dict] = {}
        self._reserved_bytes = 0

        # 保存线程间交接状态和首次失败回调。
        self._lock = threading.Lock()
        self._pending_count = 0
        self._input_closed = False
        self._completion_scheduled = False
        self._on_failure: Callable | None = on_failure
        self._on_qualified_limit = on_qualified_limit

    def finish_capture(self) -> None:
        """关闭本轮输入，记录采集结束时尚未完成初筛的图片数量。"""
        with self._lock:
            if self.capture_finished_at is None:
                self.capture_finished_at = time.monotonic()
                self.pending_at_capture_end = self._pending_count
            self._input_closed = True
            self._schedule_completion_locked()

    def cancel(self) -> None:
        """关闭本轮输入，跳过尚未开始的初筛并等待在途任务收尾。"""
        with self._lock:
            self.cancelled = True
            self._input_closed = True
            self._schedule_completion_locked()
            displacement_filter = self._displacement_filter

        # 唤醒相邻帧排序中的等待线程。
        if displacement_filter is not None:
            displacement_filter.cancel()

    def _schedule_completion_locked(self) -> None:
        """在输入关闭且全部任务回收后通知所属事件循环。"""
        if (
            self._input_closed
            and self._pending_count == 0
            and not self._completion_scheduled
        ):
            self._completion_scheduled = True
            self.screening_finished_at = time.monotonic()
            self._loop.call_soon_threadsafe(self._complete)

    def _complete(self) -> None:
        """完成本轮通知，错误保留在上下文中。"""
        if not self.completion.done():
            self.completion.set_result(None)

    async def wait_finished(self) -> tuple[
        tuple[CycleFrame, ...],
        list[tuple[int, PreparedROIFrame]],
        FrameProcessingStats,
    ]:
        """等待本轮全部任务结束，并按原采集顺序返回初筛结果。

        Args:
            无外部参数。

        Returns:
            全部周期帧、带采集序号的合格 ROI 和累计处理统计。
        """
        # 等待方取消时保留本轮完成通知。
        await asyncio.shield(self.completion)
        with self._lock:
            if self.error is not None:
                raise self.error
            if self.cancelled:
                raise OcrAbortedError(f"图片初筛已取消 cycle_id={self.cycle_id}")

            # 按提交序号整理结果，不采用后台完成顺序。
            cycle_frames = tuple(
                self._cycle_frames[index] for index in sorted(self._cycle_frames)
            )
            qualified_roi_frames = sorted(self._qualified_roi_frames.items())
            return (
                cycle_frames,
                qualified_roi_frames,
                self.stats,
            )

    def get_debug_records(self) -> dict[int, dict]:
        """按采集序号返回本轮已记录的逐帧初筛调试明细。"""
        with self._lock:
            return {
                index: self._frame_debug_records[index]
                for index in sorted(self._frame_debug_records)
            }


class FrameScreeningWorker:
    """使用独立固定线程和有界图片队列执行单台机器的初筛。"""

    def __init__(
        self,
        recognizer: TextRecognizer,
        machine_id: str,
        worker_count: int,
        queue_capacity: int,
        memory_budget: FrameMemoryBudget,
    ) -> None:
        # 保存初筛依赖和本机资源上限。
        self.recognizer = recognizer
        self.machine_id = machine_id
        self.worker_count = worker_count
        self.memory_budget = memory_budget
        self.queue: queue.Queue = queue.Queue(maxsize=queue_capacity)

        # 登记本机上下文和首轮启动时建立的固定线程。
        self._contexts: dict[str, FrameScreeningContext] = {}
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._closed = False

    def begin_cycle(
        self,
        cycle: Cycle,
        on_failure: Callable,
        on_qualified_limit: Callable | None = None,
        qualified_frame_count: int = DEFAULT_QUALIFIED_FRAME_COUNT,
        *,
        sensor_roi_y: int = DEFAULT_CAMERA_REGION[1],
        displacement_config: DisplacementFilterConfig | None = None,
        collect_debug: bool = False,
    ) -> FrameScreeningContext:
        """登记本轮上下文，首轮启动时建立固定初筛线程。

        Args:
            cycle: 本轮业务身份和相机信息。
            on_failure: 首次失败时停止所属采集的线程安全回调。
            on_qualified_limit: 主力图达到目标数量时停止所属采集的线程安全回调。
            qualified_frame_count: 本轮目标主力图数。
            sensor_roi_y: 本机采集 ROI 在传感器上的起始行。
            displacement_config: 本机本次监测的位移参数。
            collect_debug: 是否在初筛期间收集逐帧调试明细。

        Returns:
            本轮独立的初筛上下文。
        """
        context = FrameScreeningContext(
            cycle,
            on_failure,
            on_qualified_limit,
            qualified_frame_count,
            sensor_roi_y=sensor_roi_y,
            collect_debug=collect_debug,
        )
        with self._lock:
            if self._closed:
                raise OCRProcessingError("图片初筛服务已经停止")
            self._contexts[context.cycle_id] = context
            reset_displacement_filter = getattr(self.recognizer, "reset_displacement_filter", None)
            if callable(reset_displacement_filter):
                context._displacement_filter = reset_displacement_filter(
                    context.cycle_id,
                    context.camera_serial,
                    displacement_config=displacement_config,
                    ordered=True,
                )

            # 在周期启动线程建立固定工作线程。
            if not self._threads:
                for worker_index in range(self.worker_count):
                    thread = threading.Thread(
                        target=self._run_screening,
                        name=f"frame-screening-{self.machine_id}-{worker_index}",
                    )
                    thread.start()
                    self._threads.append(thread)
        return context

    def submit_frame(
        self,
        context: FrameScreeningContext,
        frame: CameraFrame,
        frame_index: int,
    ) -> None:
        """非阻塞交接一张独立相机图片，交接失败时终止所属周期。

        Args:
            context: 图片所属的初筛上下文。
            frame: 已复制并脱离 SDK Buffer 的图片。
            frame_index: 本轮从 1 开始的采集序号。

        Returns:
            None，图片已进入独立交接队列。
        """
        try:
            with self._lock:
                if self._closed:
                    raise OCRProcessingError("图片初筛服务已经停止")

                with context._lock:
                    # 已取消周期不再接收迟到图片。
                    if context.cancelled:
                        return
                    if context.error is not None:
                        raise context.error
                    if context._input_closed:
                        raise OCRProcessingError("本轮图片初筛输入已经关闭")

                    # 登记原始图片内存和本轮待处理数量。
                    byte_count = len(frame.image_bytes)
                    self.memory_budget.reserve(byte_count)
                    context._reserved_bytes += byte_count
                    context._raw_frames[frame_index] = frame
                    context._pending_count += 1

                    # 队列满时撤回本次交接，不等待后台腾出空位。
                    try:
                        self.queue.put_nowait((context, frame, frame_index))
                    except queue.Full as error:
                        context._pending_count -= 1
                        del context._raw_frames[frame_index]
                        context._reserved_bytes -= byte_count
                        self.memory_budget.release(byte_count)
                        raise OCRProcessingError("图片初筛交接队列已满") from error
                    context.stats.raw_frame_count += 1
        except Exception as error:
            # 将交接失败固定到图片所属周期，并通知停止本轮采集。
            processing_error = self._record_failure(
                context, error, f"{context.capture_id}-{frame.frame_number}"
            )
            raise processing_error

    def _record_failure(
        self,
        context: FrameScreeningContext,
        error: Exception,
        frame_id: str,
    ) -> OCRProcessingError:
        """保存本轮首个初筛异常并通知所属采集停止。"""
        processing_error = OCRProcessingError(
            f"图片初筛失败 frame_id={frame_id}：{error}"
        )
        processing_error.__cause__ = error

        # 在短锁内保存首因并关闭本轮输入。
        with context._lock:
            first_failure = context.error is None
            if first_failure:
                context.error = processing_error
                context._input_closed = True
            processing_error = context.error
            callback = context._on_failure if first_failure else None
            displacement_filter = context._displacement_filter if first_failure else None
            context._schedule_completion_locked()

        # 失败回调只操作源周期，不占用上下文锁。
        if first_failure:
            if displacement_filter is not None:
                displacement_filter.cancel()
            logger.error(
                "图片初筛失败 machine_id=%s cycle_id=%s，原因：%s",
                self.machine_id,
                context.cycle_id,
                processing_error,
            )
        if callback is not None:
            try:
                callback(processing_error)
            except Exception:
                logger.exception(
                    "图片初筛停止通知失败 machine_id=%s cycle_id=%s",
                    self.machine_id,
                    context.cycle_id,
                )
        return processing_error

    def _run_screening(self) -> None:
        """持续读取独立队列，执行初筛并回收本轮待处理计数。"""
        while not self._stopping.is_set() or not self.queue.empty():
            try:
                task = self.queue.get(timeout=0.05)
            except queue.Empty:
                continue
            context, frame, frame_index = task

            # 处理图片后清空线程局部引用，再通知本轮任务完成。
            try:
                self._screen_frame(context, frame, frame_index)
            finally:
                frame = None
                task = None
                with context._lock:
                    context._pending_count -= 1
                    context._schedule_completion_locked()
                context = None
                self.queue.task_done()

    def _screen_frame(
        self,
        context: FrameScreeningContext,
        frame: CameraFrame,
        frame_index: int,
    ) -> None:
        """完成一张图片的周期信息整理、初筛和独立统计归并。"""
        with context._lock:
            if context.cancelled or context.error is not None:
                return
        stats = FrameProcessingStats(raw_frame_count=1)
        screening_started_at = time.perf_counter()

        # 在线程锁外整理周期帧并复用原有初筛规则。
        debug_record = {} if context.collect_debug else None
        try:
            cycle_frame = self.recognizer.create_cycle_frame(
                context.cycle_id,
                context.capture_id,
                context.camera_serial,
                frame,
                sensor_roi_y=context.sensor_roi_y,
            )
            if debug_record is None:
                prepared_roi_frame = self.recognizer._filter_frame_for_ocr(
                    cycle_frame,
                    frame_index,
                    stats,
                )
            else:
                prepared_roi_frame = self.recognizer._filter_frame_for_ocr(
                    cycle_frame,
                    frame_index,
                    stats,
                    debug_record=debug_record,
                )
            elapsed_ms = (time.perf_counter() - screening_started_at) * 1000

            # 按序保存初筛结果，合格 ROI 共用已登记的原始像素。
            limit_callback = None
            with context._lock:
                if not context.cancelled and context.error is None:
                    if prepared_roi_frame is not None:
                        context._qualified_roi_frames[frame_index] = prepared_roi_frame
                        if prepared_roi_frame.is_primary:
                            context.stats.primary_frame_count += 1
                            if context.stats.primary_frame_count == context.qualified_frame_count:
                                limit_callback = context._on_qualified_limit
                    context._cycle_frames[frame_index] = cycle_frame
                    if debug_record is not None:
                        context._frame_debug_records[frame_index] = debug_record

            # 主力图满额后只通知所属采集，继续完成已经交接的图片。
            if limit_callback is not None:
                limit_callback()
        except OcrAbortedError:
            # 周期取消或已有首因时结束等待中的初筛。
            elapsed_ms = (time.perf_counter() - screening_started_at) * 1000
        except Exception as error:
            elapsed_ms = (time.perf_counter() - screening_started_at) * 1000
            self._record_failure(
                context, error, f"{context.capture_id}-{frame.frame_number}"
            )
        finally:
            # 归并各线程独立统计和本轮实际初筛耗时。
            with context._lock:
                context.screening_elapsed_ms += elapsed_ms
                context.stats.roi_frame_count += stats.roi_frame_count
                context.stats.no_text_remaining_count += stats.no_text_remaining_count
                context.stats.edge_remaining_count += stats.edge_remaining_count
                context.stats.displacement_remaining_count += stats.displacement_remaining_count
                context.stats.roi_elapsed_ms += stats.roi_elapsed_ms
                context.stats.no_text_elapsed_ms += stats.no_text_elapsed_ms
                context.stats.edge_elapsed_ms += stats.edge_elapsed_ms

    def retain_evidence_frames(
        self, context: FrameScreeningContext, selected_frames: tuple[CycleFrame, ...]
    ) -> None:
        """OCR 完成后释放证据以外的原图和预算。

        Args:
            context: 已完成初筛的周期上下文。
            selected_frames: 本轮要保存的正式字证据帧或复核证据帧。

        Returns:
            None，剩余证据预算由周期回收时归还。
        """
        selected_ids = {id(frame) for frame in selected_frames}
        with context._lock:
            # 周期帧已引用证据原图，初筛原图表和 ROI 视图都可清空。
            context._raw_frames.clear()
            context._qualified_roi_frames.clear()
            context._cycle_frames = {
                index: frame for index, frame in context._cycle_frames.items() if id(frame) in selected_ids
            }
            retained_bytes = sum(len(frame.camera_frame.image_bytes) for frame in context._cycle_frames.values())
            released_bytes = context._reserved_bytes - retained_bytes
            context._reserved_bytes = retained_bytes
            self.memory_budget.release(released_bytes)

    def release_context(self, context: FrameScreeningContext) -> None:
        """释放已结束周期的图片引用并归还全局内存预算。

        Args:
            context: 输入已关闭且没有在途任务的初筛上下文。

        Returns:
            None，本轮不再占用图片内存和本机上下文位置。
        """
        with self._lock:
            with context._lock:
                if not context._input_closed or context._pending_count:
                    raise RuntimeError("图片初筛尚未完成，不能释放本轮资源")

                # 在短锁内摘除本轮图片、错误和回调引用。
                raw_frames = context._raw_frames
                cycle_frames = context._cycle_frames
                qualified_roi_frames = context._qualified_roi_frames
                frame_debug_records = context._frame_debug_records
                error = context.error
                reserved_bytes = context._reserved_bytes
                context._raw_frames = {}
                context._cycle_frames = {}
                context._qualified_roi_frames = {}
                context._frame_debug_records = {}
                context.error = None
                context._on_failure = None
                context._on_qualified_limit = None
                context._displacement_filter = None
                context._reserved_bytes = 0
            self._contexts.pop(context.cycle_id, None)
            release_displacement_filter = getattr(self.recognizer, "release_displacement_filter", None)
            if callable(release_displacement_filter):
                release_displacement_filter(context.cycle_id, context.camera_serial)

        # 在锁外清空图片和异常栈帧，再归还本轮预算。
        raw_frames.clear()
        cycle_frames.clear()
        qualified_roi_frames.clear()
        frame_debug_records.clear()
        pending_errors = [error] if error is not None else []
        seen_error_identifiers = set()
        while pending_errors:
            retained_error = pending_errors.pop()
            if id(retained_error) in seen_error_identifiers:
                continue
            seen_error_identifiers.add(id(retained_error))
            retained_error.__traceback__ = None
            for linked_error in (
                retained_error.__cause__,
                retained_error.__context__,
            ):
                if linked_error is not None:
                    pending_errors.append(linked_error)
        self.memory_budget.release(reserved_bytes)

    def close(self) -> None:
        """取消所有未释放周期，排空图片队列并等待固定线程退出。

        Args:
            无外部参数。

        Returns:
            None，全部线程、排队图片和已登记预算均已释放。
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            contexts = tuple(self._contexts.values())
            threads = tuple(self._threads)

        # 取消各轮后续初筛，并唤醒空闲线程退出。
        for context in contexts:
            context.cancel()
        self._stopping.set()
        for thread in threads:
            thread.join()

        # 在线程全部结束后释放各轮图片及预算。
        for context in contexts:
            self.release_context(context)
