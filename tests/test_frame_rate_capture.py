"""使用受控时钟验证分段切档、停止优先级和每轮恢复。"""

import threading
from types import SimpleNamespace

import pytest

from src.camera import camera as camera_module
from src.camera.camera import CaptureTask
from src.exceptions import CameraParameterError, OCRProcessingError
from src.capture_schedule import CaptureScheduleStep


class ControlledCamera:
    """在取帧和参数操作中推进时钟，记录实际调用顺序。"""

    def __init__(self, clock, read_durations):
        self.clock = clock
        self.read_durations = read_durations
        self.serial = "CAM1"
        self.faulted = False
        self.received_frame_count = 0
        self.abnormal_image_count = 0
        self.grabbing = False
        self.read_index = 0
        self.events = []
        self.write_error = None
        self.prepare_error = None

    def prepare_capture_schedule(self, schedule):
        self.events.append(("prepare", schedule[0].fps, threading.get_ident()))
        self.clock.now_ms += 400
        if self.prepare_error is not None:
            raise self.prepare_error
        return {
            "fps": schedule[0].fps,
        }

    def apply_capture_step(self, step, previous_step, *, step_number):
        if step.fps == previous_step.fps:
            return {}
        self.events.append(("set", step.fps, threading.get_ident()))
        if self.write_error is not None:
            raise self.write_error
        return {
            "fps": step.fps,
        }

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
    """只替换采集模块时钟，不修改事件循环和其他测试。"""
    clock = SimpleNamespace(now_ms=5000)
    monkeypatch.setattr(camera_module, "time", SimpleNamespace(monotonic=lambda: clock.now_ms / 1000))
    return clock


def create_capture(camera, schedule, *, frame_count=5, timeout_ms=8000):
    """建立独立采集任务，使用合格帧通知结束受控读取。"""
    task = CaptureTask(
        sdk_camera=camera,
        capture_start_time=0,
        timeout_ms=50,
        capture_timeout_ms=timeout_ms,
        capture_schedule=tuple(schedule),
    )

    def complete_capture(frame, frame_index):
        if frame_index == frame_count:
            task.qualified_frame_limit_reached.set()

    task.on_frame_received = complete_capture
    return task


def test_schedule_clock_starts_after_preparation_and_holds_last_step(capture_clock):
    """排队和启动耗时不消耗档位，边界到达时切换，末档不重复写入。"""
    camera = ControlledCamera(capture_clock, [1000] * 5)
    task = create_capture(
        camera,
        [CaptureScheduleStep(0, 5), CaptureScheduleStep(2000, 10), CaptureScheduleStep(4000, 20)],
    )
    result = task.run_capture()

    # 首档在取流前设置，其余档位在同一线程按实际拍摄时长切换。
    updates = result.statistics["capture_settings_updates"]
    assert [update["target_fps"] for update in updates] == [5, 10, 20]
    assert [round(update["elapsed_ms"]) for update in updates] == [0, 2000, 4000]
    assert [event[0] for event in camera.events[:2]] == ["prepare", "start"]
    assert {event[2] for event in camera.events} == {threading.get_ident()}
    assert result.statistics["stop_reason"] == "qualified_frame_count"
    assert result.statistics["sdk_prepare_ms"] == pytest.approx(700)


def test_slow_read_skips_expired_steps_without_replaying(capture_clock):
    """一次取帧跨过两档时，直接设置当前时间对应值。"""
    camera = ControlledCamera(capture_clock, [2300, 100, 100])
    task = create_capture(
        camera,
        [CaptureScheduleStep(0, 5), CaptureScheduleStep(2000, 10), CaptureScheduleStep(2200, 20)],
        frame_count=3,
    )
    result = task.run_capture()
    assert [update["target_fps"] for update in result.statistics["capture_settings_updates"]] == [5, 20]
    assert [event[1] for event in camera.events if event[0] == "set"] == [20]


@pytest.mark.parametrize("stop_kind", ["close", "qualified", "timeout", "screening_failure"])
def test_stop_conditions_prevent_due_rate_change(capture_clock, stop_kind):
    """停拍条件与切档时间同时到达时，不再执行切档。"""
    camera = ControlledCamera(capture_clock, [2000])
    task = create_capture(camera, [CaptureScheduleStep(0, 5), CaptureScheduleStep(2000, 10)], frame_count=1)
    if stop_kind == "timeout":
        task.capture_timeout_ms = 2000
        task.on_frame_received = None
    elif stop_kind in ("close", "screening_failure"):
        def close_capture(frame, frame_index):
            if stop_kind == "screening_failure":
                task.frame_processing_error = OCRProcessingError("模拟初筛失败")
            task.stop_requested.set()

        task.on_frame_received = close_capture

    result = task.run_capture()
    expected_reasons = {
        "close": "external_close",
        "qualified": "qualified_frame_count",
        "timeout": "capture_timeout",
        "screening_failure": "frame_processing_failed",
    }
    assert result.statistics["stop_reason"] == expected_reasons[stop_kind]
    assert not [event for event in camera.events if event[0] == "set"]


@pytest.mark.parametrize("future_after_ms", [3000, 6000, 10**400])
def test_future_steps_do_not_extend_safety_timeout(capture_clock, future_after_ms):
    """晚于安全时限的档位保留在配置中，但不会延长拍摄或执行。"""
    camera = ControlledCamera(capture_clock, [1000] * 3)
    task = create_capture(
        camera,
        [CaptureScheduleStep(0, 5), CaptureScheduleStep(future_after_ms, 10)],
        timeout_ms=3000,
    )
    result = task.run_capture()
    assert result.statistics["stop_reason"] == "capture_timeout"
    assert [update["target_fps"] for update in result.statistics["capture_settings_updates"]] == [5]
    assert len(result.frames) == 3


@pytest.mark.parametrize("failure_phase", ["prepare", "switch"])
def test_parameter_failure_ends_capture_without_disabling_camera(capture_clock, failure_phase):
    """首档或后续切档失败时结束本轮，不自动重试或退回固定帧率。"""
    camera = ControlledCamera(capture_clock, [2000, 1000])
    failure = CameraParameterError("参数不可写", failure_phase, "AcquisitionFrameRate", 10, 0x80000106)
    if failure_phase == "prepare":
        camera.prepare_error = failure
    else:
        camera.write_error = failure
    task = create_capture(camera, [CaptureScheduleStep(0, 5), CaptureScheduleStep(2000, 10)])
    with pytest.raises(CameraParameterError) as raised:
        task.run_capture()
    assert raised.value is failure
    assert not camera.faulted
    assert not camera.grabbing
    assert camera.read_index == (0 if failure_phase == "prepare" else 1)


def test_each_new_capture_restores_first_step(capture_clock):
    """上一轮到达高帧率后，下一轮重新设置首档并从零计时。"""
    camera = ControlledCamera(capture_clock, [2000, 1000])
    schedule = [CaptureScheduleStep(0, 5), CaptureScheduleStep(2000, 10)]
    for capture_number in range(2):
        task = create_capture(camera, schedule, frame_count=2)
        task.run_capture()
    assert [event[1] for event in camera.events if event[0] in ("prepare", "set")] == [5, 10, 5, 10]


def test_identical_frame_rate_stages_are_skipped(capture_clock):
    """帧率保持不变的档位不重复设置，切档记录只包含帧率。"""
    camera = ControlledCamera(capture_clock, [1000] * 5)
    schedule = [
        CaptureScheduleStep(0, 5),
        CaptureScheduleStep(1000, 5),
        CaptureScheduleStep(2000, 10),
        CaptureScheduleStep(3000, 10),
        CaptureScheduleStep(4000, 20),
    ]
    result = create_capture(camera, schedule).run_capture()
    updates = result.statistics["capture_settings_updates"]
    assert [round(update["elapsed_ms"]) for update in updates] == [0, 2000, 4000]
    assert [update["accepted_fps"] for update in updates] == [5, 10, 20]
    assert [update["step_number"] for update in updates] == [1, 3, 5]
    assert all(set(update) == {"elapsed_ms", "step_number", "target_fps", "accepted_fps"} for update in updates)
