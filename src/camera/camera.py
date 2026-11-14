"""在线程中采集一轮图片，并一次性发送给对应周期。"""

import asyncio
import logging
import time
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from src.logging_config import format_exception_traceback, summarize_log_reason
from src.async_utils import run_in_thread_pool
from src.enums import EventType
from src.config_util import DEFAULT_QUALIFIED_FRAME_COUNT
from src.models import CaptureResult, RuntimeEvent, PublishEvent
from src.camera.hikrobot_sdk import CameraFrame, MvsCamera
from src.exceptions import CameraParameterError, MvsError, OCRProcessingError
from src.capture_schedule import CaptureScheduleStep


logger = logging.getLogger(__name__)


@dataclass(eq=False)
class CaptureTask:
    """保存采集参数、停止信号和完成通知。"""

    sdk_camera: MvsCamera  # 本轮使用的 SDK 相机对象
    capture_start_time: float  # START 事件记录的单调时间
    timeout_ms: int  # 单次取帧超时毫秒数
    capture_start_delay_ms: int = 0  # START 到启动取流的配置延迟
    delay_wait_ms: float = 0.0  # 异步延迟等待的实际毫秒数
    capture_submitted_at: float | None = None  # 提交采集线程池的单调时间
    stop_requested: threading.Event = field(default_factory=threading.Event)  # 停止采集通知
    stop_notified: asyncio.Event = field(default_factory=asyncio.Event)  # 唤醒延迟等待
    capture_finished: asyncio.Event = field(default_factory=asyncio.Event)  # 采集与停流结束通知
    lock_released: bool = False  # 所属采集锁是否已归还
    capture_timeout_ms: int = 3000  # 等待合格帧的采集安全超时毫秒数
    qualified_frame_count: int = DEFAULT_QUALIFIED_FRAME_COUNT  # 本轮目标合格帧数
    qualified_frame_limit_reached: threading.Event = field(default_factory=threading.Event)  # 合格帧满额通知
    capture_schedule: tuple[CaptureScheduleStep, ...] = ()  # 本轮独立时间表快照

    # 保存本轮图片交接入口和交接失败结果。
    on_frame_received: Callable[[CameraFrame, int], None] | None = None
    on_capture_finished: Callable[[], None] | None = None
    frame_processing_error: OCRProcessingError | None = None  # 本轮图片交接错误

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
                        "retained_frame_count": 0,  # 保存帧数
                        "capture_timeout_ms": 3000,  # 采集安全超时上限
                        "qualified_frame_count": 24,  # 本轮目标合格帧数
                        "stop_reason": "qualified_frame_count",  # 停止原因
                        "actual_frame_rate_fps": 0.0,  # 本轮实际接收并保留的平均 FPS
                        "capture_start_delay_ms": 1800,  # 配置的启动延迟
                        "delay_wait_ms": 1800.0,  # 实际异步等待毫秒数
                        "capture_thread_wait_ms": 20.0,  # 提交到采集线程执行的毫秒数
                        "sdk_prepare_ms": 30.0,  # 启动取流并清空缓存的毫秒数，未启动时为 None
                        "first_frame_wait_ms": None,  # SDK 就绪到首帧返回的毫秒数，无首帧时为 None
                        "start_to_first_frame_ms": None,  # START 到首帧返回的毫秒数，无首帧时为 None
                        "read_loop_finished_ms": 3855.0,  # START 到取帧循环结束的毫秒数
                        "capture_timeout_overrun_ms": 0.0,  # 超出采集超时的毫秒数
                        "stop_grabbing_ms": 16.0,  # 停止取流调用的毫秒数
                        "read_call_count": 0,  # 正常返回的取帧调用次数
                        "empty_read_count": 0,  # 取帧返回 None 的次数
                        "max_read_frame_ms": None,  # 最长取帧调用毫秒数，无调用时为 None
                        "max_frame_interval_ms": None,  # 相邻有效帧最大返回间隔，不足两帧时为 None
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

        # 初始化 SDK 帧编号和疑似缺口统计。
        first_frame_number = None
        last_frame_number = None
        previous_frame_number = None
        frame_number_gap_count = 0
        possible_missing_frame_count = 0
        nonincreasing_frame_number_count = 0

        # 记录本轮开始前的 SDK 累计帧数和异常图像次数。
        initial_frame_count = self.sdk_camera.received_frame_count
        initial_abnormal_image_count = self.sdk_camera.abnormal_image_count

        # 准备本轮图片和停止状态。
        frames = []
        timeout_deadline = None
        stop_reason = None
        capture_error = None

        # 初始化本轮拍摄档位和切档记录。
        capture_settings_updates = []
        capture_step_index = 0

        try:
            # 将本轮参数配置计入 SDK 准备耗时。
            if not self.stop_requested.is_set():
                sdk_start_at = time.monotonic()

            # 开始取流前准备本轮拍摄参数。
            if not self.stop_requested.is_set() and self.capture_schedule:
                accepted_settings = self.sdk_camera.prepare_capture_schedule(self.capture_schedule)

                # 保存首档设置的读回结果。
                capture_settings_updates.append({
                    "elapsed_ms": 0.0,
                    "step_number": 1,
                    "target_fps": self.capture_schedule[0].fps,
                    "accepted_fps": accepted_settings["fps"],
                })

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

                # 找出当前拍摄时间对应的档位。
                elapsed_ms = (capture_checked_at - sdk_ready_at) * 1000
                previous_step_index = capture_step_index
                while capture_step_index + 1 < len(self.capture_schedule):
                    step = self.capture_schedule[capture_step_index + 1]
                    if (
                        step.after_ms >= self.capture_timeout_ms
                        or capture_checked_at < sdk_ready_at + step.after_ms / 1000
                    ):
                        break
                    capture_step_index += 1

                # 应用本档变化的帧率。
                if capture_step_index != previous_step_index:
                    target_step = self.capture_schedule[capture_step_index]
                    changed_settings = self.sdk_camera.apply_capture_step(
                        target_step,
                        self.capture_schedule[previous_step_index],
                        step_number=capture_step_index + 1,
                    )

                    # 保存本次切档的时间和设备读回值。
                    if changed_settings:
                        accepted_settings.update(changed_settings)
                        capture_settings_updates.append({
                            "elapsed_ms": elapsed_ms,
                            "step_number": capture_step_index + 1,
                            "target_fps": target_step.fps,
                            "accepted_fps": accepted_settings["fps"],
                        })
                        logger.info(
                            "相机拍摄切档，序列号：%s，第%s档，拍摄时间：%.1fms，帧率：%g FPS",
                            self.sdk_camera.serial,
                            capture_step_index + 1,
                            elapsed_ms,
                            accepted_settings["fps"],
                        )

                    # 切档后再次检查是否需要停止拍照。
                    if (
                        self.stop_requested.is_set()
                        or self.qualified_frame_limit_reached.is_set()
                        or time.monotonic() >= timeout_deadline
                    ):
                        continue

                # 统计完整取帧调用耗时，包含等待、复制和缓存释放。
                read_started_at = time.monotonic()
                frame = self.sdk_camera.read_frame(
                    self.stop_requested,
                    self.timeout_ms,
                )
                read_finished_at = time.monotonic()
                read_frame_ms = (read_finished_at - read_started_at) * 1000
                read_call_count += 1
                max_read_frame_ms = (
                    read_frame_ms
                    if max_read_frame_ms is None
                    else max(max_read_frame_ms, read_frame_ms)
                )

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

                    # 保留停止信号或采集期限到达时返回的尾帧。
                    frames.append(frame)

                    # 将已复制的有效帧和采集序号交给本轮图片处理。
                    if self.on_frame_received is not None:
                        try:
                            self.on_frame_received(frame, len(frames))
                        except OCRProcessingError as error:
                            self.frame_processing_error = error
                            stop_reason = "frame_processing_failed"
                            break

                # 收到现场关闭后保留尾帧并立即退出。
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
                    raise
            finally:
                # 记录停止取流调用结束的时间。
                stop_grabbing_finished_at = time.monotonic()

        # 从 SDK 就绪到取帧结束计算实际拍照耗时和平均帧率。
        capture_duration_seconds = (
            read_loop_finished_at - sdk_ready_at if sdk_ready_at is not None else 0.0
        )
        actual_frame_rate_fps = 0.0
        if capture_duration_seconds > 0:
            actual_frame_rate_fps = len(frames) / capture_duration_seconds

        # 计算已完成的启动阶段耗时，未发生的阶段保留 None。
        sdk_prepare_ms = (
            (sdk_ready_at - sdk_start_at) * 1000 if sdk_ready_at is not None else None
        )
        first_frame_wait_ms = (
            (first_frame_at - sdk_ready_at) * 1000
            if first_frame_at is not None else None
        )
        start_to_first_frame_ms = (
            (first_frame_at - self.capture_start_time) * 1000
            if first_frame_at is not None else None
        )

        # 单独统计线程池排队时间，不包含异步延迟等待。
        capture_thread_wait_ms = (
            (thread_started_at - self.capture_submitted_at) * 1000
            if self.capture_submitted_at is not None else 0.0
        )

        # 计算取帧循环结束时间。
        read_loop_finished_ms = (
            read_loop_finished_at - self.capture_start_time
        ) * 1000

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

        # 统计 SDK 本轮接收的帧数。
        received_frame_count = (
            self.sdk_camera.received_frame_count - initial_frame_count
        )

        # 在归还采集锁前固定本轮异常图像次数。
        abnormal_image_count = (
            self.sdk_camera.abnormal_image_count - initial_abnormal_image_count
        )

        # 返回本轮全部帧和统计。
        return CaptureResult(
            frames=tuple(frames),
            statistics={
                "capture_duration_seconds": capture_duration_seconds,
                "received_frame_count": received_frame_count,
                "abnormal_image_count": abnormal_image_count,
                "retained_frame_count": len(frames),
                "capture_timeout_ms": self.capture_timeout_ms,
                "qualified_frame_count": self.qualified_frame_count,
                "stop_reason": stop_reason,
                "actual_frame_rate_fps": actual_frame_rate_fps,
                "capture_settings_updates": capture_settings_updates,
                "capture_start_delay_ms": self.capture_start_delay_ms,
                "delay_wait_ms": self.delay_wait_ms,
                "capture_thread_wait_ms": capture_thread_wait_ms,
                "sdk_prepare_ms": sdk_prepare_ms,
                "first_frame_wait_ms": first_frame_wait_ms,
                "start_to_first_frame_ms": start_to_first_frame_ms,
                "read_loop_finished_ms": read_loop_finished_ms,
                "capture_timeout_overrun_ms": capture_timeout_overrun_ms,
                "stop_grabbing_ms": stop_grabbing_ms,
                "read_call_count": read_call_count,
                "empty_read_count": empty_read_count,
                "max_read_frame_ms": max_read_frame_ms,
                "max_frame_interval_ms": max_frame_interval_ms,
                "last_frame_returned_ms": last_frame_returned_ms,
                "first_frame_number": first_frame_number,
                "last_frame_number": last_frame_number,
                "frame_number_gap_count": frame_number_gap_count,
                "possible_missing_frame_count": possible_missing_frame_count,
                "nonincreasing_frame_number_count": nonincreasing_frame_number_count,
            },
        )


class Camera:
    """管理相机采集任务，并按周期发送结果。"""

    def __init__(
        self,
        machine_id: str,
        machine_name: str,
        capture_start_delay_ms: int,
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
            capture_start_delay_ms: START 到启动取流的延迟毫秒数。
            camera_timeout_ms: 单帧读取超时毫秒数。
            publish_event: 整轮采集结果的事件发送入口。
            on_system_failure: 系统故障回调，把采集异常交给运行时处理。
            capture_executor: 本次监测共用的采集专用线程池。
            capture_timeout_ms: 等待合格帧的采集安全超时毫秒数。
            qualified_frame_count: 本轮停拍和 OCR 共用的目标合格帧数。

        Returns:
            返回示例：
                None  # 相机适配器初始化完成
        """
        # 登记机器身份与采集参数。
        self.machine_id = machine_id
        self.machine_name = machine_name
        self.capture_start_delay_ms = capture_start_delay_ms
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
        on_frame_received: Callable[[CameraFrame, int], None] | None = None,
        on_capture_finished: Callable[[], None] | None = None,
        capture_schedule: tuple[CaptureScheduleStep, ...] = (),
    ) -> tuple[CaptureTask, asyncio.Task]:
        """启动本轮采集任务，采集结束后一次性发送结果。

        Args:
            cycle_id: 周期编号。
            capture_start_time: START 事件记录的单调时间。
            on_frame_received: 非阻塞交接已复制帧及本轮帧序号的回调。
            on_capture_finished: 停流且释放采集锁后执行的非阻塞完成回调。
            capture_schedule: 当前周期独立的拍摄时间表快照。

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

            # 创建本轮任务，登记延迟和取帧参数。
            capture_task = CaptureTask(
                sdk_camera=sdk_camera,
                capture_start_time=capture_start_time,
                timeout_ms=self.camera_timeout_ms,
                capture_start_delay_ms=self.capture_start_delay_ms,
                capture_timeout_ms=self.capture_timeout_ms,
                qualified_frame_count=self.qualified_frame_count,
                on_frame_received=on_frame_received,
                on_capture_finished=on_capture_finished,
                capture_schedule=capture_schedule,
            )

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

        # 记录本轮采集任务的启动延迟。
        logger.debug(
            "相机采集已安排，启动延迟：%sms",
            self.capture_start_delay_ms,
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
            capture_task.stop_notified.set()
            await capture_task.capture_finished.wait()

    async def capture_and_deliver_result(
        self,
        cycle_id: str,
        capture_task: CaptureTask,
    ) -> None:
        """等待启动延迟，在线程中完成采集，再发布本轮结果。

        Args:
            cycle_id: 帧集合所属周期。
            capture_task: 本轮底层采集任务。

        Returns:
            返回示例：
                None  # 整轮结果已发送，采集引用已移除
        """
        capture_error: MvsError | None = None
        try:
            # 按 START 事件时间计算剩余延迟，停止通知可立即结束等待。
            delay_wait_started_at = time.monotonic()
            delay_deadline = (
                capture_task.capture_start_time
                + capture_task.capture_start_delay_ms / 1000
            )
            remaining_delay_seconds = delay_deadline - delay_wait_started_at
            while (
                remaining_delay_seconds > 0
                and not capture_task.stop_requested.is_set()
            ):
                try:
                    await asyncio.wait_for(
                        capture_task.stop_notified.wait(), remaining_delay_seconds
                    )
                except TimeoutError:
                    pass
                remaining_delay_seconds = delay_deadline - time.monotonic()
            capture_task.delay_wait_ms = (
                time.monotonic() - delay_wait_started_at
            ) * 1000

            # 等待期间已经关闭时交付空结果，不提交相机采集线程。
            if capture_task.stop_requested.is_set():
                result = CaptureResult(
                    frames=(),
                    statistics={
                        "capture_timeout_ms": capture_task.capture_timeout_ms,
                        "qualified_frame_count": capture_task.qualified_frame_count,
                        "capture_start_delay_ms": capture_task.capture_start_delay_ms,
                        "delay_wait_ms": capture_task.delay_wait_ms,
                        "capture_duration_seconds": 0.0,
                        "received_frame_count": 0,
                        "abnormal_image_count": 0,
                        "retained_frame_count": 0,
                        "actual_frame_rate_fps": 0.0,
                        "stop_reason": "external_close",
                    },
                )
            else:
                # 延迟结束后提交采集，线程执行前再次检查所属停止信号。
                capture_task.capture_submitted_at = time.monotonic()
                result = await run_in_thread_pool(
                    self.capture_executor, capture_task.run_capture
                )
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

        # 本轮丢弃过异常图像时，汇总记录一次警告。
        if result.statistics["abnormal_image_count"]:
            logger.warning(
                "本轮采集丢弃异常图像：%s张",
                result.statistics["abnormal_image_count"],
                extra={"machine_id": self.machine_id, "cycle_id": cycle_id},
            )

        # 格式化启动统计，未发生的阶段保留说明。
        startup_timings = {}
        for name in (
            "delay_wait_ms",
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
            "qualified_frame_count": f"达到{capture_task.qualified_frame_count}张合格帧",
            "capture_timeout": "采集超时",
            "external_close": "现场关闭",
            "frame_processing_failed": "图片处理失败",
        }.get(stop_reason, f"未知停止原因：{stop_reason}")

        # 用一条正式日志记录采集结果。
        logger.info(
            "相机采集完成，图片：%s张，耗时：%.0fms，帧率：%.1fFPS，停止原因：%s",
            len(result.frames),
            result.statistics["capture_duration_seconds"] * 1000,
            result.statistics["actual_frame_rate_fps"],
            stop_reason_text,
            extra={"machine_id": self.machine_id, "cycle_id": cycle_id},
        )

        # 将采集准备阶段和首帧诊断写入详细日志。
        logger.debug(
            "相机准备耗时，配置延迟：%sms，延迟等待：%s，线程排队：%s，"
            "SDK准备：%s，首帧等待：%s，START到首帧：%s",
            capture_task.capture_start_delay_ms,
            startup_timings["delay_wait_ms"],
            startup_timings["capture_thread_wait_ms"],
            startup_timings["sdk_prepare_ms"],
            startup_timings["first_frame_wait_ms"],
            startup_timings["start_to_first_frame_ms"],
            extra={"machine_id": self.machine_id, "cycle_id": cycle_id},
        )

        # START 到首帧超出配置延迟和 400ms 容差时记录告警。
        start_to_first_frame_ms = result.statistics.get("start_to_first_frame_ms")
        if (
            start_to_first_frame_ms is not None
            and start_to_first_frame_ms > capture_task.capture_start_delay_ms + 400
        ):
            logger.warning(
                "相机首帧延迟超限，配置延迟：%sms，START到首帧：%.1fms，"
                "允许额外延迟：400ms，延迟等待：%s，线程排队：%s，"
                "SDK准备：%s，首帧等待：%s",
                capture_task.capture_start_delay_ms,
                start_to_first_frame_ms,
                startup_timings["delay_wait_ms"],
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
            self.current_capture.stop_notified.set()

        # 等待全部采集流程任务，包括上一轮仍在排队的任务。
        tasks = tuple(self.unfinished_capture_workflow_tasks)
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # 将采集流程任务的失败返回给停止流程。
        for result in results:
            if isinstance(result, Exception):
                raise result
