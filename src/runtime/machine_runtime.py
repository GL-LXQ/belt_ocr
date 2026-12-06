"""定义单台机器运行时实例及其事件处理流程。"""

import asyncio
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from functools import partial
from itertools import count
from uuid import uuid4

import numpy as np

from src.logging_config import format_exception_traceback, summarize_log_reason
from src.camera.camera import Camera, CaptureTask
from src.config_util import MachineConfig, AppConfig
from src.debug.cycle_debug_report import CycleDebugReportWriter, submit_machine_cycle_debug_report
from src.frequency_adapter import FrequencyAdapter, FrequencyReading, FrequencySnapshot
from src.frame_screening import FrameScreeningContext, FrameScreeningWorker
from src.evidence_storage import (
    FREQUENCY_IMAGE_PATH,
    cleanup_evidence_write,
    save_evidence_images,
)
from src.enums import (
    EventType,
    FrequencyMode,
    FrequencyState,
    MachineOverallStatus,
    OCRState,
    ProgressStage,
    ProgressStatus,
    CycleState,
)
from src.camera.hikrobot_sdk import CameraFrame
from src.exceptions import (
    CommitIntegrityConflictError,
    EvidenceWriteError,
    ImageEncodingError,
    MonthSchemaError,
    MvsError,
    OCRProcessingError,
    OcrAbortedError,
    OcrProcessError,
)
from src.models import Cycle, CycleFrame, FrequencyMeasurement, RuntimeEvent, PublishEvent
from src.async_utils import run_blocking_operation
from src.text_recognizer import FrameProcessingStats, TextRecognizer
from src.database import Database
from src.repo.cycle_record_repo import CycleRecord, get_local_finish_date


logger = logging.getLogger(__name__)
timing_logger = logging.getLogger("cycle.timing")


@dataclass
class CycleContext:
    """保存一轮现场与后台处理的运行资源。"""

    cycle: Cycle  # 本轮业务状态
    capture_task: CaptureTask | None = None  # 本轮现场采集
    capture_workflow_task: asyncio.Task | None = None  # 本轮相机采集流程任务
    recognition_task: asyncio.Task | None = None  # 本轮 OCR 任务
    result_storage_task: asyncio.Task | None = None  # 本轮正式结果保存
    failure_audit_task: asyncio.Task | None = None  # 本轮失败记录保存任务
    frequency_image: np.ndarray | None = field(default=None, repr=False)  # 最终读数确认帧或收尾快照
    deadline_tasks: dict[EventType, asyncio.Task] = field(default_factory=dict)  # 本轮超时
    capture_result_pending: bool = False  # 相机帧结果尚未消费或丢弃
    ocr_result_pending: bool = False  # 识别结果中的帧尚未消费或丢弃
    ocr_failure: OcrProcessError | None = None  # 已接收的源周期 OCR 故障
    failure_traceback_text: str | None = None  # 本轮尚未保存的异常堆栈
    frame_screening: FrameScreeningContext | None = None  # 本轮后台初筛与图片占用


class MachineRuntime:
    def __init__(
        self,
        machine_config: MachineConfig,
        config: AppConfig,
        camera: Camera,
        frequency_adapter: FrequencyAdapter,
        text_recognizer: TextRecognizer,
        database: Database,
        publish_event: PublishEvent,
        notify_cycle_progress: Callable[[str, str, ProgressStage, ProgressStatus], None]
        | None,
        on_system_failure: Callable[[Exception], None],
        state_changed: asyncio.Event,
        notify_camera_state: Callable[[str, str, str], None] | None = None,
        notify_ocr_result: Callable[[str, str, tuple[str, ...]], None] | None = None,
        notify_onsite_phase_closed: Callable[[str, str], None] | None = None,
        notify_machine_status: Callable[[str, str], None] | None = None,
        notify_machine_warning: Callable[[str, str], None] | None = None,
        notify_cycle_finished: Callable[[Cycle], None] | None = None,
        frame_screening_worker: FrameScreeningWorker | None = None,
        is_system_stopping: Callable[[], bool] | None = None,
        cycle_debug_writer: CycleDebugReportWriter | None = None,
        stop_all_starts: Callable[[], None] | None = None,
    ) -> None:
        """初始化单台机器运行时及其业务依赖。

        Args:
            machine_config: 机器身份配置。
            config: 采集、超时和存储配置。
            camera: 当前机器的相机适配器。
            frequency_adapter: 当前机器的频率接收适配器。
            text_recognizer: 系统共享的 OCR 处理器。
            database: 数据库访问对象。
            publish_event: 业务事件发送入口。
            notify_cycle_progress: 可选进度通知函数，接收机器编号、周期编号、处理阶段和阶段状态。
            on_system_failure: 系统故障回调，把后台任务异常交给运行时处理。
            state_changed: 周期状态变化通知。
            notify_camera_state: 可选相机状态通知函数，接收机器编号、状态和原因。
            notify_ocr_result: 可选文字通知函数，接收机器编号、周期编号、正式识别文字。
            notify_onsite_phase_closed: 可选进入现场关闭处理的通知函数，接收机器编号和周期编号。
            notify_machine_warning: 可选机器运行告警，接收机器编号和说明。
            notify_cycle_finished: 可选周期结束通知，在资源释放后发送 Cycle 业务对象。
            notify_machine_status: 可选机器整体状态通知函数，接收机器编号和
                online、offline 或 fault。
            frame_screening_worker: 本机独立的后台初筛工作线程。
            is_system_stopping: 可选系统停止状态查询，用于取消未完成的周期耗时统计。
            cycle_debug_writer: 可选周期调试报告异步写入器。
            stop_all_starts: 系统级存储故障时同步禁止各机开新周期，独立运行时只关闭本机。

        Returns:
            返回示例：
                None  # 本机事件队列、当前周期和后台任务引用已初始化
        """
        # 保存机器配置和公共运行配置。
        self.machine_config = machine_config
        self.config = config

        # 保存本机相机和频率适配器。
        self.camera = camera
        self.frequency_adapter = frequency_adapter

        # 保存共享 OCR 识别器、调试写入器、数据库和事件发送入口。
        self.text_recognizer = text_recognizer
        self.frame_screening_worker = frame_screening_worker
        self.cycle_debug_writer = cycle_debug_writer
        self.database = database
        self.publish_event = publish_event

        # 保存界面通知回调。
        self.notify_camera_state = notify_camera_state
        self.notify_cycle_progress = notify_cycle_progress
        self.notify_ocr_result = notify_ocr_result
        self.notify_onsite_phase_closed = notify_onsite_phase_closed
        self.notify_machine_status = notify_machine_status
        self.notify_machine_warning = notify_machine_warning
        self.notify_cycle_finished = notify_cycle_finished

        # 保存系统故障回调和状态变化通知。
        self.on_system_failure = on_system_failure
        self.stop_all_starts = stop_all_starts or self.stop_accepting_starts
        self.state_changed = state_changed
        self.is_system_stopping = is_system_stopping

        # 保存已经成功写入周期异常记录的系统错误。
        self.audited_system_error: Exception | None = None

        # 创建本机事件队列，事件按进入顺序处理。
        self.queue: asyncio.Queue[RuntimeEvent] = asyncio.Queue(
            config.event_queue_capacity
        )
        self._signal_sequence = count(1)
        self._last_close_sequence = 0
        self._last_close_at: float | None = None

        # 登记唯一现场周期和所有未完整回收的后台周期。
        self.active_cycle_id: str | None = None
        self.frequency_tail_cycle_id: str | None = None  # 正在等待频率收尾的周期
        self.cycle_contexts: dict[str, CycleContext] = {}
        self.waiting_cycle_reset = False
        self.pending_reset_cycle_id: str | None = None  # 等待真实 CLOSE 复位的中断周期

        # 保存已正常停流、等待下一周期启动条件恢复的原周期。
        self.pending_cycle_timing: Cycle | None = None

        # 保存本次运行是否继续受理启动事件。
        self.accepting_starts = True

        # 保存机器故障和初始化状态。
        self.machine_failure_reason: str | None = None
        self.initialized = False

        # 保存本轮监测的事件队列故障状态。
        self.event_queue_failed = False

        # 保存独立后台异常审计任务。
        self.background_audit_tasks: set[asyncio.Task] = set()

    def enqueue_event(self, event: RuntimeEvent) -> None:
        """按本机顺序入队，CLOSE 成功入队后立即通知所属采集。

        Args:
            event: 已记录接收时间的业务事件。

        Returns:
            None。队列已满时由调用方处理 QueueFull。
        """
        if event.event_type in (EventType.MACHINE_STARTED, EventType.MACHINE_CLOSED):
            event = replace(event, signal_sequence=next(self._signal_sequence))
        self.queue.put_nowait(event)
        if event.event_type != EventType.MACHINE_CLOSED:
            return

        # 无周期号的 CLOSE 同时截止此前排队的 START，定向 CLOSE 只影响匹配的现场周期。
        if event.cycle_id is None:
            self._last_close_sequence = event.signal_sequence
            self._last_close_at = event.received_monotonic
        elif event.cycle_id != self.active_cycle_id:
            return

        context = self.cycle_contexts.get(self.active_cycle_id)
        if context is not None and context.capture_task is not None:
            context.capture_task.stop_at_close(event.received_monotonic)

    @property
    def active_cycle(self) -> Cycle | None:
        """取得当前占用现场的周期。

        Args:
            无外部参数。

        Returns:
            返回示例：
                cycle  # 占用现场的业务周期
                None  # 现场空闲，后台周期仍可存在
        """
        cycle_context = self.cycle_contexts.get(self.active_cycle_id)
        return cycle_context.cycle if cycle_context is not None else None

    @property
    def overall_status(self) -> MachineOverallStatus:
        """返回当前机器用于实时监测展示的整体状态。

        Args:
            无外部参数。

        Returns:
            返回示例：
                MachineOverallStatus.OFFLINE  # 尚未初始化或相机不可用
                MachineOverallStatus.FAULT  # 初始化后已登记机器故障
                MachineOverallStatus.ONLINE  # 初始化后相机可用且没有机器故障
        """
        # 未初始化或已释放资源的机器显示离线。
        if not self.initialized:
            return MachineOverallStatus.OFFLINE

        # 已登记机器级故障的机器显示故障。
        if self.machine_failure_reason is not None:
            return MachineOverallStatus.FAULT

        # 尚未建立可用相机连接的机器显示离线。
        if not self.camera.available:
            return MachineOverallStatus.OFFLINE

        return MachineOverallStatus.ONLINE

    def notify_overall_status(self) -> None:
        """把当前机器整体状态发送给界面。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 已发送整体状态，未配置通知时直接返回
        """
        # 未配置界面通知时跳过发送。
        if self.notify_machine_status is None:
            return

        # 发送机器编号和当前整体状态。
        self.notify_machine_status(
            self.machine_config.machine_id,
            self.overall_status.value,
        )

    async def listen_events(self) -> None:
        """持续监听本机事件队列，按顺序处理事件并反馈处理结果。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 持续运行直到任务被取消
        """
        while True:
            # 等待本机的下一个事件。
            event = await self.queue.get()
            try:
                # 队列故障后逐条释放积压事件，取消对应回执。
                if self.event_queue_failed:
                    self.discard_event_payload(event)
                    if event.acknowledgement is not None:
                        event.acknowledgement.cancel()
                else:
                    try:
                        # 处理当前事件。
                        affected_cycle_id = await self.process_event(event)
                    finally:
                        # 清除当前事件的图片占用标志。
                        self.discard_event_payload(event)

                    # 通知等待方本次事件已处理完成。
                    if event.acknowledgement is not None:
                        if not event.acknowledgement.done():
                            event.acknowledgement.set_result(affected_cycle_id)
            except asyncio.CancelledError:
                # 取消正在处理的事件回执。
                if event.acknowledgement is not None and not event.acknowledgement.done():
                    event.acknowledgement.cancel()
                raise
            except Exception as error:
                # 将处理异常返回给等待方并继续抛出。
                if event.acknowledgement is not None and not event.acknowledgement.done():
                    event.acknowledgement.set_exception(error)
                raise
            finally:
                # 通知运行状态发生变化，并标记当前事件已经处理完成。
                self.state_changed.set()
                self.queue.task_done()

                # 清空当前事件引用。
                event = None

            # 积压载荷释放后，由本机 worker 完成故障周期收尾。
            if self.event_queue_failed and self.queue.empty():
                await self.finish_event_queue_failure()

    async def finish_event_queue_failure(self) -> None:
        """将队列故障机器的运行中周期结算为失败并关闭现场。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 现场已关闭，失败审计和已开始的正式保存继续收尾
        """
        # 固定本次需要收尾的周期集合。
        contexts = tuple(self.cycle_contexts.values())
        failure_reason = f"机器事件队列已满 machine_id={self.machine_config.machine_id}"

        # 关闭现场计时和频率归属。
        if self.active_cycle_id is not None:
            active_context = self.cycle_contexts[self.active_cycle_id]
            if active_context.cycle.capture_stop_time is None:
                self.begin_onsite_close(active_context, True, None, failure_reason)

        # 只结算仍在运行的周期，已开始的正式保存保持原流程。
        for cycle_context in contexts:
            if cycle_context.cycle.state == CycleState.RUNNING:
                await self.handle_cycle_failure(cycle_context.cycle, failure_reason)

        # 安全停流后解除现场占用，重复失败由现有流程忽略。
        if self.active_cycle_id is not None:
            await self.end_onsite_phase(interrupted=True, failure_reason=failure_reason)

        # 检查已经完成后台收尾的周期是否可以释放。
        for cycle_context in contexts:
            self.release_finished_cycle(cycle_context.cycle.cycle_id)

    async def wait_until_event_queue_drained(self) -> None:
        """等待本机事件队列中已提交的事件全部处理结束。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 队列中不再有等待处理和正在处理的事件
        """
        await self.queue.join()

    def discard_pending_events(self) -> None:
        """移除队列中尚未处理的事件，并取消等待这些事件的任务。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 队列已清空，等待这些事件处理结果的任务已取消
        """
        # 逐条移除还没有开始处理的事件。
        while not self.queue.empty():
            pending_event = self.queue.get_nowait()

            # 取消等待本次事件处理结果的任务。
            if pending_event.acknowledgement is not None and not pending_event.acknowledgement.done():
                pending_event.acknowledgement.cancel()

            # 更新队列的未完成任务计数。
            self.queue.task_done()

            # 清除本次事件的图片占用标志并检查周期释放条件。
            self.discard_event_payload(pending_event)
            pending_event = None

    def apply_io_baseline(self, is_open: bool) -> None:
        """根据启动或通信恢复时确认的 DI 基线更新本机复位标志。

        Args:
            is_open: True 表示 OPEN 电平，False 表示 CLOSED 电平。

        Returns:
            返回示例：
                None  # 复位标志已更新，没有触发启动或关闭事件
        """
        # 按基线电平更新等待复位状态。
        self.waiting_cycle_reset = is_open

        # 现场已关闭或没有活动周期时，清除等待复位的旧周期编号。
        if not is_open or self.active_cycle is None:
            self.pending_reset_cycle_id = None

        # 复位状态更新后检查上一周期是否已恢复启动条件。
        self.log_cycle_ready_duration()

    def stop_accepting_starts(self) -> None:
        """停止受理本机新周期，已入队的 CLOSE 继续处理。"""
        self.accepting_starts = False

    def get_cycle_start_rejection_reason(self) -> str | None:
        """查询新周期的首个启动阻碍，不记录日志或修改状态。"""
        # 按原有受理顺序检查系统、现场和机器状态。
        if not self.accepting_starts:
            return "stopping"
        if self.active_cycle is not None:
            return "active_cycle"
        if self.machine_failure_reason is not None:
            return "machine_failure"
        if self.waiting_cycle_reset:
            return "waiting_reset"

        # 检查相机连接和采集锁占用。
        if not self.camera.available:
            return "camera_unavailable"
        if self.camera.is_capturing:
            return "camera_capturing"

        # 检查尚未释放的周期是否占满容量。
        if len(self.cycle_contexts) >= self.config.max_inflight_cycles:
            return "cycle_capacity"
        return None

    def log_cycle_ready_duration(self) -> None:
        """在正常关闭周期重新具备启动条件时记录一次耗时。"""
        # 没有等待就绪的周期时跳过统计。
        cycle = self.pending_cycle_timing
        if cycle is None:
            return

        # 停止、故障或周期失败后取消本轮统计。
        rejection_reason = self.get_cycle_start_rejection_reason()
        if (
            rejection_reason in {"stopping", "machine_failure"}
            or cycle.state == CycleState.FAILED
            or (self.is_system_stopping is not None and self.is_system_stopping())
        ):
            self.pending_cycle_timing = None
            return

        # 启动条件尚未恢复时保留原周期继续等待。
        if rejection_reason is not None:
            return

        # 清除待计时引用并输出原周期从 START 到就绪的耗时。
        self.pending_cycle_timing = None
        duration_ms = (time.monotonic() - cycle.capture_start_time) * 1000
        logger.info(
            "下一周期可启动，从本周期收到启动信号到下一周期就绪：%.0fms machine_id=%s cycle_id=%s",
            duration_ms,
            cycle.machine_id,
            cycle.cycle_id,
        )

    def can_start_new_cycle(self, event: RuntimeEvent | None = None) -> bool:
        """检查是否允许开始新的测量周期，并处理拒绝启动的状态更新。"""
        rejection_reason = self.get_cycle_start_rejection_reason()

        # 停止期间忽略尚未处理的启动事件。
        if rejection_reason == "stopping":
            logger.debug(
                "监测系统正在停止，已忽略启动 machine_id=%s",
                self.machine_config.machine_id,
            )
            return False

        # 现场仍被当前周期占用时，忽略重复启动信号。
        if rejection_reason == "active_cycle":
            logger.warning(
                "当前周期尚未结束，已忽略启动 machine_id=%s cycle_id=%s",
                self.machine_config.machine_id,
                self.active_cycle.cycle_id,
            )
            return False

        # 故障期间也以现场 CLOSE 分轮，复位前重复的 START 只记日志。
        if self.waiting_cycle_reset:
            logger.warning(
                "等待现场关闭复位，已忽略启动 machine_id=%s",
                self.machine_config.machine_id,
            )
            return False

        # 清除旧周期的复位编号，后续 CLOSE 按本轮状态处理。
        self.pending_reset_cycle_id = None

        # 故障机台每轮只登记一次漏采，具体故障原因留在详情中。
        if rejection_reason == "machine_failure":
            self.waiting_cycle_reset = True
            detail = summarize_log_reason(self.machine_failure_reason)
            logger.warning(
                "机器处于故障状态，已忽略启动 machine_id=%s，原因：%s",
                self.machine_config.machine_id,
                detail,
            )
            self.record_rejected_start("机器处于故障状态，本次启动未采集", event, detail=detail)
            return False

        # 相机不可用或仍在采集时，不能开始新的周期。
        if rejection_reason in {"camera_unavailable", "camera_capturing"}:
            # 相机不可用时同步机器整体状态。
            if not self.camera.available:
                self.notify_overall_status()

            # 等待现场关闭信号完成复位。
            self.waiting_cycle_reset = True

            # 记录本次启动失败时的相机状态。
            logger.error(
                "周期启动失败 machine_id=%s，原因：%s",
                self.machine_config.machine_id,
                "相机不可用" if not self.camera.available else "相机仍在采集",
            )

            # 为本次相机拒收单独保存漏采记录。
            reason = (
                "相机不可用，本次启动未采集"
                if not self.camera.available
                else "相机仍在采集，本次启动未采集"
            )
            self.record_rejected_start(reason, event, detail=f"相机序列号：{self.machine_config.camera_serial}")
            return False

        # 达到周期容量时拒收本次启动并等待现场关闭复位。
        if rejection_reason == "cycle_capacity":
            self.waiting_cycle_reset = True
            message = "后台处理积压，本次启动未采集，请暂停换带"
            logger.warning(
                "未结束周期数量已达上限 %s/%s，machine_id=%s，请暂停换带",
                len(self.cycle_contexts),
                self.config.max_inflight_cycles,
                self.machine_config.machine_id,
            )
            if self.notify_machine_warning is not None:
                self.notify_machine_warning(self.machine_config.machine_id, message)

            # 为本次容量拒收单独保存事件身份和容量信息。
            self.record_rejected_start(
                message,
                event,
                capacity=self.config.max_inflight_cycles,
                occupied=len(self.cycle_contexts),
            )
            return False

        # 黑屏的频率仪不能开始新周期，等现场关闭后再检查。
        if self.config.frequency_mode == FrequencyMode.ENABLED:
            snapshot = event.payload if event is not None else None
            is_black = self.frequency_adapter.is_black if snapshot is None else snapshot.is_black
            if is_black:
                self.waiting_cycle_reset = True
                message = "频率仪已黑屏，请开启频率仪"
                if self.notify_machine_warning is not None:
                    self.notify_machine_warning(self.machine_config.machine_id, message)
                self.record_rejected_start(
                    message, event, detail=f"频率摄像头：{self.machine_config.frequency_meter_serial}"
                )
                return False

        return True

    async def handle_machine_start(self, event: RuntimeEvent | None = None) -> None:
        """检查接收条件，创建本轮周期档案并启动采集窗口和超时任务。

        Args:
            event: 当前真实 START 事件，直接调用时可省略。

        Returns:
            返回示例：
                None  # 启动本轮周期，或在不满足接收条件时提前结束
        """
        # 记录启动信号进入机器处理流程的时间和排队耗时。
        if event is not None:
            timing_logger.debug(
                "开始处理启动信号 trace=START_SIGNAL_PROCESSING machine_id=%s event_id=%s received_at=%s "
                "queue_wait_ms=%.1f",
                event.machine_id,
                event.event_id,
                event.received_at,
                (time.monotonic() - event.received_monotonic) * 1000,
            )

        # 先检查本次是否允许创建新周期。
        if not self.can_start_new_cycle(event):
            return

        # 只有受理的 START 才结束上一轮频率尾窗。
        snapshot = event.payload if event is not None else None
        discard_previous = self.frequency_tail_cycle_id is not None
        await self.finish_frequency_tail(snapshot)

        # 创建新周期前完成上一周期尚未输出的就绪统计。
        self.log_cycle_ready_duration()

        # 沿用 START 接收时间，直接调用时记录当前单调时间。
        capture_start_time = (
            event.received_monotonic if event is not None else time.monotonic()
        )

        # 创建新的周期，并生成周期编号、采集 ID 和开始时间。
        cycle = Cycle(
            cycle_id=uuid4().hex,
            machine_id=self.machine_config.machine_id,
            camera_serial=self.machine_config.camera_serial,
            frequency_meter_serial=self.machine_config.frequency_meter_serial,
            capture_id=uuid4().hex,
            start_time=datetime.now(timezone.utc).isoformat(),
            capture_start_time=capture_start_time,
            frequency_state=(
                FrequencyState.SKIPPED
                if self.config.frequency_mode == FrequencyMode.DISABLED
                else FrequencyState.RUNNING
            ),
        )

        # 先登记本轮上下文和现场占用。
        cycle_context = CycleContext(cycle)
        self.cycle_contexts[cycle.cycle_id] = cycle_context
        self.active_cycle_id = cycle.cycle_id

        # 记录周期开始，并保留完整周期编号对应关系。
        logger.info(
            "周期开始，完整周期ID：%s machine_id=%s cycle_id=%s",
            cycle.cycle_id,
            cycle.machine_id,
            cycle.cycle_id,
        )

        # 记录启动时序和后台任务数量。
        timing_logger.debug(
            "开始新的周期 machine_id=%s cycle_id=%s unfinished_ocr_tasks=%s trace=CYCLE_STARTED started_at=%s",
            cycle.machine_id,
            cycle.cycle_id,
            sum(
                cycle_context.recognition_task is not None
                for cycle_context in self.cycle_contexts.values()
            ),
            cycle.start_time,
        )

        # 登记相机采集流程，由采集器直接提交采集。
        cycle_context.capture_result_pending = True
        capture_arguments = {}
        collect_debug = self.cycle_debug_writer is not None
        if self.frame_screening_worker is not None:
            # 初筛异常只停止所属采集，不修改相机硬件故障状态。
            def stop_failed_frame_processing(error: OCRProcessingError) -> None:
                capture_task = cycle_context.capture_task
                if capture_task is not None and not capture_task.lock_released:
                    capture_task.frame_processing_error = error
                    capture_task.stop_requested.set()

            # 主力图满额只通知所属采集，不停止频率接收。
            def stop_qualified_frame_capture() -> None:
                capture_task = cycle_context.capture_task
                if capture_task is not None and not capture_task.lock_released:
                    capture_task.mark_qualified_limit()

            # 为本轮建立独立初筛上下文和逐帧交接入口。
            screening = self.frame_screening_worker.begin_cycle(
                cycle,
                stop_failed_frame_processing,
                stop_qualified_frame_capture,
                self.config.capture_qualified_frame_count,
                sensor_roi_y=self.machine_config.camera_region[1],
                displacement_config=self.machine_config.displacement_filter,
                collect_debug=collect_debug,
            )
            cycle_context.frame_screening = screening
            screening.completion.add_done_callback(
                lambda future: self.handle_frame_screening_finished(cycle.cycle_id)
            )
            capture_arguments = {
                "on_frame_received": partial(
                    self.frame_screening_worker.submit_frame, screening
                ),
                "on_capture_finished": screening.finish_capture,
            }

        # 为采集任务传入本次监测的单机拍摄参数。
        if self.machine_config.capture_fps is not None:
            capture_arguments["capture_fps"] = self.machine_config.capture_fps
        if collect_debug:
            capture_arguments["collect_debug"] = True

        # 即使启停时间相同，也只跳过排在无标签 CLOSE 之前的 START。
        if (
            event is not None
            and event.signal_sequence is not None
            and event.signal_sequence < self._last_close_sequence
        ):
            capture_arguments["closed_at"] = self._last_close_at

        # 启动失败时关闭本轮图片入口并取消尚未执行的初筛。
        cold_start_duration_ms = self.machine_config.cold_start_duration_ms
        cold_start_interval_ms = self.machine_config.cold_start_interval_ms
        try:
            cycle_context.capture_task, cycle_context.capture_workflow_task = (
                self.camera.start_capture(
                    cycle.cycle_id,
                    cycle.capture_start_time,
                    cold_start_duration_ms=cold_start_duration_ms,
                    cold_start_interval_ms=cold_start_interval_ms,
                    **capture_arguments,
                )
            )
        except Exception as error:
            if cycle_context.frame_screening is not None:
                cycle_context.frame_screening.cancel()
                cycle_context.frame_screening.finish_capture()
            cycle_context.capture_result_pending = False

            # 相机在建立采集任务前拒绝启动时，本轮没有有效帧。
            if collect_debug and isinstance(error, MvsError):
                cycle.capture_summary = {
                    "capture_duration_seconds": 0.0,
                    "capture_timeout_ms": self.camera.capture_timeout_ms,
                    "received_frame_count": 0,
                    "retained_frame_count": 0,
                    "cold_start_skipped_frame_count": 0,
                    "cold_start_retained_frame_count": 0,
                    "cold_start_duration_ms": cold_start_duration_ms,
                    "cold_start_interval_ms": cold_start_interval_ms if cold_start_duration_ms else 0,
                    "target_capture_fps": self.machine_config.capture_fps,
                    "stop_reason": "capture_failed",
                }
                self._submit_cycle_debug_report(cycle, (), {}, capture_error=str(error))
            raise
        cycle_context.capture_workflow_task.add_done_callback(
            lambda task: self.handle_capture_workflow_finished(task, cycle.cycle_id)
        )

        # 让后续读数归到本轮，忽略窗到期时再认期初基准。
        if self.config.frequency_mode == FrequencyMode.ENABLED:
            ignore_ms = self.config.start_ignore_ms
            self.frequency_adapter.start_cycle(
                cycle.cycle_id, bool(ignore_ms), snapshot, discard_previous=discard_previous
            )
            if ignore_ms:
                remaining_ms = ignore_ms - (time.monotonic() - cycle.capture_start_time) * 1000
                self.schedule_timeout(cycle, EventType.FREQUENCY_BASELINE, max(0, remaining_ms))

        # 通知界面周期已经开始，相机采集和频率采集正在进行。
        if self.notify_cycle_progress is not None:
            self.notify_cycle_progress(
                cycle.machine_id,
                cycle.cycle_id,
                ProgressStage.CYCLE_START,
                ProgressStatus.SUCCESS,
            )
            self.notify_cycle_progress(
                cycle.machine_id,
                cycle.cycle_id,
                ProgressStage.IMAGE_CAPTURE,
                ProgressStatus.RUNNING,
            )
            if cycle.frequency_state == FrequencyState.RUNNING:
                self.notify_cycle_progress(
                    cycle.machine_id,
                    cycle.cycle_id,
                    ProgressStage.FREQUENCY_COLLECTION,
                    ProgressStatus.RUNNING,
                )

        # 启动本轮周期超时任务。
        self.schedule_timeout(
            cycle, EventType.CYCLE_TIMEOUT, self.config.max_cycle_open_ms
        )

    async def end_onsite_phase(
        self,
        interrupted: bool = False,
        capture_stop_time: float | None = None,
        close_event: RuntimeEvent | None = None,
        failure_reason: str = "周期中断",
        failure_event_required: bool = True,
    ) -> None:
        """结束本轮采集，确定最终频率，并检查本轮周期是否可以完成。

        Args:
            interrupted: False 表示正常 CLOSE；True 表示故障、超时或退出中断。
            capture_stop_time: 关闭信号接收时的单调时间，省略时取当前时间。
            close_event: 触发本次关闭的事件，省略时表示关闭没有事件来源。
            failure_reason: 中断关闭时记录的失败原因。
            failure_event_required: 是否单独保存本机的异常事件。

        Returns:
            返回示例：
                None  # 本轮相机和频率采集已结束，OCR 与结果保存按各自状态继续处理
        """
        # CLOSE 只匹配现场周期或仍等待复位的中断周期。
        if close_event is not None and close_event.cycle_id is not None:
            expected_cycle_id = self.active_cycle_id
            if not interrupted and expected_cycle_id is None and self.waiting_cycle_reset:
                expected_cycle_id = self.pending_reset_cycle_id
            if close_event.cycle_id != expected_cycle_id:
                return

        # 获取当前周期和关闭前的复位等待状态。
        cycle = self.active_cycle
        reset_was_pending = self.waiting_cycle_reset

        # 异常关闭取消尚未完成的正常周期计时。
        if interrupted:
            self.pending_cycle_timing = None

        # 当前没有周期时，正常关闭信号只用于解除等待复位状态。
        if cycle is None:
            if not interrupted:
                self.waiting_cycle_reset = False
                self.pending_reset_cycle_id = None

                # 只记录从等待复位变为复位完成的状态变化。
                if reset_was_pending:
                    logger.info(
                        "现场关闭复位完成 machine_id=%s",
                        self.machine_config.machine_id,
                    )

                # 真实 CLOSE 解除复位后检查上一周期的启动条件。
                self.log_cycle_ready_duration()
            return

        # 取得本轮上下文，重复关闭继续等待所属相机停流。
        cycle_context = self.cycle_contexts[cycle.cycle_id]
        if cycle.capture_stop_time is not None:
            if not interrupted:
                self.waiting_cycle_reset = False
                self.pending_reset_cycle_id = None
        else:
            self.begin_onsite_close(
                cycle_context,
                interrupted,
                capture_stop_time,
                failure_reason,
                close_event.payload if close_event is not None and not interrupted else None,
            )

        # 记录本次关闭解除的现场复位等待。
        if reset_was_pending and not self.waiting_cycle_reset:
            logger.info("现场关闭复位完成 machine_id=%s", cycle.machine_id)

        # 等待本轮相机停止采集。
        await self.camera.inform_capture_workflow_stop(cycle_context.capture_task)

        # 停止采集后允许现场开始下一轮周期。
        if self.active_cycle_id == cycle.cycle_id:
            self.active_cycle_id = None

            # 正常停流后独立保留原周期的计时归属。
            if not interrupted:
                self.pending_cycle_timing = cycle

            # 相机仍可用时记录正常停流后的现场阶段摘要。
            if self.camera.available:
                logger.info(
                    "现场阶段结束，相机：已停止采集 machine_id=%s cycle_id=%s",
                    cycle.machine_id,
                    cycle.cycle_id,
                )

        # 按关闭原因处理本轮失败或检查结果是否可以保存。
        if interrupted:
            await self.handle_cycle_failure(
                cycle,
                failure_reason,
                failure_event_required=failure_event_required,
                event=close_event,
            )
        else:
            await self.try_finalize_cycle_result(cycle)

        # 检查本轮释放条件并通知状态等待方。
        self.release_finished_cycle(cycle.cycle_id)
        self.log_cycle_ready_duration()
        self.state_changed.set()

    def begin_onsite_close(
        self,
        cycle_context: CycleContext,
        interrupted: bool,
        capture_stop_time: float | None,
        failure_reason: str,
        snapshot: FrequencySnapshot | None = None,
    ) -> None:
        """登记首次现场关闭，并按表屏状态决定频率收尾方式。

        Args:
            cycle_context: 正在结束现场阶段的周期上下文。
            interrupted: 是否由故障、超时或退出触发关闭。
            capture_stop_time: 采集截止时间，省略时使用当前单调时间。
            failure_reason: 中断时记录的失败原因。
            snapshot: CLOSE 信号到达时的频率仪画面。

        Returns:
            None，相机停拍由主流程等待。
        """
        cycle = cycle_context.cycle

        # 先通知海康取帧停止，再检查频率收尾条件。
        if cycle_context.capture_task is not None:
            cycle_context.capture_task.stop_requested.set()

        # 记录本轮首次受理的现场关闭。
        logger.info(
            "现场关闭已受理 machine_id=%s cycle_id=%s，方式：%s",
            cycle.machine_id,
            cycle.cycle_id,
            "中断关闭" if interrupted else "正常关闭",
        )

        # 保存本轮采集停止时间。
        cycle.capture_stop_time = (
            capture_stop_time
            if capture_stop_time is not None
            else asyncio.get_running_loop().time()
        )

        # 通知界面当前周期已进入现场关闭处理。
        if self.notify_onsite_phase_closed is not None:
            self.notify_onsite_phase_closed(cycle.machine_id, cycle.cycle_id)

        # 异常中断后，等待现场真正关闭后再允许开始下一轮周期。
        self.waiting_cycle_reset = interrupted
        self.pending_reset_cycle_id = cycle.cycle_id if interrupted else None

        # 取消本轮等待现场关闭的超时任务。
        timeout_task = cycle_context.deadline_tasks.get(EventType.CYCLE_TIMEOUT)
        if timeout_task is not None:
            timeout_task.cancel()

        # 中断或不认数时直接结算频率，正常只拍模式保留 CLOSE 快照。
        if interrupted or self.config.frequency_mode != FrequencyMode.ENABLED:
            self.freeze_frequency(cycle_context, interrupted=interrupted, snapshot=snapshot)
            return

        if cycle.frequency_state != FrequencyState.RUNNING:
            self.freeze_frequency(cycle_context, snapshot=snapshot)
            return

        # 按 CLOSE 入队时的忽略状态结算，即使基准事件已在队列中处理。
        snapshot = self.frequency_adapter.snapshot() if snapshot is None else snapshot
        if snapshot.baseline_pending:
            self.freeze_frequency(cycle_context, snapshot=snapshot, use_confirmed_reading=False)
            return

        # START 尚未处理时，CLOSE 快照可能仍属于上一轮。
        if snapshot.cycle_id == cycle.cycle_id and not (snapshot.is_black or snapshot.waiting_for_old_wave):
            # 没有稳数且未在测量时，先用 CLOSE 画面补一次读数。
            if (
                not snapshot.measurement_pending
                and not cycle.measurement_frequencies
                and snapshot.get_image_since(cycle.capture_start_time) is not None
            ):
                value_hz = self.frequency_adapter.detect_close_value(cycle.cycle_id, snapshot)
                if value_hz is not None:
                    measurement = FrequencyMeasurement(cycle.cycle_id, cycle.frequency_meter_serial, value_hz)
                    cycle.measurement_frequencies.append(measurement)
                    cycle_context.frequency_image = snapshot.image

            # 正在测量或仍缺读数时，共用从停拍时刻起算的一次短尾窗。
            if snapshot.measurement_pending or not cycle.measurement_frequencies:
                self.frequency_tail_cycle_id = cycle.cycle_id
                self.schedule_timeout(
                    cycle, EventType.FREQUENCY_TAIL_TIMEOUT, self.config.close_tail_window_ms,
                    start_time=cycle.capture_stop_time,
                )
                return

        self.freeze_frequency(cycle_context, snapshot=snapshot)

    def freeze_frequency(
        self,
        cycle_context: CycleContext,
        *,
        interrupted: bool = False,
        snapshot: FrequencySnapshot | None = None,
        use_confirmed_reading: bool = True,
    ) -> None:
        """停止本轮认数，结算已确认频率或保留缺频率快照。

        Args:
            cycle_context: 本轮周期与资源。
            interrupted: 周期是否因故障或停止而中断。
            snapshot: 关闭或截断时的表屏快照。
            use_confirmed_reading: 是否采纳最后一条已确认的读数。

        Returns:
            None，已更新本轮频率状态与证据截图。
        """
        cycle = cycle_context.cycle
        if cycle.frequency_state == FrequencyState.SKIPPED:
            return

        if self.config.frequency_mode == FrequencyMode.ENABLED:
            self.frequency_adapter.finish_cycle(cycle.cycle_id)

            # 取消尚未到期的期初基准任务。
            baseline_task = cycle_context.deadline_tasks.get(EventType.FREQUENCY_BASELINE)
            if baseline_task is not None:
                baseline_task.cancel()

            # 取消本轮短尾窗并清除归属。
            if self.frequency_tail_cycle_id == cycle.cycle_id:
                self.frequency_tail_cycle_id = None
                timeout_task = cycle_context.deadline_tasks.get(EventType.FREQUENCY_TAIL_TIMEOUT)
                if timeout_task is not None:
                    timeout_task.cancel()

        # 已经结算的频率不再重复结算。
        if cycle.frequency_state != FrequencyState.RUNNING:
            return

        # 正常结算时采用最后一条有效读数及其确认帧。
        if not interrupted and use_confirmed_reading and cycle.measurement_frequencies:
            cycle.final_frequency = cycle.measurement_frequencies[-1]
            cycle.frequency_state = FrequencyState.SUCCESS
        else:
            cycle.final_frequency = None
            cycle.frequency_state = FrequencyState.FAILED
            if not interrupted:
                cycle.errors.append("FREQUENCY_NO_VALID_MEASUREMENT")
                if snapshot is None:
                    snapshot = self.frequency_adapter.snapshot()
                cycle_context.frequency_image = snapshot.get_image_since(cycle.capture_start_time)
                if cycle_context.frequency_image is None and self.frequency_adapter.online:
                    message = "频率摄像头疑似停帧，本轮未取得表屏画面，已按无表屏图处理"
                    logger.warning("%s machine_id=%s cycle_id=%s", message, cycle.machine_id, cycle.cycle_id)
                    if self.notify_machine_warning is not None:
                        self.notify_machine_warning(cycle.machine_id, message)

        # 记录本轮缺少有效频率的复核提示。
        if not interrupted and cycle.frequency_state == FrequencyState.FAILED:
            logger.warning(
                "当前周期缺少有效频率，需要复核 machine_id=%s cycle_id=%s",
                cycle.machine_id,
                cycle.cycle_id,
            )

        # 通知界面频率采集的最终状态。
        if self.notify_cycle_progress is not None:
            frequency_progress_status = (
                ProgressStatus.SUCCESS
                if cycle.frequency_state == FrequencyState.SUCCESS
                else ProgressStatus.FAILED
            )

            self.notify_cycle_progress(
                cycle.machine_id,
                cycle.cycle_id,
                ProgressStage.FREQUENCY_COLLECTION,
                frequency_progress_status,
            )

    async def finish_frequency_tail(
        self, snapshot: FrequencySnapshot | None = None, *, has_new_reading: bool = False,
    ) -> None:
        """以新稳数结束尾窗，或在超时与截断时按缺频率结算。

        Args:
            snapshot: 超时或截断事件入队时的表屏快照。
            has_new_reading: 本次收尾是否由已登记的尾窗新稳数触发。

        Returns:
            None，已结束尾窗并检查周期汇合条件。
        """
        if self.frequency_tail_cycle_id is None:
            return
        cycle_context = self.cycle_contexts[self.frequency_tail_cycle_id]
        self.freeze_frequency(cycle_context, snapshot=snapshot, use_confirmed_reading=has_new_reading)
        await self.try_finalize_cycle_result(cycle_context.cycle)

    async def process_event(self, event: RuntimeEvent) -> str | None:
        """按事件类型处理机器信号和周期数据，并检查本轮是否完成。

        Args:
            event: 待处理的周期事件，包含事件身份、来源信息和业务数据。

        Returns:
            返回示例：
                IO 中断返回实际中止的周期编号，其余事件处理完成后返回空值。
        """
        # 处理启动、关闭与中断信号。
        match event.event_type:
            case EventType.IO_BASELINE_RECEIVED:
                # 按 FIFO 应用恢复电平，不触发 START 或 CLOSE 业务。
                self.apply_io_baseline(event.payload)
                return

            case EventType.MACHINE_STARTED:
                await self.handle_machine_start(event)
                return

            case EventType.MACHINE_CLOSED:
                await self.end_onsite_phase(
                    capture_stop_time=event.received_monotonic,
                    close_event=event,
                )
                return

            # 系统退出时中断当前周期。
            case EventType.SHUTDOWN:
                await self.finish_frequency_tail(event.payload)
                await self.end_onsite_phase(interrupted=True)
                return

            # IO 通信中断时，结束仍在采集的当前周期。
            case EventType.IO_INTERRUPTED:
                return await self.handle_io_interrupted(event)

            case EventType.FREQUENCY_CAMERA_FAILED:
                # 断线只中断本机现场周期或仍在等待频率的周期。
                cycle = self.active_cycle
                if cycle is None and self.frequency_tail_cycle_id is not None:
                    cycle = self.cycle_contexts[self.frequency_tail_cycle_id].cycle
                await self.handle_machine_failure(cycle, event.payload, event=event)
                return

        # 只在识别模式处理频率读数，没有周期编号时仅记录异常。
        if event.event_type == EventType.FREQUENCY_MEASURED and self.config.frequency_mode != FrequencyMode.ENABLED:
            return
        if event.event_type == EventType.FREQUENCY_MEASURED and not event.cycle_id:
            measurement = event.payload.measurement
            create_time = time.time()
            await run_blocking_operation(
                self.database.save_abnormal_event,
                "频率读数缺少周期编号",
                create_time=create_time,
                machine_id=event.machine_id,
                cycle_id=event.cycle_id,
                event_type=event.event_type,
                event_id=event.event_id,
                frequency_meter_serial=measurement.frequency_meter_serial,
                frequency_value_hz=measurement.value_hz,
                traceback_text=event.traceback_text,
            )
            return

        # 按事件编号取得所属后台周期。
        cycle_context = self.cycle_contexts.get(event.cycle_id)

        # 未知周期事件直接忽略，避免旧事件影响当前周期。
        if cycle_context is None:
            logger.debug(
                "已忽略未知周期事件 machine_id=%s cycle_id=%s，当前周期：%s，事件类型：%s",
                event.machine_id,
                event.cycle_id,
                self.active_cycle_id,
                event.event_type,
            )
            return
        cycle = cycle_context.cycle

        if event.event_type in {EventType.CAPTURE_FAILED, EventType.CAPTURE_SETTINGS_FAILED}:
            await self.handle_capture_failed(cycle_context, event)
            return

        # 收到周期超时时，只处理尚未关闭的当前周期。
        if event.event_type == EventType.CYCLE_TIMEOUT:
            if (
                self.active_cycle_id == cycle.cycle_id
                and cycle.capture_stop_time is None
            ):
                await self.end_onsite_phase(
                    interrupted=True,
                    failure_reason="周期超时",
                    close_event=event,
                )
            return

        # 当前周期已结束或已发生 OCR 进程故障时，忽略迟到结果。
        if (
            cycle.state != CycleState.RUNNING
            or self.cycle_contexts[cycle.cycle_id].ocr_failure is not None
        ):
            logger.debug(
                "已忽略结束周期的迟到结果 machine_id=%s cycle_id=%s，周期状态：%s，事件类型：%s",
                cycle.machine_id,
                cycle.cycle_id,
                cycle.state.value,
                event.event_type,
            )
            return

        # 处理当前周期的采集、OCR 和频率事件。
        match event.event_type:
            case EventType.CAPTURE_COMPLETED:
                await self.handle_capture_completed(cycle, cycle_context, event)
                return

            case EventType.OCR_COMPLETED:
                ocr_completion_handled = self.handle_ocr_completed(cycle, event)
                if not ocr_completion_handled:
                    return

            case EventType.OCR_FAILED | EventType.OCR_TIMEOUT:
                ocr_failure_handled = self.handle_ocr_failure(
                    cycle,
                    cycle_context,
                    event,
                )
                if not ocr_failure_handled:
                    return

            case EventType.FREQUENCY_BASELINE:
                self.frequency_adapter.capture_baseline(cycle.cycle_id, event.payload)
                return

            case EventType.FREQUENCY_TAIL_TIMEOUT:
                if self.frequency_tail_cycle_id == cycle.cycle_id:
                    await self.finish_frequency_tail(event.payload)
                return

            # 处理新的有效频率读数。
            case EventType.FREQUENCY_MEASURED:
                await self.handle_frequency_measured(cycle, event)
                return

            # 未识别的事件只记录异常，不参与当前周期。
            case _:
                create_time = time.time()
                await run_blocking_operation(
                    self.database.save_abnormal_event,
                    "未知事件类型",
                    create_time=create_time,
                    machine_id=event.machine_id,
                    cycle_id=event.cycle_id,
                    event_id=event.event_id,
                    detail=f"未知事件类型：{event.event_type}",
                    traceback_text=event.traceback_text,
                )
                return

        # 事件处理完成后，统一检查本轮是否失败或可以保存结果。
        await self.try_finalize_cycle_result(cycle, event=event)

    async def handle_io_interrupted(self, event: RuntimeEvent) -> str | None:
        """处理 IO 通信中断事件，结束仍在采集的当前周期。

        Args:
            event: 包含中断来源周期编号的业务事件。

        Returns:
            实际中止的周期编号，没有活动周期时为空值。
        """
        # 忽略不属于当前现场周期的中断事件。
        if event.cycle_id is not None and event.cycle_id != self.active_cycle_id:
            return
        cycle = self.active_cycle

        # IO 中断立即结算此前已关闭的频率短尾窗。
        await self.finish_frequency_tail(event.payload)

        # IO 中断取消等待启动条件恢复的周期计时。
        self.pending_cycle_timing = None

        # 只中断尚未收到关闭信号的周期，由系统统一记录受影响机台。
        affected_cycle_id = None
        if cycle is not None and cycle.capture_stop_time is None:
            affected_cycle_id = cycle.cycle_id
            await self.end_onsite_phase(interrupted=True, failure_reason="IO 通信中断", failure_event_required=False)

        # 标记现场等待复位。
        self.waiting_cycle_reset = True
        if cycle is None:
            self.pending_reset_cycle_id = None
        return affected_cycle_id

    async def handle_capture_completed(
        self,
        cycle: Cycle,
        cycle_context: CycleContext,
        event: RuntimeEvent,
    ) -> None:
        """处理相机采集完成事件并启动本轮 OCR。

        Args:
            cycle: 事件所属的周期档案。
            cycle_context: 事件所属周期的运行资源。
            event: 包含采集结果的业务事件。

        Returns:
            None，采集结果已处理，或已忽略重复结果。
        """
        # 只有尚未开始 OCR 时才接收这次采集结果。
        if cycle.ocr_state != OCRState.WAITING:
            return

        # 保存本轮采集统计。
        capture_result = event.payload
        cycle.capture_summary = capture_result.statistics

        # 保存采集结束时的初筛积压数量。
        if cycle_context.frame_screening is not None:
            pending_frame_count = cycle_context.frame_screening.pending_at_capture_end
            cycle.capture_summary["pending_screening_frame_count"] = pending_frame_count

        # 本轮没有采到图片时，通知界面采集失败。
        if not capture_result.frames:
            if self.notify_cycle_progress is not None:
                self.notify_cycle_progress(
                    cycle.machine_id,
                    cycle.cycle_id,
                    ProgressStage.IMAGE_CAPTURE,
                    ProgressStatus.FAILED,
                )

            # 本轮没有采到图片时，按周期失败处理。
            capture_stats = capture_result.statistics
            stop_reason_labels = {
                "capture_timeout": "采集超时",
                "external_close": "现场关闭",
                "qualified_frame_count": "已达主力图数",
                "frame_processing_failed": "图片处理失败",
            }
            stop_reason = capture_stats.get("stop_reason")
            capture_details = [f"接收帧数：{capture_stats.get('received_frame_count', 0)}"]
            if "abnormal_image_count" in capture_stats:
                capture_details.append(f"异常帧数：{capture_stats['abnormal_image_count']}")
            if capture_stats.get("packet_loss_frame_count"):
                packet_loss_frames = capture_stats["packet_loss_frame_count"]
                capture_details.append(f"丢包帧：{packet_loss_frames}张，丢包：{capture_stats['lost_packet_count']}个")
            if capture_stats.get("invalid_payload_frame_count"):
                capture_details.append(f"Mono8 长度异常：{capture_stats['invalid_payload_frame_count']}张")
            if "capture_timeout_ms" in capture_stats:
                capture_details.append(f"采集超时阈值：{capture_stats['capture_timeout_ms']} ms")
            if "capture_duration_seconds" in capture_stats:
                capture_details.append(f"采集耗时：{capture_stats['capture_duration_seconds']:.3f} 秒")
            if stop_reason:
                capture_details.append(f"停止原因：{stop_reason_labels.get(stop_reason, stop_reason)}")

            # 保存零有效帧周期的采集诊断。
            self._submit_cycle_debug_report(cycle, (), {})
            await self.handle_cycle_failure(cycle, "本轮未采集到图像", event=event, detail="；".join(capture_details))
            return

        # 有效采图完成后独立登记断帧，不等待审计写库。
        self._record_capture_gap(cycle, event)

        # 通知界面图像采集完成。
        if self.notify_cycle_progress is not None:
            self.notify_cycle_progress(
                cycle.machine_id,
                cycle.cycle_id,
                ProgressStage.IMAGE_CAPTURE,
                ProgressStatus.SUCCESS,
            )

            # 通知界面 OCR 开始。
            self.notify_cycle_progress(
                cycle.machine_id,
                cycle.cycle_id,
                ProgressStage.CHARACTER_RECOGNITION,
                ProgressStatus.RUNNING,
            )

        # 将本轮标记为识别中，并启动 OCR 任务。
        cycle.ocr_state = OCRState.RUNNING
        task = asyncio.create_task(self.run_ocr_pipeline(cycle, capture_result.frames))
        cycle_context.recognition_task = task

        # 注册 OCR 任务的完成回调。
        task.add_done_callback(
            lambda task: self.handle_recognition_task_finished(
                task,
                cycle.cycle_id,
            )
        )

    def _record_capture_gap(self, cycle: Cycle, event: RuntimeEvent) -> None:
        """为已完成采集的周期提交断帧异常事件。

        Args:
            cycle: 至少采到一张有效图的周期及采集统计。
            event: 本轮成功交付采集结果的事件。

        Returns:
            None，超过或达到门槛时已提交后台审计。
        """
        capture_stats = cycle.capture_summary
        capture_fps = capture_stats.get("target_capture_fps")
        max_gap_ms = capture_stats.get("max_capture_gap_ms", 0)
        gap_limit_ms = 1000 if capture_fps is None else max(1000, 3000 / capture_fps)
        if max_gap_ms < gap_limit_ms:
            return

        # 随异常记录保存定位取流停顿所需的帧率与坏帧统计。
        target_fps = "未配置" if capture_fps is None else f"{capture_fps:g} FPS"
        detail = (
            f"最长缺帧间隔：{max_gap_ms:g} ms；判定阈值：{gap_limit_ms:g} ms；目标帧率：{target_fps}；"
            f"接收帧数：{capture_stats.get('received_frame_count', 0)}；"
            f"异常帧数：{capture_stats.get('abnormal_image_count', 0)}；"
            f"丢包帧：{capture_stats.get('packet_loss_frame_count', 0)} 张；"
            f"丢包：{capture_stats.get('lost_packet_count', 0)} 个；"
            f"Mono8 长度异常：{capture_stats.get('invalid_payload_frame_count', 0)} 张"
        )
        audit_task = asyncio.create_task(
            run_blocking_operation(
                self.database.save_abnormal_event,
                "相机采集中途断帧",
                create_time=time.time(),
                machine_id=cycle.machine_id,
                cycle_id=cycle.cycle_id,
                event_type=event.event_type,
                event_id=event.event_id,
                detail=detail,
            )
        )
        self.background_audit_tasks.add(audit_task)
        audit_task.add_done_callback(self.handle_background_audit_finished)

    async def handle_capture_failed(self, cycle_context: CycleContext, event: RuntimeEvent) -> None:
        """处理本轮参数拒绝或相机采集故障。

        Args:
            cycle_context: 事件所属周期的运行资源。
            event: 包含相机错误信息的业务事件。

        Returns:
            None，本轮失败已处理，设备故障已单独登记。
        """
        cycle = cycle_context.cycle
        capture_task = cycle_context.capture_task
        failed_result = capture_task.take_failed_result() if capture_task is not None else None

        # 通知界面当前机器的相机故障。
        if event.event_type == EventType.CAPTURE_FAILED and self.notify_camera_state is not None:
            self.notify_camera_state(
                self.machine_config.machine_id, "相机故障", event.payload
            )

        if cycle.state == CycleState.RUNNING:
            # 保存故障前的采集账本和已完成的初筛明细。
            if failed_result is not None:
                cycle.capture_summary = failed_result.statistics
                cycle.capture_summary["stop_reason"] = (
                    "capture_settings_failed" if event.event_type == EventType.CAPTURE_SETTINGS_FAILED
                    else "capture_failed"
                )
                screening = cycle_context.frame_screening
                self._submit_cycle_debug_report(
                    cycle,
                    (),
                    screening.get_debug_records() if screening is not None else {},
                    capture_error=event.payload,
                    raw_frames=failed_result.frames,
                )

            # 通知界面本轮图像采集失败。
            if self.notify_cycle_progress is not None:
                self.notify_cycle_progress(
                    cycle.machine_id,
                    cycle.cycle_id,
                    ProgressStage.IMAGE_CAPTURE,
                    ProgressStatus.FAILED,
                )

            # 保存相机返回的具体错误。
            cycle.errors.append(event.payload)

            # 参数拒绝仍允许复位重试，通过运行告警提示本轮漏采。
            if event.event_type == EventType.CAPTURE_SETTINGS_FAILED and self.notify_machine_warning is not None:
                self.notify_machine_warning(cycle.machine_id, event.payload)

        # 拍摄参数设置失败时只结束本轮。
        if event.event_type == EventType.CAPTURE_SETTINGS_FAILED:
            await self.handle_cycle_failure(cycle, event.payload, event=event, traceback_text=event.traceback_text)
            return

        # 标记机器故障，并结束仍在运行的当前周期。
        await self.handle_machine_failure(
            cycle,
            f"相机采集失败：{summarize_log_reason(event.payload)}",
            event=event,
            traceback_text=event.traceback_text,
        )

    def handle_ocr_completed(self, cycle: Cycle, event: RuntimeEvent) -> bool:
        """处理 OCR 完成事件并通知界面识别结果。

        Args:
            cycle: 事件所属的周期档案。
            event: 包含 OCR 结果的业务事件。

        Returns:
            True，OCR 结果已保存并通知界面；False，OCR 状态不符合接收条件。
        """
        # 只有 OCR 仍在处理中时才接收结果。
        if cycle.ocr_state != OCRState.RUNNING:
            return False

        # 保存 OCR 结果，并将 OCR 状态改为已完成。
        cycle.ocr_result = event.payload
        cycle.ocr_state = OCRState.COMPLETED

        # 把本轮最终识别文字发送给界面。
        if self.notify_ocr_result is not None:
            self.notify_ocr_result(
                cycle.machine_id,
                cycle.cycle_id,
                cycle.ocr_result.recognized_lines,
            )

        # 通知界面 OCR 已完成。
        if self.notify_cycle_progress is not None:
            self.notify_cycle_progress(
                cycle.machine_id,
                cycle.cycle_id,
                ProgressStage.CHARACTER_RECOGNITION,
                ProgressStatus.SUCCESS,
            )

        return True

    def handle_ocr_failure(
        self,
        cycle: Cycle,
        cycle_context: CycleContext,
        event: RuntimeEvent,
    ) -> bool:
        """处理 OCR 失败或超时事件并更新周期状态。

        Args:
            cycle: 事件所属的周期档案。
            cycle_context: 事件所属周期的运行资源。
            event: 包含 OCR 失败或超时信息的业务事件。

        Returns:
            True，OCR 失败或超时已处理；False，OCR 已结束并忽略本次事件。
        """
        # OCR 已经结束时，忽略重复到达的失败或超时事件。
        if cycle.ocr_state not in {OCRState.WAITING, OCRState.RUNNING}:
            return False

        # 记录 OCR 执行超时及期限。
        if event.event_type == EventType.OCR_TIMEOUT:
            logger.error(
                "OCR识别超时 machine_id=%s cycle_id=%s，超过 %g 秒执行期限",
                cycle.machine_id,
                cycle.cycle_id,
                self.config.ocr_result_timeout_ms / 1000,
            )

        # 更新 OCR 状态。
        cycle.ocr_state = (
            OCRState.TIMED_OUT
            if event.event_type == EventType.OCR_TIMEOUT
            else OCRState.FAILED
        )

        # 执行失败时保存错误信息。
        if event.event_type == EventType.OCR_FAILED:
            cycle.errors.append(event.payload)
            cycle_context.failure_traceback_text = event.traceback_text

        # 通知界面 OCR 失败。
        if self.notify_cycle_progress is not None:
            self.notify_cycle_progress(
                cycle.machine_id,
                cycle.cycle_id,
                ProgressStage.CHARACTER_RECOGNITION,
                ProgressStatus.FAILED,
            )

        return True

    async def handle_machine_failure(
        self,
        cycle: Cycle | None,
        failure_reason: str,
        *,
        event: RuntimeEvent | None = None,
        traceback_text: str | None = None,
    ) -> None:
        """记录机器故障，并结束仍在运行的当前周期。

        Args:
            cycle: 受影响的周期，空闲时为空。
            failure_reason: 本机设备故障原因。
            event: 载有底层故障原文的设备事件。
            traceback_text: 本机故障现场的真实异常堆栈。

        Returns:
            返回示例：
                None  # 机器故障已记录，运行中的周期已按失败处理
        """
        # 只在首次机器故障时保存主故障原因。
        if self.machine_failure_reason is None:
            self.machine_failure_reason = failure_reason

        # 发布登记故障后的机器整体状态。
        self.notify_overall_status()

        # 记录机器故障日志。
        logger.error(
            "机器故障 machine_id=%s cycle_id=%s，原因：%s",
            self.machine_config.machine_id,
            cycle.cycle_id if cycle else None,
            summarize_log_reason(failure_reason),
        )

        # 保存故障设备和原始错误。
        detail = failure_reason
        frequency_failed = event is not None and event.event_type == EventType.FREQUENCY_CAMERA_FAILED
        if event is not None and not frequency_failed:
            detail = f"相机序列号：{self.machine_config.camera_serial}；失败原因：{event.payload}"

        # 空闲或周期已收尾时只登记设备故障。
        if cycle is None or cycle.state != CycleState.RUNNING:
            await run_blocking_operation(
                self.database.save_abnormal_event,
                failure_reason,
                machine_id=self.machine_config.machine_id,
                event_type=event.event_type if event else None,
                event_id=event.event_id if event else None,
                detail=detail,
                traceback_text=traceback_text,
            )
            return

        # 频率摄像头断线时立即停拍并解除现场占用。
        if frequency_failed and self.active_cycle_id == cycle.cycle_id:
            await self.end_onsite_phase(interrupted=True, failure_reason=failure_reason, close_event=event)
            return

        # 当前周期仍在运行时，按周期失败流程清理。
        await self.handle_cycle_failure(
            cycle,
            failure_reason,
            event=event,
            detail=detail,
            traceback_text=traceback_text,
        )

    def bind_ocr_failure(self, error: OcrProcessError) -> Cycle | None:
        """为仍在运行的原周期保存 OCR 进程故障。

        Args:
            error: 已由系统按机器编号分发的 OCR 原始故障。

        Returns:
            返回示例：
                cycle  # 已保存故障的原周期，供系统继续处理失败
                None  # 源周期不存在或不处于 RUNNING 状态
        """
        # 按故障携带的周期编号查找源周期。
        cycle_context = self.cycle_contexts.get(error.cycle_id)
        if cycle_context is None or cycle_context.cycle.state != CycleState.RUNNING:
            return None

        # 保存本轮 OCR 故障及失败状态。
        cycle_context.ocr_failure = error
        cycle = cycle_context.cycle
        cycle.ocr_state = OCRState.TIMED_OUT if error.timed_out else OCRState.FAILED

        # 通知界面本轮 OCR 失败。
        if self.notify_cycle_progress is not None:
            self.notify_cycle_progress(
                error.machine_id,
                error.cycle_id,
                ProgressStage.CHARACTER_RECOGNITION,
                ProgressStatus.FAILED,
            )
        return cycle

    async def handle_cycle_failure(
        self,
        cycle: Cycle,
        failure_reason: str,
        *,
        system_error: Exception | None = None,
        failure_event_required: bool = True,
        event: RuntimeEvent | None = None,
        detail: str | None = None,
        traceback_text: str | None = None,
    ) -> None:
        """停止失败周期的后台处理并安排保存异常记录。

        Args:
            cycle: 处理失败、中断或保存失败的当前周期。
            failure_reason: 本轮失败的原因描述。
            system_error: 已发生的系统级异常，失败记录保存结束后优先上报。
            failure_event_required: 系统已统一记录中断时为 False。
            event: 触发本次失败的原始事件。
            detail: 可直接用于排查的现场参数。
            traceback_text: 本轮失败现场的真实异常堆栈，不参与故障升级。

        Returns:
            返回示例：
                None  # 当前周期已清理，失败记录由本机后台任务继续保存
        """
        # 已结束的周期不重复处理失败，系统级异常仍向上报告。
        cycle_context = self.cycle_contexts.get(cycle.cycle_id)
        if cycle_context is None or cycle.state in {
            CycleState.FAILED,
            CycleState.COMMITTED,
        }:
            if system_error is not None:
                self.on_system_failure(system_error)
            return

        # 当前待计时周期失败后不再记录正常就绪耗时。
        if self.pending_cycle_timing is cycle:
            self.pending_cycle_timing = None

        # 确认本轮需要记录失败后，固定异常时间。
        create_time = time.time()

        # 优先使用本轮原始 OCR 故障的原因和堆栈。
        if cycle_context.ocr_failure is not None:
            failure_reason = str(cycle_context.ocr_failure)
            traceback_text = cycle_context.ocr_failure.traceback_text
        cycle.errors.append(failure_reason)

        # 将当前周期标记为失败，并记录结束时间。
        cycle.state = CycleState.FAILED
        cycle.finish_time = datetime.now(timezone.utc).isoformat()

        # 记录当前周期的失败信息。
        logger.error(
            "周期失败 machine_id=%s cycle_id=%s，原因：%s",
            cycle.machine_id,
            cycle.cycle_id,
            summarize_log_reason(failure_reason),
        )

        # 取消本轮 OCR，实际任务结束前继续保留周期资源。
        if cycle_context.frame_screening is not None:
            cycle_context.frame_screening.cancel()
        if cycle_context.recognition_task is not None:
            cycle_context.recognition_task.cancel()

        # 清空本轮 OCR 结果。
        cycle.ocr_result = None

        # 取消本轮超时任务；如果现场还没有关闭，继续保留周期超时任务。
        for event_type in tuple(cycle_context.deadline_tasks):
            if (
                cycle.capture_stop_time is None
                and event_type == EventType.CYCLE_TIMEOUT
            ):
                continue
            cycle_context.deadline_tasks[event_type].cancel()

        # 中断本轮频率并释放截图。
        self.freeze_frequency(cycle_context, interrupted=True)
        cycle_context.frequency_image = None

        # 将与主要失败原因不同的周期错误整理为补充文本。
        additional_errors = [
            error for error in dict.fromkeys(cycle.errors)
            if error != failure_reason and (not detail or error not in detail)
        ]
        if detail:
            additional_errors.insert(0, detail)

        # 为超时附上配置阈值和本轮现场耗时。
        if cycle.ocr_state == OCRState.TIMED_OUT or failure_reason == "周期超时":
            is_ocr_timeout = cycle.ocr_state == OCRState.TIMED_OUT
            timeout_ms = self.config.ocr_result_timeout_ms if is_ocr_timeout else self.config.max_cycle_open_ms
            cycle_elapsed_ms = (time.monotonic() - cycle.capture_start_time) * 1000
            timeout_stage = "OCR" if is_ocr_timeout else "周期"
            additional_errors.append(f"{timeout_stage}超时阈值：{timeout_ms} ms；周期已耗时：{cycle_elapsed_ms:.0f} ms")
            if "received_frame_count" in cycle.capture_summary:
                additional_errors.append(f"已接收帧数：{cycle.capture_summary['received_frame_count']}")

        # 普通失败登记到本机，IO 中断由系统统一登记。
        if failure_event_required or cycle_context.ocr_failure is not None:
            cycle_context.failure_audit_task = asyncio.create_task(
                run_blocking_operation(
                    self.database.save_abnormal_event,
                    failure_reason,
                    create_time=create_time,
                    machine_id=cycle.machine_id,
                    cycle_id=cycle.cycle_id,
                    event_type=event.event_type if event else None,
                    event_id=event.event_id if event else None,
                    detail="；".join(additional_errors) or None,
                    traceback_text=traceback_text,
                )
            )

        # 停止本轮相机采集；停止异常或取消时仍回收失败记录任务。
        try:
            if self.active_cycle_id == cycle.cycle_id:
                await self.camera.inform_capture_workflow_stop(
                    cycle_context.capture_task
                )
        finally:
            # 相机停止流程返回后，再允许保存回调释放当前周期或上报故障。
            if cycle_context.failure_audit_task is not None:
                cycle_context.failure_audit_task.add_done_callback(
                    lambda task: self.handle_failure_audit_finished(task, cycle, system_error)
                )
            else:
                self.release_finished_cycle(cycle.cycle_id)
                self.state_changed.set()

    def handle_failure_audit_finished(
        self,
        task: asyncio.Task[None],
        cycle: Cycle,
        system_error: Exception | None,
    ) -> None:
        """回收失败记录保存任务，优先上报原始故障并检查周期释放条件。

        Args:
            task: 已结束的失败记录保存任务。
            cycle: 失败记录所属的周期。
            system_error: 调用方已有的系统级故障，未发生时为 None。

        Returns:
            返回示例：
                None  # 保存任务已回收，故障已上报且当前周期已检查释放条件
        """
        # 清空已结束的失败记录保存任务引用。
        cycle_context = self.cycle_contexts.get(cycle.cycle_id)
        if cycle_context is not None and cycle_context.failure_audit_task is task:
            cycle_context.failure_audit_task = None

        # 读取保存异常，意外取消也按系统故障处理。
        audit_error = RuntimeError("周期失败记录保存任务意外取消") if task.cancelled() else task.exception()
        if audit_error is not None:
            logger.error(
                "周期失败记录保存失败 machine_id=%s cycle_id=%s，原因：%s",
                cycle.machine_id,
                cycle.cycle_id,
                summarize_log_reason(audit_error),
                exc_info=(type(audit_error), audit_error, audit_error.__traceback__),
            )

        # 标记已经成功保存的周期系统错误。
        if system_error is not None and audit_error is None:
            self.audited_system_error = system_error

        # 优先将原始系统故障交给现有故障入口。
        escalated_error = system_error if system_error is not None else audit_error
        if escalated_error is not None:
            self.on_system_failure(escalated_error)

        # 保存结束后检查周期释放条件，并通知状态等待方。
        self.release_finished_cycle(cycle.cycle_id)
        self.state_changed.set()

    def release_finished_cycle(self, cycle_id: str) -> None:
        """释放已停止采集且全部后台处理已结束的周期资源。

        Args:
            cycle_id: 待检查的周期编号。

        Returns:
            返回示例：
                None  # 满足条件时移除周期上下文，腾出一个周期位置
        """
        # 只释放已离开现场且成功或失败处理已完成的周期。
        cycle_context = self.cycle_contexts.get(cycle_id)
        if cycle_context is None or self.active_cycle_id == cycle_id:
            return
        if cycle_context.cycle.state not in {CycleState.COMMITTED, CycleState.FAILED}:
            return

        # OCR 实际调用尚未结束时保留资源，避免提前释放图片。
        if self.text_recognizer.has_pending_operation(self.machine_config.machine_id, cycle_id):
            return

        # 检查采集流程、识别和保存任务是否全部完成。
        tasks = (
            cycle_context.capture_workflow_task,
            cycle_context.recognition_task,
            cycle_context.result_storage_task,
            cycle_context.failure_audit_task,
        )
        if cycle_context.capture_result_pending or cycle_context.ocr_result_pending:
            return
        # 等待完成回调清除任务引用后再释放周期资源。
        if any(task is not None for task in tasks):
            return
        if cycle_context.deadline_tasks:
            return

        # 等待本轮在途初筛退出后归还图片预算。
        screening = cycle_context.frame_screening
        if screening is not None:
            if not screening.completion.done():
                return
            self.frame_screening_worker.release_context(screening)
            cycle_context.frame_screening = None

        # 释放本轮图片引用和周期上下文。
        cycle_context.cycle.ocr_result = None
        del self.cycle_contexts[cycle_id]

        # 周期容量释放后检查等待中的原周期是否已经就绪。
        self.log_cycle_ready_duration()

        # 发送周期结束通知，包含最终错误、结束时间和频率。
        if self.notify_cycle_finished is not None:
            self.notify_cycle_finished(cycle_context.cycle)

        # 计算本周期收到 START 到资源释放后的实际总耗时。
        total_duration_ms = (
            time.monotonic() - cycle_context.cycle.capture_start_time
        ) * 1000

        # 记录本轮资源释放后的最终状态和总耗时。
        logger.info(
            "周期结束，结果：%s，总耗时：%.0fms machine_id=%s cycle_id=%s",
            "成功" if cycle_context.cycle.state == CycleState.COMMITTED else "失败",
            total_duration_ms,
            cycle_context.cycle.machine_id,
            cycle_id,
        )

        # 记录本轮释放后的周期容量占用。
        logger.debug(
            "周期资源已释放 machine_id=%s cycle_id=%s，未结束周期：%s/%s",
            cycle_context.cycle.machine_id,
            cycle_id,
            len(self.cycle_contexts),
            self.config.max_inflight_cycles,
        )

        # 唤醒等待周期状态变化的任务。
        self.state_changed.set()

    def discard_event_payload(self, event: RuntimeEvent) -> None:
        """清除事件中的图片占用标志，并检查对应周期是否可以释放。

        Args:
            event: 已处理或退出时丢弃的业务事件。

        Returns:
            返回示例：
                None  # 不再等待处理该事件中的图片
        """
        cycle_context = self.cycle_contexts.get(event.cycle_id)
        if cycle_context is None:
            return

        # 清除已消费或丢弃的相机帧及识别帧标志。
        if event.event_type in {
            EventType.CAPTURE_COMPLETED,
            EventType.CAPTURE_FAILED,
            EventType.CAPTURE_SETTINGS_FAILED,
        }:
            cycle_context.capture_result_pending = False
        if event.event_type == EventType.OCR_COMPLETED:
            cycle_context.ocr_result_pending = False

        # 检查图片处理结束后的周期释放条件。
        self.release_finished_cycle(cycle_context.cycle.cycle_id)

    def handle_frame_screening_finished(self, cycle_id: str) -> None:
        """在所属初筛收尾后检查周期释放条件。"""
        self.release_finished_cycle(cycle_id)
        self.state_changed.set()

    def handle_capture_workflow_finished(self, task: asyncio.Task, cycle_id: str) -> None:
        """清除相机采集流程任务，队列中的图片继续保留到事件处理结束。

        Args:
            task: 已结束的相机采集流程任务。
            cycle_id: 所属周期编号。

        Returns:
            返回示例：
                None  # 本轮采集流程任务已清除，新轮采集不受影响
        """
        # 清除本轮已结束的采集流程任务及失败时的图片占用标志。
        cycle_context = self.cycle_contexts.get(cycle_id)
        if cycle_context is not None and cycle_context.capture_workflow_task is task:
            cycle_context.capture_workflow_task = None
            if task.cancelled() or task.exception() is not None:
                cycle_context.capture_result_pending = False
                if cycle_context.frame_screening is not None:
                    cycle_context.frame_screening.cancel()

        # 检查周期释放条件并通知状态等待方。
        self.release_finished_cycle(cycle_id)
        self.state_changed.set()

    def handle_deadline_finished(
        self,
        task: asyncio.Task,
        cycle_id: str,
        event_type: EventType,
    ) -> None:
        """回收所属周期已结束的超时任务。

        Args:
            task: 已发送事件或取消的超时任务。
            cycle_id: 所属周期编号。
            event_type: 所属超时类型。

        Returns:
            返回示例：
                None  # 仅移除仍对应该任务的超时引用
        """
        # 清除本轮已结束的超时任务。
        cycle_context = self.cycle_contexts.get(cycle_id)
        if cycle_context is not None and cycle_context.deadline_tasks.get(event_type) is task:
            cycle_context.deadline_tasks.pop(event_type)

        # 将超时事件发送失败上报为系统故障。
        if not task.cancelled() and task.exception() is not None:
            self.on_system_failure(task.exception())

        # 检查周期释放条件并通知状态等待方。
        self.release_finished_cycle(cycle_id)
        self.state_changed.set()

    def handle_recognition_task_finished(
        self,
        task: asyncio.Task,
        cycle_id: str,
    ) -> None:
        """回收所属 OCR 任务并上报未分类异常。

        Args:
            task: 实际线程已收尾的 OCR 任务。
            cycle_id: 所属周期编号。

        Returns:
            返回示例：
                None  # 所属 OCR 已回收，不修改其他周期
        """
        # 清除本轮已结束的 OCR 任务。
        cycle_context = self.cycle_contexts.get(cycle_id)
        if cycle_context is not None and cycle_context.recognition_task is task:
            cycle_context.recognition_task = None

        # 上报 OCR 后台任务未处理的异常。
        if not task.cancelled() and task.exception() is not None:
            self.on_system_failure(task.exception())
            logger.debug(
                "OCR后台任务异常结束并回收 machine_id=%s cycle_id=%s",
                self.machine_config.machine_id,
                cycle_id,
            )
        elif task.cancelled():
            logger.debug(
                "OCR后台任务已取消并回收 machine_id=%s cycle_id=%s",
                self.machine_config.machine_id,
                cycle_id,
            )

        # 检查周期释放条件并通知状态等待方。
        self.release_finished_cycle(cycle_id)
        self.state_changed.set()

    def record_rejected_start(
        self,
        reason: str,
        event: RuntimeEvent | None,
        *,
        detail: str | None = None,
        capacity: int | None = None,
        occupied: int | None = None,
    ) -> None:
        """为一次未创建周期的 START 登记独立后台异常保存任务。

        Args:
            reason: 本次启动未采集的明确原因。
            event: 原始 START 事件，直接调用启动方法时可为空。
            detail: 拒收时的设备信息。
            capacity: 容量拒收时的最大后台周期数量。
            occupied: 容量拒收时已占用的后台周期数量。

        Returns:
            返回示例：
                None  # 本次审计已登记，不等待数据库写入
        """
        # 提交后台任务前固定本次拒收时间。
        create_time = time.time()

        # 后台保存本次拒收的原因、事件身份和容量字段。
        audit_task = asyncio.create_task(
            run_blocking_operation(
                self.database.save_abnormal_event,
                reason,
                create_time=create_time,
                machine_id=self.machine_config.machine_id,
                event_type=EventType.MACHINE_STARTED,
                event_id=event.event_id if event is not None else None,
                detail=detail,
                capacity=capacity,
                occupied=occupied,
            )
        )

        # 登记独立任务并在完成时观察结果、移除引用。
        self.background_audit_tasks.add(audit_task)
        audit_task.add_done_callback(self.handle_background_audit_finished)

    def handle_background_audit_finished(self, task: asyncio.Task) -> None:
        """清除独立后台审计任务并上报保存错误。

        Args:
            task: 已结束的独立异常记录保存任务。

        Returns:
            返回示例：
                None  # 保存任务已清除，保存错误已上报为系统故障
        """
        # 移除本次已结束的任务，保留其他未完成审计。
        self.background_audit_tasks.discard(task)

        # 观察保存异常并上报系统故障。
        error = (
            RuntimeError("后台异常审计任务意外取消")
            if task.cancelled()
            else task.exception()
        )
        if error is not None:
            self.on_system_failure(error)

        # 通知状态等待方重新检查剩余任务。
        self.state_changed.set()

    def has_pending_work(self) -> bool:
        """判断本机是否仍有周期、后台审计或相机结果尚未处理结束。

        Args:
            无外部参数。

        Returns:
            返回示例：
                True  # 本机仍有未完成的工作
                False  # 本机周期和后台记录任务均已结束
        """
        return bool(
            self.cycle_contexts
            or self.background_audit_tasks
            or self.camera.unfinished_capture_workflow_tasks
        )

    async def release_resources(self, shutdown_reason: str) -> None:
        """停止本机采集并等待周期、采集流程和记录保存任务结束。

        Args:
            shutdown_reason: 退出时未完成业务周期的失败原因。

        Returns:
            返回示例：
                None  # 所有周期资源已回收，机器已通知离线
        """
        # 资源释放期间取消尚未完成的周期计时。
        self.pending_cycle_timing = None

        # 取消各轮排队初筛，正在执行的单帧处理继续收尾。
        for cycle_context in self.cycle_contexts.values():
            if cycle_context.frame_screening is not None:
                cycle_context.frame_screening.cancel()

        # 停机截断已经离开现场的频率尾窗。
        await self.finish_frequency_tail()

        # 中断仍在现场采集的周期。
        if self.active_cycle_id is not None:
            try:
                await self.end_onsite_phase(
                    interrupted=True,
                    failure_reason=shutdown_reason,
                )
            except Exception as error:
                self.on_system_failure(error)

        # 停止相机并等待剩余采集流程完毕。
        try:
            await self.camera.stop()
        except Exception as error:
            self.on_system_failure(error)
        contexts = tuple(self.cycle_contexts.values())

        # 取消识别和超时任务，实际线程结束前继续保留周期资源。
        tasks = []
        for cycle_context in contexts:
            tasks.extend(cycle_context.deadline_tasks.values())
            if cycle_context.recognition_task is not None:
                tasks.append(cycle_context.recognition_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

        # 已经开始的正式保存继续执行，不取消文件或事务。
        storage_tasks = [
            cycle_context.result_storage_task
            for cycle_context in contexts
            if cycle_context.result_storage_task is not None
        ]
        await asyncio.gather(*storage_tasks, return_exceptions=True)

        # 将尚未完成的周期标记为失败，已保存的周期不重复处理。
        for cycle_context in contexts:
            if cycle_context.cycle.state in {
                CycleState.RUNNING,
                CycleState.SAVING_RESULT,
            }:
                await self.handle_cycle_failure(cycle_context.cycle, shutdown_reason)

        # 等待周期失败和独立后台审计全部保存完毕。
        audit_tasks = [
            cycle_context.failure_audit_task
            for cycle_context in contexts
            if cycle_context.failure_audit_task is not None
        ]
        audit_tasks.extend(tuple(self.background_audit_tasks))
        await asyncio.gather(*audit_tasks, return_exceptions=True)

        # 丢弃退出后的剩余事件。
        self.discard_pending_events()

        # 等待本机初筛线程退出并清除剩余图片引用。
        if self.frame_screening_worker is not None:
            await run_blocking_operation(self.frame_screening_worker.close)

        # 释放全部任务已结束的周期资源。
        for cycle_context in contexts:
            cycle_context.capture_result_pending = False
            cycle_context.ocr_result_pending = False
            self.release_finished_cycle(cycle_context.cycle.cycle_id)

        # 结束机器初始化状态并通知离线。
        self.initialized = False
        self.notify_overall_status()

    def _submit_cycle_debug_report(
        self,
        cycle: Cycle,
        cycle_frames: tuple[CycleFrame, ...],
        frame_debug_records: dict[int, dict],
        *,
        processing_stats: object | None = None,
        ocr_debug: dict | None = None,
        ocr_result: object | None = None,
        ocr_elapsed_ms: float | None = None,
        ocr_error: str | None = None,
        capture_error: str | None = None,
        prepared_frames: tuple | None = None,
        raw_frames: tuple[CameraFrame, ...] = (),
    ) -> None:
        """在开启调试报告时异步提交本轮报告，失败不影响生产周期。"""
        submit_machine_cycle_debug_report(
            getattr(self, "cycle_debug_writer", None),
            cycle,
            self.machine_config,
            self.config,
            self.text_recognizer,
            cycle_frames,
            frame_debug_records,
            processing_stats=processing_stats,
            ocr_debug=ocr_debug,
            ocr_result=ocr_result,
            ocr_elapsed_ms=ocr_elapsed_ms,
            ocr_error=ocr_error,
            capture_error=capture_error,
            prepared_frames=prepared_frames,
            raw_frames=raw_frames,
        )

    async def run_ocr_pipeline(
        self, cycle: Cycle, frames: tuple[CameraFrame, ...]
    ) -> None:
        """识别本轮采集图片，并发送识别结果或失败事件。

        Args:
            cycle: 当前周期，处理前检查其状态。
            frames: 本轮全部原始帧。

        Returns:
            返回示例：
                None  # 最终结果或失败原因通过事件发送
        """
        traceback_text = None
        cycle_context = self.cycle_contexts.get(cycle.cycle_id)
        screening = getattr(cycle_context, "frame_screening", None)
        debug_writer = getattr(self, "cycle_debug_writer", None)
        cycle_frames: tuple[CycleFrame, ...] = ()
        qualified_frames = None
        frame_debug_records: dict[int, dict] = {}
        processing_stats = None
        ocr_debug: dict | None = {} if debug_writer is not None else None
        ocr_elapsed_ms: float | None = None
        report_error = None
        try:
            if screening is not None:
                # 等待本轮尾帧初筛完成，按原始采集顺序取得结果。
                cycle_frames, qualified_roi_frames, processing_stats = (
                    await screening.wait_finished()
                )
                if debug_writer is not None:
                    frame_debug_records = screening.get_debug_records()
                screening_wait_ms = max(
                    0.0,
                    screening.screening_finished_at - screening.capture_finished_at,
                ) * 1000
                cycle.capture_summary.update({
                    "pending_screening_frame_count": screening.pending_at_capture_end,
                    "screening_wait_ms": screening_wait_ms,
                    "screening_elapsed_ms": screening.screening_elapsed_ms,
                    "screening_qualified_frame_count": len(qualified_roi_frames),
                })

                # 记录采集结束后的初筛积压和实际等待耗时。
                logger.debug(
                    "图片初筛完成 machine_id=%s cycle_id=%s，"
                    "停拍未筛完：%s张，停拍后等待：%.0fms，逐张处理耗时合计：%.0fms",
                    cycle.machine_id,
                    cycle.cycle_id,
                    screening.pending_at_capture_end,
                    screening_wait_ms,
                    screening.screening_elapsed_ms,
                )

                # 按采集顺序和配置数量增强合格图片。
                enhancement_started_at = time.perf_counter()
                if debug_writer is None:
                    qualified_frames = await run_blocking_operation(
                        self.text_recognizer.select_and_enhance_frames,
                        qualified_roi_frames,
                        processing_stats,
                        self.config.capture_qualified_frame_count,
                    )
                else:
                    qualified_frames = await run_blocking_operation(
                        self.text_recognizer.select_and_enhance_frames,
                        qualified_roi_frames,
                        processing_stats,
                        self.config.capture_qualified_frame_count,
                        frame_debug_records=frame_debug_records,
                    )
                processing_stats.preparation_elapsed_ms = (
                    screening.screening_elapsed_ms
                    + (time.perf_counter() - enhancement_started_at) * 1000
                )
                qualified_roi_frames = []
            else:
                # 直接调用识别入口时，继续支持整轮图片准备。
                if debug_writer is None:
                    cycle_frames, qualified_frames = await run_blocking_operation(
                        self.text_recognizer.prepare_frames_for_ocr,
                        cycle.cycle_id,
                        cycle.capture_id,
                        cycle.camera_serial,
                        frames,
                        self.config.capture_qualified_frame_count,
                        sensor_roi_y=self.machine_config.camera_region[1],
                        displacement_config=self.machine_config.displacement_filter,
                    )
                else:
                    cycle_frames, qualified_frames = await run_blocking_operation(
                        self.text_recognizer.prepare_frames_for_ocr,
                        cycle.cycle_id,
                        cycle.capture_id,
                        cycle.camera_serial,
                        frames,
                        self.config.capture_qualified_frame_count,
                        sensor_roi_y=self.machine_config.camera_region[1],
                        displacement_config=self.machine_config.displacement_filter,
                        frame_debug_records=frame_debug_records,
                    )

            # 图片准备完成后清空原始 frames 引用。
            frames = ()

            # 图片准备完成后输出保留数量、OCR 图片数量和处理耗时合计。
            processing_stats = getattr(qualified_frames, "stats", None) or FrameProcessingStats(len(cycle_frames))
            logger.info(
                "图片处理完成，初筛保留：%s张，进入OCR：%s张，处理耗时合计：%.0fms，主力图：%s张，备用图：%s张 "
                "machine_id=%s cycle_id=%s",
                processing_stats.displacement_remaining_count,
                len(qualified_frames),
                processing_stats.preparation_elapsed_ms,
                processing_stats.primary_frame_count,
                processing_stats.displacement_remaining_count - processing_stats.primary_frame_count,
                cycle.machine_id,
                cycle.cycle_id,
            )

            # 计算实际 OCR 首末帧的接收时间跨度。
            if qualified_frames:
                first_frame = qualified_frames[0]
                last_frame = qualified_frames[-1]
                frame_span_ms = (last_frame.captured_monotonic - first_frame.captured_monotonic) * 1000

                # 保存 OCR 图片数量和首末帧范围。
                cycle.capture_summary.update({
                    "ocr_frame_count": len(qualified_frames),
                    "first_ocr_frame_id": first_frame.frame_id,
                    "last_ocr_frame_id": last_frame.frame_id,
                    "ocr_frame_span_ms": frame_span_ms,
                })

                # 输出首末帧身份、接收时间和时间跨度。
                logger.debug(
                    "OCR输入范围，首帧：%s/%s，末帧：%s/%s，跨度：%.0fms machine_id=%s cycle_id=%s",
                    first_frame.frame_id,
                    first_frame.captured_at,
                    last_frame.frame_id,
                    last_frame.captured_at,
                    frame_span_ms,
                    cycle.machine_id,
                    cycle.cycle_id,
                )
                del first_frame, last_frame

            # 保留各图片处理阶段的数量和耗时。
            logger.debug(
                "图片处理明细 machine_id=%s cycle_id=%s，ROI裁剪：%s张/%.0fms，"
                "无字过滤后：%s张/%.0fms，边缘过滤后：%s张/%.0fms，图像增强：%s张/%.0fms",
                cycle.machine_id,
                cycle.cycle_id,
                processing_stats.roi_frame_count,
                processing_stats.roi_elapsed_ms,
                processing_stats.no_text_remaining_count,
                processing_stats.no_text_elapsed_ms,
                processing_stats.edge_remaining_count,
                processing_stats.edge_elapsed_ms,
                processing_stats.enhanced_count,
                processing_stats.enhancement_elapsed_ms,
            )

            # 图片准备完成后，再确认当前周期仍在运行。
            if cycle.state != CycleState.RUNNING:
                return

            # 没有合格帧时，记录跳过识别和转人工复核。
            if not qualified_frames:
                logger.warning(
                    "图片全部被过滤，跳过OCR，需要人工复核 machine_id=%s cycle_id=%s，采集%s张",
                    cycle.machine_id,
                    cycle.cycle_id,
                    len(cycle_frames),
                )

                # 生成没有合格图片的待复核结果。
                result = self.text_recognizer.create_no_qualified_frames_result(
                    cycle_frames
                )
                self._submit_cycle_debug_report(
                    cycle,
                    cycle_frames,
                    frame_debug_records,
                    processing_stats=processing_stats,
                    ocr_debug=ocr_debug,
                    ocr_result=result,
                )
                event_type, payload = EventType.OCR_COMPLETED, result
            else:
                # 记录开始 OCR 排队的时间，用于统计实际等待时长。
                wait_started = time.monotonic()

                # 等待空闲 OCR Worker。
                async with self.text_recognizer.acquire_ocr_access() as ocr_process:
                    # 排队期间当前周期可能已经结束，取得 OCR 使用权后再次确认状态。
                    if cycle.state != CycleState.RUNNING:
                        logger.debug(
                            "OCR排队结束时本轮周期已失效，已取消识别 machine_id=%s cycle_id=%s，周期状态：%s",
                            cycle.machine_id,
                            cycle.cycle_id,
                            cycle.state.value,
                        )
                        return

                    # 记录 OCR 真正开始处理的时间，用于统计识别耗时。
                    processing_started = time.monotonic()
                    logger.info(
                        "OCR开始识别 machine_id=%s cycle_id=%s，图片：%s张",
                        cycle.machine_id,
                        cycle.cycle_id,
                        len(qualified_frames),
                    )

                    # 记录实际取得的 Worker 和本次排队耗时。
                    logger.debug(
                        "OCR调度 machine_id=%s cycle_id=%s，进程：%s，排队耗时：%.0fms",
                        cycle.machine_id,
                        cycle.cycle_id,
                        ocr_process.process_id,
                        (processing_started - wait_started) * 1000,
                    )

                    # 在线程中识别合格帧，并生成最终文字和证据图片。
                    try:
                        with self.text_recognizer.request_ocr(
                            ocr_process,
                            cycle.machine_id,
                            cycle.cycle_id,
                            self.config.ocr_result_timeout_ms / 1000,
                        ):
                            if ocr_debug is None:
                                result = await (
                                    self.text_recognizer.recognize_qualified_frames_async(
                                        ocr_process,
                                        cycle.cycle_id,
                                        cycle_frames,
                                        qualified_frames,
                                    )
                                )
                            else:
                                result = await (
                                    self.text_recognizer.recognize_qualified_frames_async(
                                        ocr_process,
                                        cycle.cycle_id,
                                        cycle_frames,
                                        qualified_frames,
                                        ocr_debug=ocr_debug,
                                    )
                                )
                    except (OCRProcessingError, OcrProcessError):
                        # OCR 执行失败时记录已经处理的时间。
                        ocr_elapsed_ms = (time.monotonic() - processing_started) * 1000
                        logger.debug(
                            "OCR执行返回失败 machine_id=%s cycle_id=%s，耗时 %.3f 秒",
                            cycle.machine_id,
                            cycle.cycle_id,
                            ocr_elapsed_ms / 1000,
                        )
                        raise

                    # 读取最终置信度，旧对象缺失字段时使用空元组。
                    ocr_elapsed_ms = (time.monotonic() - processing_started) * 1000
                    recognized_confidences = getattr(result, "recognized_confidences", ())
                    text_confidence_items = []

                    # 按文字顺序格式化分数，缺失分数时标记未提供。
                    for line_index, recognized_text in enumerate(result.recognized_lines):
                        confidence_text = (
                            f"{recognized_confidences[line_index]:.3f}"
                            if line_index < len(recognized_confidences) else "未提供"
                        )
                        text_confidence_items.append(f"{recognized_text}({confidence_text})")

                    # OCR 完成后记录识别数量和耗时。
                    logger.info(
                        "OCR识别完成，文字：%s条，耗时：%.0fms machine_id=%s cycle_id=%s",
                        len(result.recognized_lines),
                        ocr_elapsed_ms,
                        cycle.machine_id,
                        cycle.cycle_id,
                    )

                    # 记录最终文字和对应置信度。
                    logger.debug(
                        "识别文字及置信度：%s machine_id=%s cycle_id=%s",
                        "，".join(text_confidence_items) or "无",
                        cycle.machine_id,
                        cycle.cycle_id,
                    )
                    self._submit_cycle_debug_report(
                        cycle,
                        cycle_frames,
                        frame_debug_records,
                        processing_stats=processing_stats,
                        ocr_debug=ocr_debug,
                        ocr_result=result,
                        ocr_elapsed_ms=ocr_elapsed_ms,
                        prepared_frames=getattr(qualified_frames, "prepared_frames", None),
                    )
                    event_type, payload = EventType.OCR_COMPLETED, result
        except asyncio.CancelledError:
            # 周期取消时停止排队初筛，所属线程继续回收在途图片。
            if screening is not None:
                screening.cancel()
            raise
        except OcrAbortedError:
            # 主动停止后由系统退出流程处理本轮周期。
            return
        except OcrProcessError as error:
            # 原始进程故障继续交给既有完成回调处理。
            report_error = error
            raise
        except OCRProcessingError as error:
            # 图片准备或 OCR 出现已知错误时，发送本轮失败事件。
            report_error = error
            logger.exception(
                "OCR识别失败 machine_id=%s cycle_id=%s，原因：%s",
                cycle.machine_id,
                cycle.cycle_id,
                summarize_log_reason(error),
            )
            await asyncio.sleep(0)
            event_type, payload = EventType.OCR_FAILED, str(error)
            traceback_text = format_exception_traceback(error)
        finally:
            if debug_writer is not None:
                # 系统可能先登记进程故障再取消识别任务，仍用原周期首因补报。
                if cycle_context is not None and cycle_context.ocr_failure is not None:
                    report_error = cycle_context.ocr_failure
                if report_error is not None:
                    if not cycle_frames and screening is not None:
                        frame_debug_records = screening.get_debug_records()
                    self._submit_cycle_debug_report(
                        cycle,
                        cycle_frames,
                        frame_debug_records,
                        processing_stats=processing_stats,
                        ocr_debug=ocr_debug,
                        ocr_elapsed_ms=ocr_elapsed_ms,
                        ocr_error=str(report_error),
                        prepared_frames=getattr(qualified_frames, "prepared_frames", None),
                        raw_frames=frames,
                    )

        # 交付事件前清空识别输入，避免等待期间继续持有淘汰原图。
        frames = ()
        cycle_frames = ()
        qualified_frames = None

        # 只有当前周期仍在运行时才发送 OCR 结果。
        if cycle.state == CycleState.RUNNING:
            if event_type == EventType.OCR_COMPLETED:
                # 调试报告关闭时，只为本轮实际要保存的证据保留原图预算。
                if screening is not None and debug_writer is None:
                    evidence_frames = (
                        result.review_frames if result.review_reason is not None else result.selected_frames
                    )
                    self.frame_screening_worker.retain_evidence_frames(screening, evidence_frames)

                # 记录从受理START到本轮OCR结果返回的总耗时。
                start_to_ocr_result_ms = (
                    time.monotonic() - cycle.capture_start_time
                ) * 1000
                cycle.capture_summary["start_to_ocr_result_ms"] = start_to_ocr_result_ms
                timing_logger.debug(
                    "START到OCR结果返回 machine_id=%s cycle_id=%s，耗时%.0fms",
                    cycle.machine_id,
                    cycle.cycle_id,
                    start_to_ocr_result_ms,
                )

            # 标记结果中的图片尚待处理，事件处理前不释放本轮资源。
            cycle_context = self.cycle_contexts[cycle.cycle_id]
            cycle_context.ocr_result_pending = event_type == EventType.OCR_COMPLETED
            try:
                await self.publish_event(RuntimeEvent(
                    event_type,
                    cycle.machine_id,
                    cycle.cycle_id,
                    payload,
                    traceback_text=traceback_text,
                ))
            except asyncio.CancelledError:
                # 入队等待被取消时清除未发送图片的占用标志。
                cycle_context.ocr_result_pending = False
                raise
            except Exception:
                # OCR 结果发送失败时记录异常，并结束当前后台任务。
                logger.exception("OCR结果交付到周期流程失败 machine_id=%s cycle_id=%s", cycle.machine_id, cycle.cycle_id)
                raise

    async def handle_frequency_measured(
        self, cycle: Cycle, event: RuntimeEvent
    ) -> None:
        """按收到的顺序保存本轮有效频率读数。

        Args:
            cycle: 事件所属的周期档案。
            event: 包含事件类型、机器编号、周期编号和数据的业务事件。

        Returns:
            返回示例：
                None  # 已保存有效频率，或已登记迟到读数的后台审计
        """
        # 分开读取频率数值与随事件传入的截图。
        reading: FrequencyReading = event.payload
        measurement = reading.measurement

        # 本轮频率采集已经结束时，后续读数只记录为迟到数据。
        if cycle.frequency_state != FrequencyState.RUNNING:
            create_time = time.time()

            # 固定事件字段并提交后台异常保存任务。
            audit_task = asyncio.create_task(
                run_blocking_operation(
                    self.database.save_abnormal_event,
                    "迟到的频率读数",
                    create_time=create_time,
                    machine_id=event.machine_id,
                    cycle_id=event.cycle_id,
                    event_type=event.event_type,
                    event_id=event.event_id,
                    frequency_meter_serial=measurement.frequency_meter_serial,
                    frequency_value_hz=measurement.value_hz,
                    traceback_text=event.traceback_text,
                )
            )

            # 登记独立审计及完成回调，结束本次事件处理。
            self.background_audit_tasks.add(audit_task)
            audit_task.add_done_callback(self.handle_background_audit_finished)
            return

        # 尾窗按到达时间筛选已确认的读数。
        is_tail = self.frequency_tail_cycle_id == cycle.cycle_id
        if is_tail:
            deadline = cycle.capture_stop_time + self.config.close_tail_window_ms / 1000
            if event.received_monotonic > deadline:
                return

        # 保存读数与该读数的确认帧。
        cycle.measurement_frequencies.append(measurement)
        self.cycle_contexts[cycle.cycle_id].frequency_image = reading.image

        # 短尾窗取得第一条新稳数时马上结算。
        if is_tail:
            await self.finish_frequency_tail(has_new_reading=True)

    async def try_finalize_cycle_result(self, cycle: Cycle, event: RuntimeEvent | None = None) -> None:
        """检查本轮周期是否完成，条件满足后启动结果保存任务。

        Args:
            cycle: 待检查完成条件的本轮周期档案。
            event: 本次触发检查的现场事件。

        Returns:
            返回示例：
                None  # 条件不足时继续等待，否则已启动本轮结果保存
        """
        cycle_context = self.cycle_contexts.get(cycle.cycle_id)
        if cycle_context is None:
            return

        # 当前周期已经不在运行时，不再继续保存结果。
        if cycle.state != CycleState.RUNNING:
            return

        # 队列故障期间恢复执行的当前事件不再生成正式结果。
        if self.event_queue_failed:
            failure_reason = f"机器事件队列已满 machine_id={self.machine_config.machine_id}"
            await self.handle_cycle_failure(cycle, failure_reason)
            return

        # 按本轮初筛首因或 OCR 状态记录异常主因。
        if cycle.ocr_state in {OCRState.FAILED, OCRState.TIMED_OUT}:
            screening = cycle_context.frame_screening
            if cycle.ocr_state == OCRState.TIMED_OUT:
                failure_reason = "OCR 识别超时"
            elif screening is not None and screening.error is not None:
                failure_reason = "图片初筛失败"
            else:
                failure_reason = "OCR 识别执行失败"
            await self.handle_cycle_failure(
                cycle,
                failure_reason,
                event=event,
                traceback_text=cycle_context.failure_traceback_text,
            )
            return

        # 等待现场停拍、OCR 完成、频率收尾后一起落盘。
        if (
            cycle.capture_stop_time is None
            or self.active_cycle_id == cycle.cycle_id
            or cycle.ocr_state != OCRState.COMPLETED
            or cycle.frequency_state == FrequencyState.RUNNING
        ):
            return

        # 记录本轮周期结束时间。
        cycle.finish_time = datetime.now(timezone.utc).isoformat()

        # 读取本轮最终频率和 OCR 结果。
        final_frequency = cycle.final_frequency
        ocr_result = cycle.ocr_result

        # 汇总需要人工复核的原因。
        review_reasons = []
        if ocr_result.review_reason is not None:
            review_reasons.append(ocr_result.review_reason)

        if final_frequency is None:
            review_reasons.append("缺少频率")
        needs_review = bool(review_reasons)
        review_reason = "；".join(review_reasons) if review_reasons else None

        # 按 OCR 复核原因选择要保存的皮带证据。
        if ocr_result.review_reason is not None:
            evidence_frames = ocr_result.review_frames
        else:
            evidence_frames = ocr_result.selected_frames

        # 按月库使用的完成日生成本轮证据目录。
        finish_date = get_local_finish_date(cycle.finish_time)
        evidence_directory = self.config.evidence_directory / finish_date.strftime("%Y/%m/%d")
        evidence_directory = evidence_directory / cycle.machine_id / cycle.cycle_id

        # 生成本轮要写入数据库的周期记录。
        record = CycleRecord(
            machine_id=cycle.machine_id,
            machine_name=self.machine_config.machine_name,
            cycle_id=cycle.cycle_id,
            start_time=cycle.start_time,
            finish_time=cycle.finish_time,
            recognized_lines=tuple(ocr_result.recognized_lines),
            backup_lines=ocr_result.backup_lines,
            final_frequency_hz=final_frequency.value_hz if final_frequency else None,
            measurement_frequencies=tuple(
                asdict(measurement) for measurement in cycle.measurement_frequencies
            ),
            evidence_directory=evidence_directory,
            needs_review=needs_review,
            review_reason=review_reason,
            frequency_image_path=FREQUENCY_IMAGE_PATH if cycle_context.frequency_image is not None else None,
        )

        # 将当前周期状态改为正在保存结果。
        cycle.state = CycleState.SAVING_RESULT

        # 通知界面开始保存周期结果。
        if self.notify_cycle_progress is not None:
            self.notify_cycle_progress(
                cycle.machine_id,
                cycle.cycle_id,
                ProgressStage.EVIDENCE_STORAGE,
                ProgressStatus.RUNNING,
            )

        # 清空 Cycle 中的 OCR 结果引用。
        cycle.ocr_result = None

        # 记录即将保存的证据图片数量。
        logger.debug(
            "准备保存周期结果 machine_id=%s cycle_id=%s，证据：%s张",
            cycle.machine_id,
            cycle.cycle_id,
            len(evidence_frames),
        )

        # 启动本轮保存任务，不阻塞机器事件和 DI 轮询。
        cycle_context.result_storage_task = asyncio.create_task(
            self.store_cycle_result(cycle, record, evidence_frames)
        )
        cycle_context.result_storage_task.add_done_callback(
            lambda task: self.handle_result_storage_finished(task, cycle.cycle_id)
        )

    def handle_result_storage_finished(
        self,
        task: asyncio.Task[None],
        cycle_id: str,
    ) -> None:
        """回收结果保存任务，上报未处理异常并检查周期释放条件。

        Args:
            task: 已结束的结果保存任务。
            cycle_id: 保存任务所属周期。

        Returns:
            返回示例：
                None  # 保存任务已回收，异常已上报且当前周期已检查释放条件
        """
        # 清空已结束的保存任务引用。
        cycle_context = self.cycle_contexts.get(cycle_id)
        if cycle_context is not None and cycle_context.result_storage_task is task:
            cycle_context.result_storage_task = None

        # 保存任务意外取消或失败时通知系统故障入口。
        if task.cancelled():
            self.on_system_failure(RuntimeError("周期结果保存任务意外取消"))
        else:
            error = task.exception()
            if error is not None:
                self.on_system_failure(error)

        # 释放已完成的周期，并通知状态等待方。
        self.release_finished_cycle(cycle_id)
        self.state_changed.set()

    async def store_cycle_result(
        self,
        cycle: Cycle,
        record: CycleRecord,
        evidence_frames: tuple[CycleFrame, ...],
    ) -> None:
        """保存证据和周期记录，并更新所属周期的最终状态。

        Args:
            cycle: 当前正在保存结果的周期。
            record: 本轮正式周期记录。
            evidence_frames: 本轮需要保存的证据帧。

        Returns:
            返回示例：
                None  # 本轮结果已保存，或已按现有失败流程处理
        """
        # 在线程中一起保存证据图片和周期记录。
        frequency_image = self.cycle_contexts[cycle.cycle_id].frequency_image
        try:
            await run_blocking_operation(
                self.save_evidence_images_and_cycle_record,
                record,
                evidence_frames,
                frequency_image,
            )
        except (MvsError, ImageEncodingError) as error:
            # 保存证据图片编码错误。
            cycle.errors.append(str(error))

            # 通知界面周期结果保存失败。
            if self.notify_cycle_progress is not None:
                self.notify_cycle_progress(
                    cycle.machine_id,
                    cycle.cycle_id,
                    ProgressStage.EVIDENCE_STORAGE,
                    ProgressStatus.FAILED,
                )

            # 证据图片编码失败时，本轮周期按失败处理。
            await self.handle_cycle_failure(cycle, "证据图片编码失败", traceback_text=format_exception_traceback(error))
            return
        except EvidenceWriteError as error:
            # 写盘最终失败时先禁止各机开新周期，再报告故障。
            self.stop_all_starts()
            logger.error(
                "证据图片保存失败 machine_id=%s cycle_id=%s，原因：%s",
                cycle.machine_id,
                cycle.cycle_id,
                summarize_log_reason(error),
            )

            # 通知界面周期结果保存失败。
            if self.notify_cycle_progress is not None:
                self.notify_cycle_progress(
                    cycle.machine_id,
                    cycle.cycle_id,
                    ProgressStage.EVIDENCE_STORAGE,
                    ProgressStatus.FAILED,
                )

            # 证据图片写入失败时，先结束本轮周期，再按系统故障处理。
            await self.handle_cycle_failure(
                cycle,
                "证据图片保存失败",
                system_error=error,
                traceback_text=format_exception_traceback(error),
            )
            return
        except (CommitIntegrityConflictError, MonthSchemaError, OSError, sqlite3.Error) as error:
            # 写库最终失败时先禁止各机开新周期，再区分提交冲突和其他故障。
            self.stop_all_starts()
            failure_reason = (
                "周期记录提交冲突"
                if isinstance(error, CommitIntegrityConflictError)
                else "周期结果入库失败"
            )
            logger.error(
                "周期结果保存失败 machine_id=%s cycle_id=%s，原因：%s",
                cycle.machine_id,
                cycle.cycle_id,
                summarize_log_reason(error),
            )

            # 通知界面周期结果保存失败。
            if self.notify_cycle_progress is not None:
                self.notify_cycle_progress(
                    cycle.machine_id,
                    cycle.cycle_id,
                    ProgressStage.EVIDENCE_STORAGE,
                    ProgressStatus.FAILED,
                )

            # 数据库保存失败时，先结束本轮周期，再按系统故障处理。
            await self.handle_cycle_failure(
                cycle,
                failure_reason,
                system_error=error,
                traceback_text=format_exception_traceback(error),
            )
            return

        # 将当前周期状态改为已保存。
        cycle.state = CycleState.COMMITTED

        # 通知界面周期结果保存完成。
        if self.notify_cycle_progress is not None:
            self.notify_cycle_progress(
                cycle.machine_id,
                cycle.cycle_id,
                ProgressStage.EVIDENCE_STORAGE,
                ProgressStatus.SUCCESS,
            )

        # 整理本轮结果的复核提示。
        review_message = "人工复核：否"
        if record.needs_review:
            review_message = "人工复核：是，原因：" + summarize_log_reason(record.review_reason)

        # 记录本轮周期结果保存完成。
        logger.info("周期结果已保存 machine_id=%s cycle_id=%s，%s", cycle.machine_id, cycle.cycle_id, review_message)

    def save_evidence_images_and_cycle_record(
        self,
        record: CycleRecord,
        evidence_frames: tuple[CycleFrame, ...],
        frequency_image: np.ndarray | None = None,
    ) -> None:
        """逐张保存证据图片，再写入本轮周期记录。

        Args:
            record: 本轮周期的业务字段和证据图片目录。
            evidence_frames: 本轮需要保存的原始帧。
            frequency_image: 本轮频率仪截图，无图时为空。

        Returns:
            返回示例：
                None  # 证据图片和周期记录均已保存
        """
        # 从本轮监测配置固定文件后缀和相机编码格式。
        evidence_image_format = self.config.evidence_image_format
        encode_image = partial(
            self.camera.encode_image,
            image_format=evidence_image_format,
        )

        # 保存本轮证据图片，失败时由图片存储模块清理本次新建文件。
        write_result = save_evidence_images(
            evidence_directory=record.evidence_directory,
            evidence_frames=evidence_frames,
            encode_image=encode_image,
            evidence_image_format=evidence_image_format,
            machine_id=record.machine_id,
            cycle_id=record.cycle_id,
            frequency_image=frequency_image,
        )

        # 所有证据图片保存成功后，再写入周期记录。
        try:
            self.database.write_cycle_record(record)
        except Exception:
            # 数据库失败时只清理本次新建的图片和空目录。
            cleanup_evidence_write(write_result)
            raise

    def schedule_timeout(
        self, cycle: Cycle, event_type: EventType, timeout_ms: float, *, start_time: float | None = None,
    ) -> None:
        """为当前周期启动指定类型的超时任务。

        Args:
            cycle: 当前周期。
            event_type: 周期关闭或 OCR 超时事件类型。
            timeout_ms: 等待毫秒数。
            start_time: 已知的计时起点，省略时从任务开始等待。

        Returns:
            返回示例：
                None  # 超时任务已按事件类型保存
        """
        async def publish_timeout() -> None:
            """等待超时时间到达，然后发送带有原周期编号的超时事件。

            Args:
                无外部参数。

            Returns:
                返回示例：
                    None  # 超时事件已发送，或任务被提前取消
            """
            # 已到期也交回事件循环，让已入队的按时读数先处理。
            remaining_seconds = timeout_ms / 1000
            if start_time is not None:
                remaining_seconds = max(0, start_time + remaining_seconds - time.monotonic())
            await asyncio.sleep(remaining_seconds)

            # 发送带有原周期编号的超时事件。
            await self.publish_event(RuntimeEvent(event_type, cycle.machine_id, cycle.cycle_id))

        # 保存本轮这个类型的超时任务。
        cycle_context = self.cycle_contexts[cycle.cycle_id]
        task = asyncio.create_task(publish_timeout())
        cycle_context.deadline_tasks[event_type] = task
        task.add_done_callback(
            lambda finished: self.handle_deadline_finished(
                finished,
                cycle.cycle_id,
                event_type,
            )
        )
