"""在线程中采集一轮图片，并一次性发送给对应周期。"""

import asyncio
import logging
import math
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from src.logging_config import format_exception_traceback, summarize_log_reason
from src.async_utils import run_in_thread_pool
from src.enums import EventType
from src.config_util import DEFAULT_COLD_START_INTERVAL_MS, DEFAULT_QUALIFIED_FRAME_COUNT
from src.models import CaptureResult, RuntimeEvent, PublishEvent
from src.camera.hikrobot_sdk import CameraFrame, MvsCamera
from src.exceptions import CameraParameterError, MvsError, OCRProcessingError


logger = logging.getLogger(__name__)


@dataclass(eq=False)
class CaptureTask:
    """保存采集参数、停止信号和完成通知。"""

    sdk_camera: MvsCamera  # 本轮使用的 SDK 相机对象
    capture_start_time: float  # START 事件记录的单调时间
    timeout_ms: int  # 单次取帧超时毫秒数
    capture_submitted_at: float | None = None  # 提交采集线程池的单调时间
    stop_requested: threading.Event = field(default_factory=threading.Event)  # 停止采集通知
    close_deadline: float = field(default=math.inf, init=False)  # 首次现场 CLOSE 入队时刻
    capture_finished: asyncio.Event = field(default_factory=asyncio.Event)  # 采集与停流结束通知
    lock_released: bool = False  # 所属采集锁是否已归还
    capture_timeout_ms: int = 3000  # 等待主力图满额的采集安全超时毫秒数
    qualified_frame_count: int = DEFAULT_QUALIFIED_FRAME_COUNT  # 本轮目标主力图数
    qualified_frame_limit_reached: threading.Event = field(default_factory=threading.Event)  # 主力图满额通知
    qualified_limit_at: float = field(default=math.inf, init=False)  # 初筛主力图达到目标的时刻
    capture_fps: float | None = None  # 本轮固定帧率
    frame_loss_statistics: dict[str, int] = field(default_factory=dict, init=False)  # 本轮停流时的坏帧和跳号统计

    # 保存本轮图片交接入口和交接失败结果。
    on_frame_received: Callable[[CameraFrame, int], None] | None = None
    on_capture_finished: Callable[[], None] | None = None
    frame_processing_error: OCRProcessingError | None = None  # 本轮图片交接错误
    cold_start_duration_ms: int = 0
    cold_start_interval_ms: int = DEFAULT_COLD_START_INTERVAL_MS
    collect_debug: bool = False
    _failed_result: CaptureResult | None = field(default=None, init=False, repr=False)

    def stop_at_close(self, closed_at: float) -> None:
        """固定本轮首次 CLOSE 截止时间，并通知采集线程停拍。

        Args:
            closed_at: 现场 CLOSE 入队时的单调时间。

        Returns:
            None，已通知本轮停止读取。
        """
        self.close_deadline = min(self.close_deadline, closed_at)
        self.stop_requested.set()

    def mark_qualified_limit(self) -> None:
        """记录主力图满额时刻，通知采集线程在本次读取完成后停拍。"""
        self.qualified_limit_at = time.monotonic()
        self.qualified_frame_limit_reached.set()

    def take_failed_result(self) -> CaptureResult | None:
        """取走停流后的故障采集快照，释放任务持有的原图引用。

        Returns:
            故障前的原图和采集统计，未保留故障快照时为 None。
        """
        result = self._failed_result
        self._failed_result = None
        return result

    def run_capture(self) -> CaptureResult:
        """循环采集图片，停止相机后返回整轮图片和统计。

        Args:
            无外部参数。

        Returns:
            返回示例：
                CaptureResult(
                    frames=(),  # 本轮原始帧集合
                    statistics={
                        "capture_duration_seconds": 2.005,  # 实际拍照耗时秒数
                        "received_frame_count": 0,  # SDK 接收帧数
                        "abnormal_image_count": 0,  # 丢弃的异常帧总数
                        "packet_loss_frame_count": 0,  # 其中 SDK 报告丢包的帧数
                        "lost_packet_count": 0,  # 丢包帧报告的包数
                        "invalid_payload_frame_count": 0,  # 其中 Mono8 长度异常帧数
                        "retained_frame_count": 0,  # 保存帧数
                        "cold_start_skipped_frame_count": 0,  # 冷启动跳过的有效帧数
                        "cold_start_retained_frame_count": 0,  # 冷启动放行的有效帧数
                        "cold_start_duration_ms": 0,  # 本轮冷启动窗口，关闭时为 0
                        "cold_start_interval_ms": 0,  # 本轮冷启动抽帧间隔，关闭时为 0
                        "capture_timeout_ms": 3000,  # 采集安全超时上限
                        "qualified_frame_count": 24,  # 本轮目标主力图数
                        "stop_reason": "qualified_frame_count",  # 停止原因
                        "actual_frame_rate_fps": 0.0,  # 主机实际收到的有效帧平均 FPS
                        "target_capture_fps": 80.0,  # 本轮固定帧率目标
                        "accepted_capture_fps": 80.0,  # 相机读回的帧率，未设置时为 None
                        "resulting_frame_rate_fps": 80.0,  # 设备预计输出帧率，节点不可用时为 None
                        "capture_thread_wait_ms": 20.0,  # 提交到采集线程执行的毫秒数
                        "sdk_prepare_ms": 30.0,  # 确认帧率到清空缓存的毫秒数，未启动时为 None
                        "fps_prepare_ms": 5.0,  # 其中帧率节点读写耗时，单位毫秒
                        "first_frame_wait_ms": None,  # SDK 就绪到首帧返回的毫秒数，无首帧时为 None
                        "start_to_first_frame_ms": None,  # START 到首帧返回的毫秒数，无首帧时为 None
                        "read_loop_finished_ms": 3855.0,  # START 到取帧循环结束的毫秒数
                        "capture_timeout_overrun_ms": 0.0,  # 超出采集超时的毫秒数
                        "stop_grabbing_ms": 16.0,  # 停止取流调用的毫秒数
                        "read_call_count": 0,  # 正常返回的取帧调用次数
                        "empty_read_count": 0,  # 取帧返回 None 的次数
                        "max_read_frame_ms": None,  # 最长取帧调用毫秒数，无调用时为 None
                        "max_frame_interval_ms": None,  # 相邻有效帧最大返回间隔，不足两帧时为 None
                        "max_capture_gap_ms": 0.0,  # 首个有效帧后，采集窗口内最长的连续无有效图像时间
                        "last_frame_returned_ms": None,  # START 到末帧返回的毫秒数，无帧时为 None
                        "first_frame_number": None,  # 首个可用 SDK 帧编号，无编号时为 None
                        "last_frame_number": None,  # 最后一个可用 SDK 帧编号，无编号时为 None
                        "frame_number_gap_count": 0,  # SDK 帧编号向前跳号次数
                        "possible_missing_frame_count": 0,  # 向前跳号的疑似缺口数量
                        "nonincreasing_frame_number_count": 0,  # SDK 帧编号不递增次数
                    },
                )
        """
        # 记录采集线程实际开始时间。
        thread_started_at = time.monotonic()
        sdk_start_at = None
        sdk_ready_at = None
        first_frame_at = None

        # 初始化取帧耗时和有效帧返回时间统计。
        read_call_count = 0
        empty_read_count = 0
        max_read_frame_ms = None
        max_frame_interval_ms = None
        last_frame_at = None
        last_window_frame_at = None
        max_capture_gap_ms = 0.0

        # 初始化 SDK 帧编号和疑似缺口统计。
        first_frame_number = None
        last_frame_number = None
        previous_frame_number = None
        frame_number_gap_count = 0
        possible_missing_frame_count = 0
        nonincreasing_frame_number_count = 0

        # 用整数纳秒判定毫秒窗和节拍边界，避免浮点误差漏放到点帧。
        cold_start_duration_ns = self.cold_start_duration_ms * 1_000_000
        cold_start_interval_ns = self.cold_start_interval_ms * 1_000_000
        next_cold_start_slot_ns = None
        cold_start_skipped_frame_count = 0
        cold_start_retained_frame_count = 0

        # 记录本轮开始前的 SDK 累计帧数和异常图像次数。
        initial_frame_count = self.sdk_camera.received_frame_count
        initial_abnormal_image_count = self.sdk_camera.abnormal_image_count
        initial_packet_loss_frames = self.sdk_camera.packet_loss_frame_count
        initial_lost_packets = self.sdk_camera.lost_packet_count
        initial_invalid_count = self.sdk_camera.invalid_payload_frame_count

        # 准备本轮图片和停止状态。
        frames = []
        timeout_deadline = None
        stop_reason = None
        capture_error = None
        accepted_capture_fps = None
        resulting_frame_rate_fps = None
        fps_prepare_ms = None

        try:
            # 将本轮参数配置计入 SDK 准备耗时。
            if not self.stop_requested.is_set():
                sdk_start_at = time.monotonic()

            # 开始取流前设置本轮固定帧率。
            if not self.stop_requested.is_set() and self.capture_fps is not None:
                accepted_capture_fps = self.sdk_camera.prepare_capture_fps(self.capture_fps)
                resulting_frame_rate_fps = self.sdk_camera.resulting_frame_rate
                fps_prepare_ms = (time.monotonic() - sdk_start_at) * 1000

            # 未收到停止信号时启动取流。
            if not self.stop_requested.is_set():
                self.sdk_camera.start_grabbing()
                sdk_ready_at = time.monotonic()

                # SDK 就绪后计算采集安全超时截止时间。
                timeout_deadline = sdk_ready_at + self.capture_timeout_ms / 1000

            # 每次取帧前先处理外部停止，再检查采集期限。
            while True:
                if self.stop_requested.is_set():
                    stop_reason = (
                        "frame_processing_failed"
                        if self.frame_processing_error is not None else "external_close"
                    )
                    break

                # 达到安全超时时停止，不再发起下一次 SDK 读取。
                capture_checked_at = time.monotonic()
                if capture_checked_at >= timeout_deadline:
                    stop_reason = "capture_timeout"
                    break

                # 初筛满额时停止拍照。
                if self.qualified_frame_limit_reached.is_set():
                    stop_reason = "qualified_frame_count"
                    break

                # 单帧等待上限取配置值和本轮剩余毫秒数中的较小值。
                remaining_ms = math.ceil((timeout_deadline - capture_checked_at) * 1000)
                read_timeout_ms = min(self.timeout_ms, remaining_ms)

                # 统计完整取帧调用耗时，包含等待、复制和缓存释放。
                read_started_at = time.monotonic()
                frame = self.sdk_camera.read_frame(self.stop_requested, read_timeout_ms)
                read_finished_at = time.monotonic()
                read_frame_ms = (read_finished_at - read_started_at) * 1000
                read_call_count += 1
                max_read_frame_ms = (
                    read_frame_ms
                    if max_read_frame_ms is None
                    else max(max_read_frame_ms, read_frame_ms)
                )

                # CLOSE 前已发起的读取保留尾帧，之后发起的读取不交给初筛。
                if read_started_at > self.close_deadline:
                    stop_reason = "external_close"
                    break

                # 无帧时累计空返回次数。
                if frame is None:
                    empty_read_count += 1
                else:
                    # 记录有效帧返回时间和相邻有效帧的最大间隔。
                    if first_frame_at is None:
                        first_frame_at = read_finished_at
                    if last_frame_at is not None:
                        interval_ms = (read_finished_at - last_frame_at) * 1000
                        max_frame_interval_ms = (
                            interval_ms
                            if max_frame_interval_ms is None
                            else max(max_frame_interval_ms, interval_ms)
                        )
                    last_frame_at = read_finished_at

                    # 断帧统计覆盖全部有效帧，晚于采集窗口返回的尾帧另按截止时间结算。
                    if read_finished_at <= min(timeout_deadline, self.close_deadline, self.qualified_limit_at):
                        last_window_frame_at = read_finished_at
                        max_capture_gap_ms = max_frame_interval_ms or 0.0

                    # 记录可用 SDK 帧编号，跳过没有编号的测试帧。
                    frame_number = getattr(frame, "frame_number", None)
                    if frame_number is not None:
                        if first_frame_number is None:
                            first_frame_number = frame_number
                        last_frame_number = frame_number

                        # 向前跳号累计疑似缺口，回绕或重置只累计不递增次数。
                        if previous_frame_number is not None:
                            frame_number_step = frame_number - previous_frame_number
                            if frame_number_step > 1:
                                frame_number_gap_count += 1
                                possible_missing_frame_count += frame_number_step - 1
                            elif frame_number_step <= 0:
                                nonincreasing_frame_number_count += 1
                    previous_frame_number = frame_number

                    # 窗内首帧立即放行，后续沿固定节拍推进，跨过的节拍不补放。
                    retain_frame = True
                    if cold_start_duration_ns:
                        elapsed_ns = round((frame.received_monotonic - self.capture_start_time) * 1_000_000_000)
                        if 0 <= elapsed_ns < cold_start_duration_ns:
                            if next_cold_start_slot_ns is None:
                                next_cold_start_slot_ns = elapsed_ns
                            if elapsed_ns < next_cold_start_slot_ns:
                                cold_start_skipped_frame_count += 1
                                retain_frame = False
                            else:
                                elapsed_slots = (elapsed_ns - next_cold_start_slot_ns) // cold_start_interval_ns
                                next_cold_start_slot_ns += (elapsed_slots + 1) * cold_start_interval_ns
                                cold_start_retained_frame_count += 1

                    # 只交接放行帧，保留帧按连续序号送入初筛。
                    if retain_frame:
                        frames.append(frame)
                        if self.on_frame_received is not None:
                            try:
                                self.on_frame_received(frame, len(frames))
                            except OCRProcessingError as error:
                                self.frame_processing_error = error
                                stop_reason = "frame_processing_failed"
                                break

                # 读帧后立即响应现场关闭，跳过的帧也走停止检查。
                if self.stop_requested.is_set():
                    stop_reason = (
                        "frame_processing_failed"
                        if self.frame_processing_error is not None else "external_close"
                    )
                    break

                # SDK 返回时已超时则结束采集，保留本次返回的图片。
                if read_finished_at >= timeout_deadline:
                    stop_reason = "capture_timeout"
                    break

                # 保留正在读取的尾帧后响应初筛满额通知。
                if self.qualified_frame_limit_reached.is_set():
                    stop_reason = "qualified_frame_count"
                    break

        except CameraParameterError as error:
            # 记录本轮拍摄参数设置失败。
            capture_error = error
            logger.error("相机拍摄参数设置失败，相机序列号：%s，原因：%s", self.sdk_camera.serial, error)
            raise
        except Exception as error:
            # 保存采集首因。
            capture_error = error

            # 标记相机故障，记录采集异常并继续抛出。
            self.sdk_camera.faulted = True
            logger.exception("相机取流失败，相机序列号：%s", self.sdk_camera.serial)
            raise
        finally:
            # 记录离开取帧循环的时间。
            read_loop_finished_at = time.monotonic()

            # 在同一线程停止取流。
            try:
                stop_grabbing_started_at = time.monotonic()
                self.sdk_camera.stop_grabbing()
            except Exception as cleanup_error:
                # 停流失败时标记相机故障，并记录清理异常。
                self.sdk_camera.faulted = True
                logger.exception("相机停止取流失败，相机序列号：%s", self.sdk_camera.serial)

                # 已分类停流错误保留采集首因，未知清理错误仍交给系统处理。
                if capture_error is None or not isinstance(cleanup_error, MvsError):
                    capture_error = cleanup_error
                    raise
            finally:
                # 记录停止取流调用结束的时间。
                stop_grabbing_finished_at = time.monotonic()

                # 在释放采集锁前固定本轮丢帧统计，包含故障退出的周期。
                self.frame_loss_statistics = {
                    "abnormal_image_count": self.sdk_camera.abnormal_image_count - initial_abnormal_image_count,
                    "packet_loss_frame_count": self.sdk_camera.packet_loss_frame_count - initial_packet_loss_frames,
                    "lost_packet_count": self.sdk_camera.lost_packet_count - initial_lost_packets,
                    "invalid_payload_frame_count": self.sdk_camera.invalid_payload_frame_count - initial_invalid_count,
                    "frame_number_gap_count": frame_number_gap_count,
                    "possible_missing_frame_count": possible_missing_frame_count,
                }

                # 正常采集和已开启调试的 SDK 故障使用同一套账本。
                if capture_error is None or (self.collect_debug and isinstance(capture_error, MvsError)):
                    capture_duration_seconds = (
                        read_loop_finished_at - sdk_ready_at if sdk_ready_at is not None else 0.0
                    )
                    valid_frame_count = len(frames) + cold_start_skipped_frame_count
                    actual_frame_rate_fps = (
                        valid_frame_count / capture_duration_seconds if capture_duration_seconds > 0 else 0.0
                    )
                    start_to_first_frame_ms = (
                        (first_frame_at - self.capture_start_time) * 1000 if first_frame_at is not None else None
                    )
                    capture_statistics = {
                        "capture_duration_seconds": capture_duration_seconds,
                        "received_frame_count": self.sdk_camera.received_frame_count - initial_frame_count,
                        **self.frame_loss_statistics,
                        "retained_frame_count": len(frames),
                        "cold_start_skipped_frame_count": cold_start_skipped_frame_count,
                        "cold_start_retained_frame_count": cold_start_retained_frame_count,
                        "cold_start_duration_ms": self.cold_start_duration_ms,
                        "cold_start_interval_ms": self.cold_start_interval_ms if cold_start_duration_ns else 0,
                        "capture_timeout_ms": self.capture_timeout_ms,
                        "qualified_frame_count": self.qualified_frame_count,
                        "stop_reason": stop_reason,
                        "actual_frame_rate_fps": actual_frame_rate_fps,
                        "target_capture_fps": self.capture_fps,
                        "accepted_capture_fps": accepted_capture_fps,
                        "resulting_frame_rate_fps": resulting_frame_rate_fps,
                        "fps_prepare_ms": fps_prepare_ms,
                        "start_to_first_frame_ms": start_to_first_frame_ms,
                        "read_loop_finished_ms": (read_loop_finished_at - self.capture_start_time) * 1000,
                        "max_frame_interval_ms": max_frame_interval_ms,
                    }
                    if capture_error is not None:
                        self._failed_result = CaptureResult(tuple(frames), capture_statistics)

        # 计算已完成的启动阶段耗时，未发生的阶段保留 None。
        sdk_prepare_ms = (
            (sdk_ready_at - sdk_start_at) * 1000 if sdk_ready_at is not None else None
        )
        first_frame_wait_ms = (
            (first_frame_at - sdk_ready_at) * 1000
            if first_frame_at is not None else None
        )

        # 统计提交到采集线程执行的排队时间。
        capture_thread_wait_ms = (
            (thread_started_at - self.capture_submitted_at) * 1000
            if self.capture_submitted_at is not None else 0.0
        )

        # 统计取帧循环超过安全超时和停止取流的耗时。
        capture_timeout_overrun_ms = (
            max(0.0, (read_loop_finished_at - timeout_deadline) * 1000)
            if timeout_deadline is not None else 0.0
        )
        stop_grabbing_ms = (
            stop_grabbing_finished_at - stop_grabbing_started_at
        ) * 1000

        # 计算末帧相对 START 的返回时间。
        last_frame_returned_ms = (
            (last_frame_at - self.capture_start_time) * 1000
            if last_frame_at is not None else None
        )

        # 补上末帧之后仍应采图的时段，排除超时、满额或 CLOSE 后的等待读取时间。
        if last_window_frame_at is not None:
            window_end = min(read_loop_finished_at, timeout_deadline, self.close_deadline, self.qualified_limit_at)
            max_capture_gap_ms = max(max_capture_gap_ms, (window_end - last_window_frame_at) * 1000)

        # 补齐取流诊断并返回本轮全部帧和统计。
        capture_statistics.update({
            "capture_thread_wait_ms": capture_thread_wait_ms,
            "sdk_prepare_ms": sdk_prepare_ms,
            "first_frame_wait_ms": first_frame_wait_ms,
            "capture_timeout_overrun_ms": capture_timeout_overrun_ms,
            "stop_grabbing_ms": stop_grabbing_ms,
            "read_call_count": read_call_count,
            "empty_read_count": empty_read_count,
            "max_read_frame_ms": max_read_frame_ms,
            "last_frame_returned_ms": last_frame_returned_ms,
            "max_capture_gap_ms": max_capture_gap_ms,
            "first_frame_number": first_frame_number,
            "last_frame_number": last_frame_number,
            "nonincreasing_frame_number_count": nonincreasing_frame_number_count,
        })
        return CaptureResult(frames=tuple(frames), statistics=capture_statistics)


class Camera:
    """管理相机采集任务，并按周期发送结果。"""

    def __init__(
        self,
        machine_id: str,
        machine_name: str,
        camera_timeout_ms: int,
        publish_event: PublishEvent,
        on_system_failure: Callable[[Exception], None],
        capture_executor: ThreadPoolExecutor,
        capture_timeout_ms: int = 3000,
        qualified_frame_count: int = DEFAULT_QUALIFIED_FRAME_COUNT,
    ) -> None:
        """登记机器身份、采集任务与业务事件入口。

        Args:
            machine_id: 本机编号。
            machine_name: 本机名称。
            camera_timeout_ms: 单帧读取超时毫秒数。
            publish_event: 整轮采集结果的事件发送入口。
            on_system_failure: 系统故障回调，把采集异常交给运行时处理。
            capture_executor: 本次监测共用的采集专用线程池。
            capture_timeout_ms: 等待主力图满额的采集安全超时毫秒数。
            qualified_frame_count: 本轮停拍和 OCR 共用的目标主力图数。

        Returns:
            返回示例：
                None  # 相机适配器初始化完成
        """
        # 登记机器身份与采集参数。
        self.machine_id = machine_id
        self.machine_name = machine_name
        self.camera_timeout_ms = camera_timeout_ms

        # 登记本轮采集目标参数。
        self.capture_timeout_ms = capture_timeout_ms
        self.qualified_frame_count = qualified_frame_count

        # 登记事件入口与系统故障回调。
        self.publish_event = publish_event
        self.on_system_failure = on_system_failure

        # 保存本次监测共用的采集线程池。
        self.capture_executor = capture_executor

        # 初始化 SDK 相机对象空位。
        self.sdk_camera: MvsCamera | None = None

        # 保存现场采集和采集流程任务。
        self.current_capture: CaptureTask | None = None
        self.capture_workflow_task: asyncio.Task | None = None
        self.unfinished_capture_workflow_tasks: set[asyncio.Task] = set()

    @property
    def available(self) -> bool:
        """返回相机是否可以采集。

        Args:
            无外部参数。

        Returns:
            返回示例：
                True  # 相机已打开且未关闭、无故障
                False  # 相机未打开、已关闭或有故障
        """
        return (
            self.sdk_camera is not None
            and not self.sdk_camera.closed
            and not self.sdk_camera.faulted
        )

    @property
    def is_capturing(self) -> bool:
        """返回相机是否被现场采集占用。

        Args:
            无外部参数。

        Returns:
            返回示例：
                True  # 相机采集锁已被占用
                False  # 相机未打开或采集锁空闲
        """
        return self.sdk_camera is not None and self.sdk_camera.capture_lock.locked()

    def encode_image(
        self,
        camera_frame: CameraFrame,
        image_format: str = "jpg",
    ) -> bytes:
        """将独立相机帧编码为指定格式的图片文件字节。

        Args:
            camera_frame: 已复制到程序内存的原始相机帧。
            image_format: 本轮监测确定的保存格式，接受 jpg 或 bmp。

        Returns:
            bytes  # 当前配置格式的完整图片文件字节
        """
        return self.sdk_camera.encode_image(camera_frame, image_format=image_format)

    def start_capture(
        self,
        cycle_id: str,
        capture_start_time: float,
        *,
        closed_at: float | None = None,
        on_frame_received: Callable[[CameraFrame, int], None] | None = None,
        on_capture_finished: Callable[[], None] | None = None,
        capture_fps: float | None = None,
        cold_start_duration_ms: int = 0,
        cold_start_interval_ms: int = DEFAULT_COLD_START_INTERVAL_MS,
        collect_debug: bool = False,
    ) -> tuple[CaptureTask, asyncio.Task]:
        """启动本轮采集任务，采集结束后一次性发送结果。

        Args:
            cycle_id: 周期编号。
            capture_start_time: START 事件记录的单调时间。
            closed_at: 本轮排队期间已收到 CLOSE 时的采集截止时间。
            on_frame_received: 非阻塞交接已复制帧及本轮帧序号的回调。
            on_capture_finished: 停流且释放采集锁后执行的非阻塞完成回调。
            capture_fps: 本轮开始取流前设置的固定帧率。
            cold_start_duration_ms: 从 START 起的软件抽帧窗口，0 表示关闭。
            cold_start_interval_ms: 冷启动窗口内的放行间隔，单位毫秒。
            collect_debug: SDK 采集失败时是否保留本轮帧和统计供报告使用。

        Returns:
            返回示例：
                (
                    capture_task,  # 所属现场采集任务
                    capture_workflow_task,  # 本轮采集流程任务
                )
        """
        # 取出本机 SDK 相机对象。
        sdk_camera = self.sdk_camera

        # 非阻塞申请相机采集锁，已被占用时抛出异常。
        if not sdk_camera.capture_lock.acquire(blocking=False):
            raise MvsError(f"相机正在采集：{sdk_camera.serial}")
        try:
            # 相机已关闭或有故障时抛出异常。
            if sdk_camera.closed or sdk_camera.faulted:
                raise MvsError(f"相机不可用：{sdk_camera.serial}")

            # 创建本轮任务，登记取帧参数。
            capture_task = CaptureTask(
                sdk_camera=sdk_camera,
                capture_start_time=capture_start_time,
                timeout_ms=self.camera_timeout_ms,
                capture_timeout_ms=self.capture_timeout_ms,
                qualified_frame_count=self.qualified_frame_count,
                on_frame_received=on_frame_received,
                on_capture_finished=on_capture_finished,
                capture_fps=capture_fps,
                cold_start_duration_ms=cold_start_duration_ms,
                cold_start_interval_ms=cold_start_interval_ms,
                collect_debug=collect_debug,
            )

            # START 排队期间现场已结束，沿用未开流的零帧交付流程。
            if closed_at is not None:
                capture_task.stop_at_close(closed_at)

        except Exception:
            # 启动失败时释放相机采集锁。
            sdk_camera.capture_lock.release()
            raise

        # 创建相机采集和结果发送的异步流程。
        capture_workflow = self.capture_and_deliver_result(cycle_id, capture_task)
        try:
            # 将本轮采集流程作为后台任务运行。
            self.capture_workflow_task = asyncio.create_task(capture_workflow)
        except Exception:
            # 创建失败时关闭尚未启动的协程并归还相机占用。
            capture_workflow.close()
            sdk_camera.capture_lock.release()
            raise

        # 登记采集引用与结束回调。
        self.current_capture = capture_task
        capture_workflow_task = self.capture_workflow_task
        self.unfinished_capture_workflow_tasks.add(capture_workflow_task)
        capture_workflow_task.add_done_callback(
            lambda task: self.handle_capture_task_finished(task, capture_task)
        )

        # 记录本轮采集任务已安排。
        logger.debug(
            "相机采集已安排",
            extra={"machine_id": self.machine_id, "cycle_id": cycle_id},
        )

        return capture_task, capture_workflow_task

    def handle_capture_task_finished(
        self,
        task: asyncio.Task,
        capture_task: CaptureTask,
    ) -> None:
        """清除本轮采集和采集流程任务，并报告未处理异常。

        Args:
            task: 已结束的采集流程任务。
            capture_task: 该采集流程任务对应的现场采集任务。

        Returns:
            返回示例：
                None  # 任务引用已移除，异常已报告
        """
        # 释放本轮采集锁，包括后台任务尚未运行就被取消的情况。
        self.finish_capture(capture_task)

        # 清除已结束的采集流程任务。
        self.unfinished_capture_workflow_tasks.discard(task)
        if self.capture_workflow_task is task:
            self.capture_workflow_task = None

        # 任务被取消时不再读取异常。
        if task.cancelled():
            return

        # 将采集或流程错误上报为系统故障。
        error = task.exception()
        if error is not None:
            self.on_system_failure(error)

    def finish_capture(self, capture_task: CaptureTask) -> None:
        """归还所属采集锁并通知停流完成。

        Args:
            capture_task: 已停止或尚未执行即取消的采集任务。

        Returns:
            返回示例：
                None  # 所属锁已归还一次，不清理新轮引用
        """
        # 所属采集锁只归还一次。
        if not capture_task.lock_released:
            capture_task.sdk_camera.capture_lock.release()
            capture_task.lock_released = True
            capture_task.capture_finished.set()

            # 通知本轮图片处理采集已结束，不等待后台初筛。
            if capture_task.on_capture_finished is not None:
                capture_task.on_capture_finished()

        # 仅清理仍指向所属采集的现场引用。
        if self.current_capture is capture_task:
            self.current_capture = None

    async def inform_capture_workflow_stop(
        self,
        capture_task: CaptureTask | None,
    ) -> None:
        """停止指定采集任务，只等待读帧和停止取流完成。

        Args:
            capture_task: 需要停止的本轮采集，None 表示没有采集任务。

        Returns:
            返回示例：
                None  # 指定采集已停止，采集流程仍可继续排队
        """
        if capture_task is not None:
            capture_task.stop_requested.set()
            await capture_task.capture_finished.wait()

    async def capture_and_deliver_result(self, cycle_id: str, capture_task: CaptureTask) -> None:
        """直接在线程中完成采集，再发布本轮结果。

        Args:
            cycle_id: 帧集合所属周期。
            capture_task: 本轮底层采集任务。

        Returns:
            返回示例：
                None  # 整轮结果已发送，采集引用已移除
        """
        capture_error: MvsError | None = None
        try:
            # 提交前已经停止时交付空结果，不启动相机采集线程。
            if capture_task.stop_requested.is_set():
                result = CaptureResult(
                    frames=(),
                    statistics={
                        "capture_timeout_ms": capture_task.capture_timeout_ms,
                        "qualified_frame_count": capture_task.qualified_frame_count,
                        "capture_duration_seconds": 0.0,
                        "received_frame_count": 0,
                        "abnormal_image_count": 0,
                        "packet_loss_frame_count": 0,
                        "lost_packet_count": 0,
                        "invalid_payload_frame_count": 0,
                        "frame_number_gap_count": 0,
                        "possible_missing_frame_count": 0,
                        "retained_frame_count": 0,
                        "cold_start_skipped_frame_count": 0,
                        "cold_start_retained_frame_count": 0,
                        "cold_start_duration_ms": capture_task.cold_start_duration_ms,
                        "cold_start_interval_ms": (
                            capture_task.cold_start_interval_ms if capture_task.cold_start_duration_ms else 0
                        ),
                        "actual_frame_rate_fps": 0.0,
                        "target_capture_fps": capture_task.capture_fps,
                        "accepted_capture_fps": None,
                        "resulting_frame_rate_fps": None,
                        "fps_prepare_ms": None,
                        "max_capture_gap_ms": 0.0,
                        "stop_reason": "external_close",
                    },
                )
            else:
                # 直接提交采集，线程执行前再次检查所属停止信号。
                capture_task.capture_submitted_at = time.monotonic()
                result = await run_in_thread_pool(self.capture_executor, capture_task.run_capture)
        except MvsError as error:
            # 登记本轮明确的相机采集故障。
            capture_error = error
        except Exception:
            # 采集线程未记录过的调度异常在此记录。
            if not capture_task.sdk_camera.faulted:
                logger.exception("相机采集任务发生未分类异常 machine_id=%s", self.machine_id)
            raise
        finally:
            # 归还本轮锁并通知现场停流完成。
            self.finish_capture(capture_task)

            # 每轮汇总一次坏帧和有效帧跳号，保留故障周期的告警。
            losses = capture_task.frame_loss_statistics
            if losses and (losses["abnormal_image_count"] or losses["frame_number_gap_count"]):
                logger.warning(
                    "本轮采集丢弃异常图像：%d张，其中丢包帧：%d张（%d包），长度异常：%d张；有效帧编号缺口：%d处/%d张",
                    losses["abnormal_image_count"],
                    losses["packet_loss_frame_count"],
                    losses["lost_packet_count"],
                    losses["invalid_payload_frame_count"],
                    losses["frame_number_gap_count"],
                    losses["possible_missing_frame_count"],
                    extra={
                        "machine_id": self.machine_id,
                        "cycle_id": cycle_id,
                    },
                )

        # 相机采集故障交给所属机器处理。
        if capture_error is not None:
            # 记录发生采集故障的机器和周期编号。
            logger.error(
                "相机采集失败 machine_id=%s cycle_id=%s，相机序列号：%s，原因：%s",
                self.machine_id,
                cycle_id,
                capture_task.sdk_camera.serial,
                summarize_log_reason(capture_error),
            )

            # 根据相机故障状态选择本轮失败事件。
            event_type = EventType.CAPTURE_FAILED
            if isinstance(capture_error, CameraParameterError) and not capture_task.sdk_camera.faulted:
                event_type = EventType.CAPTURE_SETTINGS_FAILED
            await self.publish_event(RuntimeEvent(
                event_type,
                self.machine_id,
                cycle_id,
                str(capture_error),
                traceback_text=format_exception_traceback(capture_error),
            ))
            return

        # 格式化启动统计，未发生的阶段保留说明。
        startup_timings = {}
        for name in (
            "capture_thread_wait_ms",
            "sdk_prepare_ms",
            "first_frame_wait_ms",
            "start_to_first_frame_ms",
        ):
            value = result.statistics.get(name)
            startup_timings[name] = "未发生" if value is None else f"{value:.1f}ms"

        # 将本轮原始停止原因转换为中文说明。
        stop_reason = result.statistics["stop_reason"]
        stop_reason_text = {
            "qualified_frame_count": f"达到{capture_task.qualified_frame_count}张主力图",
            "capture_timeout": "采集超时",
            "external_close": "现场关闭",
            "frame_processing_failed": "图片处理失败",
        }.get(stop_reason, f"未知停止原因：{stop_reason}")

        # 用一条正式日志记录采集结果。
        accepted_fps = result.statistics["accepted_capture_fps"]
        logger.info(
            "相机采集完成，保留帧：%d张，冷启动跳过：%d张，耗时：%.0fms，"
            "主机有效帧率：%.1fFPS，相机设定读回值：%s，停止原因：%s",
            result.statistics["retained_frame_count"],
            result.statistics["cold_start_skipped_frame_count"],
            result.statistics["capture_duration_seconds"] * 1000,
            result.statistics["actual_frame_rate_fps"],
            "未读回" if accepted_fps is None else f"{accepted_fps:g}FPS",
            stop_reason_text,
            extra={"machine_id": self.machine_id, "cycle_id": cycle_id},
        )

        # 将采集准备阶段和首帧诊断写入详细日志。
        logger.debug(
            "相机准备耗时，线程排队：%s，"
            "SDK准备：%s，首帧等待：%s，START到首帧：%s",
            startup_timings["capture_thread_wait_ms"],
            startup_timings["sdk_prepare_ms"],
            startup_timings["first_frame_wait_ms"],
            startup_timings["start_to_first_frame_ms"],
            extra={"machine_id": self.machine_id, "cycle_id": cycle_id},
        )

        # START 到首帧超出 400ms 时记录告警。
        start_to_first_frame_ms = result.statistics.get("start_to_first_frame_ms")
        if start_to_first_frame_ms is not None and start_to_first_frame_ms > 400:
            logger.warning(
                "相机首帧延迟超限，START到首帧：%.1fms，"
                "允许延迟：400ms，线程排队：%s，"
                "SDK准备：%s，首帧等待：%s",
                start_to_first_frame_ms,
                startup_timings["capture_thread_wait_ms"],
                startup_timings["sdk_prepare_ms"],
                startup_timings["first_frame_wait_ms"],
                extra={"machine_id": self.machine_id, "cycle_id": cycle_id},
            )

        # 格式化本轮诊断耗时，未发生的操作保留说明。
        diagnostic_timings = {}
        for name in (
            "read_loop_finished_ms",
            "capture_timeout_overrun_ms",
            "stop_grabbing_ms",
            "max_read_frame_ms",
            "max_frame_interval_ms",
            "last_frame_returned_ms",
        ):
            value = result.statistics.get(name)
            diagnostic_timings[name] = "未发生" if value is None else f"{value:.1f}ms"

        # 汇总取帧停顿、疑似编号缺口和停止取流耗时。
        logger.debug(
            "相机取帧检查，取帧循环结束：%s，超出采集超时：%s，"
            "停止取流：%s，取帧调用：%s次，空返回：%s次，单次最长：%s，"
            "最大帧间隔：%s，末帧返回：%s，帧编号：%s→%s，"
            "疑似跳号：%s次，疑似缺帧：%s张，编号异常：%s次",
            diagnostic_timings["read_loop_finished_ms"],
            diagnostic_timings["capture_timeout_overrun_ms"],
            diagnostic_timings["stop_grabbing_ms"],
            result.statistics.get("read_call_count"),
            result.statistics.get("empty_read_count"),
            diagnostic_timings["max_read_frame_ms"],
            diagnostic_timings["max_frame_interval_ms"],
            diagnostic_timings["last_frame_returned_ms"],
            result.statistics.get("first_frame_number"),
            result.statistics.get("last_frame_number"),
            result.statistics.get("frame_number_gap_count"),
            result.statistics.get("possible_missing_frame_count"),
            result.statistics.get("nonincreasing_frame_number_count"),
            extra={"machine_id": self.machine_id, "cycle_id": cycle_id},
        )

        try:
            # 向机器流程发送整轮采集结果。
            await self.publish_event(
                RuntimeEvent(
                    EventType.CAPTURE_COMPLETED,
                    self.machine_id,
                    cycle_id,
                    result,
                )
            )
        except Exception:
            # 记录结果发送错误并继续抛出。
            logger.exception(
                "相机采集结果交付到周期流程失败 machine_id=%s cycle_id=%s",
                self.machine_id,
                cycle_id,
            )
            raise

    async def stop(self) -> None:
        """停止当前采集并等待全部采集流程任务结束。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 本机采集流程全部结束
        """
        # 有采集任务时发出停止通知。
        if self.current_capture is not None:
            self.current_capture.stop_requested.set()

        # 等待全部采集流程任务，包括上一轮仍在排队的任务。
        tasks = tuple(self.unfinished_capture_workflow_tasks)
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # 将采集流程任务的失败返回给停止流程。
        for result in results:
            if isinstance(result, Exception):
                raise result
