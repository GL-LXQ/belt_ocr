"""验证实际监测入口加载模板、打开频率摄像头和回收资源。"""

import asyncio
import time
from contextlib import suppress
from dataclasses import replace
from functools import partial
from itertools import chain, repeat
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, PropertyMock

import pytest

from src.camera import uvc
from src.database import initialize_database_schema
from src.enums import CycleState, EventType, FrequencyMode, FrequencyState, MachineOverallStatus
from src.frequency_adapter import FrequencyAdapter, FrequencyCameraError
from src.models import RuntimeEvent
from src.repo.machine_repo import MachineRepo
from src.runtime import system_runtime as runtime_module
from src.runtime.system_runtime import SystemRuntime
from test_frequency_adapter import FrameVision, make_configuration, make_image
from test_camera_connection_audit import FakeCameraSdk, FakeModbusClient, FakeOwnershipLock, FakeTextRecognizer


@pytest.fixture
def startup_environment(tmp_path, monkeypatch, request):
    """准备三台真实运行时配置和可控的设备入口。"""
    # 初始化业务数据库和模板目录。
    template_directory = tmp_path / "templates"
    template_directory.mkdir()
    config = make_configuration(
        tmp_path,
        frequency_mode=getattr(request, "param", FrequencyMode.ENABLED),
        template_directory=template_directory,
        modbus_serial_port="TEST-IO",
        io_machine_channels={"1": 0, "2": 1, "3": 2},
    )
    initialize_database_schema(config.database_path)
    machine_repo = MachineRepo(config.database_path)
    for machine_number in range(1, 4):
        machine_repo.insert(
            f"机台{machine_number}",
            f"hik-{machine_number}",
            f"usb-{machine_number}",
            frequency_region=config.default_roi,
            capture_fps=25,
        )

    # 仅正式识别模式需要临时模板文件。
    if config.frequency_mode == FrequencyMode.ENABLED:
        for digit in range(10):
            (template_directory / f"{digit}.png").touch()

    # 硬件入口使用测试实现。
    sdk_factory = Mock(return_value=FakeCameraSdk())
    monkeypatch.setattr(runtime_module, "TextRecognizer", FakeTextRecognizer)
    monkeypatch.setattr(runtime_module, "ModbusClient", FakeModbusClient)
    monkeypatch.setattr(runtime_module, "load_mvs_sdk", sdk_factory)

    # 每个摄像头保留读取和释放调用，由启动测试控制失败设备。
    capture_factory = Mock()
    monkeypatch.setattr(runtime_module, "FrequencyAdapter", partial(FrequencyAdapter, capture_factory=capture_factory))
    runtime = SystemRuntime(config, FakeOwnershipLock())
    runtime.listen_io = AsyncMock(side_effect=asyncio.Event().wait)
    return SimpleNamespace(runtime=runtime, capture_factory=capture_factory, sdk_factory=sdk_factory)


@pytest.mark.asyncio
async def test_missing_template_blocks_start_before_any_camera(startup_environment):
    """缺模板时禁止打开摄像头，并提示具体缺失数字。"""
    runtime = startup_environment.runtime
    (runtime.config.template_directory / "7.png").unlink()
    with pytest.raises(ValueError, match="模板.*7"):
        await runtime.start()
    startup_environment.capture_factory.assert_not_called()
    startup_environment.sdk_factory.assert_not_called()
    assert not runtime.accepting_signals
    assert runtime.shutdown_task.done()


@pytest.mark.asyncio
async def test_camera_startup_failure_releases_previously_opened_cameras(startup_environment):
    """任一机台频率摄像头失败，拦截整个启动并释放之前打开的设备。"""
    runtime = startup_environment.runtime
    first_camera = SimpleNamespace(read=lambda: (True, make_image(0)), release=Mock())
    startup_environment.capture_factory.side_effect = [first_camera, OSError("设备未接入")]

    with pytest.raises(FrequencyCameraError, match="机台2.*检查该机台 USB 摄像头.*usb-2"):
        await runtime.start()
    first_camera.release.assert_called_once()
    assert startup_environment.capture_factory.call_count == 2
    startup_environment.sdk_factory.assert_not_called()
    assert not runtime.accepting_signals
    assert all(machine.frequency_adapter.capture_executor is None for machine in runtime.machines.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("startup_environment", [FrequencyMode.ENABLED, FrequencyMode.CAPTURE_ONLY], indirect=True)
async def test_stop_monitoring_releases_all_frequency_workers(startup_environment, monkeypatch):
    """正常启动后各机台空闲仍取帧，停机后全部回收。"""
    runtime = startup_environment.runtime
    initial_frame = make_image(12)
    later_frame = make_image(0)
    cameras = [
        SimpleNamespace(
            read=Mock(side_effect=chain([(True, initial_frame)], repeat((True, later_frame)))),
            release=Mock(),
        )
        for _ in range(3)
    ]
    startup_environment.capture_factory.side_effect = cameras
    if runtime.config.frequency_mode == FrequencyMode.CAPTURE_ONLY:
        # 只拍模式的取流和快照都不应检查黑屏或波浪状态。
        monkeypatch.setattr(FrequencyAdapter, "is_black", PropertyMock(side_effect=AssertionError("检查了黑屏状态")))
        monkeypatch.setattr(
            FrequencyAdapter, "measurement_pending", PropertyMock(side_effect=AssertionError("检查了波浪状态"))
        )
    await runtime.start()

    # 等待每个工作线程均完成首帧后的空闲读取。
    try:
        async with asyncio.timeout(1):
            while any(
                machine.frequency_adapter.latest_image[0, 0, 0] != 0
                for machine in runtime.machines.values()
            ):
                await asyncio.sleep(0.005)
        if runtime.config.frequency_mode == FrequencyMode.CAPTURE_ONLY:
            for machine in runtime.machines.values():
                snapshot = machine.frequency_adapter.snapshot()
                assert snapshot.image is not None
                assert snapshot.analysis is None and not snapshot.is_black and not snapshot.measurement_pending
    finally:
        await runtime.stop()
    assert runtime.failure is None
    assert runtime.frequency_tasks == []
    for camera in cameras:
        camera.release.assert_called_once()
    assert all(machine.frequency_adapter.capture_executor is None for machine in runtime.machines.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("startup_environment", [FrequencyMode.DISABLED], indirect=True)
async def test_disabled_monitoring_never_uses_frequency_devices(startup_environment, monkeypatch):
    """无模板且没有频率设备时可以启停监测，停机不调用频率适配器。"""
    runtime = startup_environment.runtime
    close = AsyncMock()
    snapshot = Mock()
    monkeypatch.setattr(FrequencyAdapter, "close", close)
    monkeypatch.setattr(FrequencyAdapter, "snapshot", snapshot)

    await runtime.start()
    try:
        assert runtime.accepting_signals
        assert runtime.frequency_tasks == []
    finally:
        await runtime.stop()
    assert runtime.failure is None
    startup_environment.capture_factory.assert_not_called()
    close.assert_not_awaited()
    snapshot.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("startup_environment", list(FrequencyMode), indirect=True)
async def test_frequency_snapshot_is_sampled_only_for_mode_events(startup_environment, monkeypatch):
    """分发事件时按模式保存现场时刻的快照或保留原载荷。"""
    runtime = startup_environment.runtime
    runtime.initialize_machines()
    machine = runtime.machines["1"]
    saved_snapshot = object()
    snapshot = Mock(return_value=saved_snapshot)
    monkeypatch.setattr(machine.frequency_adapter, "snapshot", snapshot)
    events = (
        EventType.MACHINE_STARTED,
        EventType.MACHINE_CLOSED,
        EventType.FREQUENCY_BASELINE,
        EventType.FREQUENCY_TAIL_TIMEOUT,
        EventType.IO_INTERRUPTED,
        EventType.SHUTDOWN,
    )
    sampled_events = {
        FrequencyMode.ENABLED: events,
        FrequencyMode.CAPTURE_ONLY: (EventType.MACHINE_CLOSED,),
        FrequencyMode.DISABLED: (),
    }[runtime.config.frequency_mode]
    try:
        for event_type in events:
            payload = object()
            await runtime.publish_event(RuntimeEvent(event_type, "1", payload=payload))
            queued_event = machine.queue.get_nowait()
            machine.queue.task_done()
            expected_payload = saved_snapshot if event_type in sampled_events else payload
            assert queued_event.payload is expected_payload
        assert snapshot.call_count == len(sampled_events)
    finally:
        await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("fresh_before_close", [False, True])
@pytest.mark.parametrize("start_already_processed", [False, True])
async def test_fifo_close_ignores_unowned_or_pending_baseline_wave(
    startup_environment, monkeypatch, start_already_processed, fresh_before_close,
):
    """CLOSE 入队时尚无归属或仍未建立基准，不因队列之后的状态开尾窗。"""
    runtime = startup_environment.runtime
    if start_already_processed:
        runtime.config = replace(runtime.config, start_ignore_ms=60000)
    runtime.initialize_machines()
    machine = runtime.machines["1"]
    machine.initialized = True
    machine.camera.sdk_camera = SimpleNamespace(closed=False, faulted=False, capture_lock=Lock())
    capture_workflow = asyncio.create_task(asyncio.sleep(0))
    monkeypatch.setattr(machine.camera, "start_capture", Mock(return_value=(None, capture_workflow)))
    adapter = machine.frequency_adapter
    adapter.online = True
    adapter.vision = FrameVision()
    close_image = make_image(255)
    adapter.process_frame(close_image, time.monotonic())

    # 用真实系统入口取快照并入队，在 CLOSE 处理前让 START 或基准事件改变频率状态。
    worker = asyncio.create_task(machine.listen_events())
    baseline_task = None
    try:
        await runtime.publish_event(RuntimeEvent(EventType.MACHINE_STARTED, "1"))
        if start_already_processed:
            await asyncio.wait_for(machine.queue.join(), 1)
            cycle_id = machine.active_cycle_id
            assert adapter.baseline_pending
            baseline_task = machine.cycle_contexts[cycle_id].deadline_tasks[EventType.FREQUENCY_BASELINE]
            await runtime.publish_event(RuntimeEvent(EventType.FREQUENCY_BASELINE, "1", cycle_id))
        if fresh_before_close:
            adapter.process_frame(close_image, time.monotonic())
        await runtime.publish_event(RuntimeEvent(EventType.MACHINE_CLOSED, "1"))
        adapter.process_frame(make_image(120), time.monotonic())
        await asyncio.wait_for(machine.queue.join(), 1)

        # 保留 CLOSE 快照，取消未到期的期初基准任务。
        context, = machine.cycle_contexts.values()
        assert machine.active_cycle_id is None
        assert context.cycle.frequency_state is FrequencyState.FAILED
        assert context.cycle.final_frequency is None
        assert context.frequency_image is (close_image if fresh_before_close else None)
        assert machine.frequency_tail_cycle_id is None
        if baseline_task is not None:
            assert baseline_task.cancelling()
    finally:
        worker.cancel()
        try:
            with suppress(asyncio.CancelledError):
                await worker
        finally:
            await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("startup_environment", [FrequencyMode.CAPTURE_ONLY], indirect=True)
@pytest.mark.parametrize(
    ("format_name", "width", "exposure", "error_message"),
    [
        ("MJPG", 10, -5, "无法锁定手动曝光"),
        ("YUY2", 10, -6, "未能以 MJPG 格式打开"),
        ("MJPG", 9, -6, "首帧实际为 9×8"),
    ],
)
async def test_capture_only_enforces_windows_camera_settings(
    startup_environment, monkeypatch, format_name, width, exposure, error_message
):
    """只拍模式通过正式 UVC 入口严格检查格式、分辨率和曝光。"""
    runtime = startup_environment.runtime
    monkeypatch.setattr(runtime_module, "FrequencyAdapter", FrequencyAdapter)
    device = uvc.UvcDevice("LRCP", "usb-1", 4, uvc.cv2.CAP_DSHOW)
    monkeypatch.setattr(uvc, "discover_uvc_devices", lambda: [device])
    driver = Mock()
    driver.set.return_value = True
    format_code = uvc.cv2.VideoWriter_fourcc(*format_name)
    driver.get.side_effect = lambda key: format_code if key == uvc.cv2.CAP_PROP_FOURCC else exposure
    driver.read.return_value = (True, make_image(0)[:, :width])
    monkeypatch.setattr(uvc.cv2, "VideoCapture", Mock(return_value=driver))

    with pytest.raises(FrequencyCameraError, match=f"机台1.*usb-1.*{error_message}"):
        await runtime.start()
    driver.release.assert_called_once()
    startup_environment.sdk_factory.assert_not_called()
    assert not runtime.accepting_signals
    assert runtime.shutdown_task.done()


@pytest.mark.asyncio
@pytest.mark.parametrize("startup_environment", [FrequencyMode.CAPTURE_ONLY], indirect=True)
async def test_capture_only_disconnect_aborts_current_cycle(startup_environment):
    """后台连续读帧失败时停掉本机采集周期，其他机台继续在线。"""
    runtime = startup_environment.runtime
    runtime.text_recognizer.has_pending_operation = Mock(return_value=False)
    disconnected = Event()
    image = make_image(0)

    # 等周期启动后再断开第一台频率相机。
    def read_first_camera():
        return (False, None) if disconnected.wait(0.005) else (True, image)

    def read_belt_frame(stop_requested, timeout_ms):
        stop_requested.wait(0.01)
        return None

    camera = SimpleNamespace(read=read_first_camera, release=Mock())
    startup_environment.capture_factory.side_effect = [camera, *(
        SimpleNamespace(read=lambda: (True, image), release=Mock()) for _ in range(2)
    )]
    await runtime.start()
    try:
        # 海康相机空流等待停拍，保留真实采集流程与故障事件路由。
        machine = runtime.machines["1"]
        capture_started = Event()
        sdk_camera = machine.camera.sdk_camera = SimpleNamespace(
            closed=False,
            faulted=False,
            capture_lock=Lock(),
            serial=machine.machine_config.camera_serial,
            received_frame_count=0,
            abnormal_image_count=0,
            packet_loss_frame_count=0,
            lost_packet_count=0,
            invalid_payload_frame_count=0,
            resulting_frame_rate=25.0,
            prepare_capture_fps=Mock(return_value=25.0),
            start_grabbing=Mock(side_effect=capture_started.set),
            read_frame=read_belt_frame,
            stop_grabbing=Mock(),
        )

        await runtime.handle_start("1")
        cycle = machine.active_cycle
        assert cycle is not None
        assert await asyncio.to_thread(capture_started.wait, 2)
        disconnected.set()
        async with asyncio.timeout(2):
            await asyncio.shield(runtime.frequency_tasks[0])
            await machine.wait_until_event_queue_drained()

        assert cycle.state == CycleState.FAILED
        assert machine.active_cycle is None
        assert machine.overall_status == MachineOverallStatus.FAULT
        assert runtime.machines["2"].overall_status == MachineOverallStatus.ONLINE
        assert runtime.failure is None
        sdk_camera.stop_grabbing.assert_called_once()
        camera.release.assert_called_once()
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_missing_bound_camera_blocks_monitoring(startup_environment, monkeypatch):
    """即使识别模板齐全，找不到相机的机台也不能启动。"""
    runtime = startup_environment.runtime
    monkeypatch.setattr(runtime_module, "FrequencyAdapter", FrequencyAdapter)

    monkeypatch.setattr("src.camera.uvc.discover_uvc_devices", lambda: [])
    with pytest.raises(FrequencyCameraError, match="机台1.*usb-1.*设备未连接"):
        await runtime.start()

    # 检查启动在连接其他设备前就停下了。
    startup_environment.capture_factory.assert_not_called()
    startup_environment.sdk_factory.assert_not_called()
    assert not runtime.accepting_signals
    assert runtime.shutdown_task.done()
    assert all(machine.frequency_adapter.capture_executor is None for machine in runtime.machines.values())


@pytest.mark.asyncio
async def test_default_fixed_binding_releases_first_port_when_second_is_missing(startup_environment, monkeypatch):
    """第二台相机缺席时，第一台已打开的相机也应关闭。"""
    runtime = startup_environment.runtime
    monkeypatch.setattr(runtime_module, "FrequencyAdapter", FrequencyAdapter)

    # 只让系统查到第一台相机。
    connected = uvc.UvcDevice("LRCP", "usb-1", 4, uvc.cv2.CAP_DSHOW)
    monkeypatch.setattr(uvc, "discover_uvc_devices", lambda: [connected])
    capture = SimpleNamespace(read=lambda: (True, make_image(0)), release=Mock())
    factory = Mock(return_value=capture)
    monkeypatch.setattr(uvc, "UvcCapture", factory)

    # 启动失败的提示应点明缺少第二台相机。
    with pytest.raises(FrequencyCameraError, match="机台2.*usb-2.*未连接"):
        await runtime.start()

    # 检查第一台相机只打开一次，也已正常关闭。
    assert factory.call_args.args[0] is connected
    factory.assert_called_once()
    capture.release.assert_called_once()
    assert all(machine.frequency_adapter.capture_executor is None for machine in runtime.machines.values())
