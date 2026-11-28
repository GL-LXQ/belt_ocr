"""持续读取频率仪画面，并在本轮测量稳定后发送频率。"""

import asyncio
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable
import numpy as np

from src.async_utils import run_in_thread_pool
from src.camera.uvc import FrequencyCameraError, UvcCapture, open_bound_camera
from src.config_util import AppConfig, MachineConfig
from src.enums import EventType
from src.frequency_vision import FrequencyFrameAnalysis, FrequencyVision
from src.models import FrequencyMeasurement, PublishEvent, RuntimeEvent


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FrequencySnapshot:
    """保存信号到达时的表屏图片和测量状态。"""

    image: np.ndarray | None = field(repr=False, compare=False)
    analysis: FrequencyFrameAnalysis | None = field(repr=False, compare=False)
    is_black: bool
    measurement_pending: bool
    baseline_pending: bool = False
    waiting_for_old_wave: bool = False
    baseline_value: float | None = None
    cycle_id: str | None = None
    captured_at: float | None = None

    def get_image_since(self, start_time: float) -> np.ndarray | None:
        """返回指定单调时刻起采集的画面。"""
        if self.captured_at is None or self.captured_at < start_time:
            return None
        return self.image


@dataclass(frozen=True)
class FrequencyReading:
    """携带已确认的读数及其表屏截图。"""

    measurement: FrequencyMeasurement
    image: np.ndarray | None = field(default=None, repr=False, compare=False)


def open_uvc_camera(machine: MachineConfig, config: AppConfig) -> UvcCapture:
    """打开这台机器在正式监测时使用的频率相机。

    Args:
        machine: 机台资料，里面有相机的固定标识和曝光值。
        config: 正式监测使用的画面宽高和每秒取图张数。

    Returns:
        调用 read() 可以取图，调用 release() 可以关闭相机。
    """
    # 使用与调试页相同的方式查找相机。
    try:
        return open_bound_camera(
            machine.frequency_meter_serial,
            config.camera_width,
            config.camera_height,
            int(machine.frequency_exposure),
            config.camera_fps,
        )
    except (FrequencyCameraError, OSError) as error:
        # 在启动错误中带上机台名和绑定标识。
        raise FrequencyCameraError(f"机台 {machine.machine_name}（{machine.frequency_meter_serial}）：{error}") from error


class FrequencyAdapter:
    """跟踪表屏状态、期初基准与测量过程。"""

    def __init__(
        self,
        machine: MachineConfig,
        config: AppConfig,
        publish_event: PublishEvent,
        *,
        capture_factory: Callable = open_uvc_camera,
        wave_frame_count: int = 2,
        stable_frame_count: int = 2,
        black_screen_seconds: float = 0.5,
        read_failure_count: int = 3,
    ) -> None:
        """登记摄像头和测量参数，等待监测启动时打开设备。"""
        # 保存采集依赖和判定门槛。
        self.machine = machine
        self.config = config
        self.publish_event = publish_event
        self.capture_factory = capture_factory
        self.wave_frame_count = wave_frame_count
        self.stable_frame_count = stable_frame_count
        self.black_screen_seconds = black_screen_seconds
        self.read_failure_count = read_failure_count

        # 保存摄像头及最新画面状态。
        self.capture = None
        self.capture_executor: ThreadPoolExecutor | None = None
        self._close_error: Exception | None = None
        self.vision: FrequencyVision | None = None
        self.latest_image: np.ndarray | None = None
        self.latest_captured_at: float | None = None
        self.latest_analysis: FrequencyFrameAnalysis | None = None
        self.dark_since: float | None = None
        self.online = False

        # 保存本轮测量进度。
        self.active_cycle_id: str | None = None
        self.baseline_pending = False
        self.baseline_value: float | None = None
        self.waiting_for_old_wave = False
        self.wave_frames = 0
        self.measuring = False
        self.stable_value: float | None = None
        self.stable_frames = 0

    @property
    def is_black(self) -> bool:
        """读取表屏是否已持续黑屏。"""
        return self.dark_since is not None and time.monotonic() - self.dark_since >= self.black_screen_seconds

    @property
    def measurement_pending(self) -> bool:
        """判断是否拍到波浪，或正在等波浪后的连续稳数。"""
        return (
            self.active_cycle_id is not None
            and not self.baseline_pending
            and not self.waiting_for_old_wave
            and not self.is_black
            and (self.measuring or (self.latest_analysis is not None and self.latest_analysis.is_wave))
        )

    def snapshot(self) -> FrequencySnapshot:
        """记录当前表屏状态，供队列稍后处理现场信号。"""
        image = self.latest_image if self.online else None
        captured_at = self.latest_captured_at if self.online else None
        if self.vision is None:
            return FrequencySnapshot(
                image=image, analysis=None, is_black=False, measurement_pending=False, captured_at=captured_at,
            )

        return FrequencySnapshot(
            image=image,
            analysis=self.latest_analysis if self.online else None,
            is_black=self.is_black,
            measurement_pending=self.measurement_pending,
            baseline_pending=self.baseline_pending,
            waiting_for_old_wave=self.waiting_for_old_wave,
            baseline_value=self.baseline_value,
            cycle_id=self.active_cycle_id,
            captured_at=captured_at,
        )

    async def open(self, vision: FrequencyVision | None) -> None:
        """打开本机摄像头并确认能读到首帧。

        Args:
            vision: 已加载数字模板的视觉识别器，只拍模式传 None。

        Returns:
            无，首帧读取成功后设备在线。
        """
        # 在同一线程打开和读取设备。
        self.vision = vision
        self.capture_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="frequency-capture")

        # 首帧有效后再将设备标记为在线。
        try:
            frame = await run_in_thread_pool(self.capture_executor, self.open_and_read)
            if frame is None:
                raise FrequencyCameraError("无法取得首帧")
            image, captured_at = frame
            self.inspect_frame(image, captured_at)
            self.online = True
        except Exception as error:
            await self.close()
            message = f"机台 {self.machine.machine_name}（{self.machine.machine_id}）频率采集启动失败，请检查该机台 USB 摄像头"
            raise FrequencyCameraError(f"{message}（{self.machine.frequency_meter_serial}）：{error}") from error

    def open_and_read(self) -> tuple[np.ndarray, float] | None:
        """连接设备后读取首帧，保留设备引用供清理使用。"""
        self.capture = self.capture_factory(self.machine, self.config)
        return self.read_image()

    def read_image(self) -> tuple[np.ndarray, float] | None:
        """返回表屏 ROI 副本和取帧线程收到画面时的单调时间。"""
        success, frame = self.capture.read()
        if not success or frame is None or frame.size == 0:
            return None
        captured_at = time.monotonic()

        # 裁出本机表屏区域。
        region_x, region_y, region_width, region_height = self.machine.frequency_region
        if region_x + region_width > frame.shape[1] or region_y + region_height > frame.shape[0]:
            raise FrequencyCameraError("表屏 ROI 超出实际图像尺寸")
        image = frame[region_y:region_y + region_height, region_x:region_x + region_width].copy()
        return image, captured_at

    async def close(self) -> None:
        """在取帧线程内释放设备，然后回收线程。"""
        # 启动或取帧流程关闭失败时，停机仍需收到同一清理异常。
        if self._close_error is not None:
            raise self._close_error

        # 相机未初始化或已经释放时直接返回。
        executor = self.capture_executor
        if executor is None:
            return
        self.online = False

        # 等待设备释放后关闭专用线程池。
        try:
            try:
                if self.capture is not None:
                    await run_in_thread_pool(executor, self.capture.release)
            finally:
                executor.shutdown(wait=True)
                self.capture_executor = None
                self.capture = None
                self.latest_image = None
                self.latest_captured_at = None
                self.latest_analysis = None
                self.dark_since = None
        except Exception as error:
            self._close_error = error
            raise

    async def listen_measurements(self) -> None:
        """持续取帧并发布测量事件，设备异常时只通知所属机台。"""
        failures = 0
        while failures < self.read_failure_count:
            # 按相机帧率读最新帧，读取失败则在下一帧时重试。
            try:
                frame = await run_in_thread_pool(self.capture_executor, self.read_image)
            except (FrequencyCameraError, OSError):
                frame = None
            if frame is None:
                failures += 1
                await asyncio.sleep(1 / self.config.camera_fps)
                continue

            # 更新表屏状态，并把确认帧随读数交给本机事件队列。
            failures = 0
            image, captured_at = frame
            event = self.process_frame(image, captured_at)
            if event is not None:
                await self.publish_event(event)

        # 连续取帧失败只关闭本机设备并通知本机。
        self.online = False
        reason = f"频率 USB 摄像头连续取帧失败，请检查该机台 USB 摄像头（{self.machine.frequency_meter_serial}）"
        event = RuntimeEvent(EventType.FREQUENCY_CAMERA_FAILED, self.machine.machine_id, payload=reason)
        await self.publish_event(event)
        await self.close()

    def inspect_frame(self, image: np.ndarray, captured_at: float) -> FrequencyFrameAnalysis | None:
        """保存最新截图，启用识别时分析画面并更新黑屏起点。"""
        self.latest_image = image
        self.latest_captured_at = captured_at
        if self.vision is None:
            return None

        analysis = self.vision.inspect(image)
        self.latest_analysis = analysis

        # 恢复黄色时立刻解除黑屏。
        if analysis.has_yellow:
            self.dark_since = None
        elif self.dark_since is None:
            self.dark_since = captured_at
        return analysis

    def start_cycle(
        self,
        cycle_id: str,
        ignore_start: bool,
        snapshot: FrequencySnapshot | None = None,
        *,
        discard_previous: bool = False,
    ) -> None:
        """登记新周期，忽略窗结束后再记录基准。"""
        self.active_cycle_id = cycle_id
        self.baseline_pending = True
        self.baseline_value = None
        self.reset_measurement()

        # 截断上一轮尾窗时，仍在显示的旧波浪要先等它出稳数。
        analysis = self.latest_analysis if snapshot is None else snapshot.analysis
        self.waiting_for_old_wave = discard_previous and analysis is not None and analysis.is_wave

        # 忽略窗为零时，直接处理 START 当下的画面。
        if not ignore_start:
            self.capture_baseline(cycle_id, snapshot)

    def capture_baseline(self, cycle_id: str, snapshot: FrequencySnapshot | None = None) -> None:
        """读取忽略窗结束时的画面，遇波浪直接进入测量。"""
        if self.active_cycle_id != cycle_id or not self.baseline_pending:
            return
        self.baseline_pending = False
        analysis = self.latest_analysis if snapshot is None else snapshot.analysis
        if analysis is None or self.waiting_for_old_wave:
            return

        # 基准时刻已在测量时跟踪接下来的稳数。
        if analysis.is_wave:
            self.measuring = True
        else:
            self.baseline_value = self.vision.recognize(analysis)

    def reset_measurement(self) -> None:
        """清空当前波浪和稳数的连续帧计数。"""
        self.wave_frames = 0
        self.measuring = False
        self.stable_value = None
        self.stable_frames = 0

    def finish_cycle(self, cycle_id: str) -> None:
        """结束指定周期的认数并清空基准状态。"""
        if self.active_cycle_id == cycle_id:
            self.active_cycle_id = None
            self.baseline_pending = False
            self.waiting_for_old_wave = False
            self.baseline_value = None
            self.reset_measurement()

    def detect_close_value(self, cycle_id: str, snapshot: FrequencySnapshot) -> float | None:
        """在 CLOSE 画面中补读与信号到达时基准不同的数字。

        Args:
            cycle_id: 待结算的周期编号。
            snapshot: 已由机台确认画面属于本轮的 CLOSE 快照。

        Returns:
            通过补读条件的频率值，没有有效新读数时为空。
        """
        if self.active_cycle_id != cycle_id:
            return None

        # 补读使用同一时刻的周期状态、基准和非波浪画面。
        if (
            snapshot.cycle_id != cycle_id
            or snapshot.baseline_pending
            or snapshot.waiting_for_old_wave
            or snapshot.is_black
            or snapshot.baseline_value is None
            or snapshot.analysis is None
            or snapshot.analysis.is_wave
        ):
            return None
        value_hz = self.vision.recognize(snapshot.analysis)
        return value_hz if value_hz != snapshot.baseline_value else None

    def process_frame(self, image: np.ndarray, captured_at: float) -> RuntimeEvent | None:
        """更新全屏状态，并在波浪结束后确认连续一致的读数。

        Args:
            image: 表屏 ROI 内的 BGR 图片。
            captured_at: 画面收到时的单调时间。

        Returns:
            新读数事件，或尚无稳数时为空。
        """
        analysis = self.inspect_frame(image, captured_at)
        cycle_id = self.active_cycle_id
        if analysis is None or cycle_id is None:
            return None

        # 持续黑屏清空尚未完成的帧计数。
        if self.is_black:
            self.reset_measurement()
            return None

        # 忽略窗内不处理测量。
        if self.baseline_pending:
            return None

        # 连续波浪达到门槛后开始等稳数。
        if analysis.is_wave:
            if not self.waiting_for_old_wave:
                self.wave_frames += 1
                self.measuring = self.measuring or self.wave_frames >= self.wave_frame_count
            self.stable_frames = 0
            self.stable_value = None
            return None

        # 波浪结束后识别数字，旧波浪的稳数只用作基准。
        self.wave_frames = 0
        if not self.measuring and not self.waiting_for_old_wave:
            return None
        value_hz = self.vision.recognize(analysis)

        # 无效帧或不同读数重新计算连续帧数。
        if value_hz is None:
            self.stable_frames = 0
        elif value_hz == self.stable_value:
            self.stable_frames += 1
        else:
            self.stable_frames = 1
        self.stable_value = value_hz
        if self.stable_frames < self.stable_frame_count:
            return None

        # 旧波浪结束后，用稳数建立新一轮的期初基准。
        self.reset_measurement()
        if self.waiting_for_old_wave:
            self.waiting_for_old_wave = False
            self.baseline_value = value_hz
            return None

        # 上报本轮测量的确认读数和对应截图。
        measurement = FrequencyMeasurement(cycle_id, self.machine.frequency_meter_serial, value_hz)
        reading = FrequencyReading(measurement, image)
        return RuntimeEvent(EventType.FREQUENCY_MEASURED, self.machine.machine_id, cycle_id, reading)
