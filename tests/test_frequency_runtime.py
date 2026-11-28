"""验证 START、CLOSE 和频率证据在单机队列中的归属。"""

import asyncio
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import cv2
import numpy as np
import pytest

from src.config_util import MachineConfig
from src.enums import (
    CycleState,
    EventType,
    FrequencyMode,
    FrequencyState,
    MachineOverallStatus,
    OCRState,
    ProgressStage,
)
from src.evidence_storage import FREQUENCY_IMAGE_PATH
from src.frequency_adapter import FrequencyAdapter
from src.models import OCRResult, RuntimeEvent
from src.runtime.machine_runtime import MachineRuntime
from test_frequency_adapter import FrameVision, make_configuration, make_image


def make_machine(tmp_path, *, machine_id="machine-1", **overrides):
    """替换现场硬件，使用真实频率状态机和证据保存。"""
    # 保存真实事件与结果，模拟海康停拍。
    config = make_configuration(tmp_path, **overrides)
    posted_events = asyncio.Queue()
    camera = SimpleNamespace(
        available=True,
        is_capturing=False,
        inform_capture_workflow_stop=AsyncMock(),
        start_capture=Mock(),
        encode_image=Mock(),
        stop=AsyncMock(),
    )
    camera.start_capture.side_effect = lambda *arguments, **keywords: (None, asyncio.create_task(asyncio.sleep(0)))
    settings = MachineConfig(machine_id, "测试机台", "hik-1", "usb-1")

    # 模拟系统路由给现场信号附加的实时表屏快照。
    async def publish_event(event):
        if event.event_type in {EventType.FREQUENCY_BASELINE, EventType.FREQUENCY_TAIL_TIMEOUT}:
            event = replace(event, payload=adapter.snapshot())
        await posted_events.put(event)

    # 构建机台业务对象并接入测试视觉。
    adapter = FrequencyAdapter(settings, config, publish_event)
    adapter.vision = FrameVision()
    adapter.online = True
    machine = MachineRuntime(
        settings,
        config,
        camera,
        adapter,
        SimpleNamespace(has_pending_operation=Mock(return_value=False)),
        SimpleNamespace(save_abnormal_event=Mock(), write_cycle_record=Mock()),
        publish_event,
        None,
        Mock(),
        asyncio.Event(),
        notify_machine_warning=Mock(),
    )
    machine.initialized = True
    return machine, posted_events


async def send_signal(machine, event_type):
    """向机器发送附带表屏快照的现场信号。"""
    await machine.process_event(RuntimeEvent(
        event_type,
        machine.machine_config.machine_id,
        payload=machine.frequency_adapter.snapshot(),
    ))


async def send_images(machine, *markers):
    """依次送入帧，把确认读数交给同一台机器。"""
    for marker in markers:
        event = machine.frequency_adapter.process_frame(make_image(marker), time.monotonic())
        if event is not None:
            await machine.process_event(event)


def complete_ocr(machine, cycle):
    """在测试中提供已完成的 OCR 结果。"""
    context = machine.cycle_contexts[cycle.cycle_id]
    context.capture_result_pending = False
    cycle.ocr_state = OCRState.COMPLETED
    cycle.ocr_result = OCRResult((), (), ())
    return context


async def get_record(machine, context):
    """等待正式记录保存完成并读取参数。"""
    await context.result_storage_task
    machine.on_system_failure.assert_not_called()
    return machine.database.write_cycle_record.call_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("has_previous", "wave_after_close"),
    [(True, False), (False, False), (False, True)],
)
async def test_close_waits_for_stable_reading_with_ocr_already_complete(tmp_path, has_previous, wave_after_close):
    """CLOSE 立刻停拍，途中 OCR 完成也要等确认帧，随后提前结算。"""
    machine, _ = make_machine(tmp_path)
    await send_images(machine, 100)
    await send_signal(machine, EventType.MACHINE_STARTED)
    cycle = machine.active_cycle
    if has_previous:
        await send_images(machine, 255, 255, 110, 110)
    if not wave_after_close:
        await send_images(machine, 255, 255, 120)

    # 准备好文字结果，验证频率尾窗仍阻止正式保存。
    context = complete_ocr(machine, cycle)
    await send_signal(machine, EventType.MACHINE_CLOSED)
    machine.camera.inform_capture_workflow_stop.assert_awaited_once()
    assert machine.active_cycle is None
    assert cycle.frequency_state == FrequencyState.RUNNING
    assert context.result_storage_task is None
    assert machine.frequency_tail_cycle_id == cycle.cycle_id

    # CLOSE 后才出现的波浪也在同一个短尾窗内等待稳数。
    if wave_after_close:
        timeout_task = context.deadline_tasks[EventType.FREQUENCY_TAIL_TIMEOUT]
        await send_images(machine, 255, 255, 120)
        assert context.deadline_tasks[EventType.FREQUENCY_TAIL_TIMEOUT] is timeout_task
        assert context.result_storage_task is None

    # 下一帧确认数字，直接保存本轮及对应 JPEG。
    await send_images(machine, 120)
    record = await get_record(machine, context)
    assert cycle.frequency_state == FrequencyState.SUCCESS
    assert record.final_frequency_hz == 12
    assert [reading["value_hz"] for reading in record.measurement_frequencies] == ([11, 12] if has_previous else [12])
    assert record.frequency_image_path == FREQUENCY_IMAGE_PATH
    saved_image = cv2.imread(str(record.evidence_directory / FREQUENCY_IMAGE_PATH))
    assert np.all(saved_image == 120)
    assert machine.frequency_tail_cycle_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["new_start", "timeout", "stop", "io", "release"])
@pytest.mark.parametrize("has_previous", [True, False])
async def test_tail_cutoff_requires_review_and_preserves_reading_history(tmp_path, trigger, has_previous):
    """尾窗截断后转人工复核，旧稳数只留在明细。"""
    machine, posted_events = make_machine(tmp_path, close_tail_window_ms=30 if trigger == "timeout" else 1200)
    await send_images(machine, 100)
    await send_signal(machine, EventType.MACHINE_STARTED)
    cycle = machine.active_cycle
    if has_previous:
        await send_images(machine, 255, 255, 110, 110)
    await send_images(machine, 255, 255, 120)

    # 模拟重拨出数尚不稳定时关闭，再触发一种截断事件。
    context = complete_ocr(machine, cycle)
    await send_signal(machine, EventType.MACHINE_CLOSED)
    assert machine.frequency_tail_cycle_id == cycle.cycle_id
    await send_images(machine, 125)

    # 保存截断信号到达时的截图。直接释放资源时使用当时最新画面。
    if trigger == "release":
        await machine.release_resources("测试结束")
        machine.on_system_failure.assert_not_called()
        record = machine.database.write_cycle_record.call_args.args[0]
    else:
        if trigger == "timeout":
            cutoff = await asyncio.wait_for(posted_events.get(), timeout=1)
            assert cutoff.event_type == EventType.FREQUENCY_TAIL_TIMEOUT
        else:
            cutoff = RuntimeEvent(
                {
                    "new_start": EventType.MACHINE_STARTED,
                    "stop": EventType.SHUTDOWN,
                    "io": EventType.IO_INTERRUPTED,
                }[trigger],
                cycle.machine_id,
                payload=machine.frequency_adapter.snapshot(),
            )
        await send_images(machine, 126)
        await machine.process_event(cutoff)
        record = await get_record(machine, context)

    assert machine.frequency_tail_cycle_id is None
    assert cycle.frequency_state == FrequencyState.FAILED
    assert cycle.final_frequency is None
    assert "FREQUENCY_NO_VALID_MEASUREMENT" in cycle.errors
    assert record.final_frequency_hz is None
    assert [reading["value_hz"] for reading in record.measurement_frequencies] == ([11] if has_previous else [])
    assert record.needs_review and record.review_reason == "缺少频率"
    image = cv2.imread(str(record.evidence_directory / FREQUENCY_IMAGE_PATH))
    assert np.all(image == 125)
    if trigger != "new_start":
        return

    # 上一轮剩余稳数不可进入新周期。
    next_cycle = machine.active_cycle
    assert next_cycle.cycle_id != cycle.cycle_id
    await send_images(machine, 120, 120)
    assert next_cycle.measurement_frequencies == []
    await send_signal(machine, EventType.SHUTDOWN)
    await machine.release_resources("测试结束")


@pytest.mark.asyncio
@pytest.mark.parametrize("online", [True, False])
async def test_tail_release_filters_cached_image_and_warns_only_if_online(tmp_path, online):
    """直接释放尾窗时，上一轮旧图与离线设备的缓存图均不能进入证据。"""
    machine, _ = make_machine(tmp_path)
    await send_images(machine, 100)
    await send_signal(machine, EventType.MACHINE_STARTED)
    cycle = machine.active_cycle
    complete_ocr(machine, cycle)
    await send_signal(machine, EventType.MACHINE_CLOSED)
    assert machine.frequency_tail_cycle_id == cycle.cycle_id

    # 在线设备只剩旧图；离线设备虽有本轮缓存，释放时也必须通过快照取图。
    if not online:
        await send_images(machine, 130)
        machine.frequency_adapter.online = False
    await machine.release_resources("测试结束")
    record = machine.database.write_cycle_record.call_args.args[0]
    assert record.frequency_image_path is None and record.review_reason == "缺少频率"
    assert not (record.evidence_directory / FREQUENCY_IMAGE_PATH).exists()
    assert machine.notify_machine_warning.call_count == int(online)


@pytest.mark.asyncio
@pytest.mark.parametrize(("close_marker", "expected"), [(130, 13), (120, None), (254, None)])
async def test_close_without_wave_only_accepts_value_different_from_timed_baseline(tmp_path, close_marker, expected):
    """优先比较 CLOSE 当下的画面和期初基准，补读失败时等待新测量。"""
    machine, posted_events = make_machine(tmp_path, start_ignore_ms=10, close_tail_window_ms=30)
    await send_images(machine, 100)
    await send_signal(machine, EventType.MACHINE_STARTED)
    cycle = machine.active_cycle

    # 忽略启动噪音，等待定时任务拍下 12.0 的基准。
    await send_images(machine, 255, 255, 110, 120)
    baseline = await asyncio.wait_for(posted_events.get(), timeout=1)
    await send_images(machine, 142)
    await machine.process_event(baseline)

    # CLOSE 进入队列后的画面不能用于补读。
    context = complete_ocr(machine, cycle)
    await send_images(machine, close_marker)
    close_event = RuntimeEvent(
        EventType.MACHINE_CLOSED, cycle.machine_id, payload=machine.frequency_adapter.snapshot()
    )
    await send_images(machine, 155)
    await machine.process_event(close_event)
    if expected is None:
        assert machine.frequency_tail_cycle_id == cycle.cycle_id
        await send_images(machine, 155, 155)
        assert context.result_storage_task is None
        cutoff = await asyncio.wait_for(posted_events.get(), timeout=1)
        assert cutoff.event_type == EventType.FREQUENCY_TAIL_TIMEOUT
        await machine.process_event(cutoff)

    record = await get_record(machine, context)
    assert record.final_frequency_hz == expected
    assert record.needs_review is (expected is None)
    assert machine.frequency_tail_cycle_id is None
    image = cv2.imread(str(record.evidence_directory / FREQUENCY_IMAGE_PATH))
    assert np.all(image == (close_marker if expected is not None else 155))


@pytest.mark.asyncio
async def test_close_during_start_ignore_state_skips_tail(tmp_path):
    """即使稍后处理基准事件，也按 CLOSE 收到时的忽略状态结算。"""
    machine, posted_events = make_machine(tmp_path, start_ignore_ms=10)
    await send_images(machine, 100)
    await send_signal(machine, EventType.MACHINE_STARTED)
    cycle = machine.active_cycle
    await send_images(machine, 255, 255)

    # 基准任务已投递，表屏捕获 CLOSE 快照时机台尚未应用基准。
    baseline = await asyncio.wait_for(posted_events.get(), timeout=1)
    close_event = RuntimeEvent(
        EventType.MACHINE_CLOSED, cycle.machine_id, payload=machine.frequency_adapter.snapshot()
    )
    await machine.process_event(baseline)
    context = complete_ocr(machine, cycle)
    await machine.process_event(close_event)

    assert machine.frequency_tail_cycle_id is None
    assert EventType.FREQUENCY_TAIL_TIMEOUT not in context.deadline_tasks
    record = await get_record(machine, context)
    assert record.final_frequency_hz is None and record.review_reason == "缺少频率"


@pytest.mark.asyncio
async def test_queued_close_without_current_cycle_snapshot_skips_tail(tmp_path):
    """START 尚未处理时，随后收到的 CLOSE 无法取得本轮表屏状态。"""
    machine, _ = make_machine(tmp_path)
    await send_images(machine, 100)
    machine_id = machine.machine_config.machine_id
    start_event = RuntimeEvent(EventType.MACHINE_STARTED, machine_id, payload=machine.frequency_adapter.snapshot())
    await send_images(machine, 130)
    close_event = RuntimeEvent(EventType.MACHINE_CLOSED, machine_id, payload=machine.frequency_adapter.snapshot())

    await machine.process_event(start_event)
    context = complete_ocr(machine, machine.active_cycle)
    await machine.process_event(close_event)
    assert machine.frequency_tail_cycle_id is None
    record = await get_record(machine, context)
    assert record.final_frequency_hz is None and record.review_reason == "缺少频率"


@pytest.mark.asyncio
@pytest.mark.parametrize("extra_waves", [(), (255,)])
async def test_tail_accepts_reading_from_baseline_wave(tmp_path, extra_waves):
    """期初波浪已进入正式测量，CLOSE 后按时确认稳数即可结算。"""
    machine, _ = make_machine(tmp_path)
    await send_images(machine, 255)
    await send_signal(machine, EventType.MACHINE_STARTED)
    cycle = machine.active_cycle
    await send_images(machine, *extra_waves, 120)
    context = complete_ocr(machine, cycle)
    await send_signal(machine, EventType.MACHINE_CLOSED)
    assert machine.frequency_tail_cycle_id == cycle.cycle_id
    assert context.result_storage_task is None

    await send_images(machine, 120)
    assert machine.frequency_tail_cycle_id is None
    record = await get_record(machine, context)
    assert record.final_frequency_hz == 12
    assert [reading["value_hz"] for reading in record.measurement_frequencies] == [12]


@pytest.mark.asyncio
@pytest.mark.parametrize("measurement_pending", [True, False])
async def test_close_before_confirming_frame_uses_wave_state_at_signal_time(tmp_path, measurement_pending):
    """FIFO 积压时按 CLOSE 当时状态留尾窗，接收随后到达的正式稳数。"""
    machine, _ = make_machine(tmp_path)
    await send_images(machine, 100)
    await send_signal(machine, EventType.MACHINE_STARTED)
    cycle = machine.active_cycle
    if measurement_pending:
        await send_images(machine, 255, 255, 120)

    # 先收到 CLOSE，机器处理前采到了完整的稳数。
    close_event = RuntimeEvent(
        EventType.MACHINE_CLOSED, cycle.machine_id, payload=machine.frequency_adapter.snapshot()
    )
    if not measurement_pending:
        await send_images(machine, 255, 255, 120)
    reading = machine.frequency_adapter.process_frame(make_image(120), time.monotonic())
    context = complete_ocr(machine, cycle)
    await machine.process_event(close_event)
    assert cycle.frequency_state == FrequencyState.RUNNING
    assert cycle.capture_stop_time == close_event.received_monotonic
    machine.camera.inform_capture_workflow_stop.assert_awaited_once()
    await machine.process_event(reading)
    assert (await get_record(machine, context)).final_frequency_hz == 12


@pytest.mark.asyncio
async def test_same_value_across_cycles_and_remeasurement_are_new_results(tmp_path):
    """重复读数只要有新波浪就认收入本轮，重拨覆盖截图。"""
    machine, _ = make_machine(tmp_path)
    for cycle_number in range(2):
        await send_images(machine, 120)
        await send_signal(machine, EventType.MACHINE_STARTED)
        cycle = machine.active_cycle

        # 每次相同频率都在波浪后上报，重拨后继续等待下一波浪。
        await send_images(machine, 255, 255, 120, 120, 255, 255, 120, 120)
        assert [reading.value_hz for reading in cycle.measurement_frequencies] == [12, 12]
        if cycle_number:
            await send_images(machine, 255, 255, 127, 127)

        # 不开尾窗，使用本轮最后一条有效读数。
        context = complete_ocr(machine, cycle)
        await send_images(machine, 160)
        await send_signal(machine, EventType.MACHINE_CLOSED)
        assert machine.frequency_tail_cycle_id is None
        record = await get_record(machine, context)
        assert record.final_frequency_hz == (12.7 if cycle_number else 12)
        image = cv2.imread(str(record.evidence_directory / FREQUENCY_IMAGE_PATH))
        assert np.all(image == (127 if cycle_number else 120))


@pytest.mark.asyncio
async def test_black_screen_rejects_start_and_recovers_after_reset(tmp_path):
    """黑屏期间空闲无提示，拒收 START，复位并亮屏后恢复。"""
    machine, _ = make_machine(tmp_path)
    adapter = machine.frequency_adapter
    adapter.process_frame(make_image(0), time.monotonic() - adapter.black_screen_seconds)
    machine.notify_machine_warning.assert_not_called()
    for _ in range(2):
        await send_signal(machine, EventType.MACHINE_STARTED)
        assert machine.active_cycle is None
        assert machine.waiting_cycle_reset
        machine.camera.start_capture.assert_not_called()
        await send_signal(machine, EventType.MACHINE_CLOSED)

    # 两次黑屏拒收都有告警和审计。
    assert machine.notify_machine_warning.call_count == 2
    machine.notify_machine_warning.assert_called_with(machine.machine_config.machine_id, "频率仪已黑屏，请开启频率仪")
    await asyncio.gather(*machine.background_audit_tasks)
    assert machine.database.save_abnormal_event.call_count == 2

    # 亮屏后可重新启动，周期中途黑屏按缺频率结算。
    await send_images(machine, 120)
    await send_signal(machine, EventType.MACHINE_STARTED)
    cycle = machine.active_cycle
    assert cycle is not None
    await send_images(machine, 0)
    await asyncio.sleep(adapter.black_screen_seconds)
    close_event = RuntimeEvent(
        EventType.MACHINE_CLOSED, cycle.machine_id, payload=adapter.snapshot()
    )
    await send_images(machine, 140)
    context = complete_ocr(machine, cycle)
    await machine.process_event(close_event)
    assert machine.frequency_tail_cycle_id is None
    record = await get_record(machine, context)
    assert record.needs_review and record.review_reason == "缺少频率"
    image = cv2.imread(str(record.evidence_directory / FREQUENCY_IMAGE_PATH))
    assert np.all(image == 0)
    assert machine.notify_machine_warning.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("frequency_mode", [FrequencyMode.CAPTURE_ONLY, FrequencyMode.DISABLED])
@pytest.mark.parametrize("event_type", [EventType.CYCLE_TIMEOUT, EventType.IO_INTERRUPTED, EventType.SHUTDOWN])
async def test_frequency_bypass_interruption_cleans_up_without_recognition(tmp_path, frequency_mode, event_type):
    """超时、IO 中断和停机取消本轮，跳过识别且不留正式证据。"""
    machine, _ = make_machine(tmp_path, frequency_mode=frequency_mode, start_ignore_ms=1000)
    machine.notify_cycle_progress = Mock()
    adapter = machine.frequency_adapter
    adapter.start_cycle = Mock()
    adapter.finish_cycle = Mock()

    await machine.process_event(RuntimeEvent(EventType.MACHINE_STARTED, machine.machine_config.machine_id))
    cycle = machine.active_cycle
    await machine.process_event(RuntimeEvent(event_type, cycle.machine_id, cycle.cycle_id))
    await machine.release_resources("测试结束")

    assert cycle.state == CycleState.FAILED
    assert machine.active_cycle is None
    assert machine.frequency_tail_cycle_id is None
    assert not machine.cycle_contexts
    adapter.start_cycle.assert_not_called()
    adapter.finish_cycle.assert_not_called()
    machine.database.write_cycle_record.assert_not_called()
    machine.on_system_failure.assert_not_called()
    machine.notify_machine_warning.assert_not_called()
    if frequency_mode == FrequencyMode.DISABLED:
        assert cycle.frequency_state == FrequencyState.SKIPPED
        assert all(
            call.args[2] != ProgressStage.FREQUENCY_COLLECTION
            for call in machine.notify_cycle_progress.call_args_list
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["idle", "active", "tail"])
async def test_camera_disconnect_faults_only_its_machine_and_aborts_its_cycle(tmp_path, phase):
    """断线写异常、不落正式周期，其他机台独立工作。"""
    machine, _ = make_machine(tmp_path)
    neighbor, _ = make_machine(tmp_path, machine_id="machine-2")
    cycle = None
    if phase != "idle":
        await send_signal(machine, EventType.MACHINE_STARTED)
        cycle = machine.active_cycle
    if phase == "tail":
        await send_images(machine, 255, 255)
        await send_signal(machine, EventType.MACHINE_CLOSED)
    await send_signal(neighbor, EventType.MACHINE_STARTED)

    # 处理适配器投递的单机故障事件。
    await machine.process_event(RuntimeEvent(
        EventType.FREQUENCY_CAMERA_FAILED,
        machine.machine_config.machine_id,
        payload="频率 USB 摄像头断线",
    ))
    assert machine.overall_status == MachineOverallStatus.FAULT
    assert neighbor.overall_status == MachineOverallStatus.ONLINE
    assert neighbor.active_cycle.state == CycleState.RUNNING
    assert machine.active_cycle is None
    assert machine.frequency_tail_cycle_id is None
    if cycle is not None:
        assert cycle.state == CycleState.FAILED
        assert cycle.frequency_state == FrequencyState.FAILED

    # 周期中途断线后，复位前的 START 仍属于原故障周期。
    if phase == "active":
        assert machine.waiting_cycle_reset and machine.pending_reset_cycle_id == cycle.cycle_id
        await send_signal(machine, EventType.MACHINE_STARTED)
        assert machine.pending_reset_cycle_id == cycle.cycle_id
        assert not machine.background_audit_tasks
        await send_signal(machine, EventType.MACHINE_CLOSED)

    # 新一轮 START 单独登记漏采，同一轮重复 START 只记日志。
    await send_signal(machine, EventType.MACHINE_STARTED)
    await send_signal(machine, EventType.MACHINE_STARTED)
    assert machine.active_cycle is None
    await machine.release_resources("测试结束")
    machine.database.write_cycle_record.assert_not_called()
    reasons = [call.args[0] for call in machine.database.save_abnormal_event.call_args_list]
    assert sorted(reasons) == sorted(["频率 USB 摄像头断线", "机器处于故障状态，本次启动未采集"])
    machine.notify_machine_warning.assert_not_called()
    await send_signal(neighbor, EventType.SHUTDOWN)
    await neighbor.release_resources("测试结束")


@pytest.mark.asyncio
async def test_faulted_start_audit_failure_reaches_system(tmp_path):
    """故障拒收的写库任务由单机收尾，并按既有通道上报写入错误。"""
    machine, _ = make_machine(tmp_path)
    await machine.handle_machine_failure(None, "相机断线")
    error = OSError("审计写入失败")
    machine.database.save_abnormal_event.side_effect = error

    await send_signal(machine, EventType.MACHINE_STARTED)
    assert len(machine.background_audit_tasks) == 1
    await machine.release_resources("测试结束")
    assert not machine.background_audit_tasks
    machine.on_system_failure.assert_called_once_with(error)


@pytest.mark.asyncio
@pytest.mark.parametrize(("close_marker", "expected"), [(120, None), (130, 13)])
async def test_old_wave_sets_new_baseline_for_close_fallback(tmp_path, close_marker, expected):
    """截断尾窗后，旧波浪的稳数只用作新周期基准。"""
    machine, posted_events = make_machine(tmp_path, close_tail_window_ms=30)
    await send_images(machine, 100)
    await send_signal(machine, EventType.MACHINE_STARTED)
    old_context = complete_ocr(machine, machine.active_cycle)
    await send_signal(machine, EventType.MACHINE_CLOSED)
    assert machine.frequency_tail_cycle_id == old_context.cycle.cycle_id
    await send_images(machine, 255, 255)

    # CLOSE 后才出现的旧波浪仍在显示，此时受理新 START。
    await send_signal(machine, EventType.MACHINE_STARTED)
    new_cycle = machine.active_cycle
    assert machine.frequency_adapter.waiting_for_old_wave
    old_record = await get_record(machine, old_context)
    assert old_record.final_frequency_hz is None and old_record.review_reason == "缺少频率"
    await send_images(machine, 255, 255, 120, 254, 120)
    assert machine.frequency_adapter.baseline_value is None

    # 无效帧会打断连续计数。等旧值稳定后才有新基准。
    await send_images(machine, 120)
    assert new_cycle.measurement_frequencies == []
    assert machine.frequency_adapter.baseline_value == 12
    assert not machine.frequency_adapter.waiting_for_old_wave

    # CLOSE 可以补记相对基准变化的读数。
    context = complete_ocr(machine, new_cycle)
    await send_images(machine, close_marker)
    await send_signal(machine, EventType.MACHINE_CLOSED)
    if expected is None:
        assert machine.frequency_tail_cycle_id == new_cycle.cycle_id
        cutoff = await asyncio.wait_for(posted_events.get(), timeout=1)
        assert cutoff.event_type == EventType.FREQUENCY_TAIL_TIMEOUT
        await machine.process_event(cutoff)
    record = await get_record(machine, context)
    assert record.final_frequency_hz == expected
    assert record.needs_review is (expected is None)


@pytest.mark.asyncio
async def test_close_while_waiting_for_previous_wave_skips_tail(tmp_path):
    """本轮 CLOSE 到达时仍在等上一轮波浪出稳数，不留尾窗。"""
    machine, _ = make_machine(tmp_path)
    await send_images(machine, 100)
    await send_signal(machine, EventType.MACHINE_STARTED)
    old_context = complete_ocr(machine, machine.active_cycle)
    await send_images(machine, 255, 255)
    await send_signal(machine, EventType.MACHINE_CLOSED)
    await send_signal(machine, EventType.MACHINE_STARTED)
    assert (await get_record(machine, old_context)).needs_review

    # 等待处理 CLOSE 时，旧波浪的数字已经成为基准。
    cycle = machine.active_cycle
    context = complete_ocr(machine, cycle)
    close_event = RuntimeEvent(
        EventType.MACHINE_CLOSED, cycle.machine_id, payload=machine.frequency_adapter.snapshot()
    )
    await send_images(machine, 120, 120)
    assert machine.frequency_adapter.baseline_value == 12
    await machine.process_event(close_event)
    assert machine.frequency_tail_cycle_id is None
    assert EventType.FREQUENCY_TAIL_TIMEOUT not in context.deadline_tasks
    record = await get_record(machine, context)
    assert record.final_frequency_hz is None and record.review_reason == "缺少频率"


@pytest.mark.asyncio
async def test_new_wave_after_old_wave_has_disappeared_can_be_measured(tmp_path):
    """上轮尾窗中已出数时，新 START 后出现的独立波浪可以认数。"""
    machine, _ = make_machine(tmp_path)
    await send_images(machine, 100)
    await send_signal(machine, EventType.MACHINE_STARTED)
    old_context = complete_ocr(machine, machine.active_cycle)
    await send_images(machine, 255, 255, 120)
    await send_signal(machine, EventType.MACHINE_CLOSED)

    # START 时旧波浪已消失，新波浪不等待旧数字完全稳定。
    await send_signal(machine, EventType.MACHINE_STARTED)
    new_context = complete_ocr(machine, machine.active_cycle)
    assert (await get_record(machine, old_context)).needs_review
    await send_images(machine, 255, 255, 131, 131)
    await send_signal(machine, EventType.MACHINE_CLOSED)
    assert (await get_record(machine, new_context)).final_frequency_hz == 13.1


@pytest.mark.asyncio
@pytest.mark.parametrize(("read_delay", "expected"), [(0.8, 12), (1.0, 12), (1.3, None)])
async def test_delayed_close_uses_measurement_event_timestamp(tmp_path, read_delay, expected):
    """机器队列较忙时，读数归属仍由实际到达时间决定。"""
    machine, posted_events = make_machine(tmp_path, close_tail_window_ms=1000)
    await send_images(machine, 100)
    await send_signal(machine, EventType.MACHINE_STARTED)
    cycle = machine.active_cycle
    await send_images(machine, 255, 255, 120)

    # 两条事件先后到达，机器稍晚才处理 CLOSE。
    close_event = RuntimeEvent(
        EventType.MACHINE_CLOSED,
        cycle.machine_id,
        payload=machine.frequency_adapter.snapshot(),
        received_monotonic=int(time.monotonic()) - 2,
    )
    reading = machine.frequency_adapter.process_frame(make_image(120), time.monotonic())
    reading = replace(reading, received_monotonic=close_event.received_monotonic + read_delay)
    context = complete_ocr(machine, cycle)

    # 队列内按截止时间取舍，只有按时的稳数可以落盘。
    await machine.process_event(close_event)
    await machine.process_event(reading)
    if expected is None:
        await machine.process_event(await asyncio.wait_for(posted_events.get(), timeout=1))
    record = await get_record(machine, context)
    assert record.final_frequency_hz == expected


@pytest.mark.asyncio
async def test_close_without_baseline_requires_review_even_when_reading_is_valid(tmp_path):
    """期初画面无法认数时，单次 CLOSE 数字不能确认发生了新测量。"""
    machine, posted_events = make_machine(tmp_path, close_tail_window_ms=30)
    await send_images(machine, 254)
    await send_signal(machine, EventType.MACHINE_STARTED)

    # 直接出数，整轮未抓到测量波浪。
    context = complete_ocr(machine, machine.active_cycle)
    await send_images(machine, 130)
    await send_signal(machine, EventType.MACHINE_CLOSED)

    # 尾窗未收到新测量，转人工复核并保留窗末快照。
    assert machine.frequency_tail_cycle_id == context.cycle.cycle_id
    await send_images(machine, 135, 135)
    assert context.result_storage_task is None
    cutoff = await asyncio.wait_for(posted_events.get(), timeout=1)
    assert cutoff.event_type == EventType.FREQUENCY_TAIL_TIMEOUT
    await machine.process_event(cutoff)
    record = await get_record(machine, context)
    assert record.final_frequency_hz is None
    assert record.review_reason == "缺少频率"
    assert record.frequency_image_path == FREQUENCY_IMAGE_PATH
    image = cv2.imread(str(record.evidence_directory / FREQUENCY_IMAGE_PATH))
    assert np.all(image == 135)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rejection",
    ("stopping", "fault", "waiting_reset", "camera_unavailable", "camera_capturing", "capacity", "black_screen"),
)
async def test_rejected_start_leaves_previous_tail_open(tmp_path, rejection):
    """START 被拒收时，上一轮还能在原尾窗内收到稳数。"""
    # 让上一轮在 CLOSE 后等待最后一帧。
    capacity = 1 if rejection == "capacity" else 8
    machine, _ = make_machine(tmp_path, max_inflight_cycles=capacity)
    await send_images(machine, 100)
    await send_signal(machine, EventType.MACHINE_STARTED)
    old_cycle = machine.active_cycle
    old_context = complete_ocr(machine, old_cycle)
    await send_images(machine, 255, 255, 120)
    await send_signal(machine, EventType.MACHINE_CLOSED)
    assert machine.frequency_tail_cycle_id == old_cycle.cycle_id

    # 分别设置可能拒收 START 的机器状态。
    snapshot = machine.frequency_adapter.snapshot()
    if rejection == "stopping":
        machine.accepting_starts = False
    elif rejection == "fault":
        machine.machine_failure_reason = "机台故障"
    elif rejection == "waiting_reset":
        machine.waiting_cycle_reset = True
    elif rejection == "camera_unavailable":
        machine.camera.available = False
    elif rejection == "camera_capturing":
        machine.camera.is_capturing = True
    elif rejection == "black_screen":
        snapshot = replace(snapshot, is_black=True)

    # 拒收只影响本次 START，旧周期继续等待频率。
    await machine.process_event(RuntimeEvent(EventType.MACHINE_STARTED, old_cycle.machine_id, payload=snapshot))
    assert machine.active_cycle is None
    assert machine.frequency_tail_cycle_id == old_cycle.cycle_id
    assert old_cycle.frequency_state == FrequencyState.RUNNING
    assert machine.camera.start_capture.call_count == 1

    # 后续稳数依然归入上一轮。
    await send_images(machine, 120)
    assert (await get_record(machine, old_context)).final_frequency_hz == 12
    await asyncio.gather(*machine.background_audit_tasks)
