"""验证摄像头生命周期和频率测量状态。"""

import asyncio
import time
from dataclasses import replace
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from src.config_util import AppConfig, MachineConfig
from src.enums import EventType
from src.frequency_adapter import FrequencyAdapter, FrequencyCameraError, open_uvc_camera


class FrameVision:
    """以像素标记区分测试画面，保留裁剪、状态和截图流程。"""

    def inspect(self, image):
        marker = image[0, 0, 0]
        return SimpleNamespace(
            has_yellow=marker != 0,
            is_wave=marker == 255,
            value=marker / 10 if 0 < marker < 254 else None,
        )

    def recognize(self, analysis):
        return analysis.value if not analysis.is_wave else None


def make_image(marker):
    """生成带标记的 BGR 测试图。"""
    return np.full((8, 10, 3), marker, np.uint8)


def make_configuration(tmp_path, **overrides):
    """生成小图像的独立测试配置。"""
    configuration = AppConfig(
        database_path=tmp_path / "runtime.db",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        camera_width=10,
        camera_height=8,
        default_roi=(0, 0, 10, 8),
    )
    return replace(configuration, **overrides)


@pytest.fixture
def adapter(tmp_path):
    """创建已注入测试视觉的频率适配器。"""
    machine = MachineConfig("machine-1", "测试机台", "hik-1", "usb-1", frequency_region=(2, 1, 6, 5))
    adapter = FrequencyAdapter(machine, make_configuration(tmp_path), AsyncMock())
    adapter.vision = FrameVision()
    adapter.online = True
    return adapter


def test_recognizes_only_after_consecutive_wave_and_stable_frames(adapter):
    """波浪、无效帧或不同数字都会重置稳数计数。"""
    def feed(marker):
        return adapter.process_frame(make_image(marker), time.monotonic())

    # 单帧波浪和无波浪数字均不会触发读数。
    feed(120)
    adapter.start_cycle("cycle-1", False)
    for marker in (255, 120, 120, 255, 255, 120, 254, 121, 120):
        assert feed(marker) is None

    # 稳态确认使用第二帧截图，频率可以与期初相同。
    confirmed_image = make_image(120)
    event = adapter.process_frame(confirmed_image, time.monotonic())
    assert event.event_type == EventType.FREQUENCY_MEASURED
    assert event.cycle_id == "cycle-1"
    assert event.payload.measurement.value_hz == 12
    assert event.payload.image is confirmed_image
    assert not adapter.measurement_pending
    assert feed(120) is None


def test_ignore_window_captures_the_scheduled_baseline(adapter):
    """忽略窗内的读数不参与测量，基准取自到期画面。"""
    # 忽略启动时的旧读数和随后出现的噪音。
    adapter.process_frame(make_image(100), time.monotonic())
    adapter.start_cycle("cycle-1", True)
    for marker in (255, 255, 110, 120):
        assert adapter.process_frame(make_image(marker), time.monotonic()) is None

    # 排队期间画面变化也保留原本的基准。
    baseline = adapter.snapshot()
    adapter.process_frame(make_image(130), time.monotonic())
    adapter.capture_baseline("cycle-1", baseline)
    assert adapter.baseline_value == 12
    assert adapter.detect_close_value("cycle-1", adapter.snapshot()) == 13
    assert adapter.detect_close_value("cycle-1", baseline) is None


@pytest.mark.parametrize("wave_frames", [0, 1, 2])
def test_ignore_window_can_end_during_wave(adapter, wave_frames):
    """期初画面正在闪波浪时立即跟踪随后出现的稳数。"""
    adapter.start_cycle("cycle-1", True)
    adapter.process_frame(make_image(255), time.monotonic())
    snapshot = adapter.snapshot()
    assert snapshot.baseline_pending
    assert not snapshot.measurement_pending

    adapter.capture_baseline("cycle-1")
    assert adapter.measurement_pending
    for _ in range(wave_frames):
        assert adapter.process_frame(make_image(255), time.monotonic()) is None

    assert adapter.process_frame(make_image(125), time.monotonic()) is None
    event = adapter.process_frame(make_image(125), time.monotonic())
    assert event.event_type == EventType.FREQUENCY_MEASURED
    assert event.payload.measurement.value_hz == 12.5


@pytest.mark.parametrize("ignore_start", [False, True])
def test_finish_cycle_clears_baseline_state_from_idle_snapshot(adapter, ignore_start):
    """周期结束后继续保留表屏画面，移除该周期的基准状态。"""
    image = make_image(255 if ignore_start else 120)
    adapter.process_frame(image, time.monotonic())
    adapter.start_cycle("cycle-1", ignore_start, discard_previous=ignore_start)
    active_snapshot = adapter.snapshot()
    assert active_snapshot.baseline_pending is ignore_start
    assert bool(active_snapshot.waiting_for_old_wave) is ignore_start
    assert active_snapshot.baseline_value == (None if ignore_start else 12)

    adapter.finish_cycle("cycle-1")

    idle_snapshot = adapter.snapshot()
    assert idle_snapshot.cycle_id is None
    assert not idle_snapshot.baseline_pending
    assert not idle_snapshot.waiting_for_old_wave
    assert idle_snapshot.baseline_value is None
    assert idle_snapshot.image is image


@pytest.mark.parametrize("capture_only", [False, True])
def test_snapshot_preserves_capture_time_and_hides_offline_frame(adapter, capture_only):
    """快照保留取帧时间，START 同刻的画面有效，离线后缓存不再可见。"""
    if capture_only:
        adapter.vision = None
    image = make_image(120)
    adapter.process_frame(image, 10.0)
    snapshot = adapter.snapshot()
    adapter.process_frame(make_image(130), 11.0)
    assert snapshot.captured_at == 10.0
    assert snapshot.get_image_since(10.0) is image
    assert snapshot.get_image_since(10.001) is None

    adapter.online = False
    offline = adapter.snapshot()
    assert offline.image is None and offline.captured_at is None


def test_close_before_baseline_never_uses_a_later_value(adapter):
    """CLOSE 排队期间获得的基准不能用于之前的画面。"""
    adapter.start_cycle("cycle-1", True)
    adapter.process_frame(make_image(110), time.monotonic())
    close_snapshot = adapter.snapshot()
    assert close_snapshot.baseline_pending
    assert close_snapshot.baseline_value is None

    adapter.process_frame(make_image(120), time.monotonic())
    adapter.capture_baseline("cycle-1")

    assert adapter.baseline_value == 12
    assert adapter.detect_close_value("cycle-1", close_snapshot) is None


def test_close_fallback_never_sends_wave_to_recognition(adapter):
    """波浪可触发短尾窗，不能交给单帧补读。"""
    adapter.process_frame(make_image(100), time.monotonic())
    adapter.start_cycle("cycle-1", False)
    adapter.process_frame(make_image(255), time.monotonic())
    close_snapshot = adapter.snapshot()
    adapter.vision.recognize = Mock(return_value=12)

    assert close_snapshot.measurement_pending
    assert adapter.detect_close_value("cycle-1", close_snapshot) is None
    adapter.vision.recognize.assert_not_called()


def test_waits_for_old_wave_baseline_after_ignore_window(adapter):
    """旧波浪基准也要等忽略窗结束，稳定后才能监听新波浪。"""
    # 新周期在一段旧波浪中开始，忽略窗内不采纳数字。
    adapter.process_frame(make_image(255), time.monotonic())
    adapter.start_cycle("cycle-2", True, discard_previous=True)
    for marker in (110, 110):
        assert adapter.process_frame(make_image(marker), time.monotonic()) is None
    assert adapter.baseline_value is None

    # 忽略窗结束后用连续稳数建立基准。
    adapter.capture_baseline("cycle-2")
    adapter.process_frame(make_image(110), time.monotonic())
    close_snapshot = adapter.snapshot()
    assert close_snapshot.waiting_for_old_wave
    assert not close_snapshot.measurement_pending
    for marker in (120, 120):
        assert adapter.process_frame(make_image(marker), time.monotonic()) is None
    assert adapter.baseline_value == 12
    assert adapter.detect_close_value("cycle-2", close_snapshot) is None

    # 下一段波浪正常产生本轮读数。
    for marker in (255, 255, 130):
        assert adapter.process_frame(make_image(marker), time.monotonic()) is None
    reading = adapter.process_frame(make_image(130), time.monotonic())
    assert reading.payload.measurement.value_hz == 13


def test_black_screen_requires_continuous_darkness_and_clears_immediately(adapter):
    """短时间无黄色不判黑屏，恢复黄色时立即清除黑屏状态。"""
    dark = make_image(0)
    adapter.process_frame(dark, time.monotonic())
    assert not adapter.is_black

    # 连续黑屏达到阈值后阻断新周期条件。
    adapter.process_frame(make_image(120), time.monotonic())
    adapter.process_frame(dark, time.monotonic() - adapter.black_screen_seconds)
    assert adapter.is_black
    adapter.process_frame(make_image(120), time.monotonic())
    assert not adapter.is_black


@pytest.mark.asyncio
async def test_camera_keeps_reading_while_idle_and_releases_on_disconnect(adapter):
    """监测启动就取帧，偶发读帧失败恢复，连续失败只发一次机台故障。"""
    # 返回首帧、偶发空帧和后续帧，再模拟摄像头断开。
    calls = []
    source_frame = make_image(17)
    results = iter((source_frame, None, make_image(18), None, None, None))
    adapter.config = replace(adapter.config, camera_fps=1000)

    def open_camera(machine, config):
        calls.append(("open", get_ident()))
        return camera

    def read_frame():
        calls.append(("read", get_ident()))
        image = next(results)
        return image is not None, image

    def release_camera():
        calls.append(("release", get_ident()))

    camera = SimpleNamespace(read=read_frame, release=release_camera)
    adapter.capture_factory = open_camera

    # 相机保持同一线程，初始截图裁出机台 ROI。
    await adapter.open(adapter.vision)
    assert adapter.online
    assert adapter.latest_image.shape == (5, 6, 3)
    assert not np.shares_memory(adapter.latest_image, source_frame)
    assert adapter.snapshot().captured_at is not None

    # 空闲也持续排空，失败后通知机台并释放设备。
    await asyncio.wait_for(adapter.listen_measurements(), timeout=1)
    assert [operation for operation, _ in calls] == ["open", *(["read"] * 6), "release"]
    assert len({thread_id for _, thread_id in calls}) == 1
    assert calls[0][1] != get_ident()
    assert not adapter.online and adapter.capture_executor is None
    assert adapter.latest_image is None and adapter.latest_captured_at is None
    adapter.publish_event.assert_awaited_once()
    event = adapter.publish_event.await_args.args[0]
    assert event.event_type == EventType.FREQUENCY_CAMERA_FAILED
    assert event.machine_id == adapter.machine.machine_id


@pytest.mark.asyncio
async def test_listener_release_failure_is_reported_again_on_shutdown(adapter):
    """监听退出已回收线程时，正式停机仍取得摄像头释放错误。"""
    release_error = OSError("释放频率相机失败")
    capture = SimpleNamespace(
        read=Mock(side_effect=[(True, make_image(17)), (False, None)]),
        release=Mock(side_effect=release_error),
    )
    adapter.capture_factory = lambda machine, config: capture
    adapter.read_failure_count = 1
    await adapter.open(adapter.vision)

    # 模拟断流关闭失败，然后由停机流程再次检查资源回收结果。
    with pytest.raises(OSError) as listener_error:
        await asyncio.wait_for(adapter.listen_measurements(), timeout=1)
    assert adapter.capture_executor is None
    with pytest.raises(OSError) as shutdown_error:
        await adapter.close()

    assert listener_error.value is shutdown_error.value is release_error
    capture.release.assert_called_once()


@pytest.mark.asyncio
async def test_missing_first_frame_releases_camera_and_reports_machine(adapter):
    """首帧失败会释放设备并在异常中注明机台和 USB 摄像头。"""
    release_calls = []
    adapter.capture_factory = lambda machine, config: SimpleNamespace(
        read=lambda: (False, None), release=lambda: release_calls.append("released")
    )

    with pytest.raises(FrequencyCameraError, match="测试机台.*检查该机台 USB 摄像头.*无法取得首帧"):
        await adapter.open(adapter.vision)
    assert release_calls == ["released"]
    assert adapter.capture_executor is None


def test_open_uvc_camera_reports_missing_binding(adapter, monkeypatch):
    """拔掉已绑定的相机后，启动错误中应能看到机台名和相机标识。"""
    monkeypatch.setattr("src.camera.uvc.discover_uvc_devices", lambda: [])
    with pytest.raises(FrequencyCameraError, match="测试机台.*usb-1.*设备未连接"):
        open_uvc_camera(adapter.machine, adapter.config)
