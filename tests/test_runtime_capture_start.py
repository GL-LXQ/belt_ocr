"""验证 START 直接采集、事件并发处理和停止时的资源回收。"""

import asyncio
import json
import logging
import threading
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from src.config_util import AppConfig
from src.camera.hikrobot_sdk import CameraFrame, PIXEL_TYPE_MONO8
from src.debug.cycle_debug_report import CycleDebugReportWriter
from src.enums import CycleState, EventType
from src.exceptions import MvsError
from src.frequency_adapter import FrequencyReading
from src.models import FrequencyMeasurement, RuntimeEvent
from src.ocr_pipeline.image_preprocess import ImagePreprocessor
from src.runtime import system_runtime as system_runtime_module
from src import text_recognizer as text_recognizer_module


@pytest_asyncio.fixture
async def capture_runtime(tmp_path, monkeypatch):
    """准备真实机器运行时、采集器和独立数据库。"""
    # 替换 OCR 处理器，保留真实运行时和数据库。
    recognizer = text_recognizer_module.TextRecognizer.__new__(
        text_recognizer_module.TextRecognizer
    )
    recognizer.close_async = AsyncMock()
    recognizer.request_abort = Mock()
    recognizer.has_pending_operation = Mock(return_value=False)
    recognizer.roi_config = SimpleNamespace(enabled=False)
    recognizer.preprocessor = ImagePreprocessor(SimpleNamespace(enabled=False))
    monkeypatch.setattr(
        text_recognizer_module,
        "analyze_no_text_frame",
        lambda image, **options: SimpleNamespace(excluded=False),
    )
    monkeypatch.setattr(
        text_recognizer_module,
        "analyze_edge_text",
        lambda image, **options: SimpleNamespace(excluded=False),
    )
    monkeypatch.setattr(
        system_runtime_module, "TextRecognizer", lambda directory: recognizer
    )
    configuration = AppConfig(
        database_path=tmp_path / "runtime.db",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
    )
    runtime = system_runtime_module.SystemRuntime(configuration, Mock())
    runtime.database.initialize()

    # 登记三台机器，建立本次监测共用的采集线程池。
    for machine_number in range(1, 4):
        runtime.database.machine_repo.insert(
            f"测试机器{machine_number}",
            f"CAM{machine_number}",
            f"FREQ{machine_number}",
            capture_fps=100,
        )
    runtime.initialize_machines()

    # 相机持续读取空帧，收到停止信号后退出。
    def read_frame(stop_requested, timeout_ms):
        stop_requested.wait(0.01)
        return None

    for machine in runtime.machines.values():
        capture_started = threading.Event()
        machine.camera.sdk_camera = SimpleNamespace(
            closed=False,
            faulted=False,
            capture_lock=threading.Lock(),
            serial=machine.machine_config.camera_serial,
            received_frame_count=0,
            abnormal_image_count=0,
            packet_loss_frame_count=0,
            lost_packet_count=0,
            invalid_payload_frame_count=0,
            resulting_frame_rate=None,
            capture_started=capture_started,
            start_grabbing=Mock(side_effect=capture_started.set),
            read_frame=Mock(side_effect=read_frame),
            stop_grabbing=Mock(),
            prepare_capture_fps=Mock(return_value=100.0),
        )
        machine.initialized = True

    try:
        yield runtime
    finally:
        # 清理测试中的采集、审计和数据库资源。
        runtime.application_exit_requested.set()
        await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_reason", ["request_stop", "system_failure", "stop"])
async def test_cycle_timing_ignores_stop_before_cleanup_runs(
    capture_runtime, monkeypatch, caplog, stop_reason
):
    """验证停止状态先于清理任务生效时，不输出现场就绪耗时。"""
    # 启动真实采集并保留本轮现场周期。
    machine = capture_runtime.machines["1"]
    await machine.handle_machine_start()
    stop_capture = machine.camera.inform_capture_workflow_stop
    capture_stopped = asyncio.Event()
    allow_close_return = asyncio.Event()
    allow_system_cleanup = asyncio.Event()
    stop_task = None

    # 相机安全停流后暂停 CLOSE 返回。
    async def wait_before_close_return(capture_task):
        await stop_capture(capture_task)
        capture_stopped.set()
        await allow_close_return.wait()

    # 暂停异步清理，单独观察停止请求和直接系统故障的同步行为。
    cleanup_system = capture_runtime._shutdown_system_and_release_resources

    async def wait_before_system_cleanup():
        await allow_system_cleanup.wait()
        await cleanup_system()

    monkeypatch.setattr(
        machine.camera, "inform_capture_workflow_stop", wait_before_close_return
    )
    monkeypatch.setattr(
        capture_runtime,
        "_shutdown_system_and_release_resources",
        wait_before_system_cleanup,
    )

    # 在 CLOSE 等待返回期间发起停止或系统故障。
    with caplog.at_level(logging.INFO):
        close_task = asyncio.create_task(machine.end_onsite_phase())
        await asyncio.wait_for(capture_stopped.wait(), 1)
        if stop_reason == "request_stop":
            capture_runtime.request_stop()
        elif stop_reason == "system_failure":
            capture_runtime.handle_system_failure(RuntimeError("测试系统故障"))
        else:
            stop_task = asyncio.create_task(capture_runtime.stop())
            await asyncio.sleep(0)

        try:
            # 直接系统故障已同步禁用 START，普通停止仍在异步清理时关闭。
            assert machine.accepting_starts == (stop_reason != "system_failure")
            allow_close_return.set()
            await asyncio.wait_for(close_task, 1)
            assert not machine.camera.is_capturing
            assert machine.pending_cycle_timing is None
            assert "下一周期可启动" not in caplog.text
        finally:
            allow_close_return.set()
            allow_system_cleanup.set()
            await capture_runtime.stop()
            if stop_task is not None:
                await stop_task


@pytest.mark.asyncio
async def test_start_captures_immediately_and_preserves_received_event_time(capture_runtime):
    """验证 START 直接启动取流，并保留事件接收时间。"""
    # 使用已经排队一段时间的 START 事件启动周期。
    machine = capture_runtime.machines["1"]
    received_monotonic = time.monotonic() - 0.4
    event = RuntimeEvent(
        EventType.MACHINE_STARTED,
        "1",
        received_monotonic=received_monotonic,
    )
    await machine.handle_machine_start(event)

    # 周期与采集任务沿用同一个 START 接收时间。
    assert machine.active_cycle.capture_start_time == received_monotonic
    capture_task = machine.camera.current_capture
    assert capture_task.capture_start_time == received_monotonic

    # 等待 SDK 启动通知，确认采集已经提交到后台线程。
    assert await asyncio.to_thread(machine.camera.sdk_camera.capture_started.wait, 1)
    machine.camera.sdk_camera.start_grabbing.assert_called_once()


@pytest.mark.asyncio
async def test_direct_start_records_current_monotonic_time(capture_runtime):
    """验证直接调用启动入口时记录当前单调时间。"""
    machine = capture_runtime.machines["1"]
    started_at = time.monotonic()
    await machine.handle_machine_start()

    assert started_at <= machine.active_cycle.capture_start_time <= time.monotonic()
    assert machine.camera.current_capture.capture_start_time == (
        machine.active_cycle.capture_start_time
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stop_event_type",
    [EventType.MACHINE_CLOSED, EventType.IO_INTERRUPTED, EventType.SHUTDOWN],
)
async def test_machine_events_stop_running_capture(capture_runtime, stop_event_type):
    """验证机器事件停止正在进行的采集并归还采集锁。"""
    # 启动周期并等待 SDK 开始取流。
    machine = capture_runtime.machines["1"]
    await machine.handle_machine_start(RuntimeEvent(EventType.MACHINE_STARTED, "1"))
    capture_task = machine.camera.current_capture
    workflow_task = machine.camera.capture_workflow_task
    assert await asyncio.to_thread(machine.camera.sdk_camera.capture_started.wait, 1)

    # 通过真实事件入口停止正在进行的采集。
    event = RuntimeEvent(stop_event_type, "1")
    await asyncio.wait_for(machine.process_event(event), 0.3)
    await asyncio.wait_for(workflow_task, 0.3)

    # 事件处理结束后已停止 SDK，没有遗留采集锁。
    assert capture_task.stop_requested.is_set()
    assert capture_task.capture_finished.is_set()
    assert not machine.camera.sdk_camera.capture_lock.locked()
    assert machine.active_cycle_id is None
    machine.camera.sdk_camera.start_grabbing.assert_called_once()
    machine.camera.sdk_camera.stop_grabbing.assert_called_once()


@pytest.mark.asyncio
async def test_cycle_failure_stops_running_capture(capture_runtime):
    """验证周期失败停止当前采集。"""
    # 在 SDK 开始取流后登记周期失败。
    machine = capture_runtime.machines["1"]
    await machine.handle_machine_start()
    capture_task = machine.camera.current_capture
    workflow_task = machine.camera.capture_workflow_task
    assert await asyncio.to_thread(machine.camera.sdk_camera.capture_started.wait, 1)
    await asyncio.wait_for(
        machine.handle_cycle_failure(machine.active_cycle, "测试周期失败"), 0.3
    )
    await asyncio.wait_for(workflow_task, 0.3)

    # 失败处理完成后停止相机并归还采集锁。
    assert capture_task.stop_requested.is_set()
    assert capture_task.capture_finished.is_set()
    assert not machine.camera.sdk_camera.capture_lock.locked()
    machine.camera.sdk_camera.start_grabbing.assert_called_once()
    machine.camera.sdk_camera.stop_grabbing.assert_called_once()


@pytest.mark.asyncio
async def test_three_machine_starts_and_close_run_without_blocking(capture_runtime):
    """验证三台机器采集和关闭时仍能并发处理事件。"""
    # 为每台机器运行真实 FIFO 事件处理任务。
    workers = [
        asyncio.create_task(machine.listen_events())
        for machine in capture_runtime.machines.values()
    ]
    capture_runtime.worker_tasks.extend(workers)
    try:
        # 三台机器的 START 都应及时处理完成。
        for machine_id in capture_runtime.machines:
            await capture_runtime.publish_event(
                RuntimeEvent(EventType.MACHINE_STARTED, machine_id)
            )
        await asyncio.wait_for(
            asyncio.gather(
                *(
                    machine.queue.join()
                    for machine in capture_runtime.machines.values()
                )
            ),
            0.3,
        )
        assert all(
            machine.active_cycle is not None
            for machine in capture_runtime.machines.values()
        )

        # 拍照期间，第二台机器仍能接收本轮频率读数。
        second_machine = capture_runtime.machines["2"]
        measurement = FrequencyMeasurement(
            cycle_id=second_machine.active_cycle_id,
            frequency_meter_serial="FREQ2",
            value_hz=50.0,
        )
        await capture_runtime.publish_event(
            RuntimeEvent(
                EventType.FREQUENCY_MEASURED,
                "2",
                measurement.cycle_id,
                FrequencyReading(measurement),
            )
        )
        await asyncio.wait_for(second_machine.queue.join(), 0.3)
        assert second_machine.active_cycle.measurement_frequencies == [measurement]

        # 第一台机器关闭后，另外两台机器继续采集。
        await capture_runtime.publish_event(RuntimeEvent(EventType.MACHINE_CLOSED, "1"))
        await asyncio.wait_for(capture_runtime.machines["1"].queue.join(), 0.3)
        assert capture_runtime.machines["1"].active_cycle_id is None
        assert all(
            capture_runtime.machines[machine_id].active_cycle is not None
            for machine_id in ("2", "3")
        )
    finally:
        # 停止事件处理任务，剩余资源由测试夹具统一回收。
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        capture_runtime.worker_tasks.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_reason", ["application_exit", "system_failure"])
async def test_shutdown_stops_capture_before_slow_ocr_cleanup(capture_runtime, stop_reason):
    """验证 OCR 清理仍在等待时，相机已经停止采集。"""
    # 启动周期并等待 SDK 开始取流。
    machine = capture_runtime.machines["1"]
    event = RuntimeEvent(
        EventType.MACHINE_STARTED,
        "1",
    )
    await machine.handle_machine_start(event)
    capture_task = machine.camera.current_capture
    workflow_task = machine.camera.capture_workflow_task
    assert await asyncio.to_thread(machine.camera.sdk_camera.capture_started.wait, 1)

    # 保持 OCR 清理等待，观察此期间的相机任务。
    cleanup_started = asyncio.Event()
    allow_cleanup = asyncio.Event()

    async def wait_for_cleanup():
        cleanup_started.set()
        await allow_cleanup.wait()

    capture_runtime.text_recognizer.close_async.side_effect = wait_for_cleanup
    if stop_reason == "application_exit":
        capture_runtime.request_stop(application_exit=True)
    else:
        capture_runtime.handle_system_failure(RuntimeError("测试系统故障"))
    stop_task = asyncio.create_task(capture_runtime.stop())
    try:
        # OCR 仍在清理时，相机已停止采集并归还锁。
        await asyncio.wait_for(cleanup_started.wait(), 0.3)
        await asyncio.wait_for(workflow_task, 0.3)
        assert not stop_task.done()
        assert capture_task.stop_requested.is_set()
        assert not machine.camera.sdk_camera.capture_lock.locked()
        machine.camera.sdk_camera.start_grabbing.assert_called_once()
        machine.camera.sdk_camera.stop_grabbing.assert_called_once()

        # 慢 OCR 清理期间忽略另一台机器迟到的启动处理。
        second_machine = capture_runtime.machines["2"]
        await second_machine.handle_machine_start()
        assert not second_machine.accepting_starts
        assert second_machine.active_cycle is None
        assert second_machine.camera.current_capture is None
        second_machine.camera.sdk_camera.start_grabbing.assert_not_called()
    finally:
        # 放行清理并确认系统停止任务完整退出。
        allow_cleanup.set()
        await asyncio.wait_for(stop_task, 2)


@pytest.mark.asyncio
async def test_shutdown_ignores_start_queued_before_stopping(
    capture_runtime, monkeypatch
):
    """验证停止期间晚处理的排队 START 不会创建采集。"""
    # 在第二台机器队列中预先放入 START，暂不启动它的 worker。
    first_machine = capture_runtime.machines["1"]
    second_machine = capture_runtime.machines["2"]
    await capture_runtime.publish_event(RuntimeEvent(EventType.MACHINE_STARTED, "2"))
    first_shutdown_started = asyncio.Event()
    allow_first_shutdown = asyncio.Event()
    process_first_event = first_machine.process_event

    # 阻塞第一台机器的 SHUTDOWN 回执，让停止流程保持排空阶段。
    async def block_first_shutdown(event):
        if event.event_type == EventType.SHUTDOWN:
            first_shutdown_started.set()
            await allow_first_shutdown.wait()
        await process_first_event(event)

    monkeypatch.setattr(first_machine, "process_event", block_first_shutdown)
    first_worker = asyncio.create_task(first_machine.listen_events())
    capture_runtime.worker_tasks.append(first_worker)
    stop_task = asyncio.create_task(capture_runtime.stop())
    try:
        # 第一台机器仍未完成关闭时，再启动其余机器 worker。
        await asyncio.wait_for(first_shutdown_started.wait(), 0.3)
        assert capture_runtime.stopping
        capture_runtime.worker_tasks.extend(
            asyncio.create_task(machine.listen_events())
            for machine in (second_machine, capture_runtime.machines["3"])
        )
        await asyncio.wait_for(second_machine.queue.join(), 0.3)

        # 第二台机器消费了旧 START，但没有登记周期或调用 SDK。
        assert not second_machine.accepting_starts
        assert second_machine.active_cycle is None
        assert second_machine.cycle_contexts == {}
        assert second_machine.camera.current_capture is None
        second_machine.camera.sdk_camera.start_grabbing.assert_not_called()
    finally:
        # 放行第一台机器关闭，并等待整个系统安全停止。
        allow_first_shutdown.set()
        await asyncio.wait_for(stop_task, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("has_images", [True, False])
async def test_capture_timeout_continues_ocr_or_fails_without_images(
    capture_runtime, monkeypatch, has_images
):
    """安全超时后保留图片进入 OCR，无图片时沿用周期失败。"""
    # 准备实际灰度图像帧。
    machine = capture_runtime.machines["1"]
    sdk_camera = machine.camera.sdk_camera
    frame = CameraFrame(
        camera_serial="CAM1",
        frame_number=1,
        device_timestamp=1,
        host_timestamp=1,
        received_monotonic=time.monotonic(),
        width=2,
        height=2,
        pixel_type=PIXEL_TYPE_MONO8,
        lost_packet_count=0,
        image_bytes=b"\x00\x40\x80\xff",
    )
    machine.camera.capture_timeout_ms = 8
    sdk_camera.start_grabbing = Mock()

    # 单次取帧在采集超时后返回真实图像或空结果。
    def read_frame(stop_requested, timeout_ms):
        time.sleep(0.03)
        if not has_images:
            return None
        sdk_camera.received_frame_count += 1
        return frame

    sdk_camera.read_frame = Mock(side_effect=read_frame)
    recognize_frames = AsyncMock()
    monkeypatch.setattr(machine, "run_ocr_pipeline", recognize_frames)

    # 通过真实相机流程完成取帧和采集结果交付。
    await machine.handle_machine_start()
    cycle = machine.active_cycle
    workflow_task = machine.camera.capture_workflow_task
    await asyncio.wait_for(workflow_task, 1)
    event = machine.queue.get_nowait()
    assert event.event_type == EventType.CAPTURE_COMPLETED
    assert event.payload.frames == ((frame,) if has_images else ())
    assert event.payload.statistics["stop_reason"] == "capture_timeout"
    assert event.payload.statistics["retained_frame_count"] == int(has_images)
    assert not sdk_camera.capture_lock.locked()

    # 复用采集完成入口处理有效图片或空结果。
    try:
        await machine.process_event(event)
        if has_images:
            recognition_task = machine.cycle_contexts[cycle.cycle_id].recognition_task
            await asyncio.wait_for(recognition_task, 1)
    finally:
        machine.discard_event_payload(event)
        machine.queue.task_done()

    # 有图片时启动 OCR，无图片时保留原有失败原因。
    if has_images:
        recognize_frames.assert_awaited_once_with(cycle, (frame,))
    else:
        recognize_frames.assert_not_awaited()
        assert cycle.state == CycleState.FAILED
        assert cycle.errors == ["本轮未采集到图像"]
        await machine.cycle_contexts[cycle.cycle_id].failure_audit_task
        detail = capture_runtime.database.abnormal_event_repo.list_events(cycle_id=cycle.cycle_id)[0]["detail"]
        assert "异常帧数：0" in detail and "采集耗时：" in detail and "停止原因：采集超时" in detail
    assert cycle.capture_summary["stop_reason"] == "capture_timeout"
    sdk_camera.start_grabbing.assert_called_once()
    sdk_camera.stop_grabbing.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("has_images", [True, False])
@pytest.mark.parametrize("bad_frame_kind", ["sdk_error", "packet_loss"])
async def test_sdk_abnormal_images_allow_next_cycle_after_close(
    capture_runtime,
    simulated_frame_source,
    monkeypatch,
    has_images,
    bad_frame_kind,
    caplog,
    tmp_path,
    request,
):
    """坏帧或全坏帧经过真实 SDK 判断后，关闭再启动仍能采集。"""
    # 使用真实 SDK 适配器，首轮持续返回异常图像或先返回一张有效图。
    source = simulated_frame_source
    if bad_frame_kind == "packet_loss":
        source.frame_metadata = {number: {"nLostPacket": 3} for number in range(1 + int(has_images), 7)}
    else:
        source.default_return_code = source.errors.MV_E_ABNORMAL_IMAGE
        if has_images:
            source.return_codes.append(source.errors.MV_OK)
    machine = capture_runtime.machines["1"]
    machine.camera.sdk_camera = source.camera
    machine.camera.capture_timeout_ms = 55
    recognize_frames = AsyncMock()
    monkeypatch.setattr(machine, "run_ocr_pipeline", recognize_frames)

    # 为零有效帧路径启用实际调试报告写入器。
    if not has_images:
        writer = CycleDebugReportWriter(tmp_path / "reports", max_cycles=2)
        request.addfinalizer(writer.close)
        machine.cycle_debug_writer = writer
        monkeypatch.setattr(machine.text_recognizer, "get_debug_thresholds", lambda: {})

    # 首轮经过真实 START、采集完成事件和机器结果处理。
    with caplog.at_level(logging.WARNING):
        await machine.process_event(RuntimeEvent(EventType.MACHINE_STARTED, "1"))
        first_cycle = machine.active_cycle
        await asyncio.wait_for(machine.camera.capture_workflow_task, 1)
    first_event = machine.queue.get_nowait()
    try:
        await machine.process_event(first_event)
    finally:
        machine.discard_event_payload(first_event)
        machine.queue.task_done()
    context = machine.cycle_contexts[first_cycle.cycle_id]
    if has_images:
        await asyncio.wait_for(context.recognition_task, 1)
    else:
        await asyncio.wait_for(context.failure_audit_task, 1)

    # 安全超时结束本轮采集，零图片只导致当前周期失败。
    expected_read_count = 6
    expected_bad_count = expected_read_count - int(has_images)
    expected_stop_reason = "capture_timeout"
    assert source.handle.MV_CC_GetImageBuffer.call_count == expected_read_count
    assert first_cycle.capture_summary["stop_reason"] == expected_stop_reason
    assert first_cycle.capture_summary["abnormal_image_count"] == expected_bad_count
    expected_packet_loss_frames = expected_bad_count if bad_frame_kind == "packet_loss" else 0
    assert first_cycle.capture_summary["packet_loss_frame_count"] == expected_packet_loss_frames
    assert first_cycle.capture_summary["lost_packet_count"] == expected_packet_loss_frames * 3
    assert first_cycle.capture_summary["resulting_frame_rate_fps"] == 98
    assert first_cycle.capture_summary["retained_frame_count"] == int(has_images)
    assert source.camera.abnormal_image_count == expected_bad_count
    assert source.camera.faulted is False
    assert machine.machine_failure_reason is None
    if has_images:
        recognize_frames.assert_awaited_once()
    else:
        assert first_cycle.state == CycleState.FAILED
        assert first_cycle.errors == ["本轮未采集到图像"]
        recognize_frames.assert_not_awaited()
        if bad_frame_kind == "packet_loss":
            audit = capture_runtime.database.abnormal_event_repo.list_events(cycle_id=first_cycle.cycle_id)[0]
            assert "接收帧数：6" in audit["detail"] and "丢包帧：6张，丢包：18个" in audit["detail"]

        # 零有效帧报告保留原因统计，图片目录为空。
        writer._executor.submit(lambda: None).result(timeout=3)
        writer.close()
        report_path, = (tmp_path / "reports").glob("*/report.json")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert report["status"] == "capture_failed"
        assert report["capture"]["packet_loss_frame_count"] == expected_packet_loss_frames
        assert report["capture"]["abnormal_image_count"] == expected_bad_count
        assert report["frames"] == []
        assert not list((report_path.parent / "frames").iterdir())

    # 真实 CLOSE 完成本轮现场复位，再让 SDK 持续返回正常图像。
    await machine.process_event(RuntimeEvent(EventType.MACHINE_CLOSED, "1"))
    assert machine.active_cycle_id is None
    source.default_return_code = source.errors.MV_OK
    await machine.process_event(RuntimeEvent(EventType.MACHINE_STARTED, "1"))
    second_cycle = machine.active_cycle
    assert second_cycle is not None
    assert second_cycle.cycle_id != first_cycle.cycle_id
    await asyncio.wait_for(machine.camera.capture_workflow_task, 1)

    # 第二轮统计不继承首轮坏帧，正常图像继续进入 OCR。
    second_event = machine.queue.get_nowait()
    try:
        await machine.process_event(second_event)
    finally:
        machine.discard_event_payload(second_event)
        machine.queue.task_done()
    second_context = machine.cycle_contexts[second_cycle.cycle_id]
    await asyncio.wait_for(second_context.recognition_task, 1)
    assert second_event.event_type == EventType.CAPTURE_COMPLETED
    assert second_cycle.capture_summary["abnormal_image_count"] == 0
    assert second_cycle.capture_summary["packet_loss_frame_count"] == 0
    assert second_cycle.capture_summary["lost_packet_count"] == 0
    assert second_cycle.capture_summary["retained_frame_count"] > 0
    assert source.camera.abnormal_image_count == expected_bad_count
    assert source.camera.faulted is False
    assert machine.machine_failure_reason is None
    assert source.handle.MV_CC_StartGrabbing.call_count == 2
    assert source.handle.MV_CC_StopGrabbing.call_count == 2

    # 只有首轮出现坏帧时记录一次汇总警告。
    warnings = [
        record for record in caplog.records
        if "本轮采集丢弃异常图像" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert warnings[0].cycle_id == first_cycle.cycle_id
    assert f"本轮采集丢弃异常图像：{expected_bad_count}张" in warnings[0].getMessage()


@pytest.mark.asyncio
@pytest.mark.parametrize("running", [True, False])
async def test_capture_sdk_errors(capture_runtime, running):
    machine = capture_runtime.machines["1"]
    await machine.handle_machine_start()
    cycle = machine.active_cycle
    if not running:
        cycle.state = CycleState.FAILED

    # 设备故障仍从机器事件入口进入，保留 SDK 原文和真实堆栈。
    cause = "GetImageBuffer 失败，SDK 错误码：0x80000007"
    event = RuntimeEvent(EventType.CAPTURE_FAILED, "1", cycle.cycle_id, cause, traceback_text="SDK 调用堆栈")
    await machine.process_event(event)
    task = machine.cycle_contexts[cycle.cycle_id].failure_audit_task
    if task:
        await task
    saved = capture_runtime.database.abnormal_event_repo.list_events()[0]
    assert saved["cycle_id"] == (cycle.cycle_id if running else None)
    assert cause in saved["reason"] and saved["detail"].count(cause) == 1 and "CAM1" in saved["detail"]
    assert saved["event_type"] == "CaptureFailed" and saved["event_id"] == event.event_id
    detail = capture_runtime.database.abnormal_event_repo.get_event(saved["abnormal_event_id"])
    assert detail["traceback_text"] == "SDK 调用堆栈"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_phase", ["settings", "first_read", "partial_read"])
async def test_capture_sdk_failure_reports_partial_ledger(
    capture_runtime, simulated_frame_source, monkeypatch, tmp_path, failure_phase,
):
    """SDK 故障保留错误事件、停拍账本和故障前实际放行的原图。"""
    machine = capture_runtime.machines["1"]
    source = simulated_frame_source
    machine.camera.sdk_camera = source.camera
    sdk_error_code = 0x80000004 if failure_phase == "settings" else 0x80000000
    if failure_phase == "settings":
        source.parameter_values["AcquisitionFrameRate"] = 80
        source.handle.MV_CC_SetFloatValue.side_effect = lambda name, value: sdk_error_code
    else:
        source.default_return_code = sdk_error_code
        if failure_phase == "partial_read":
            source.return_codes.extend([source.errors.MV_OK, source.errors.MV_OK])

    report_directory = tmp_path / "reports"
    writer = CycleDebugReportWriter(report_directory)
    machine.cycle_debug_writer = writer
    monkeypatch.setattr(machine.text_recognizer, "get_debug_thresholds", lambda: {})
    monkeypatch.setattr(
        text_recognizer_module, "analyze_no_text_frame",
        lambda image, **options: SimpleNamespace(excluded=True, to_dict=lambda: {"excluded": True}),
    )

    try:
        start_event = RuntimeEvent(EventType.MACHINE_STARTED, "1", received_monotonic=time.monotonic() - 0.5)
        await machine.handle_machine_start(start_event)
        cycle = machine.active_cycle
        context = machine.cycle_contexts[cycle.cycle_id]
        await asyncio.wait_for(context.capture_workflow_task, 1)
        event = machine.queue.get_nowait()
        try:
            await machine.process_event(event)
        finally:
            machine.discard_event_payload(event)
            machine.queue.task_done()

        expected_event = EventType.CAPTURE_SETTINGS_FAILED if failure_phase == "settings" else EventType.CAPTURE_FAILED
        assert event.event_type == expected_event
        assert f"0x{sdk_error_code:08X}" in event.payload
        assert cycle.state == CycleState.FAILED
        assert context.capture_task.take_failed_result() is None
        writer._executor.submit(lambda: None).result(timeout=3)
        report_path, = report_directory.glob("*/report.json")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert report["status"] == "capture_failed"
        assert report["capture_error"] == event.payload
        assert report["stop_reason"] == (
            "capture_settings_failed" if failure_phase == "settings" else "capture_failed"
        )
        assert report["timings"]["start_to_capture_end_ms"] > 0
        expected_count = int(failure_phase == "partial_read")
        assert report["capture"]["retained_frame_count"] == expected_count
        assert report["capture"]["cold_start_retained_frame_count"] == expected_count
        assert report["capture"]["cold_start_skipped_frame_count"] == expected_count
        assert (report["timings"]["start_to_first_frame_ms"] is not None) == bool(expected_count)
        assert [frame["frame_number"] for frame in report["frames"]] == ([1] if expected_count else [])
        assert len(list((report_path.parent / "frames").glob("*.bmp"))) == expected_count
    finally:
        writer.close()


@pytest.mark.asyncio
async def test_rejected_capture_task_reports_accepted_start(capture_runtime, monkeypatch, tmp_path):
    """START 受理后相机拒绝建立采集任务，保存零帧报告并继续抛出原始错误。"""
    machine = capture_runtime.machines["1"]
    start_capture = machine.camera.start_capture

    def make_camera_unavailable(*args, **kwargs):
        machine.camera.sdk_camera.faulted = True
        return start_capture(*args, **kwargs)

    monkeypatch.setattr(machine.camera, "start_capture", make_camera_unavailable)
    monkeypatch.setattr(machine.text_recognizer, "get_debug_thresholds", lambda: {})
    writer = CycleDebugReportWriter(tmp_path / "reports")
    machine.cycle_debug_writer = writer

    try:
        with pytest.raises(MvsError, match="相机不可用") as error:
            await machine.handle_machine_start()

        cycle = machine.active_cycle
        context = machine.cycle_contexts[cycle.cycle_id]
        assert not context.capture_result_pending
        assert context.capture_task is None
        assert context.frame_screening.cancelled
        assert not machine.camera.sdk_camera.capture_lock.locked()
        machine.camera.sdk_camera.start_grabbing.assert_not_called()
        writer._executor.submit(lambda: None).result(timeout=3)
        report_path, = (tmp_path / "reports").glob("*/report.json")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert report["status"] == report["stop_reason"] == "capture_failed"
        assert report["capture_error"] == str(error.value)
        assert report["capture"]["retained_frame_count"] == report["capture"]["cold_start_retained_frame_count"] == 0
        assert report["capture"]["cold_start_duration_ms"] == machine.machine_config.cold_start_duration_ms
        assert report["timings"]["capture_ms"] == 0
        assert report["timings"]["start_to_first_frame_ms"] is None
        assert report["frames"] == []
    finally:
        writer.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type", [EventType.CYCLE_TIMEOUT, EventType.OCR_TIMEOUT])
async def test_timeout_event_details(capture_runtime, event_type):
    machine = capture_runtime.machines["1"]
    await machine.handle_machine_start()
    cycle = machine.active_cycle
    cycle.capture_summary["received_frame_count"] = 13

    # 模拟实际超时事件并等待原有失败审计完成。
    event = RuntimeEvent(event_type, "1", cycle.cycle_id)
    await machine.process_event(event)
    task = machine.cycle_contexts[cycle.cycle_id].failure_audit_task
    if task:
        await task
    saved = capture_runtime.database.abnormal_event_repo.list_events(cycle_id=cycle.cycle_id)[0]
    assert saved["event_type"] == event_type.value and saved["event_id"] == event.event_id
    threshold = (
        machine.config.max_cycle_open_ms
        if event_type == EventType.CYCLE_TIMEOUT else machine.config.ocr_result_timeout_ms
    )
    assert f"超时阈值：{threshold} ms" in saved["detail"]
    assert "周期已耗时：" in saved["detail"] and "已接收帧数：13" in saved["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_states", [None, [True, False]], ids=["no_response", "short_response"])
async def test_invalid_io_read_restarts_start_and_close_debounce(capture_runtime, monkeypatch, invalid_states):
    # 用三路 DI 同时观察 START、CLOSE 和未变化通道。
    runtime = capture_runtime
    runtime.config = replace(
        runtime.config,
        io_machine_channels={"1": 0, "2": 1, "3": 2},
        di_debounce_ms=150,
        modbus_poll_interval_ms=1,
    )
    runtime.accepting_signals = True
    runtime.notify_io_status = Mock()
    observed_at = 0.0
    monkeypatch.setattr(system_runtime_module, "time", SimpleNamespace(
        monotonic=lambda: observed_at, monotonic_ns=lambda: round(observed_at * 1_000_000_000),
    ))
    samples = iter([
        (0.00, [False, True, False]),
        (0.01, [True, False, False]),
        (0.04, invalid_states),
        (0.20, [True, False, False]),
        (0.29, [True, False, False]),
        (0.36, [True, False, False]),
    ])

    async def read_inputs(**kwargs):
        nonlocal observed_at
        sample = next(samples, None)
        if sample is None:
            runtime.accepting_signals = False
            return None
        observed_at, states = sample
        return states

    runtime.modbus_client = SimpleNamespace(read_discrete_inputs=read_inputs, disconnect=AsyncMock())
    await asyncio.wait_for(runtime.listen_io(), 2)

    # 瞬断不触发断线，两个边沿从恢复首读起重新满足 150 ms 才入队。
    runtime.notify_io_status.assert_not_called()
    for machine_id, event_type in (("1", EventType.MACHINE_STARTED), ("2", EventType.MACHINE_CLOSED)):
        queue = runtime.machines[machine_id].queue
        event = queue.get_nowait()
        queue.task_done()
        assert event.event_type == event_type
        assert event.received_monotonic == 0.36
        assert queue.empty()
    assert runtime.machines["3"].queue.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("late_response", [False, True], ids=["still_offline", "late_recovery"])
async def test_io_disconnect_summary(capture_runtime, monkeypatch, late_response):
    runtime = capture_runtime
    runtime.config = replace(
        runtime.config, io_machine_channels={"1": 0, "2": 1, "3": 2},
        modbus_poll_interval_ms=1, modbus_reconnect_interval_ms=1,
    )
    runtime.accepting_signals = True
    await runtime.handle_io_states([False, False, False])

    # START 先进入队列，断线时机器尚未生成周期号。
    for machine_id in ("1", "2"):
        await runtime.publish_event(RuntimeEvent(EventType.MACHINE_STARTED, machine_id))

    samples = iter(
        [(500, None), (1030, [True, False, True]), (1180, [True, False, True])]
        if late_response else [(1000, None)]
    )
    elapsed_ms = 0
    origin_ns = time.monotonic_ns()

    async def read_inputs(**kwargs):
        nonlocal elapsed_ms
        sample = next(samples, None)
        if sample is None:
            runtime.accepting_signals = False
            return None
        elapsed_ms, states = sample
        return states

    with monkeypatch.context() as io_patch:
        io_patch.setattr(system_runtime_module, "time", SimpleNamespace(
            monotonic_ns=lambda: origin_ns + elapsed_ms * 1_000_000, monotonic=time.monotonic, time=time.time,
        ))
        runtime.modbus_client = SimpleNamespace(read_discrete_inputs=read_inputs, disconnect=AsyncMock())
        await asyncio.wait_for(runtime.listen_io(), 2)
    assert runtime.io_status == ("connected" if late_response else "disconnected")

    # 各机处理排在中断前的 START，再通过回执报告实际中止的周期。
    finished = []
    for machine in runtime.machines.values():
        machine.notify_cycle_finished = finished.append
        runtime.worker_tasks.append(asyncio.create_task(machine.listen_events()))
    await asyncio.wait_for(asyncio.gather(*runtime.io_audit_tasks), 3)
    await asyncio.wait_for(asyncio.gather(*(machine.queue.join() for machine in runtime.machines.values())), 3)
    repo = runtime.database.abnormal_event_repo
    interruption, = repo.list_events(system_only=True)
    assert interruption["reason"] == "IO 通信中断" and interruption["cycle_id"] is None
    states = {(cycle.machine_id, cycle.state) for cycle in finished}
    assert states == {("1", CycleState.FAILED), ("2", CycleState.FAILED)}
    for cycle in finished:
        assert f"机台 {cycle.machine_id}，周期 {cycle.cycle_id}" in interruption["detail"]
    assert "机台 3" not in interruption["detail"]

    # 跨线低电平只复位机台 2，机台 3 在失联前为低、恢复为高且未中止周期。
    assert runtime.machines["1"].waiting_cycle_reset and runtime.machines["3"].waiting_cycle_reset
    assert runtime.machines["2"].waiting_cycle_reset == (not late_response)
    if late_response:
        warning, = repo.list_events(machine_id="3")
        assert warning["reason"] == "IO 恢复时机台已运行，可能漏采，请核对"
    assert len(repo.list_events()) == (2 if late_response else 1)
