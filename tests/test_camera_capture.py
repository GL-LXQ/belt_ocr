"""验证相机直接启动、正常停止、采集超时、取消和时序诊断。"""

import asyncio
import ctypes
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.camera import camera as camera_module
from src.camera.camera import Camera, CaptureTask
from src.enums import EventType
from src.exceptions import MvsError, OCRProcessingError


class SimulatedClock:
    """按毫秒推进相机使用的单调时间。"""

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

        # 模拟设备的坏帧分类和预计帧率。
        self.packet_loss_frame_count = 0
        self.lost_packet_count = 0
        self.invalid_payload_frame_count = 0
        self.resulting_frame_rate = None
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
        clock = self.clock if self.clock is not None else time
        return SimpleNamespace(frame_number=frame_number, received_monotonic=clock.monotonic())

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
            camera_timeout_ms=1,
            publish_event=publish_event,
            on_system_failure=system_failures.append,
            capture_executor=executor,
            capture_timeout_ms=20,
        )
        camera.sdk_camera = FakeSdkCamera()
        yield SimpleNamespace(
            camera=camera,
            sdk_camera=camera.sdk_camera,
            executor=executor,
            published_events=published_events,
            system_failures=system_failures,
        )


def test_sdk_abnormal_images_are_skipped_and_counted(camera_resources, simulated_frame_source, caplog):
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
    camera.capture_timeout_ms = 49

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
    assert "本轮采集丢弃异常图像：2张，其中丢包帧：0张（0包）" in warnings[0].getMessage()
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


def test_packet_loss_and_invalid_payload_never_reach_frame_handoff(
    camera_resources,
    simulated_frame_source,
    caplog,
    monkeypatch,
):
    """验证混合坏帧不复制、不交接，且每个成功取得的 SDK 缓存只归还一次。"""
    source = simulated_frame_source
    source.frame_metadata = {
        1: {"nLostPacket": 3},
        4: {"nLostPacket": 2},
        5: {"nFrameLenEx": 3},
        7: {"nLostPacket": 4},
    }
    source.return_codes.extend([0, 0, ctypes.c_int32(source.errors.MV_E_ABNORMAL_IMAGE).value])
    camera = camera_resources.camera
    camera.sdk_camera = source.camera
    camera.capture_timeout_ms = 65

    # 记录复制和初筛交接，运行正常的异步采集入口。
    copy_pixels = Mock(wraps=ctypes.string_at)
    monkeypatch.setattr(ctypes, "string_at", copy_pixels)
    handoff = Mock()

    async def capture_images():
        _, workflow = camera.start_capture("packet-loss", camera_module.time.monotonic(), on_frame_received=handoff)
        await workflow

    with caplog.at_level(logging.WARNING):
        asyncio.run(capture_images())
    result = camera_resources.published_events[0].payload

    # 证据和 OCR 接收同一组独立的有效帧。
    assert [frame.frame_number for frame in result.frames] == [2, 6]
    assert [item.args for item in handoff.call_args_list] == [(result.frames[0], 1), (result.frames[1], 2)]
    assert copy_pixels.call_count == 2
    assert source.handle.MV_CC_FreeImageBuffer.call_count == 6

    # 汇总丢包数、异常帧和有效帧缺口。
    assert result.statistics["received_frame_count"] == 6
    assert result.statistics["abnormal_image_count"] == 5
    assert result.statistics["packet_loss_frame_count"] == 3
    assert result.statistics["lost_packet_count"] == 9
    assert result.statistics["invalid_payload_frame_count"] == 1
    assert result.statistics["possible_missing_frame_count"] == 3
    assert "丢包帧：3张（9包）" in caplog.text
    assert camera.available


def test_free_failure_on_discard_faults_camera_and_preserves_loss_warning(
    camera_resources,
    simulated_frame_source,
    caplog,
):
    """丢弃残帧仍需归还 SDK 缓存，归还失败触发机器级保护。"""
    source = simulated_frame_source
    source.frame_metadata[1] = {"nLostPacket": 2}
    source.handle.MV_CC_FreeImageBuffer.return_value = 0x80000000
    camera = camera_resources.camera
    camera.sdk_camera = source.camera

    async def capture_images():
        _, workflow = camera.start_capture("free-failed", camera_module.time.monotonic())
        await workflow

    asyncio.run(capture_images())
    assert camera_resources.published_events[0].event_type == EventType.CAPTURE_FAILED
    assert "FreeImageBuffer" in camera_resources.published_events[0].payload
    assert "丢包帧：1张（2包）" in caplog.text
    source.handle.MV_CC_FreeImageBuffer.assert_called_once()
    source.handle.MV_CC_StopGrabbing.assert_called_once()
    assert not camera.available


def test_empty_mono8_payload_is_counted_and_freed_without_copy(simulated_frame_source, monkeypatch):
    """空字节数的 Mono8 与坏长度帧同样先统计后归还。"""
    source = simulated_frame_source
    source.frame_metadata[1] = {"nFrameLenEx": 0, "nFrameLen": 0}
    copy_pixels = Mock(wraps=ctypes.string_at)
    monkeypatch.setattr(ctypes, "string_at", copy_pixels)

    assert source.camera.read_frame(threading.Event(), 50) is None
    assert source.camera.abnormal_image_count == source.camera.invalid_payload_frame_count == 1
    source.handle.MV_CC_FreeImageBuffer.assert_called_once()
    copy_pixels.assert_not_called()


def test_legacy_sdk_frame_layout_and_buffer_ownership(simulated_frame_source):
    """旧绑定只提供基础尺寸和长度字段，归还缓存后原始字节仍独立。"""
    source = simulated_frame_source
    receive_image = source.handle.MV_CC_GetImageBuffer.side_effect

    def receive_legacy_frame(frame_buffer, timeout_ms):
        result = receive_image(frame_buffer, timeout_ms)
        for name in ("nFrameLenEx", "nExtendWidth", "nExtendHeight"):
            delattr(frame_buffer.stFrameInfo, name)
        return result

    # 在 Free 时改写 SDK 缓存，再核对返回的图像。
    source.handle.MV_CC_GetImageBuffer.side_effect = receive_legacy_frame
    def overwrite_buffer(frame):
        ctypes.memset(source.pixel_buffer, 0, 4)
        return source.errors.MV_OK

    source.handle.MV_CC_FreeImageBuffer.side_effect = overwrite_buffer
    frame = source.camera.read_frame(threading.Event(), 10)
    assert frame.image_bytes == bytes((0, 64, 128, 255))
    assert (frame.width, frame.height) == (2, 2)
    assert bytes(source.pixel_buffer) == bytes(4)


def test_clear_failure_stops_before_handoff(camera_resources, simulated_frame_source):
    """已启动取流后清缓存失败时立即停流，历史帧不会交接。"""
    source = simulated_frame_source
    source.handle.MV_CC_ClearImageBuffer.return_value = 0x80000000
    camera = camera_resources.camera
    camera.sdk_camera = source.camera

    async def capture_images():
        _, workflow = camera.start_capture("clear-failed", camera_module.time.monotonic())
        await workflow

    asyncio.run(capture_images())
    assert not camera.available
    assert not source.camera.grabbing
    assert "ClearImageBuffer" in camera_resources.published_events[0].payload
    source.handle.MV_CC_GetImageBuffer.assert_not_called()
    source.handle.MV_CC_StopGrabbing.assert_called_once()


def test_sdk_wait_is_limited_to_remaining_cycle_time(simulated_frame_source):
    """本轮剩余时间较短时缩短最后一次 SDK 等待。"""
    source = simulated_frame_source
    source.default_return_code = source.errors.MV_E_NODATA
    task = CaptureTask(source.camera, camera_module.time.monotonic(), 500, capture_timeout_ms=26)
    result = task.run_capture()
    waits = [item.args[1] for item in source.handle.MV_CC_GetImageBuffer.call_args_list]
    assert waits == pytest.approx([26, 16, 6], abs=1)
    assert result.statistics["stop_reason"] == "capture_timeout"


def test_qualified_frames_stop_capture_on_notification(capture_clock):
    """收到合格帧满额通知后停止拍照。"""
    # 设置第七张交接后触发合格帧满额通知。
    sdk_camera = FakeSdkCamera()
    sdk_camera.clock = capture_clock
    capture_task = CaptureTask(
        sdk_camera=sdk_camera,
        capture_start_time=0,
        timeout_ms=1,
        capture_timeout_ms=100,
    )

    def notify_qualified_limit(frame, frame_index):
        if frame_index == 7:
            capture_task.qualified_frame_limit_reached.set()

    # 满额时结束当前读帧循环，不修改相机故障状态。
    capture_task.on_frame_received = notify_qualified_limit
    result = capture_task.run_capture()
    assert [frame.frame_number for frame in result.frames] == list(range(1, 8))
    assert result.statistics["stop_reason"] == "qualified_frame_count"
    assert sdk_camera.stopped
    assert not sdk_camera.faulted


def test_qualified_frame_mode_still_stops_at_safety_timeout(capture_clock):
    """一直没有合格帧满额通知时，安全超时正常停止并保留已采图片。"""
    # 使用独立安全超时结束未收到满额通知的采集。
    sdk_camera = FakeSdkCamera()
    sdk_camera.clock = capture_clock
    capture_task = CaptureTask(
        sdk_camera=sdk_camera,
        capture_start_time=0,
        timeout_ms=1,
        capture_timeout_ms=35,
    )

    # 正在读取的最后一张保留，超时后不再发起下一次读取。
    result = capture_task.run_capture()
    assert len(result.frames) == sdk_camera.read_call_count == 4
    assert result.statistics["stop_reason"] == "capture_timeout"
    assert not capture_task.qualified_frame_limit_reached.is_set()
    assert sdk_camera.stopped
    assert not sdk_camera.faulted


@pytest.mark.parametrize("stop_kind", ["close", "failure"])
def test_close_and_screening_failure_take_priority_over_qualified_limit(capture_clock, stop_kind):
    """满额与现场关闭或初筛失败同时到达时，保留关闭或失败原因。"""
    sdk_camera = FakeSdkCamera()
    sdk_camera.clock = capture_clock
    capture_task = CaptureTask(
        sdk_camera=sdk_camera,
        capture_start_time=0,
        timeout_ms=1,
    )

    # 同一次交接中同时触发满额和外部停止。
    def notify_stop(frame, frame_index):
        capture_task.qualified_frame_limit_reached.set()
        if stop_kind == "failure":
            capture_task.frame_processing_error = OCRProcessingError("模拟初筛失败")
        capture_task.stop_requested.set()

    capture_task.on_frame_received = notify_stop
    result = capture_task.run_capture()
    expected_reason = "frame_processing_failed" if stop_kind == "failure" else "external_close"
    assert result.statistics["stop_reason"] == expected_reason
    assert len(result.frames) == 1
    assert not sdk_camera.faulted


def test_capture_has_no_raw_frame_limit_and_timeout_starts_after_sdk_ready(capture_clock):
    """原始帧数不限制采集，排队和 SDK 准备不占安全超时。"""
    sdk_camera = FakeSdkCamera()
    sdk_camera.clock = capture_clock
    sdk_camera.startup_duration_ms = 300
    sdk_camera.stop_duration_ms = 200
    capture_clock.advance(300)

    # 模拟排队 300ms，使用独立的 2000ms 采集安全超时。
    capture_task = CaptureTask(
        sdk_camera=sdk_camera,
        capture_start_time=0,
        timeout_ms=1,
        capture_submitted_at=0,
        capture_timeout_ms=2000,
    )
    result = capture_task.run_capture()
    statistics = result.statistics

    # 核对完整窗口和分阶段耗时。
    assert len(result.frames) == 200
    assert statistics["stop_reason"] == "capture_timeout"
    assert statistics["capture_timeout_ms"] == 2000
    assert statistics["capture_duration_seconds"] == pytest.approx(2)
    assert statistics["capture_thread_wait_ms"] == pytest.approx(300)
    assert statistics["sdk_prepare_ms"] == pytest.approx(300)
    assert statistics["first_frame_wait_ms"] == pytest.approx(10)
    assert statistics["start_to_first_frame_ms"] == pytest.approx(610)
    assert statistics["read_loop_finished_ms"] == pytest.approx(2600)
    assert statistics["capture_timeout_overrun_ms"] == pytest.approx(0)
    assert statistics["stop_grabbing_ms"] == pytest.approx(200)
    assert statistics["actual_frame_rate_fps"] == pytest.approx(100)
    assert statistics["received_frame_count"] == 200
    assert statistics["retained_frame_count"] == 200
    assert statistics["cold_start_skipped_frame_count"] == 0
    assert statistics["cold_start_retained_frame_count"] == 0
    assert statistics["cold_start_duration_ms"] == statistics["cold_start_interval_ms"] == 0
    assert sdk_camera.stopped is True


def test_cold_start_maintains_fixed_slots_and_resumes_at_window_end(capture_clock):
    """80 FPS 配合 30ms 节拍不累计取整误差，窗尾帧立即恢复全量。"""
    sdk_camera = FakeSdkCamera()
    sdk_camera.clock = capture_clock
    sdk_camera.frame_interval_ms = 12.5
    handoff = Mock()
    task = CaptureTask(
        sdk_camera, 0, 100, capture_timeout_ms=200, on_frame_received=handoff,
        cold_start_duration_ms=150, cold_start_interval_ms=30,
    )

    result = task.run_capture()

    assert [frame.frame_number for frame in result.frames] == [1, 4, 6, 9, 11, 12, 13, 14, 15, 16]
    assert [call.args for call in handoff.call_args_list] == list(zip(result.frames, range(1, 11)))
    assert result.statistics["received_frame_count"] == 16
    assert result.statistics["retained_frame_count"] == 10
    assert result.statistics["cold_start_skipped_frame_count"] == 6
    assert result.statistics["cold_start_retained_frame_count"] == 5
    assert result.statistics["cold_start_duration_ms"] == 150
    assert result.statistics["cold_start_interval_ms"] == 30
    assert result.statistics["max_capture_gap_ms"] == pytest.approx(12.5)
    assert result.statistics["frame_number_gap_count"] == 0
    assert result.statistics["actual_frame_rate_fps"] == pytest.approx(80)


@pytest.mark.parametrize(("closed_at", "expected_numbers"), [(0.05, [1]), (0.12, [1, 2])])
def test_close_cutoff_controls_handoff_and_frame_gap(capture_clock, closed_at, expected_numbers):
    """CLOSE 通知与读取重叠时，以读帧起点判归属，断帧只算到首次截止。"""
    camera = FakeSdkCamera()
    camera.clock = capture_clock
    task = CaptureTask(camera, 0, 50, capture_timeout_ms=3000)
    handed_off = []
    original_read = camera.read_frame

    def record_frame(frame, frame_index):
        handed_off.append(frame.frame_number)
        if frame_index == 1:
            capture_clock.advance(100)

    def read_frame(stop_requested, timeout_ms):
        if camera.read_call_count == 1:
            # 第一帧在 10 ms 返回，第二次读取从 110 ms 开始，模拟延迟送达的截止时间。
            task.stop_at_close(closed_at)
            task.stop_at_close(0.2)
            camera.frame_interval_ms = 1500
        return original_read(stop_requested, timeout_ms)

    camera.read_frame = read_frame
    task.on_frame_received = record_frame
    result = task.run_capture()
    assert handed_off == expected_numbers
    assert [frame.frame_number for frame in result.frames] == expected_numbers
    assert result.statistics["max_capture_gap_ms"] == pytest.approx((closed_at - 0.01) * 1000)


def test_qualified_tail_wait_does_not_extend_frame_gap(capture_clock):
    """满额后在途尾帧仍可交付，等待读回不增加本轮断帧时长。"""
    camera = FakeSdkCamera()
    camera.clock = capture_clock
    task = CaptureTask(camera, 0, 50, capture_timeout_ms=3000)
    original_read = camera.read_frame

    def read_frame(stop_requested, timeout_ms):
        if camera.read_call_count == 1:
            capture_clock.advance(20)
            task.mark_qualified_limit()
            capture_clock.advance(1200)
        return original_read(stop_requested, timeout_ms)

    camera.read_frame = read_frame
    result = task.run_capture()
    assert [frame.frame_number for frame in result.frames] == [1, 2]
    assert result.statistics["stop_reason"] == "qualified_frame_count"
    assert result.statistics["max_capture_gap_ms"] == pytest.approx(20)


def test_cold_start_counts_frames_with_same_display_time_on_each_side_of_boundary(capture_clock):
    """报告时间精度相同时，按采集纳秒边界区分窗内和窗外帧。"""
    sdk_camera = FakeSdkCamera()
    sdk_camera.clock = capture_clock
    sdk_camera.frame_interval_ms = 0.01
    sdk_camera.stop_after_read_count = 2
    capture_clock.advance(149.98)
    task = CaptureTask(sdk_camera, 0, 100, cold_start_duration_ms=150, cold_start_interval_ms=30)

    result = task.run_capture()

    assert [round(frame.received_monotonic * 1000, 1) for frame in result.frames] == [150.0, 150.0]
    assert result.statistics["retained_frame_count"] == 2
    assert result.statistics["cold_start_retained_frame_count"] == 1
    assert result.statistics["cold_start_skipped_frame_count"] == 0


def test_cold_start_uses_receive_timestamp_and_start_event_window(capture_clock):
    """SDK 准备耗时计入窗口，判断使用帧接收时间。"""
    sdk_camera = FakeSdkCamera()
    sdk_camera.clock = capture_clock
    sdk_camera.startup_duration_ms = 20
    read_frame = sdk_camera.read_frame

    def finish_copy_after_receiving_frame(stop_requested, timeout_ms):
        frame = read_frame(stop_requested, timeout_ms)
        frame.received_monotonic -= 0.001
        return frame

    sdk_camera.read_frame = finish_copy_after_receiving_frame
    task = CaptureTask(sdk_camera, 0, 100, capture_timeout_ms=40, cold_start_duration_ms=50)

    result = task.run_capture()

    assert [frame.frame_number for frame in result.frames] == [1, 4]
    assert result.statistics["cold_start_skipped_frame_count"] == 2


def test_cold_start_advances_past_missed_slots_after_empty_reads(capture_clock):
    """空读跨过多拍时只放行当前有效帧，后续继续按固定节拍。"""
    sdk_camera = FakeSdkCamera()
    sdk_camera.clock = capture_clock
    sdk_camera.frame_numbers = [1, *([None] * 8), *range(10, 17)]
    task = CaptureTask(
        sdk_camera, 0, 100, capture_timeout_ms=160, cold_start_duration_ms=200, cold_start_interval_ms=30,
    )

    result = task.run_capture()

    assert [frame.frame_number for frame in result.frames] == [1, 10, 13, 16]
    assert result.statistics["empty_read_count"] == 8
    assert result.statistics["cold_start_skipped_frame_count"] == 4
    assert result.statistics["stop_reason"] == "capture_timeout"


def test_cold_start_keeps_every_frame_when_camera_is_slower(capture_clock):
    """帧周期大于抽帧间隔时相机产出的每帧都能放行。"""
    sdk_camera = FakeSdkCamera()
    sdk_camera.clock = capture_clock
    sdk_camera.frame_interval_ms = 100
    task = CaptureTask(sdk_camera, 0, 100, capture_timeout_ms=500, cold_start_duration_ms=1500)

    result = task.run_capture()

    assert [frame.frame_number for frame in result.frames] == [1, 2, 3, 4, 5]
    assert result.statistics["cold_start_skipped_frame_count"] == 0
    assert result.statistics["cold_start_retained_frame_count"] == result.statistics["retained_frame_count"] == 5
    assert result.statistics["actual_frame_rate_fps"] == pytest.approx(10)


def test_cold_start_samples_only_valid_sdk_frames(simulated_frame_source):
    """坏帧、丢包与空读不消耗节拍，帧率和跳号仍统计全部有效帧。"""
    source = simulated_frame_source
    source.frame_metadata = {1: {"nLostPacket": 3}, 5: {"nFrameLenEx": 3}}
    source.return_codes.extend([source.errors.MV_OK, source.errors.MV_E_NODATA, source.errors.MV_E_ABNORMAL_IMAGE])
    task = CaptureTask(
        source.camera, camera_module.time.monotonic(), 100, capture_timeout_ms=69,
        cold_start_duration_ms=1500, cold_start_interval_ms=30,
    )

    result = task.run_capture()
    statistics = result.statistics

    assert [frame.frame_number for frame in result.frames] == [4, 7]
    assert statistics["received_frame_count"] == 5
    assert statistics["abnormal_image_count"] == 3
    assert statistics["packet_loss_frame_count"] == statistics["invalid_payload_frame_count"] == 1
    assert statistics["cold_start_skipped_frame_count"] == 1
    assert statistics["cold_start_retained_frame_count"] == statistics["retained_frame_count"] == 2
    assert statistics["possible_missing_frame_count"] == 1
    assert statistics["actual_frame_rate_fps"] == pytest.approx(3 / 0.07)


@pytest.mark.parametrize("stop_reason,read_count", [
    ("external_close", 1),
    ("external_close", 2),
    ("qualified_frame_count", 2),
    ("capture_timeout", 2),
])
def test_cold_start_keeps_first_frame_and_checks_all_stop_signals(capture_clock, stop_reason, read_count):
    """首帧到达即保留，跳过的后续帧也及时响应停拍。"""
    sdk_camera = FakeSdkCamera()
    sdk_camera.clock = capture_clock
    task = CaptureTask(
        sdk_camera, 0, 100, capture_timeout_ms=20 if stop_reason == "capture_timeout" else 1000,
        cold_start_duration_ms=1500,
    )
    if stop_reason == "external_close":
        sdk_camera.stop_after_read_count = read_count
    if stop_reason == "qualified_frame_count":
        read_frame = sdk_camera.read_frame

        def signal_limit_after_read(stop_requested, timeout_ms):
            frame = read_frame(stop_requested, timeout_ms)
            if sdk_camera.read_call_count == read_count:
                task.qualified_frame_limit_reached.set()
            return frame

        sdk_camera.read_frame = signal_limit_after_read

    result = task.run_capture()

    assert sdk_camera.stopped
    assert sdk_camera.read_call_count == read_count
    assert [frame.frame_number for frame in result.frames] == [1]
    assert result.statistics["cold_start_skipped_frame_count"] == read_count - 1
    assert result.statistics["stop_reason"] == stop_reason


@pytest.mark.parametrize("frame_number", [1, None])
def test_capture_close_has_priority_and_retains_final_frame(capture_clock, frame_number):
    """读帧期间收到 CLOSE 时保留已有图片，并优先记录外部停止。"""
    sdk_camera = FakeSdkCamera()
    sdk_camera.clock = capture_clock
    sdk_camera.stop_after_read_count = 1
    sdk_camera.frame_numbers = [frame_number]
    capture_task = CaptureTask(
        sdk_camera,
        0,
        1,
        capture_timeout_ms=2,
    )

    result = capture_task.run_capture()

    assert len(result.frames) == int(frame_number is not None)
    if frame_number is not None:
        assert result.frames[0].frame_number == frame_number
    assert result.statistics["stop_reason"] == "external_close"
    assert result.statistics["capture_duration_seconds"] == pytest.approx(0.01)
    assert sdk_camera.stopped is True


@pytest.mark.parametrize(("frame_interval_ms", "elapsed_ms"), [(10, 50), (60, 60)])
@pytest.mark.parametrize("first_frame_number", [10, None])
def test_capture_timeout_keeps_actual_frames_and_starts_after_sdk_ready(
    capture_clock,
    first_frame_number,
    frame_interval_ms,
    elapsed_ms,
):
    """安全超时保留已经采集的图片，计时从 SDK 准备完成后开始。"""
    sdk_camera = FakeSdkCamera()
    sdk_camera.clock = capture_clock
    sdk_camera.startup_duration_ms = 300
    sdk_camera.frame_interval_ms = frame_interval_ms
    sdk_camera.frame_numbers = [first_frame_number, None, None, None, None]
    capture_clock.advance(300)

    # 排队和 SDK 准备结束后才计算安全期限。
    capture_task = CaptureTask(
        sdk_camera=sdk_camera,
        capture_start_time=0,
        timeout_ms=1,
        capture_submitted_at=0,
        capture_timeout_ms=50,
    )
    result = capture_task.run_capture()
    expected_count = int(first_frame_number is not None)

    # 超时交付实际图片并记录本轮耗时。
    assert len(result.frames) == expected_count
    assert result.statistics["stop_reason"] == "capture_timeout"
    assert result.statistics["retained_frame_count"] == expected_count
    assert result.statistics["capture_thread_wait_ms"] == pytest.approx(300)
    assert result.statistics["sdk_prepare_ms"] == pytest.approx(300)
    assert result.statistics["capture_duration_seconds"] == pytest.approx(elapsed_ms / 1000)
    assert result.statistics["capture_timeout_overrun_ms"] == pytest.approx(elapsed_ms - 50)
    assert sdk_camera.stopped


@pytest.mark.parametrize("frame_number", [1, None])
def test_capture_timeout_delivers_result_and_releases_lock(camera_resources, capture_clock, frame_number):
    """采集超时仍交付已有图片或空结果，停止取流并归还采集锁。"""
    camera = camera_resources.camera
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
    sdk_camera = camera_resources.sdk_camera
    sdk_camera.clock = capture_clock
    sdk_camera.startup_duration_ms = 20
    camera.capture_timeout_ms = 2000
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

    # 准备日志保留各阶段耗时和 START 到首帧时间。
    messages = [record.getMessage() for record in caplog.records]
    assert (
        "相机准备耗时，线程排队：0.0ms，"
        "SDK准备：20.0ms，首帧等待：10.0ms，"
        "START到首帧：30.0ms"
    ) in messages

    # 取帧日志保留截止、超时、空返回、帧间隔和 SDK 帧编号指标。
    assert (
        "相机取帧检查，取帧循环结束：70.0ms，"
        "超出采集超时：0.0ms，停止取流：0.0ms，取帧调用：5次，空返回：1次，"
        "单次最长：10.0ms，最大帧间隔：20.0ms，末帧返回：70.0ms，帧编号：10→2，"
        "疑似跳号：1次，疑似缺帧：2张，编号异常：2次"
    ) in messages


@pytest.mark.parametrize("log_level", [logging.INFO, logging.DEBUG])
@pytest.mark.parametrize(
    (
        "capture_timeout_ms", "stop_after_read_count",
        "stop_reason", "stop_reason_text", "expected_frame_count",
    ),
    [
        (3000, None, "qualified_frame_count", "达到24张合格帧", 3),
        (15, None, "capture_timeout", "采集超时", 2),
        (3000, 1, "external_close", "现场关闭", 1),
    ],
)
def test_capture_logs_real_results_and_chinese_stop_reason(
    camera_resources,
    capture_clock,
    caplog,
    log_level,
    capture_timeout_ms,
    stop_after_read_count,
    stop_reason,
    stop_reason_text,
    expected_frame_count,
):
    """验证实际采集的三种停止分支、统计和 INFO、DEBUG 日志。"""
    # 配置本轮真实采集模式和可控的现场停止时点。
    caplog.set_level(log_level, logger=camera_module.__name__)
    camera = camera_resources.camera
    camera.capture_timeout_ms = capture_timeout_ms
    sdk_camera = camera_resources.sdk_camera
    sdk_camera.clock = capture_clock
    sdk_camera.stop_after_read_count = stop_after_read_count
    cycle_id = "capture-cycle-0123456789"

    async def run_capture():
        def notify_qualified_limit(frame, frame_index):
            if stop_reason == "qualified_frame_count" and frame_index == expected_frame_count:
                capture_task.qualified_frame_limit_reached.set()

        capture_task, workflow = camera.start_capture(cycle_id, 0, on_frame_received=notify_qualified_limit)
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
        f"相机采集完成，保留帧：{expected_frame_count}张，冷启动跳过：0张，耗时：{expected_duration_ms}ms，"
        f"主机有效帧率：100.0FPS，相机设定读回值：未读回，停止原因：{stop_reason_text}"
    ]

    # DEBUG 保留安排、准备和取帧检查，INFO 隐藏这三条日志。
    debug_records = [record for record in records if record.levelno == logging.DEBUG]
    if log_level == logging.DEBUG:
        assert len(debug_records) == 3
        assert debug_records[0].getMessage() == "相机采集已安排"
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


@pytest.mark.parametrize("elapsed_before_workflow_ms", [0, 700, 2000])
def test_start_submits_capture_immediately(camera_resources, capture_clock, monkeypatch, elapsed_before_workflow_ms):
    """收到 START 后直接启动取流，事件排队时间仅用于时序统计。"""
    camera = camera_resources.camera
    camera_resources.sdk_camera.clock = capture_clock
    capture_clock.advance(elapsed_before_workflow_ms)

    # 相机流程直接提交采集，不等待额外期限。
    async def reject_wait(waiter, timeout):
        waiter.close()
        pytest.fail("提交采集前不应等待")

    monkeypatch.setattr(
        camera_module,
        "asyncio",
        SimpleNamespace(create_task=asyncio.create_task, wait_for=reject_wait),
    )

    async def run_capture():
        capture_task, workflow = camera.start_capture("cycle", 0)
        await asyncio.wait_for(workflow, 1)
        return capture_task

    # 核对取流启动时间和首帧统计。
    capture_task = asyncio.run(run_capture())
    assert camera_resources.sdk_camera.started_at == pytest.approx(elapsed_before_workflow_ms / 1000)
    assert capture_task.capture_start_time == 0

    # 核对本轮完成事件和首帧统计。
    completed_event = camera_resources.published_events[0]
    assert completed_event.event_type == EventType.CAPTURE_COMPLETED
    statistics = completed_event.payload.statistics
    assert statistics["start_to_first_frame_ms"] == pytest.approx(elapsed_before_workflow_ms + 10)
    assert camera_resources.sdk_camera.capture_lock.locked() is False


@pytest.mark.parametrize("stop_mode", ["close", "stop", "cancel"])
def test_capture_stop_before_submission_releases_lock_without_starting(camera_resources, stop_mode):
    """首次调度前关闭、停止及取消均归还采集锁，且不启动 SDK。"""
    camera = camera_resources.camera

    async def stop_capture():
        capture_task, workflow = camera.start_capture(
            "cycle", time.monotonic(), cold_start_duration_ms=180, cold_start_interval_ms=35,
        )

        # 在采集流程首次调度前停止或取消任务。
        if stop_mode == "close":
            await camera.inform_capture_workflow_stop(capture_task)
            await asyncio.wait_for(workflow, 1)
        elif stop_mode == "stop":
            await camera.stop()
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
        assert statistics["stop_reason"] == "external_close"
        assert statistics["cold_start_retained_frame_count"] == statistics["cold_start_skipped_frame_count"] == 0
        assert statistics["cold_start_duration_ms"] == 180
        assert statistics["cold_start_interval_ms"] == 35
        assert statistics["abnormal_image_count"] == 0
    else:
        assert camera_resources.published_events == []


def test_three_cameras_capture_concurrently():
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
                camera_timeout_ms=1,
                publish_event=publish_event,
                on_system_failure=system_failures.append,
                capture_executor=executor,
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


@pytest.mark.parametrize("first_frame_ms", [400, 401])
def test_first_frame_warning_respects_400ms_threshold(camera_resources, capture_clock, caplog, first_frame_ms):
    """首帧等于容差时保持 DEBUG 诊断，超出容差时记录 WARNING。"""
    camera = camera_resources.camera
    camera_resources.sdk_camera.clock = capture_clock
    camera_resources.sdk_camera.startup_duration_ms = first_frame_ms - 10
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
    assert len(warnings) == int(first_frame_ms > 400)
    assert any(
        record.levelno == logging.DEBUG and "相机准备" in record.getMessage()
        for record in records
    )
    assert any(
        record.levelno == logging.DEBUG and "相机取帧检查" in record.getMessage()
        for record in records
    )
    statistics = camera_resources.published_events[0].payload.statistics
    assert statistics["start_to_first_frame_ms"] == pytest.approx(first_frame_ms)


@pytest.mark.parametrize("failure_phase", ["start", "read", "stop"])
def test_sdk_failure_stops_stream_and_publishes_capture_failed(camera_resources, capture_clock, failure_phase):
    """SDK 的已分类异常均执行停流并向所属周期发送采集失败事件。"""
    sdk_camera = camera_resources.sdk_camera
    sdk_camera.clock = capture_clock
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


def test_frame_callback_receives_close_tail_frame():
    """关闭信号与有效帧同时返回时，末帧仍交接一次。"""
    sdk_camera = FakeSdkCamera()
    sdk_camera.stop_after_read_count = 1
    received_frames = []

    # 在真实采集线程中记录末帧及本轮序号。
    capture_task = CaptureTask(
        sdk_camera,
        time.monotonic(),
        1,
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
    camera.sdk_camera.stop_after_read_count = 4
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


@pytest.mark.parametrize("close_before_submission", [False, True])
def test_close_completion_hook_runs_after_lock_release_once(camera_resources, close_before_submission):
    """现场 CLOSE 后完成回调观察到锁已释放，重复结束不会再次回调。"""
    camera = camera_resources.camera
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

        # 分别在首次调度前或取得有效帧后关闭采集。
        if not close_before_submission:
            assert await asyncio.to_thread(frame_received.wait, 1)
        await camera.inform_capture_workflow_stop(capture_task)
        await asyncio.wait_for(workflow, 1)
        camera.finish_capture(capture_task)

    asyncio.run(close_capture())
    assert completion_observations == [(False, True)]
    assert camera.sdk_camera.stopped is (not close_before_submission)
    assert camera.current_capture is None
    assert camera_resources.system_failures == []


@pytest.mark.parametrize("failure_timing", ["before_read", "after_read"])
def test_background_processing_stop_preserves_failure_reason(failure_timing):
    """后台初筛发出停止信号时保留图片处理失败原因。"""
    sdk_camera = FakeSdkCamera()
    processing_error = OCRProcessingError("本轮初筛执行失败")
    capture_task = CaptureTask(sdk_camera, time.monotonic(), 1)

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
