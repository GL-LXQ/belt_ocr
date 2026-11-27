"""使用受控时钟验证固定帧率采集和停止条件。"""

import threading
from types import SimpleNamespace

import pytest

from src.camera import camera as camera_module
from src.camera.camera import CaptureTask
from src.exceptions import CameraParameterError, OCRProcessingError


class ControlledCamera:
    """在取帧和帧率设置中推进时钟，记录实际调用顺序。"""

    def __init__(self, clock, read_durations):
        self.clock = clock
        self.read_durations = read_durations
        self.serial = "CAM1"
        self.faulted = False
        self.received_frame_count = 0
        self.abnormal_image_count = 0

        # 模拟设备的坏帧分类和预计帧率。
        self.packet_loss_frame_count = 0
        self.lost_packet_count = 0
        self.invalid_payload_frame_count = 0
        self.resulting_frame_rate = None
        self.grabbing = False
        self.read_index = 0
        self.events = []
        self.prepare_error = None

    def prepare_capture_fps(self, target_fps):
        self.events.append(("prepare", target_fps, threading.get_ident()))
        self.clock.now_ms += 400
        if self.prepare_error is not None:
            raise self.prepare_error
        return target_fps

    def start_grabbing(self):
        self.clock.now_ms += 300
        self.read_index = 0
        self.grabbing = True
        self.events.append(("start", self.clock.now_ms, threading.get_ident()))

    def read_frame(self, stop_requested, timeout_ms):
        self.clock.now_ms += self.read_durations[self.read_index]
        self.read_index += 1
        self.received_frame_count += 1
        self.events.append(("read", self.clock.now_ms, threading.get_ident()))
        return SimpleNamespace(frame_number=self.read_index)

    def stop_grabbing(self):
        if self.grabbing:
            self.events.append(("stop", self.clock.now_ms, threading.get_ident()))
        self.grabbing = False


@pytest.fixture
def capture_clock(monkeypatch):
    """替换采集模块时钟。"""
    clock = SimpleNamespace(now_ms=5000)
    monkeypatch.setattr(camera_module, "time", SimpleNamespace(monotonic=lambda: clock.now_ms / 1000))
    return clock


def create_capture(camera, capture_fps=80.0, *, frame_count=5, timeout_ms=8000):
    """建立任务并在达到合格帧数时发出停拍通知。"""
    task = CaptureTask(
        sdk_camera=camera,
        capture_start_time=0,
        timeout_ms=50,
        capture_timeout_ms=timeout_ms,
        capture_fps=capture_fps,
    )

    def complete_capture(frame, frame_index):
        if frame_index == frame_count:
            task.qualified_frame_limit_reached.set()

    task.on_frame_received = complete_capture
    return task


def test_capture_sets_fixed_fps_once_before_grabbing(capture_clock):
    """每轮只在开始取流前设置一次固定帧率。"""
    camera = ControlledCamera(capture_clock, [1000] * 5)
    result = create_capture(camera, capture_fps=80.5).run_capture()

    # 核对设置帧率、取流和取帧的顺序。
    assert [event[0] for event in camera.events] == ["prepare", "start"] + ["read"] * 5 + ["stop"]
    assert camera.events[0][1] == 80.5
    assert {event[2] for event in camera.events} == {threading.get_ident()}

    # 核对目标、读回值和取流耗时。
    assert result.statistics["target_capture_fps"] == 80.5
    assert result.statistics["accepted_capture_fps"] == 80.5
    assert "capture_settings_updates" not in result.statistics
    assert result.statistics["capture_duration_seconds"] == pytest.approx(5)
    assert result.statistics["sdk_prepare_ms"] == pytest.approx(700)
    assert result.statistics["fps_prepare_ms"] == pytest.approx(400)


@pytest.mark.parametrize(
    "stop_reason",
    ["external_close", "qualified_frame_count", "capture_timeout", "frame_processing_failed"],
)
def test_fixed_fps_capture_preserves_stop_conditions(capture_clock, stop_reason):
    """保留首帧后按触发的停止条件结束采集。"""
    camera = ControlledCamera(capture_clock, [2000])
    task = create_capture(camera, frame_count=1)
    if stop_reason == "capture_timeout":
        task.capture_timeout_ms = 2000
        task.on_frame_received = None
    elif stop_reason in ("external_close", "frame_processing_failed"):
        def close_capture(frame, frame_index):
            if stop_reason == "frame_processing_failed":
                task.frame_processing_error = OCRProcessingError("模拟初筛失败")
            task.stop_requested.set()

        task.on_frame_received = close_capture

    result = task.run_capture()

    # 验证停止原因及保留下来的尾帧。
    assert result.statistics["stop_reason"] == stop_reason
    assert len(result.frames) == 1
    assert [event[0] for event in camera.events] == ["prepare", "start", "read", "stop"]


def test_capture_parameter_failure_stops_before_grabbing(capture_clock):
    """写入固定帧率失败时停止本轮，相机保留可用状态。"""
    camera = ControlledCamera(capture_clock, [1000])
    failure = CameraParameterError("参数不可写", "写入帧率", "AcquisitionFrameRate", 80, 0x80000106)
    camera.prepare_error = failure
    with pytest.raises(CameraParameterError) as raised:
        create_capture(camera).run_capture()

    # 验证参数失败未启动取流。
    assert raised.value is failure
    assert not camera.faulted
    assert not camera.grabbing
    assert [event[0] for event in camera.events] == ["prepare"]


def test_each_capture_sets_its_fixed_fps(capture_clock):
    """每个采集任务按本轮配置设置相机帧率。"""
    camera = ControlledCamera(capture_clock, [1000])
    for capture_fps in (50.0, 80.0):
        create_capture(camera, capture_fps, frame_count=1).run_capture()

    # 核对各轮独立设置的目标。
    assert [event[1] for event in camera.events if event[0] == "prepare"] == [50.0, 80.0]
