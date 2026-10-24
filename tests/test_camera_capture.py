"""验证相机延迟、正常停止、采集超时、取消和时序诊断。"""

import asyncio
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from types import SimpleNamespace

import pytest

from src.camera import camera as camera_module
from src.camera.camera import Camera, CaptureTask
from src.enums import EventType
from src.exceptions import MvsError, OCRProcessingError


class SimulatedClock:
    """按整数毫秒推进相机使用的单调时间。"""

    def __init__(self):
        self.elapsed_ms = 0

    def monotonic(self):
        return self.elapsed_ms / 1000

    def advance(self, duration_ms):
        self.elapsed_ms += duration_ms


class FakeSdkCamera:
    """提供可控制取帧时间、帧编号和故障的 SDK 相机。"""

    def __init__(self):
        # 保存设备状态和采集锁。
        self.serial = "CAMERA"
        self.closed = False
        self.faulted = False
        self.capture_lock = threading.Lock()
        self.received_frame_count = 0
        self.abnormal_image_count = 0
        self.read_call_count = 0

        # 配置各阶段耗时和测试帧序列。
        self.clock = None
        self.startup_duration_ms = 0
        self.frame_interval_ms = 10
        self.stop_duration_ms = 0
        self.frame_numbers = None
        self.stop_after_read_count = None

        # 配置异常和多相机启动屏障。
        self.start_error = None
        self.read_error = None
        self.stop_error = None
        self.start_barrier = None

        # 记录取流与停止调用。
        self.started = False
        self.stopped = False
        self.started_at = None
        self.capture_thread_id = None

    def start_grabbing(self):
        # 记录启动时间并同步并发相机。
        self.started = True
        self.capture_thread_id = threading.get_ident()
        if self.start_barrier is not None:
            self.start_barrier.wait(timeout=1)

        # 推进 SDK 准备耗时或抛出启动异常。
        capture_clock = self.clock if self.clock is not None else time
        self.started_at = capture_clock.monotonic()
        if self.clock is not None:
            self.clock.advance(self.startup_duration_ms)
        if self.start_error is not None:
            raise self.start_error

    def read_frame(self, stop_requested, timeout_ms):
        # 推进一次读帧耗时并记录调用次数。
        self.read_call_count += 1
        if self.clock is not None:
            self.clock.advance(self.frame_interval_ms)
        else:
            time.sleep(0.001)

        # 按当前调用触发停止通知或读取异常。
        if self.read_call_count == self.stop_after_read_count:
            stop_requested.set()
        if self.read_error is not None:
            raise self.read_error

        # 返回预设空帧或带编号的有效帧。
        frame_number = self.read_call_count
        if self.frame_numbers is not None:
            frame_number = self.frame_numbers[self.read_call_count - 1]
        if frame_number is None:
            return None
        self.received_frame_count += 1
        return SimpleNamespace(frame_number=frame_number)

    def stop_grabbing(self):
        # 记录停止调用并推进清理时间。
        self.stopped = True
        if self.clock is not None:
            self.clock.advance(self.stop_duration_ms)
        if self.stop_error is not None:
            raise self.stop_error


@pytest.fixture
def capture_clock(monkeypatch):
    """只替换相机模块的时间对象，保留事件循环真实时钟。"""
    clock = SimulatedClock()
    monkeypatch.setattr(camera_module, "time", clock)
    return clock


@pytest.fixture
def simulated_delay(monkeypatch, capture_clock):
    """记录异步等待期限，并直接推进相机时钟。"""
    wait_durations = []

    async def advance_delay(waiter, timeout):
        # 关闭未执行的等待协程，推进本次延迟。
        waiter.close()
        wait_durations.append(timeout)
        capture_clock.advance(round(timeout * 1000))
        await asyncio.sleep(0)
        raise TimeoutError

    # 只替换相机模块使用的异步入口。
    asynchronous_operations = SimpleNamespace(
        create_task=asyncio.create_task,
        wait_for=advance_delay,
        gather=asyncio.gather,
    )
    monkeypatch.setattr(camera_module, "asyncio", asynchronous_operations)
    return wait_durations


@pytest.fixture
def camera_resources():
    """创建相机适配器、独立线程池和事件记录。"""
    published_events = []
    system_failures = []

    async def publish_event(event):
        published_events.append(event)

    # 在单线程池中创建一台测试相机。
    with ThreadPoolExecutor(max_workers=1) as executor:
        camera = Camera(
            machine_id="1",
            machine_name="测试机器",
            capture_window_ms=20,
            capture_start_delay_ms=0,
            camera_timeout_ms=1,
            publish_event=publish_event,
            on_system_failure=system_failures.append,
            capture_executor=executor,
        )
        camera.sdk_camera = FakeSdkCamera()
        yield SimpleNamespace(
            camera=camera,
            sdk_camera=camera.sdk_camera,
            executor=executor,
            published_events=published_events,
            system_failures=system_failures,
        )


@pytest.mark.parametrize("capture_stop_mode", ["duration", "frames"])
def test_sdk_abnormal_images_are_skipped_and_counted(
    camera_resources,
    simulated_frame_source,
    caplog,
    capture_stop_mode,
):
    """直接返回 SDK 坏帧错误码，验证正常帧、计数和汇总日志。"""
    # 在两张有效图像之间插入无数据和两次异常图像。
    source = simulated_frame_source
    source.return_codes.extend([
        source.errors.MV_OK,
        source.errors.MV_E_ABNORMAL_IMAGE,
        source.errors.MV_E_NODATA,
        source.errors.MV_E_ABNORMAL_IMAGE,
        source.errors.MV_OK,
    ])
    camera = camera_resources.camera
    camera.sdk_camera = source.camera
    camera.capture_stop_mode = capture_stop_mode
    camera.capture_window_ms = 49
    camera.capture_target_frame_count = 2

    # 通过真实采集流程读取、复制、释放图像并交付结果。
    async def capture_images():
        capture_task, workflow = camera.start_capture(
            "bad-frame-cycle",
            camera_module.time.monotonic(),
        )
        await asyncio.wait_for(workflow, 1)
        await asyncio.sleep(0)
        return capture_task

    with caplog.at_level(logging.WARNING):
        capture_task = asyncio.run(capture_images())
    event = camera_resources.published_events[0]
    result = event.payload

    # 只有成功帧保留原始字节，且归还对应的 SDK 缓存。
    assert event.event_type == EventType.CAPTURE_COMPLETED
    assert [frame.frame_number for frame in result.frames] == [1, 5]
    assert all(frame.image_bytes == b"\x00\x40\x80\xff" for frame in result.frames)
    assert source.handle.MV_CC_GetImageBuffer.call_count == 5
    assert source.handle.MV_CC_FreeImageBuffer.call_count == 2
    source.handle.MV_CC_StopGrabbing.assert_called_once()

    # 无数据不算坏帧，坏帧不算有效帧，也不触发设备故障。
    assert result.statistics["received_frame_count"] == 2
    assert result.statistics["retained_frame_count"] == 2
    assert result.statistics["empty_read_count"] == 3
    assert result.statistics["abnormal_image_count"] == 2
    assert source.camera.abnormal_image_count == 2
    assert source.camera.faulted is False
    assert camera.available is True
    assert capture_task.lock_released is True
    assert camera_resources.system_failures == []

    # 本周期只记录一条异常图像警告，并保留机器和周期归属。
    warnings = [
        record for record in caplog.records
        if "本轮采集丢弃异常图像" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert warnings[0].getMessage() == "本轮采集丢弃异常图像：2张"
    assert warnings[0].levelno == logging.WARNING
    assert warnings[0].machine_id == "1"
    assert warnings[0].cycle_id == "bad-frame-cycle"


def test_other_sdk_read_error_still_faults_camera(
    camera_resources,
    simulated_frame_source,
):
    """底层取帧返回无效句柄错误时，保留故障保护和拒采行为。"""
    # 直接模拟 GetImageBuffer 返回 MV_E_HANDLE。
    source = simulated_frame_source
    source.default_return_code = 0x80000000
    camera = camera_resources.camera
    camera.sdk_camera = source.camera

    async def capture_images():
        capture_task, workflow = camera.start_capture("device-error-cycle", 0)
        await asyncio.wait_for(workflow, 1)
        await asyncio.sleep(0)

        # 故障周期结束后，下一周期仍应拒绝启动。
        with pytest.raises(MvsError, match="相机不可用"):
            camera.start_capture("next-cycle", 0)
        return capture_task

    capture_task = asyncio.run(capture_images())
    event = camera_resources.published_events[0]

    # 保留采集失败事件和设备故障，不把设备错误计入坏帧。
    assert event.event_type == EventType.CAPTURE_FAILED
    assert "80000000" in event.payload
    assert source.camera.faulted is True
    assert source.camera.abnormal_image_count == 0
    assert source.camera.received_frame_count == 0
    assert capture_task.lock_released is True
    source.handle.MV_CC_FreeImageBuffer.assert_not_called()
    source.handle.MV_CC_StopGrabbing.assert_called_once()


def test_capture_exceeds_120_frames_and_keeps_full_ready_window(capture_clock):
    """采集超过 120 帧，延迟、排队、SDK 准备和停流均不占拍照窗口。"""
    sdk_camera = FakeSdkCamera()
    sdk_camera.clock = capture_clock
    sdk_camera.startup_duration_ms = 300
    sdk_camera.stop_duration_ms = 200
    capture_clock.advance(2100)

    # 模拟延迟结束后排队 300ms，再执行固定 2000ms 采集。
    capture_task = CaptureTask(
        sdk_camera=sdk_camera,
        capture_start_time=0,
        duration_seconds=2,
        timeout_ms=1,
        capture_start_delay_ms=1800,
        capture_stop_mode="duration",
        target_frame_count=120,
        delay_wait_ms=1800,
        capture_submitted_at=1.8,
    )
    result = capture_task.run_capture()
    statistics = result.statistics

    # 核对完整窗口和分阶段耗时。
    assert len(result.frames) == 200
    assert statistics["stop_reason"] == "duration"
    assert statistics["capture_stop_mode"] == "duration"
    assert statistics["target_frame_count"] == 120
    assert statistics["capture_timeout_ms"] == 3000
    assert statistics["capture_duration_seconds"] == pytest.approx(2)
    assert statistics["capture_start_delay_ms"] == 1800
    assert statistics["delay_wait_ms"] == 1800
    assert statistics["capture_thread_wait_ms"] == pytest.approx(300)
    assert statistics["sdk_prepare_ms"] == pytest.approx(300)
    assert statistics["first_frame_wait_ms"] == pytest.approx(10)
    assert statistics["start_to_first_frame_ms"] == pytest.approx(2410)
    assert statistics["remaining_capture_window_ms"] == 2000
    assert statistics["read_loop_finished_ms"] == pytest.approx(4400)
    assert statistics["read_loop_overrun_ms"] == pytest.approx(0)
    assert statistics["capture_timeout_overrun_ms"] == pytest.approx(0)
    assert statistics["stop_grabbing_ms"] == pytest.approx(200)
    assert statistics["actual_frame_rate_fps"] == pytest.approx(100)
    assert statistics["received_frame_count"] == 200
    assert statistics["retained_frame_count"] == 200
    assert sdk_camera.stopped is True


@pytest.mark.parametrize("capture_stop_mode", ["duration", "frames"])
@pytest.mark.parametrize("frame_number", [1, None])
def test_capture_close_has_priority_and_retains_final_frame(
    capture_clock, capture_stop_mode, frame_number
):
    """读帧期间收到 CLOSE 时保留已有图片，并优先记录外部停止。"""
    sdk_camera = FakeSdkCamera()
    sdk_camera.clock = capture_clock
    sdk_camera.stop_after_read_count = 1
    sdk_camera.frame_numbers = [frame_number]
    capture_task = CaptureTask(
        sdk_camera,
        0,
        0.001,
        1,
        capture_stop_mode=capture_stop_mode,
        target_frame_count=1,
        capture_timeout_ms=2,
    )

    result = capture_task.run_capture()

    assert len(result.frames) == int(frame_number is not None)
    if frame_number is not None:
        assert result.frames[0].frame_number == frame_number
    assert result.statistics["stop_reason"] == "external_close"
    assert result.statistics["capture_duration_seconds"] == pytest.approx(0.01)
    assert sdk_camera.stopped is True


def test_frames_mode_stops_at_valid_frame_target(capture_clock):
    """帧数模式忽略正常采集时长，达到有效图片目标后停止。"""
    sdk_camera = FakeSdkCamera()
    sdk_camera.clock = capture_clock
    sdk_camera.frame_numbers = [10, None, 11, 12]
    capture_task = CaptureTask(
        sdk_camera,
        0,
        0.001,
        1,
        capture_stop_mode="frames",
        target_frame_count=3,
    )

    # 四次读取收到三张有效图片后结束采集。
    result = capture_task.run_capture()
    assert [frame.frame_number for frame in result.frames] == [10, 11, 12]
    assert result.statistics["stop_reason"] == "frame_count"
    assert result.statistics["capture_stop_mode"] == "frames"
    assert result.statistics["target_frame_count"] == 3
    assert result.statistics["retained_frame_count"] == 3
    assert result.statistics["received_frame_count"] == 3
    assert result.statistics["read_call_count"] == 4
    assert result.statistics["empty_read_count"] == 1
    assert result.statistics["capture_duration_seconds"] == pytest.approx(0.04)
    assert sdk_camera.stopped is True


@pytest.mark.parametrize(
    ("capture_timeout_ms", "stop_reason"),
    [(25, "capture_timeout"), (30, "frame_count"), (35, "frame_count")],
)
def test_frames_mode_uses_target_frame_return_time(
    capture_clock, capture_timeout_ms, stop_reason
):
    """目标帧在截止前、截止时或截止后返回时记录对应停止原因。"""
    sdk_camera = FakeSdkCamera()
    sdk_camera.clock = capture_clock
    capture_task = CaptureTask(
        sdk_camera,
        0,
        0.001,
        1,
        capture_stop_mode="frames",
        target_frame_count=3,
        capture_timeout_ms=capture_timeout_ms,
    )

    # 保留最后返回的目标帧，并按其返回时间记录先达到的条件。
    result = capture_task.run_capture()
    assert len(result.frames) == 3
    assert result.statistics["stop_reason"] == stop_reason
    assert result.statistics["capture_duration_seconds"] == pytest.approx(0.03)
    assert result.statistics["read_loop_overrun_ms"] == pytest.approx(
        max(0, 30 - capture_timeout_ms)
    )
    assert result.statistics["capture_timeout_overrun_ms"] == pytest.approx(
        max(0, 30 - capture_timeout_ms)
    )


def test_frames_mode_keeps_target_reason_after_late_bookkeeping(capture_clock):
    """目标帧在截止前已返回，后续统计耗时不改变达到帧数的原因。"""
    sdk_camera = FakeSdkCamera()
    sdk_camera.clock = capture_clock

    # 帧编号读取推进时间，模拟取帧返回后的统计耗时。
    class SlowFrameMetadata:
        @property
        def frame_number(self):
            capture_clock.advance(20)
            return 1

    def return_frame(stop_requested, timeout_ms):
        capture_clock.advance(10)
        sdk_camera.received_frame_count += 1
        return SlowFrameMetadata()

    sdk_camera.read_frame = return_frame
    capture_task = CaptureTask(
        sdk_camera,
        0,
        0.02,
        1,
        capture_stop_mode="frames",
        target_frame_count=1,
        capture_timeout_ms=20,
    )

    # 首帧在 10ms 返回，统计结束到 30ms 时仍记录达到目标帧数。
    result = capture_task.run_capture()
    assert len(result.frames) == 1
    assert result.statistics["last_frame_returned_ms"] == pytest.approx(10)
    assert result.statistics["capture_duration_seconds"] == pytest.approx(0.03)
    assert result.statistics["stop_reason"] == "frame_count"


@pytest.mark.parametrize(
    ("capture_stop_mode", "duration_ms", "frame_interval_ms", "elapsed_ms"),
    [("frames", 1, 10, 50), ("duration", 40, 60, 60)],
)
@pytest.mark.parametrize("first_frame_number", [10, None])
def test_capture_timeout_keeps_actual_frames_and_starts_after_sdk_ready(
    capture_clock,
    first_frame_number,
    capture_stop_mode,
    duration_ms,
    frame_interval_ms,
    elapsed_ms,
):
    """两种模式超时后保留图片，超时计时不包含延迟、排队和 SDK 准备。"""
    sdk_camera = FakeSdkCamera()
    sdk_camera.clock = capture_clock
    sdk_camera.startup_duration_ms = 300
    sdk_camera.frame_interval_ms = frame_interval_ms
    sdk_camera.frame_numbers = [first_frame_number, None, None, None, None]
    capture_clock.advance(2100)

    # SDK 准备后仍保留完整的 50ms 安全窗口。
    capture_task = CaptureTask(
        sdk_camera=sdk_camera,
        capture_start_time=0,
        duration_seconds=duration_ms / 1000,
        timeout_ms=1,
        capture_start_delay_ms=1800,
        capture_stop_mode=capture_stop_mode,
        target_frame_count=120,
        delay_wait_ms=1800,
        capture_submitted_at=1.8,
        capture_timeout_ms=50,
    )
    result = capture_task.run_capture()
    expected_frame_count = int(first_frame_number is not None)

    # 超时原因与实际采集图片一致，不登记为已达到目标帧数。
    assert len(result.frames) == expected_frame_count
    assert result.statistics["stop_reason"] == "capture_timeout"
    assert result.statistics["retained_frame_count"] == expected_frame_count
    assert result.statistics["received_frame_count"] == expected_frame_count
    assert result.statistics["target_frame_count"] == 120
    assert result.statistics["capture_thread_wait_ms"] == pytest.approx(300)
    assert result.statistics["sdk_prepare_ms"] == pytest.approx(300)
    assert result.statistics["capture_duration_seconds"] == pytest.approx(
        elapsed_ms / 1000
    )
    assert result.statistics["remaining_capture_window_ms"] == duration_ms
    assert result.statistics["capture_timeout_ms"] == 50
    assert result.statistics["capture_timeout_overrun_ms"] == pytest.approx(
        elapsed_ms - 50
    )
    assert sdk_camera.stopped is True


@pytest.mark.parametrize(
    ("frame_interval_ms", "stop_reason"),
    [
        (10, "duration"),
        (15, "duration"),
        (20, "capture_timeout"),
        (25, "capture_timeout"),
    ],
)
def test_duration_mode_distinguishes_read_return_at_normal_and_timeout_deadlines(
    capture_clock, frame_interval_ms, stop_reason
):
    """时间模式在正常时长后结束，单次读取达到安全超时时记录超时。"""
    sdk_camera = FakeSdkCamera()
    sdk_camera.clock = capture_clock
    sdk_camera.frame_interval_ms = frame_interval_ms
    capture_task = CaptureTask(
        sdk_camera,
        0,
        0.01,
        1,
        target_frame_count=1,
        capture_timeout_ms=20,
    )

    # 保留跨过采集期限返回的尾帧，按返回时间记录停止原因。
    result = capture_task.run_capture()
    assert len(result.frames) == 1
    assert result.statistics["stop_reason"] == stop_reason
    assert result.statistics["capture_duration_seconds"] == pytest.approx(
        frame_interval_ms / 1000
    )
    assert result.statistics["capture_timeout_overrun_ms"] == pytest.approx(
        max(0, frame_interval_ms - 20)
    )


def test_duration_mode_keeps_normal_reason_after_late_bookkeeping(capture_clock):
    """正常时长已在取帧返回时达到，后续统计耗时不改为采集超时。"""
    sdk_camera = FakeSdkCamera()
    sdk_camera.clock = capture_clock

    # 帧编号读取推进时间，模拟返回后的统计耗时。
    class SlowFrameMetadata:
        @property
        def frame_number(self):
            capture_clock.advance(20)
            return 1

    def return_frame(stop_requested, timeout_ms):
        capture_clock.advance(10)
        sdk_camera.received_frame_count += 1
        return SlowFrameMetadata()

    sdk_camera.read_frame = return_frame
    capture_task = CaptureTask(sdk_camera, 0, 0.005, 1, capture_timeout_ms=20)

    # 首帧返回时正常结束，统计跨过超时只影响耗时诊断。
    result = capture_task.run_capture()
    assert len(result.frames) == 1
    assert result.statistics["stop_reason"] == "duration"
    assert result.statistics["capture_duration_seconds"] == pytest.approx(0.03)
    assert result.statistics["capture_timeout_overrun_ms"] == pytest.approx(10)


@pytest.mark.parametrize("capture_stop_mode", ["duration", "frames"])
@pytest.mark.parametrize("frame_number", [1, None])
def test_capture_timeout_delivers_result_and_releases_lock(
    camera_resources, capture_clock, capture_stop_mode, frame_number
):
    """采集超时仍交付已有图片或空结果，停止取流并归还采集锁。"""
    camera = camera_resources.camera
    camera.capture_stop_mode = capture_stop_mode
    camera.capture_timeout_ms = 25
    sdk_camera = camera_resources.sdk_camera
    sdk_camera.clock = capture_clock
    sdk_camera.frame_interval_ms = 30
    sdk_camera.frame_numbers = [frame_number]

    async def run_capture():
        capture_task, workflow = camera.start_capture("cycle", 0)
        await asyncio.wait_for(workflow, 1)
        return capture_task

    # 完成本轮并核对公共超时参数和锁释放。
    capture_task = asyncio.run(run_capture())
    assert capture_task.capture_timeout_ms == 25
    assert capture_task.capture_finished.is_set() is True
    assert sdk_camera.stopped is True
    assert sdk_camera.capture_lock.locked() is False
    assert sdk_camera.faulted is False
    assert camera_resources.system_failures == []

    # 超时按采集完成发送，后续流程继续处理实际收到的图片。
    event = camera_resources.published_events[0]
    assert event.event_type == EventType.CAPTURE_COMPLETED
    assert len(event.payload.frames) == int(frame_number is not None)
    assert event.payload.statistics["stop_reason"] == "capture_timeout"
    assert event.payload.statistics["capture_timeout_ms"] == 25
    assert event.payload.statistics["capture_timeout_overrun_ms"] == pytest.approx(5)


def test_capture_preserves_read_and_frame_number_diagnostics(
    camera_resources, capture_clock, caplog
):
    """保留空帧、读帧间隔、编号跳跃和编号重置的诊断。"""
    # 使用真实采集流程记录全部取帧诊断。
    caplog.set_level(logging.DEBUG, logger=camera_module.__name__)
    camera = camera_resources.camera
    camera.capture_window_ms = 2000
    sdk_camera = camera_resources.sdk_camera
    sdk_camera.clock = capture_clock
    sdk_camera.startup_duration_ms = 20
    sdk_camera.frame_numbers = [10, None, 13, 13, 2]
    sdk_camera.stop_after_read_count = 5

    async def run_capture():
        capture_task, workflow = camera.start_capture("diagnostic-cycle", 0)
        await asyncio.wait_for(workflow, 1)

    # 采集并交付真实统计，不替换采集和停流实现。
    asyncio.run(run_capture())
    result = camera_resources.published_events[0].payload
    statistics = result.statistics

    assert len(result.frames) == 4
    assert statistics["read_call_count"] == 5
    assert statistics["empty_read_count"] == 1
    assert statistics["max_read_frame_ms"] == pytest.approx(10)
    assert statistics["max_frame_interval_ms"] == pytest.approx(20)
    assert statistics["last_frame_returned_ms"] == pytest.approx(70)
    assert statistics["first_frame_number"] == 10
    assert statistics["last_frame_number"] == 2
    assert statistics["frame_number_gap_count"] == 1
    assert statistics["possible_missing_frame_count"] == 2
    assert statistics["nonincreasing_frame_number_count"] == 2

    # 准备日志保留配置延迟、各阶段耗时和 START 到首帧时间。
    messages = [record.getMessage() for record in caplog.records]
    assert (
        "相机准备耗时，配置延迟：0ms，延迟等待：0.0ms，线程排队：0.0ms，"
        "SDK准备：20.0ms，首帧等待：10.0ms，时间模式采集时长：2000.0ms，"
        "START到首帧：30.0ms"
    ) in messages

    # 取帧日志保留截止、超时、空返回、帧间隔和 SDK 帧编号指标。
    assert (
        "相机取帧检查，取帧循环结束：70.0ms，超出采集截止：0.0ms，"
        "超出采集超时：0.0ms，停止取流：0.0ms，取帧调用：5次，空返回：1次，"
        "单次最长：10.0ms，最大帧间隔：20.0ms，末帧返回：70.0ms，帧编号：10→2，"
        "疑似跳号：1次，疑似缺帧：2张，编号异常：2次"
    ) in messages


@pytest.mark.parametrize("log_level", [logging.INFO, logging.DEBUG])
@pytest.mark.parametrize(
    (
        "capture_stop_mode", "capture_timeout_ms", "stop_after_read_count",
        "stop_reason", "stop_reason_text", "expected_frame_count",
    ),
    [
        ("duration", 3000, None, "duration", "达到采集时长", 2),
        ("frames", 3000, None, "frame_count", "达到目标帧数", 3),
        ("duration", 15, None, "capture_timeout", "采集超时", 2),
        ("duration", 3000, 1, "external_close", "现场关闭", 1),
    ],
)
def test_capture_logs_real_results_and_chinese_stop_reason(
    camera_resources,
    capture_clock,
    caplog,
    log_level,
    capture_stop_mode,
    capture_timeout_ms,
    stop_after_read_count,
    stop_reason,
    stop_reason_text,
    expected_frame_count,
):
    """验证实际采集的四种停止分支、统计和 INFO、DEBUG 日志。"""
    # 配置本轮真实采集模式和可控的现场停止时点。
    caplog.set_level(log_level, logger=camera_module.__name__)
    camera = camera_resources.camera
    camera.capture_stop_mode = capture_stop_mode
    camera.capture_target_frame_count = 3
    camera.capture_timeout_ms = capture_timeout_ms
    sdk_camera = camera_resources.sdk_camera
    sdk_camera.clock = capture_clock
    sdk_camera.stop_after_read_count = stop_after_read_count
    cycle_id = "capture-cycle-0123456789"

    async def run_capture():
        capture_task, workflow = camera.start_capture(cycle_id, 0)
        await asyncio.wait_for(workflow, 1)

    # 执行采集、停流和结果交付，确认统计保持实际值。
    asyncio.run(run_capture())
    result = camera_resources.published_events[0].payload
    assert len(result.frames) == expected_frame_count
    assert result.statistics["stop_reason"] == stop_reason
    assert result.statistics["capture_duration_seconds"] == pytest.approx(
        expected_frame_count * 0.01
    )
    assert result.statistics["actual_frame_rate_fps"] == pytest.approx(100)
    assert sdk_camera.read_call_count == expected_frame_count
    assert sdk_camera.stopped and not sdk_camera.capture_lock.locked()

    # 正式日志只输出一次真实图片、拍照耗时、帧率和中文停止原因。
    records = [
        record for record in caplog.records if record.name == camera_module.__name__
    ]
    completion_records = [
        record for record in records if record.levelno == logging.INFO
    ]
    expected_duration_ms = expected_frame_count * 10
    assert [record.getMessage() for record in completion_records] == [
        f"相机采集完成，图片：{expected_frame_count}张，耗时：{expected_duration_ms}ms，"
        f"帧率：100.0FPS，停止原因：{stop_reason_text}"
    ]

    # DEBUG 保留安排、准备和取帧检查，INFO 隐藏这三条日志。
    debug_records = [record for record in records if record.levelno == logging.DEBUG]
    if log_level == logging.DEBUG:
        assert len(debug_records) == 3
        assert debug_records[0].getMessage() == "相机采集已安排，启动延迟：0ms"
        assert debug_records[1].getMessage().startswith("相机准备耗时，")
        assert debug_records[2].getMessage().startswith("相机取帧检查，")
    else:
        assert debug_records == []

    # 正文不重复身份，日志记录保留完整机器和周期字段。
    for record in records:
        assert record.machine_id == "1" and record.cycle_id == cycle_id
        assert "machine_id=" not in record.getMessage()
        assert "cycle_id=" not in record.getMessage()


@pytest.mark.parametrize("log_level", [logging.INFO, logging.DEBUG])
def test_unknown_stop_reason_preserves_capture_delivery(
    camera_resources, capture_clock, monkeypatch, caplog, log_level
):
    """验证未知停止原因不阻断采集结果交付，日志保留原始原因和完整身份。"""
    # 保留真实采集，只在采集结果中注入未来的停止原因。
    caplog.set_level(log_level, logger=camera_module.__name__)
    camera = camera_resources.camera
    camera_resources.sdk_camera.clock = capture_clock
    run_capture = CaptureTask.run_capture
    capture_observations = []
    unknown_stop_reason = "future_stop_reason"

    def capture_with_unknown_stop_reason(capture_task):
        result = run_capture(capture_task)
        result.statistics["stop_reason"] = unknown_stop_reason
        capture_observations.append((result, dict(result.statistics)))
        return result

    monkeypatch.setattr(CaptureTask, "run_capture", capture_with_unknown_stop_reason)
    cycle_id = "unknown-stop-cycle-0123456789"

    async def run_capture_workflow():
        capture_task, workflow = camera.start_capture(cycle_id, 0)
        await asyncio.wait_for(workflow, 1)

    # 经过真实结果整理和发布入口，原始统计与帧保持完整。
    asyncio.run(run_capture_workflow())
    assert len(camera_resources.published_events) == 1
    event = camera_resources.published_events[0]
    result, statistics_before_delivery = capture_observations[0]
    assert event.event_type == EventType.CAPTURE_COMPLETED
    assert event.machine_id == "1" and event.cycle_id == cycle_id
    assert event.payload is result
    assert event.payload.statistics == statistics_before_delivery
    assert event.payload.statistics["stop_reason"] == unknown_stop_reason
    assert [frame.frame_number for frame in event.payload.frames] == [1, 2]
    assert camera_resources.system_failures == []
    assert camera_resources.sdk_camera.stopped and not camera.is_capturing

    # INFO 安全显示未知原因，DEBUG 明细遵循当前日志级别。
    records = [
        record for record in caplog.records if record.name == camera_module.__name__
    ]
    completion_records = [
        record for record in records if record.levelno == logging.INFO
    ]
    assert len(completion_records) == 1
    assert completion_records[0].getMessage().endswith(
        f"停止原因：未知停止原因：{unknown_stop_reason}"
    )
    debug_records = [record for record in records if record.levelno == logging.DEBUG]
    assert len(debug_records) == (3 if log_level == logging.DEBUG else 0)
    for record in records:
        assert record.machine_id == "1" and record.cycle_id == cycle_id


@pytest.mark.parametrize(
    ("configured_delay_ms", "elapsed_before_workflow_ms", "remaining_delay_ms"),
    [(0, 0, 0), (1800, 0, 1800), (750, 0, 750), (1800, 700, 1100), (1800, 2000, 0)],
)
@pytest.mark.parametrize("capture_stop_mode", ["duration", "frames"])
def test_capture_delay_uses_original_start_time(
    camera_resources,
    capture_clock,
    simulated_delay,
    configured_delay_ms,
    elapsed_before_workflow_ms,
    remaining_delay_ms,
    capture_stop_mode,
):
    """按 START 的原始时间等待剩余延迟，不从流程实际执行时重新计时。"""
    camera = camera_resources.camera
    camera.capture_start_delay_ms = configured_delay_ms
    camera.capture_stop_mode = capture_stop_mode
    camera_resources.sdk_camera.clock = capture_clock
    capture_clock.advance(elapsed_before_workflow_ms)

    async def run_capture():
        capture_task, workflow = camera.start_capture("cycle", 0)
        await asyncio.wait_for(workflow, 1)
        return capture_task

    # 执行采集并核对等待和取流启动时间。
    capture_task = asyncio.run(run_capture())
    expected_waits = [remaining_delay_ms / 1000] if remaining_delay_ms else []
    assert simulated_delay == pytest.approx(expected_waits)
    assert capture_task.delay_wait_ms == pytest.approx(remaining_delay_ms)
    assert camera_resources.sdk_camera.started_at == pytest.approx(
        max(configured_delay_ms, elapsed_before_workflow_ms) / 1000
    )
    completed_event = camera_resources.published_events[0]
    assert completed_event.event_type == EventType.CAPTURE_COMPLETED
    assert completed_event.payload.statistics["capture_stop_mode"] == capture_stop_mode
    assert camera_resources.sdk_camera.capture_lock.locked() is False


def test_capture_delay_leaves_single_capture_worker_available(camera_resources):
    """等待延迟期间，唯一的采集线程仍可以立即执行其他任务。"""
    camera = camera_resources.camera
    camera.capture_start_delay_ms = 1800

    async def check_worker():
        capture_task, workflow = camera.start_capture("cycle", time.monotonic())
        await asyncio.sleep(0)
        try:
            # 在同一个采集线程池执行独立任务。
            loop = asyncio.get_running_loop()
            worker = loop.run_in_executor(
                camera_resources.executor,
                threading.get_ident,
            )
            worker_thread_id = await asyncio.wait_for(worker, 0.5)
            assert worker_thread_id != threading.get_ident()
            assert camera_resources.sdk_camera.started is False
        finally:
            # 现场关闭唤醒延迟等待并归还采集锁。
            await asyncio.wait_for(camera.inform_capture_workflow_stop(capture_task), 1)
            await asyncio.wait_for(workflow, 1)

    asyncio.run(check_worker())
    assert camera_resources.sdk_camera.capture_lock.locked() is False


def test_capture_delay_expires_without_starting_early(camera_resources):
    """真实事件循环中的短延迟自然到期后才启动取流。"""
    camera = camera_resources.camera
    camera.capture_start_delay_ms = 25
    camera_resources.sdk_camera.stop_after_read_count = 1

    async def run_capture():
        # 记录 START 时间并等待延迟和采集正常完成。
        capture_start_time = time.monotonic()
        capture_task, workflow = camera.start_capture("cycle", capture_start_time)
        await asyncio.wait_for(workflow, 1)
        return capture_start_time

    capture_start_time = asyncio.run(run_capture())
    assert camera_resources.sdk_camera.started_at >= capture_start_time + 0.025
    assert camera_resources.sdk_camera.stopped is True
    assert camera_resources.sdk_camera.capture_lock.locked() is False
    assert len(camera_resources.published_events[0].payload.frames) == 1


@pytest.mark.parametrize("stop_mode", ["close", "stop", "cancel", "cancel_before_run"])
@pytest.mark.parametrize("capture_stop_mode", ["duration", "frames"])
def test_delayed_capture_stop_releases_lock_without_starting(
    camera_resources,
    stop_mode,
    capture_stop_mode,
):
    """延迟中的关闭、停止及取消均归还采集锁，且不启动 SDK。"""
    camera = camera_resources.camera
    camera.capture_start_delay_ms = 1800
    camera.capture_stop_mode = capture_stop_mode

    async def stop_capture():
        capture_task, workflow = camera.start_capture("cycle", time.monotonic())
        if stop_mode != "cancel_before_run":
            await asyncio.sleep(0)

        # 分别停止延迟中的任务或首次调度前的任务。
        if stop_mode == "close":
            await asyncio.wait_for(camera.inform_capture_workflow_stop(capture_task), 1)
            await asyncio.wait_for(workflow, 1)
        elif stop_mode == "stop":
            await asyncio.wait_for(camera.stop(), 1)
        else:
            workflow.cancel()
            with pytest.raises(asyncio.CancelledError):
                await workflow
        await asyncio.sleep(0)
        return capture_task

    # 核对所属锁、结束通知和后台任务引用。
    capture_task = asyncio.run(stop_capture())
    assert camera_resources.sdk_camera.started is False
    assert camera_resources.sdk_camera.capture_lock.locked() is False
    assert capture_task.capture_finished.is_set() is True
    assert capture_task.lock_released is True
    assert camera.current_capture is None
    assert camera.capture_workflow_task is None
    assert not camera.unfinished_capture_workflow_tasks
    assert not camera_resources.system_failures
    if stop_mode in ("close", "stop"):
        assert camera_resources.published_events[0].payload.frames == ()
        statistics = camera_resources.published_events[0].payload.statistics
        assert statistics["capture_stop_mode"] == capture_stop_mode
        assert statistics["stop_reason"] == "external_close"
        assert statistics["abnormal_image_count"] == 0
    else:
        assert camera_resources.published_events == []


@pytest.mark.parametrize("capture_stop_mode", ["duration", "frames"])
def test_three_cameras_capture_concurrently(capture_stop_mode):
    """三台相机可以同时进入 SDK 取流，无需逐台排队。"""
    start_barrier = threading.Barrier(3)
    published_events = []
    system_failures = []
    cameras = []

    async def publish_event(event):
        published_events.append(event)

    # 为三台机器共用三个采集线程。
    with ThreadPoolExecutor(max_workers=3) as executor:
        for machine_number in range(1, 4):
            camera = Camera(
                machine_id=str(machine_number),
                machine_name=f"机器{machine_number}",
                capture_window_ms=2000,
                capture_start_delay_ms=0,
                camera_timeout_ms=1,
                publish_event=publish_event,
                on_system_failure=system_failures.append,
                capture_executor=executor,
                capture_stop_mode=capture_stop_mode,
            )
            camera.sdk_camera = FakeSdkCamera()
            camera.sdk_camera.start_barrier = start_barrier
            camera.sdk_camera.stop_after_read_count = 1
            cameras.append(camera)

        async def run_captures():
            workflows = []
            for camera in cameras:
                capture_task, workflow = camera.start_capture(
                    f"cycle-{camera.machine_id}", time.monotonic()
                )
                workflows.append(workflow)
            await asyncio.wait_for(asyncio.gather(*workflows), 2)

        asyncio.run(run_captures())

    # 屏障通过后，三轮均交付结果并释放各自采集锁。
    assert len(published_events) == 3
    assert {event.machine_id for event in published_events} == {"1", "2", "3"}
    assert len({camera.sdk_camera.capture_thread_id for camera in cameras}) == 3
    assert all(camera.sdk_camera.stopped for camera in cameras)
    assert all(not camera.is_capturing for camera in cameras)
    assert system_failures == []


@pytest.mark.parametrize("configured_delay_ms", [0, 1800])
@pytest.mark.parametrize("additional_first_frame_ms", [400, 401])
def test_first_frame_warning_respects_delay_and_400ms_threshold(
    camera_resources,
    capture_clock,
    simulated_delay,
    caplog,
    configured_delay_ms,
    additional_first_frame_ms,
):
    """首帧等于容差时保持 DEBUG 诊断，超出容差时记录 WARNING。"""
    camera = camera_resources.camera
    camera.capture_start_delay_ms = configured_delay_ms
    camera.capture_window_ms = 1
    camera_resources.sdk_camera.clock = capture_clock
    camera_resources.sdk_camera.startup_duration_ms = additional_first_frame_ms - 10
    caplog.set_level(logging.DEBUG, logger=camera_module.__name__)

    async def run_capture():
        capture_task, workflow = camera.start_capture("cycle", 0)
        await asyncio.wait_for(workflow, 1)

    # 完成一轮采集并检查日志级别。
    asyncio.run(run_capture())
    records = [
        record for record in caplog.records if record.name == camera_module.__name__
    ]
    warnings = [record for record in records if record.levelno == logging.WARNING]
    assert len(warnings) == int(additional_first_frame_ms > 400)
    assert any(
        record.levelno == logging.DEBUG and "相机准备" in record.getMessage()
        for record in records
    )
    assert any(
        record.levelno == logging.DEBUG and "相机取帧检查" in record.getMessage()
        for record in records
    )
    statistics = camera_resources.published_events[0].payload.statistics
    assert statistics["start_to_first_frame_ms"] == pytest.approx(
        configured_delay_ms + additional_first_frame_ms
    )


@pytest.mark.parametrize("failure_phase", ["start", "read", "stop"])
@pytest.mark.parametrize("capture_stop_mode", ["duration", "frames"])
def test_sdk_failure_stops_stream_and_publishes_capture_failed(
    camera_resources, capture_clock, failure_phase, capture_stop_mode
):
    """SDK 的已分类异常均执行停流并向所属周期发送采集失败事件。"""
    sdk_camera = camera_resources.sdk_camera
    sdk_camera.clock = capture_clock
    camera_resources.camera.capture_stop_mode = capture_stop_mode
    capture_error = MvsError(f"SDK {failure_phase} 失败")
    setattr(sdk_camera, f"{failure_phase}_error", capture_error)

    async def run_capture():
        capture_task, workflow = camera_resources.camera.start_capture("cycle", 0)
        await asyncio.wait_for(workflow, 1)
        await asyncio.sleep(0)

    # 核对故障事件、停流和锁释放。
    asyncio.run(run_capture())
    assert sdk_camera.stopped is True
    assert sdk_camera.faulted is True
    assert sdk_camera.capture_lock.locked() is False
    assert camera_resources.system_failures == []
    assert len(camera_resources.published_events) == 1
    event = camera_resources.published_events[0]
    assert event.event_type == EventType.CAPTURE_FAILED
    assert event.cycle_id == "cycle"
    assert event.payload == str(capture_error)
    assert "MvsError" in event.traceback_text


@pytest.mark.parametrize("capture_stop_mode", ["duration", "frames"])
def test_frame_callback_receives_close_tail_frame(capture_stop_mode):
    """关闭信号与有效帧同时返回时，末帧仍交接一次。"""
    sdk_camera = FakeSdkCamera()
    sdk_camera.stop_after_read_count = 1
    received_frames = []

    # 在真实采集线程中记录末帧及本轮序号。
    capture_task = CaptureTask(
        sdk_camera,
        time.monotonic(),
        1,
        1,
        capture_stop_mode=capture_stop_mode,
        on_frame_received=lambda frame, frame_sequence: received_frames.append(
            (frame, frame_sequence)
        ),
    )
    with ThreadPoolExecutor(max_workers=1) as executor:
        capture_result = executor.submit(capture_task.run_capture).result(timeout=1)

    # 核对末帧、停止原因和停流状态。
    assert received_frames == [(capture_result.frames[0], 1)]
    assert capture_result.statistics["stop_reason"] == "external_close"
    assert sdk_camera.stopped is True
    assert sdk_camera.faulted is False


def test_frame_handoff_continues_capture_while_processing_waits(camera_resources):
    """后台初筛尚未结束时，相机仍采满目标帧并释放锁。"""
    camera = camera_resources.camera
    camera.capture_stop_mode = "frames"
    camera.capture_target_frame_count = 4
    frame_queue = Queue(maxsize=4)
    processing_started = threading.Event()
    processing_released = threading.Event()
    processed_frames = []

    # 第二次取帧等待后台初筛开始，形成可观测的重叠。
    original_read_frame = camera.sdk_camera.read_frame

    def read_frame(stop_requested, timeout_ms):
        if camera.sdk_camera.read_call_count == 1:
            assert processing_started.wait(timeout=1)
        return original_read_frame(stop_requested, timeout_ms)

    camera.sdk_camera.read_frame = read_frame

    def process_received_frames():
        # 首张图片进入初筛后停在受控等待点。
        for frame_index in range(4):
            frame, frame_sequence = frame_queue.get(timeout=1)
            processing_started.set()
            assert processing_released.wait(timeout=2)
            processed_frames.append((frame.frame_number, frame_sequence))

    async def capture_frames():
        # 每帧仅交接到独立队列，不在采集线程执行初筛。
        capture_task, workflow = camera.start_capture(
            "parallel-cycle",
            time.monotonic(),
            on_frame_received=lambda frame, sequence: frame_queue.put_nowait(
                (frame, sequence)
            ),
        )
        await asyncio.wait_for(workflow, 1)
        return capture_task

    # 固定后台线程等待期间，验证采集完成且采集锁已归还。
    with ThreadPoolExecutor(max_workers=1) as executor:
        processing_task = executor.submit(process_received_frames)
        try:
            capture_task = asyncio.run(capture_frames())
            assert processing_started.is_set()
            assert not processing_task.done()
            assert camera.sdk_camera.read_call_count == 4
            assert camera.sdk_camera.stopped is True
            assert capture_task.capture_finished.is_set()
            assert not camera.sdk_camera.capture_lock.locked()
        finally:
            processing_released.set()
        processing_task.result(timeout=1)

    # 核对每张图片按原采集顺序交接且没有缺失。
    assert processed_frames == [(1, 1), (2, 2), (3, 3), (4, 4)]
    assert camera_resources.system_failures == []


def test_frame_handoff_failure_stops_cycle_without_camera_fault(
    camera_resources, caplog
):
    """图片交接错误结束本轮，保留完成事件并归还采集锁。"""
    caplog.set_level(logging.INFO, logger=camera_module.__name__)
    processing_error = OCRProcessingError("本轮图片交接队列容量不足")

    def reject_frame(frame, frame_sequence):
        raise processing_error

    async def capture_frames():
        capture_task, workflow = camera_resources.camera.start_capture(
            "failed-cycle",
            time.monotonic(),
            on_frame_received=reject_frame,
        )
        await asyncio.wait_for(workflow, 1)
        return capture_task

    # 核对处理错误归属、采集结束通知和相机资源。
    capture_task = asyncio.run(capture_frames())
    sdk_camera = camera_resources.sdk_camera
    assert capture_task.frame_processing_error is processing_error
    assert capture_task.capture_finished.is_set()
    assert sdk_camera.stopped is True
    assert sdk_camera.faulted is False
    assert not sdk_camera.capture_lock.locked()
    assert camera_resources.system_failures == []

    # 错误通过原有完成事件进入所属周期处理。
    assert len(camera_resources.published_events) == 1
    event = camera_resources.published_events[0]
    assert event.event_type == EventType.CAPTURE_COMPLETED
    assert event.cycle_id == "failed-cycle"
    assert len(event.payload.frames) == 1
    assert event.payload.statistics["stop_reason"] == "frame_processing_failed"

    # 处理失败保留原始统计值，日志显示对应的中文停止原因。
    completion_messages = [
        record.getMessage() for record in caplog.records
        if record.getMessage().startswith("相机采集完成，")
    ]
    assert len(completion_messages) == 1
    assert completion_messages[0].endswith("停止原因：图片处理失败")


@pytest.mark.parametrize("capture_delay_ms", [0, 1800])
def test_close_completion_hook_runs_after_lock_release_once(
    camera_resources,
    capture_delay_ms,
):
    """现场 CLOSE 后完成回调观察到锁已释放，重复结束不会再次回调。"""
    camera = camera_resources.camera
    camera.capture_start_delay_ms = capture_delay_ms
    camera.capture_window_ms = 2000
    frame_received = threading.Event()
    completion_observations = []
    capture_task = None

    def record_capture_finished():
        # 记录完成通知触发时的本轮资源状态。
        completion_observations.append(
            (
                camera.sdk_camera.capture_lock.locked(),
                capture_task.capture_finished.is_set(),
            )
        )

    async def close_capture():
        nonlocal capture_task
        capture_task, workflow = camera.start_capture(
            "closed-cycle",
            time.monotonic(),
            on_frame_received=lambda frame, frame_sequence: frame_received.set(),
            on_capture_finished=record_capture_finished,
        )

        # 无延迟时等到相机取得有效帧，再关闭现场采集。
        if capture_delay_ms == 0:
            assert await asyncio.to_thread(frame_received.wait, 1)
        await asyncio.wait_for(camera.inform_capture_workflow_stop(capture_task), 1)
        await asyncio.wait_for(workflow, 1)
        camera.finish_capture(capture_task)

    asyncio.run(close_capture())
    assert completion_observations == [(False, True)]
    assert camera.sdk_camera.stopped is (capture_delay_ms == 0)
    assert camera.current_capture is None
    assert camera_resources.system_failures == []


@pytest.mark.parametrize("failure_timing", ["before_read", "after_read"])
def test_background_processing_stop_preserves_failure_reason(failure_timing):
    """后台初筛发出停止信号时保留图片处理失败原因。"""
    sdk_camera = FakeSdkCamera()
    processing_error = OCRProcessingError("本轮初筛执行失败")
    capture_task = CaptureTask(sdk_camera, time.monotonic(), 1, 1)

    def record_processing_failure():
        capture_task.frame_processing_error = processing_error
        capture_task.stop_requested.set()

    # 分别在取帧前和有效帧返回时模拟后台失败通知。
    if failure_timing == "before_read":
        record_processing_failure()
    else:
        original_read_frame = sdk_camera.read_frame

        def read_frame(stop_requested, timeout_ms):
            frame = original_read_frame(stop_requested, timeout_ms)
            record_processing_failure()
            return frame

        sdk_camera.read_frame = read_frame

    # 核对失败分类及相机停流状态。
    capture_result = capture_task.run_capture()
    assert capture_result.statistics["stop_reason"] == "frame_processing_failed"
    assert len(capture_result.frames) == int(failure_timing == "after_read")
    assert sdk_camera.stopped is True
    assert sdk_camera.faulted is False
