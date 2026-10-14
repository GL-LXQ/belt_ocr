"""验证相机采集的三种停止条件。"""

import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from src.camera.camera import CaptureTask
from src.config_util import load_config


class FakeCamera:
    """提供采集任务需要的最小相机接口。"""

    def __init__(self, stop_after_first_frame: threading.Event | None = None):
        self.serial = "CAMERA"
        self.received_frame_count = 0
        self.started = False
        self.stopped = False
        self.stop_after_first_frame = stop_after_first_frame

    def start_grabbing(self) -> None:
        self.started = True

    def read_frame(self, stop_requested, timeout_ms):
        self.received_frame_count += 1
        frame = SimpleNamespace(frame_number=self.received_frame_count)
        if self.stop_after_first_frame is not None and self.received_frame_count == 1:
            self.stop_after_first_frame.set()
        return frame

    def stop_grabbing(self) -> None:
        self.stopped = True


def run_capture(camera, *, duration_seconds=10.0, target_frame_count=120, stop_requested=None):
    """运行一次采集任务并返回结果。"""
    task = CaptureTask(
        sdk_camera=camera,
        capture_start_time=time.monotonic(),
        duration_seconds=duration_seconds,
        timeout_ms=1,
        target_frame_count=target_frame_count,
    )
    if stop_requested is not None:
        task.stop_requested = stop_requested
    return task.run_capture()


def test_capture_stops_when_target_frame_count_is_reached():
    """达到目标有效帧数后立即停止，且不多保存一帧。"""
    result = run_capture(FakeCamera(), target_frame_count=3)

    assert len(result.frames) == 3
    assert result.statistics["retained_frame_count"] == 3
    assert result.statistics["target_frame_count"] == 3
    assert result.statistics["stop_reason"] == "frame_count"


def test_capture_stops_when_duration_is_reached_before_target():
    """采集窗口先到时停止，不为了凑够目标帧数继续等待。"""
    camera = FakeCamera()
    original_read_frame = camera.read_frame

    def slow_read_frame(stop_requested, timeout_ms):
        time.sleep(0.005)
        return original_read_frame(stop_requested, timeout_ms)

    camera.read_frame = slow_read_frame
    result = run_capture(camera, duration_seconds=0.001, target_frame_count=120)

    assert 0 < len(result.frames) < 120
    assert result.statistics["stop_reason"] == "duration"


def test_capture_stops_when_external_close_is_requested():
    """现场关闭先到时立即停止，并保留已经收到的帧。"""
    stop_requested = threading.Event()
    result = run_capture(
        FakeCamera(stop_after_first_frame=stop_requested),
        target_frame_count=120,
        stop_requested=stop_requested,
    )

    assert len(result.frames) == 1
    assert result.statistics["stop_reason"] == "external_close"


def test_capture_target_frame_count_is_loaded_and_validated():
    """默认配置包含目标帧数，并拒绝非正目标帧数。"""
    config = load_config(Path("config"))

    assert config.capture_target_frame_count == 120

    config = replace(config, capture_target_frame_count=0)
    try:
        config.validate()
    except ValueError as error:
        assert "capture_target_frame_count" in str(error)
    else:
        raise AssertionError("非法目标帧数没有触发配置校验")
