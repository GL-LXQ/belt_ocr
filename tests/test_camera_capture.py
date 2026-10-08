"""验证单帧无数据和相机采集异常的交付边界。"""

import asyncio
import logging
import threading
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from src.camera.camera import Camera, CaptureTask
from src.camera.hikrobot_sdk import (
    PIXEL_TYPE_MONO8,
    CameraFrame,
    MvsError,
    convert_mono8_frame_to_array,
)
from src.enums import EventType


def test_mono8_frame_conversion_checks_pixels_and_size() -> None:
    """确认 Mono8 帧转成灰度图并拒绝错误格式或字节数。

    Args:
        无外部参数。

    Returns:
        返回示例：
            None  # 像素内容、尺寸和异常边界已核对
    """
    # 建立包含两行像素的 Mono8 原始帧。
    frame = CameraFrame(
        camera_serial="camera-1",
        frame_number=1,
        device_timestamp=1,
        host_timestamp=1,
        received_monotonic=1.0,
        width=3,
        height=2,
        pixel_type=PIXEL_TYPE_MONO8,
        lost_packet_count=0,
        image_bytes=bytes([1, 2, 3, 4, 5, 6]),
    )

    # 核对数组的像素类型、尺寸和顺序。
    image_numpy = convert_mono8_frame_to_array(frame)
    assert image_numpy.dtype == np.uint8
    assert image_numpy.shape == (2, 3)
    np.testing.assert_array_equal(image_numpy, [[1, 2, 3], [4, 5, 6]])

    # 拒绝非 Mono8 像素格式。
    with pytest.raises(ValueError, match="仅支持 Mono8"):
        convert_mono8_frame_to_array(replace(frame, pixel_type=0))

    # 拒绝短于或长于图像尺寸的字节数据。
    for invalid_image_bytes in (frame.image_bytes[:-1], frame.image_bytes + b"\x07"):
        with pytest.raises(ValueError, match="字节数与尺寸不符"):
            convert_mono8_frame_to_array(
                replace(frame, image_bytes=invalid_image_bytes)
            )


def test_single_empty_frame_does_not_end_capture() -> None:
    """确认单次无帧后继续读取并保留随后得到的帧。

    Args:
        无外部参数。

    Returns:
        返回示例：
            None  # 无帧后成功读取下一帧
    """
    camera_frame = object()
    read_results = iter((None, camera_frame))
    sdk_camera = SimpleNamespace(
        received_frame_count=0,
        start_grabbing=Mock(),
        stop_grabbing=Mock(),
    )

    def read_frame(stop_requested: threading.Event, timeout_ms: int) -> object | None:
        """依次返回无帧和有效帧，并在有效帧后停止采集。

        Args:
            stop_requested: 本轮采集的停止通知。
            timeout_ms: 单次读取的期限。

        Returns:
            返回示例：
                None  # 第一次读取没有帧
                object()  # 第二次读取的有效帧
        """
        frame = next(read_results)
        if frame is not None:
            sdk_camera.received_frame_count += 1
            stop_requested.set()
        return frame

    # 执行整轮采集并核对有效帧与读取次数。
    sdk_camera.read_frame = Mock(side_effect=read_frame)
    capture_task = CaptureTask(sdk_camera, time.monotonic(), 1.0, 50)
    result = capture_task.run_capture()
    assert result.frames == (camera_frame,)
    assert result.statistics["received_frame_count"] == 1
    assert sdk_camera.read_frame.call_count == 2
    assert result.statistics["read_call_count"] == 2
    assert result.statistics["empty_read_count"] == 1
    assert result.statistics["first_frame_number"] is None
    assert result.statistics["last_frame_number"] is None
    assert result.statistics["frame_number_gap_count"] == 0
    assert result.statistics["possible_missing_frame_count"] == 0
    assert result.statistics["max_frame_interval_ms"] is None
    sdk_camera.stop_grabbing.assert_called_once()


@pytest.mark.parametrize(
    ("retained_frame_count", "capture_duration_seconds", "expected_frame_rate_fps"),
    [(60, 1.0, 60.0), (60, 2.0, 30.0), (0, 0.0, 0.0)],
)
def test_capture_statistics_use_retained_frames_and_actual_duration(
    monkeypatch: pytest.MonkeyPatch,
    retained_frame_count: int,
    capture_duration_seconds: float,
    expected_frame_rate_fps: float,
) -> None:
    """确认实际 FPS 使用保留帧数和实际耗时，零耗时不执行除法。

    Args:
        monkeypatch: pytest 提供的替换工具。
        retained_frame_count: 本轮模拟保留的帧数。
        capture_duration_seconds: 本轮模拟的实际耗时秒数。
        expected_frame_rate_fps: 预期的实际平均 FPS。

    Returns:
        返回示例：
            None  # 帧数、实际耗时和平均 FPS 已核对
    """
    # 准备与保留帧数不同的 SDK 接收计数。
    sdk_camera = SimpleNamespace(
        received_frame_count=100,
        start_grabbing=Mock(),
        stop_grabbing=Mock(),
    )
    frames = [object() for frame_number in range(retained_frame_count)]
    remaining_frames = iter(frames)

    def read_frame(stop_requested: threading.Event, timeout_ms: int) -> object:
        """返回一帧并在最后一帧发出停止通知。

        Args:
            stop_requested: 本轮采集停止通知。
            timeout_ms: 单次读取期限。

        Returns:
            返回示例：
                object()  # 本次保留的原始帧
        """
        # 累加模拟接收计数，并在最后一帧停止采集。
        sdk_camera.received_frame_count += 2
        if sdk_camera.received_frame_count == 100 + retained_frame_count * 2:
            stop_requested.set()
        return next(remaining_frames)

    # 固定采集窗口内的时间，并单独提供停流后的实际耗时。
    sdk_camera.read_frame = Mock(side_effect=read_frame)
    capture_task = CaptureTask(sdk_camera, 10.0, 1.0, 50)
    clock = Mock(return_value=10.0)
    if retained_frame_count == 0:
        capture_task.stop_requested.set()
    sdk_camera.stop_grabbing.side_effect = lambda: setattr(clock, "return_value", 10.0 + capture_duration_seconds)
    monkeypatch.setattr(
        "src.camera.camera.time",
        SimpleNamespace(monotonic=clock),
    )

    # 核对实际耗时与两种帧数统计，平均 FPS 只使用保留帧数。
    result = capture_task.run_capture()
    assert result.frames == tuple(frames)
    assert result.statistics["received_frame_count"] == retained_frame_count * 2
    assert result.statistics["retained_frame_count"] == retained_frame_count
    assert result.statistics["capture_duration_seconds"] == capture_duration_seconds
    assert result.statistics["actual_frame_rate_fps"] == pytest.approx(
        expected_frame_rate_fps
    )
    sdk_camera.stop_grabbing.assert_called_once_with()


@pytest.mark.asyncio
async def test_mvs_capture_error_publishes_machine_failure(capture_executor) -> None:
    """确认 SDK 设备故障在采集资源释放后交付本机。

    Args:
        capture_executor: 测试共用的采集专用线程池。

    Returns:
        返回示例：
            None  # CAPTURE_FAILED 已交付且相机不可用
    """
    capture_lock = threading.Lock()
    capture_lock.acquire()
    sdk_camera = SimpleNamespace(
        serial="camera-1",
        closed=False,
        faulted=False,
        received_frame_count=0,
        capture_lock=capture_lock,
        start_grabbing=Mock(),
        read_frame=Mock(side_effect=MvsError("GetImageBuffer 失败")),
        stop_grabbing=Mock(),
    )
    publish_event = AsyncMock()
    on_system_failure = Mock()
    camera = Camera(
        "1",
        "1号皮带机",
        1000,
        50,
        publish_event,
        on_system_failure,
        capture_executor=capture_executor,
    )
    camera.sdk_camera = sdk_camera
    capture_task = CaptureTask(sdk_camera, time.monotonic(), 1.0, 50)
    camera.current_capture = capture_task

    # 执行采集交付并核对事件、资源和相机状态。
    await camera.capture_and_deliver_result("session-1", capture_task)
    event = publish_event.await_args.args[0]
    assert event.event_type == EventType.CAPTURE_FAILED
    assert event.cycle_id == "session-1"
    assert event.payload == "GetImageBuffer 失败"
    assert "Traceback (most recent call last):" in event.traceback_text
    assert "run_capture" in event.traceback_text
    assert "MvsError: GetImageBuffer 失败" in event.traceback_text
    assert capture_task.capture_finished.is_set()
    assert camera.current_capture is None
    assert not capture_lock.locked()
    assert not camera.available
    on_system_failure.assert_not_called()


@pytest.mark.asyncio
async def test_unknown_capture_error_uses_system_failure_callback(
    capture_executor,
) -> None:
    """确认未知采集异常继续进入原有全局故障回调。

    Args:
        capture_executor: 测试共用的采集专用线程池。

    Returns:
        返回示例：
            None  # 未交付 CAPTURE_FAILED，原始异常已交给系统故障入口
    """
    sdk_camera = SimpleNamespace(
        serial="camera-1",
        closed=False,
        faulted=False,
        received_frame_count=0,
        capture_lock=threading.Lock(),
        start_grabbing=Mock(),
        read_frame=Mock(side_effect=RuntimeError("程序处理错误")),
        stop_grabbing=Mock(),
    )
    publish_event = AsyncMock()
    on_system_failure = Mock()
    camera = Camera(
        "1",
        "1号皮带机",
        1000,
        50,
        publish_event,
        on_system_failure,
        capture_executor=capture_executor,
    )
    camera.sdk_camera = sdk_camera

    # 启动采集并等待任务完成回调处理原始异常。
    camera.start_capture("session-1", time.monotonic())
    delivery_task = camera.delivery_task
    await asyncio.gather(delivery_task, return_exceptions=True)
    await asyncio.sleep(0)
    publish_event.assert_not_awaited()
    assert isinstance(on_system_failure.call_args.args[0], RuntimeError)


@pytest.mark.asyncio
@pytest.mark.parametrize("capture_error_type", [MvsError, ValueError, None])
@pytest.mark.parametrize("cleanup_error_type", [MvsError, ValueError])
async def test_capture_cleanup_keeps_error_classification(
    capture_error_type,
    cleanup_error_type,
    caplog,
    capture_executor,
):
    """采集和停流同时失败时保留首因，并保持未知异常的系统故障分类。

    Args:
        capture_executor: 测试共用的采集专用线程池。
        capture_error_type: 取帧异常类型，None 表示取帧正常结束。
        cleanup_error_type: 后续停流异常类型。
        caplog: pytest 日志捕获对象。

    Returns:
        None  # 已分类停流错误不覆盖采集首因，未知错误仍进入系统故障回调
    """
    # 为采集和停流准备独立的异常对象。
    capture_error = capture_error_type("取帧首因") if capture_error_type is not None else None
    cleanup_error = cleanup_error_type("停流错误")
    publish_event = AsyncMock()
    on_system_failure = Mock()
    camera = Camera(
        "1",
        "1号皮带机",
        1000,
        50,
        publish_event,
        on_system_failure,
        capture_executor=capture_executor,
    )

    def read_frame(stop_requested, timeout_ms):
        """产生采集错误，或在没有错误时结束本轮读取。

        Args:
            stop_requested: 采集线程的停止标志。
            timeout_ms: 当前取帧超时设置。

        Returns:
            None  # 本轮没有图像
        """
        if capture_error is not None:
            raise capture_error
        stop_requested.set()
        return None

    # 保留真实采集线程与锁，只替代 SDK 设备操作。
    camera.sdk_camera = SimpleNamespace(
        serial="camera-1",
        closed=False,
        faulted=False,
        received_frame_count=0,
        capture_lock=threading.Lock(),
        start_grabbing=Mock(),
        read_frame=read_frame,
        stop_grabbing=Mock(side_effect=cleanup_error),
    )
    capture_task, delivery_task = camera.start_capture("cycle-1", time.monotonic())
    await asyncio.gather(delivery_task, return_exceptions=True)
    await asyncio.sleep(0)

    # 已分类停流错误保留取帧首因，未知停流错误仍作为系统故障交付。
    expected_error = capture_error if capture_error is not None and cleanup_error_type is MvsError else cleanup_error
    if isinstance(expected_error, MvsError):
        on_system_failure.assert_not_called()
        publish_event.assert_awaited_once()
        event = publish_event.await_args.args[0]
        assert event.event_type == EventType.CAPTURE_FAILED
        assert event.payload == str(expected_error)
        assert f"MvsError: {expected_error}" in event.traceback_text
    else:
        publish_event.assert_not_awaited()
        on_system_failure.assert_called_once_with(expected_error)
        if expected_error is cleanup_error and capture_error is not None:
            assert cleanup_error.__context__ is capture_error

    # 两次故障均有诊断记录，采集锁已经释放且设备保持不可用。
    assert "相机停止取流失败" in caplog.text
    if capture_error is not None:
        assert "相机取流失败" in caplog.text
    camera.sdk_camera.stop_grabbing.assert_called_once_with()
    assert capture_task.capture_finished.is_set()
    assert capture_task.lock_released
    assert not camera.is_capturing
    assert not camera.available


@pytest.mark.parametrize("last_returned_at, stopped_at", [(11.0, 11.016), (11.022, 14.062)])
@pytest.mark.parametrize(
    "frame_numbers, gap_count, missing_count, nonincreasing_count",
    [((1001, 1002), 0, 0, 0), ((1001, 1005), 1, 3, 0), ((1001, 1), 0, 0, 1), ((1001, 1001), 0, 0, 1)],
)
def test_capture_startup_timings_preserve_original_deadline(
    monkeypatch,
    last_returned_at,
    stopped_at,
    frame_numbers,
    gap_count,
    missing_count,
    nonincreasing_count,
):
    """用固定阶段时间验证启动统计、原截止时间和帧顺序。

    Args:
        monkeypatch: 替换采集模块时钟的工具。
        last_returned_at: 最后一次取帧返回时间。
        stopped_at: 停止取流完成时间。
        frame_numbers: 本轮 SDK 帧编号。
        gap_count: 预期疑似跳号次数。
        missing_count: 预期疑似缺口数量。
        nonincreasing_count: 预期编号不递增次数。

    Returns:
        None  # 五项启动统计、原始帧顺序和 FPS 均符合预期
    """
    clock = Mock(return_value=10.02)
    monkeypatch.setattr("src.camera.camera.time", SimpleNamespace(monotonic=clock))
    frames = tuple(SimpleNamespace(frame_number=number) for number in frame_numbers)
    readings = iter(((10.15, None), (10.35, frames[0]), (last_returned_at, frames[1])))
    sdk_camera = SimpleNamespace(
        received_frame_count=0,
        start_grabbing=Mock(side_effect=lambda: setattr(clock, "return_value", 10.05)),
        stop_grabbing=Mock(side_effect=lambda: setattr(clock, "return_value", stopped_at)),
    )

    def read_frame(stop_requested, timeout_ms):
        """按预设时间返回无帧或原始帧。

        Args:
            stop_requested: 本轮停止标志。
            timeout_ms: 原有单次取帧超时。

        Returns:
            None  # 尚未收到有效帧
            SimpleNamespace(
                frame_number=1001,  # 本次收到的 SDK 帧编号
            )
        """
        assert not stop_requested.is_set()
        assert timeout_ms == 50
        returned_at, frame = next(readings)
        clock.return_value = returned_at
        if frame is not None:
            sdk_camera.received_frame_count += 1
        return frame

    # 原截止时间到达后不再读帧，停流时间仍计入原总耗时。
    sdk_camera.read_frame = Mock(side_effect=read_frame)
    task = CaptureTask(sdk_camera, 10.0, 1.0, 50)
    result = task.run_capture()
    assert result.frames == frames
    assert sdk_camera.read_frame.call_count == 3
    sdk_camera.start_grabbing.assert_called_once_with()
    sdk_camera.stop_grabbing.assert_called_once_with()

    # 首帧计时包含第一次无帧等待，不会被第二张图片覆盖。
    assert result.statistics == pytest.approx({
        "capture_duration_seconds": stopped_at - 10.0,
        "received_frame_count": 2,
        "retained_frame_count": 2,
        "actual_frame_rate_fps": 2 / (stopped_at - 10.0),
        "capture_thread_wait_ms": 20.0,
        "sdk_prepare_ms": 30.0,
        "first_frame_wait_ms": 300.0,
        "start_to_first_frame_ms": 350.0,
        "remaining_capture_window_ms": 950.0,
        "read_loop_finished_ms": (last_returned_at - 10.0) * 1000,
        "read_loop_overrun_ms": (last_returned_at - 11.0) * 1000,
        "stop_grabbing_ms": (stopped_at - last_returned_at) * 1000,
        "read_call_count": 3,
        "empty_read_count": 1,
        "max_read_frame_ms": (last_returned_at - 10.35) * 1000,
        "max_frame_interval_ms": (last_returned_at - 10.35) * 1000,
        "last_frame_returned_ms": (last_returned_at - 10.0) * 1000,
        "first_frame_number": frame_numbers[0],
        "last_frame_number": frame_numbers[1],
        "frame_number_gap_count": gap_count,
        "possible_missing_frame_count": missing_count,
        "nonincreasing_frame_number_count": nonincreasing_count,
    })


@pytest.mark.parametrize("stage", ["empty", "expired", "stopped", "preparation_overrun"])
@pytest.mark.asyncio
async def test_unreached_capture_stages_remain_none(monkeypatch, caplog, capture_executor, stage):
    """验证无帧及未启动采集的阶段统计保持 None，结果仍正常交付。

    Args:
        monkeypatch: 替换采集模块时钟的工具。
        caplog: 采集完成日志。
        capture_executor: 采集专用线程池。
        stage: 无帧、窗口到期、提前停止或准备超出窗口。

    Returns:
        None  # 未发生阶段没有虚假耗时，原截止时间和结果交付保持不变
    """
    clock = Mock(return_value=11.1 if stage == "expired" else 10.02)
    monkeypatch.setattr("src.camera.camera.time", SimpleNamespace(monotonic=clock))
    camera = create_test_delivery_camera(AsyncMock(), capture_executor)
    ready_at = 11.2 if stage == "preparation_overrun" else 10.05
    camera.sdk_camera.start_grabbing.side_effect = lambda: setattr(clock, "return_value", ready_at)

    def return_empty_frame(stop_requested, timeout_ms):
        """在原窗口到期时返回无帧。

        Args:
            stop_requested: 本轮停止标志。
            timeout_ms: 单次取帧超时。

        Returns:
            None  # 本轮没有有效帧
        """
        clock.return_value = 11.0
        return None

    # 通过真实异步交付入口验证空结果、完成日志和采集锁释放。
    camera.sdk_camera.read_frame.side_effect = return_empty_frame
    with caplog.at_level(logging.INFO, logger="src.camera.camera"):
        task, delivery = camera.start_capture("empty-cycle", 10.0)
        if stage == "stopped":
            task.stop_requested.set()
        await delivery
    result = camera.publish_event.await_args.args[0].payload
    assert result.frames == ()
    assert result.statistics["first_frame_wait_ms"] is None
    assert result.statistics["start_to_first_frame_ms"] is None
    assert result.statistics["actual_frame_rate_fps"] == 0
    assert result.statistics["read_call_count"] == (1 if stage == "empty" else 0)
    assert result.statistics["empty_read_count"] == (1 if stage == "empty" else 0)
    assert result.statistics["max_frame_interval_ms"] is None
    assert result.statistics["last_frame_returned_ms"] is None
    assert result.statistics["first_frame_number"] is None
    assert result.statistics["last_frame_number"] is None
    assert result.statistics["stop_grabbing_ms"] == 0
    if stage != "empty":
        assert result.statistics["max_read_frame_ms"] is None
    assert "首帧等待 None" in caplog.text
    assert "START到首帧 None" in caplog.text

    # 已过窗口或提前停止时不启动取流；准备超时保留负的剩余窗口。
    if stage in {"expired", "stopped"}:
        camera.sdk_camera.start_grabbing.assert_not_called()
        assert result.statistics["sdk_prepare_ms"] is None
        assert result.statistics["remaining_capture_window_ms"] is None
    else:
        camera.sdk_camera.start_grabbing.assert_called_once_with()
        assert result.statistics["sdk_prepare_ms"] == pytest.approx((ready_at - 10.02) * 1000)
        assert result.statistics["remaining_capture_window_ms"] == pytest.approx((11.0 - ready_at) * 1000)
    if stage != "empty":
        camera.sdk_camera.read_frame.assert_not_called()
    camera.sdk_camera.stop_grabbing.assert_called_once_with()
    camera.on_system_failure.assert_not_called()
    assert task.capture_finished.is_set()
    assert not camera.is_capturing


def create_test_delivery_camera(publish_event, capture_executor) -> Camera:
    """建立保留真实采集锁和任务回调的测试相机。

    Args:
        capture_executor: 测试共用的采集专用线程池。
        publish_event: 控制交付顺序的异步事件入口。

    Returns:
        返回示例：
            Camera(...)  # 带模拟 SDK 的测试相机
    """
    # 准备单帧读取和真实采集锁。
    sdk_camera = SimpleNamespace(
        serial="camera-1", closed=False, faulted=False,
        received_frame_count=0, capture_lock=threading.Lock(),
        start_grabbing=Mock(), stop_grabbing=Mock(),
    )

    def read_frame(stop_requested: threading.Event, timeout_ms: int):
        """交付单帧后停止本轮取流。

        Args:
            stop_requested: 所属采集停止通知。
            timeout_ms: 单次读取期限。

        Returns:
            返回示例：
                object()  # 所属原始帧
        """
        sdk_camera.received_frame_count += 1
        stop_requested.set()
        return object()

    sdk_camera.read_frame = Mock(side_effect=read_frame)
    camera = Camera(
        "1",
        "1号皮带机",
        1000,
        50,
        publish_event,
        Mock(),
        capture_executor=capture_executor,
    )
    camera.sdk_camera = sdk_camera
    return camera


@pytest.mark.asyncio
async def test_capture_completion_logs_actual_frame_rate_once(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capture_executor,
) -> None:
    """确认成功采集只记录一条包含帧数和实际 FPS 的完成日志。

    Args:
        capture_executor: 测试共用的采集专用线程池。
        monkeypatch: pytest 提供的替换工具。
        caplog: pytest 提供的日志收集工具。

    Returns:
        返回示例：
            None  # 完成日志语义和结果统计已核对
    """
    # 模拟单帧采集耗时四分之一秒。
    camera = create_test_delivery_camera(AsyncMock(), capture_executor=capture_executor)
    clock = Mock(return_value=10.02)
    camera.sdk_camera.start_grabbing.side_effect = lambda: setattr(clock, "return_value", 10.05)
    camera.sdk_camera.stop_grabbing.side_effect = lambda: setattr(clock, "return_value", 10.25)
    monkeypatch.setattr("src.camera.camera.time", SimpleNamespace(monotonic=clock))
    with caplog.at_level(logging.INFO, logger="src.camera.camera"):
        capture_task, delivery_task = camera.start_capture("session-1", 10.0)
        await delivery_task

    # 核对完成日志只出现一次，并保留检索字段和简洁统计。
    completion_messages = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.INFO and "相机采集完成" in record.getMessage()
    ]
    assert len(completion_messages) == 1
    completion_message = completion_messages[0]
    for expected_text in (
        "machine_id=1", "cycle_id=session-1", "采集 1 张", "耗时 250 ms", "实际约 4.0 FPS",
        "线程等待 20.0 ms", "SDK准备 30.0 ms", "首帧等待 0.0 ms",
        "准备后剩余窗口 950.0 ms", "START到首帧 50.0 ms",
    ):
        assert expected_text in completion_message
    assert "capture_summary" not in completion_message

    # 核对诊断只汇总一次，缺少帧编号和相邻帧时显示 None。
    diagnostic_messages = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.INFO and "相机取帧诊断" in record.getMessage()
    ]
    assert len(diagnostic_messages) == 1
    for expected_text in (
        "machine_id=1", "cycle_id=session-1", "取帧循环结束 50.0 ms", "超出截止 0.0 ms",
        "StopGrabbing 200.0 ms", "取帧调用 1 次", "无帧返回 0 次", "单次取帧最长 0.0 ms",
        "有效帧最大间隔 None", "最后一帧返回 50.0 ms", "SDK帧编号 None→None",
        "疑似跳号 0 次", "疑似缺口 0 张", "编号不递增 0 次",
    ):
        assert expected_text in diagnostic_messages[0]

    # 核对日志统计随成功结果交付，采集资源已释放。
    event = camera.publish_event.await_args.args[0]
    assert event.event_type == EventType.CAPTURE_COMPLETED
    assert event.payload.statistics["actual_frame_rate_fps"] == pytest.approx(4.0)
    assert capture_task.capture_finished.is_set()
    camera.on_system_failure.assert_not_called()


@pytest.mark.asyncio
async def test_early_close_waits_for_stream_stop_not_delivery_or_old_callback(
    capture_executor,
) -> None:
    """确认早 CLOSE 只等待停流，旧轮交付回调不清除新采集或释放新锁。

    Args:
        capture_executor: 测试共用的采集专用线程池。

    Returns:
        返回示例：
            None  # 停流、交付和新旧任务引用分别保持正确
    """
    # 让第一轮结果交付等待放行。
    delivery_entered = asyncio.Event()
    delivery_release = asyncio.Event()
    first_read_entered = asyncio.Event()
    second_read_entered = asyncio.Event()
    stream_stop_entered = asyncio.Event()
    stream_stop_release = threading.Event()
    loop = asyncio.get_running_loop()

    async def deliver_after_release(event):
        """阻塞第一轮交付直到测试放行。

        Args:
            event: 所属相机结果。

        Returns:
            返回示例：
                None  # 所属结果已交付
        """
        if event.cycle_id == "first":
            delivery_entered.set()
            await delivery_release.wait()

    camera = create_test_delivery_camera(
        deliver_after_release,
        capture_executor=capture_executor,
    )
    read_number = 0

    def wait_for_stop(stop_requested, timeout_ms):
        """保持读帧等待到对应现场 CLOSE。

        Args:
            stop_requested: 所属周期停止通知。
            timeout_ms: 单帧读取期限。

        Returns:
            返回示例：
                None  # 本轮没有收到帧
        """
        nonlocal read_number
        read_number += 1
        entered = first_read_entered if read_number == 1 else second_read_entered
        loop.call_soon_threadsafe(entered.set)
        assert stop_requested.wait(5)
        return None

    def stop_after_release():
        """等待测试放行第一轮真实停流。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 所属取流已停止
        """
        if read_number == 1:
            loop.call_soon_threadsafe(stream_stop_entered.set)
            assert stream_stop_release.wait(5)

    camera.sdk_camera.read_frame.side_effect = wait_for_stop
    camera.sdk_camera.stop_grabbing.side_effect = stop_after_release
    first_capture, first_delivery = camera.start_capture("first", time.monotonic())
    close_task = None
    try:
        # 第一轮 CLOSE 必须等待底层停流完成。
        await asyncio.wait_for(first_read_entered.wait(), 1)
        close_task = asyncio.create_task(
            camera.inform_capture_workflow_stop(first_capture)
        )
        await asyncio.wait_for(stream_stop_entered.wait(), 1)
        assert not close_task.done()
        assert camera.is_capturing
        stream_stop_release.set()
        await asyncio.wait_for(close_task, 1)
        await asyncio.wait_for(delivery_entered.wait(), 1)
        assert not first_delivery.done()
        assert not camera.is_capturing

        # 新轮取流期间，旧轮完成与重复回调均不能释放新锁或清除新引用。
        second_capture, second_delivery = camera.start_capture(
            "second", time.monotonic()
        )
        await asyncio.wait_for(second_read_entered.wait(), 1)
        delivery_release.set()
        await first_delivery
        camera.handle_capture_task_finished(first_delivery, first_capture)
        assert camera.current_capture is second_capture
        assert camera.delivery_task is second_delivery
        assert camera.is_capturing
        assert first_capture.lock_released
        assert not second_capture.lock_released
        assert not second_capture.stop_requested.is_set()
        await camera.inform_capture_workflow_stop(second_capture)
        await second_delivery
        camera.on_system_failure.assert_not_called()
    finally:
        stream_stop_release.set()
        delivery_release.set()
        await camera.stop()
        if close_task is not None:
            await asyncio.gather(close_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_capture_cancelled_before_start_releases_its_lock_once(
    capture_executor,
) -> None:
    """确认交付任务尚未运行即取消时仍归还本轮锁且不影响下次采集。

    Args:
        capture_executor: 测试共用的采集专用线程池。

    Returns:
        返回示例：
            None  # 未执行 SDK 取流，本轮锁与引用已回收，下轮正常完成
    """
    camera = create_test_delivery_camera(AsyncMock(), capture_executor=capture_executor)
    first_capture, first_delivery = camera.start_capture("first", time.monotonic())
    first_delivery.cancel()
    await asyncio.gather(first_delivery, return_exceptions=True)
    assert first_capture.capture_finished.is_set()
    assert first_capture.lock_released
    assert not camera.is_capturing
    assert camera.current_capture is None
    assert camera.delivery_task is None
    camera.sdk_camera.start_grabbing.assert_not_called()

    # 下轮开始后重复旧回调不能归还下轮的锁。
    second_capture, second_delivery = camera.start_capture("second", time.monotonic())
    camera.handle_capture_task_finished(first_delivery, first_capture)
    assert camera.is_capturing
    assert camera.current_capture is second_capture
    await second_delivery
    assert not camera.unfinished_delivery_tasks
    camera.on_system_failure.assert_not_called()


@pytest.mark.asyncio
async def test_camera_stop_waits_for_all_cycle_deliveries(capture_executor) -> None:
    """确认退出等待全部交付任务，后轮先交付也不会遗漏旧轮。

    Args:
        capture_executor: 测试共用的采集专用线程池。

    Returns:
        返回示例：
            None  # 两轮交付全部完成后 stop 才返回
    """
    delivery_entered = {
        cycle_id: asyncio.Event() for cycle_id in ("first", "second")
    }
    delivery_release = {
        cycle_id: asyncio.Event() for cycle_id in ("first", "second")
    }

    async def deliver_after_release(event):
        """等待所属周期的交付放行。

        Args:
            event: 带周期编号的结果事件。

        Returns:
            返回示例：
                None  # 所属结果交付结束
        """
        delivery_entered[event.cycle_id].set()
        await delivery_release[event.cycle_id].wait()

    camera = create_test_delivery_camera(
        deliver_after_release,
        capture_executor=capture_executor,
    )
    shutdown_task = None
    try:
        # 两轮先完成停流，再各自等待交付。
        _, first_delivery = camera.start_capture("first", time.monotonic())
        await asyncio.wait_for(delivery_entered["first"].wait(), 1)
        _, second_delivery = camera.start_capture("second", time.monotonic())
        await asyncio.wait_for(delivery_entered["second"].wait(), 1)
        assert len(camera.unfinished_delivery_tasks) == 2
        shutdown_task = asyncio.create_task(camera.stop())
        delivery_release["second"].set()
        await second_delivery
        assert camera.delivery_task is None
        assert not shutdown_task.done()
        assert first_delivery in camera.unfinished_delivery_tasks

        # 旧轮交付结束后才完成退出。
        delivery_release["first"].set()
        await asyncio.wait_for(shutdown_task, 1)
        assert not camera.unfinished_delivery_tasks
        camera.on_system_failure.assert_not_called()
    finally:
        for release in delivery_release.values():
            release.set()
        await camera.stop()
        if shutdown_task is not None:
            await shutdown_task
