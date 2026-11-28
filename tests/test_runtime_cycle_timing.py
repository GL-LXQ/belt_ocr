"""验证现场 CLOSE 到下一轮真正可启动时的周期耗时日志。"""

import asyncio
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from src.camera import camera as camera_module
from src.camera.camera import Camera
from src.config_util import AppConfig, MachineConfig
from src.enums import CycleState, EventType, OCRState
from src.exceptions import MvsError
from src.frequency_adapter import FrequencyAdapter, FrequencyReading
from src.logging_config import RuntimeLogFormatter
from src.models import FrequencyMeasurement, OCRResult, RuntimeEvent
from src.runtime import machine_runtime as machine_runtime_module
from src.runtime.machine_runtime import MachineRuntime


class ControlledCamera:
    """提供真实采集锁和可暂停的 SDK 停流。"""

    def __init__(self, serial):
        # 登记设备状态和读帧记录。
        self.serial = serial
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

        # 登记取帧和停流的线程同步点。
        self.frame_received = threading.Event()
        self.stop_entered = threading.Event()
        self.allow_stop = threading.Event()
        self.allow_stop.set()

    def start_grabbing(self):
        """清除新一轮采集的线程同步状态。"""
        self.frame_received.clear()
        self.stop_entered.clear()

    def read_frame(self, stop_requested, timeout_ms):
        """返回带连续编号的独立测试帧。"""
        time.sleep(0.001)
        self.received_frame_count += 1
        self.frame_received.set()
        return SimpleNamespace(frame_number=self.received_frame_count)

    def stop_grabbing(self):
        """在受控等待结束后完成停流。"""
        self.stop_entered.set()
        assert self.allow_stop.wait(timeout=3)


@pytest_asyncio.fixture
async def timing_runtime(tmp_path, monkeypatch, caplog):
    """创建四台真实机器运行时和相机，替换 OCR 与结果保存。"""
    # 固定业务和相机计时，保留事件循环的真实时钟。
    clock = SimpleNamespace(current=time.monotonic())
    clock.monotonic = lambda: clock.current
    clock.time = time.time
    monkeypatch.setattr(machine_runtime_module, "time", clock)
    monkeypatch.setattr(camera_module, "time", clock)
    caplog.set_level(logging.INFO, logger=machine_runtime_module.__name__)

    # 登记后台任务的放行状态和系统停止状态。
    allow_recognition = asyncio.Event()
    allow_storage = asyncio.Event()
    is_system_stopping = Mock(return_value=False)
    machines = {}
    failures = []

    # OCR 就绪查询固定返回没有在途调用。
    recognizer = SimpleNamespace(has_pending_operation=Mock(return_value=False))

    async def publish_event(event):
        await machines[event.machine_id].queue.put(event)

    async def recognize_frames(cycle, frames):
        await allow_recognition.wait()

    async def save_result(cycle, record, evidence_frames):
        await allow_storage.wait()
        cycle.state = CycleState.COMMITTED

    # 创建四台机器共用的采集线程池和公共配置。
    configuration = AppConfig(
        database_path=tmp_path / "runtime.db",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        capture_timeout_ms=60000,
        max_inflight_cycles=3,
    )
    executor = ThreadPoolExecutor(max_workers=4)

    # 每台机器保留真实 START、CLOSE、停流与周期资源回收流程。
    for machine_number in range(1, 5):
        machine_id = str(machine_number)
        machine_configuration = MachineConfig(
            machine_id=machine_id,
            machine_name=f"机器{machine_id}",
            camera_serial=f"CAMERA{machine_id}",
            frequency_meter_serial=f"FREQUENCY{machine_id}",
        )
        camera = Camera(
            machine_id=machine_id,
            machine_name=machine_configuration.machine_name,
            camera_timeout_ms=1,
            publish_event=publish_event,
            on_system_failure=failures.append,
            capture_executor=executor,
            capture_timeout_ms=configuration.capture_timeout_ms,
        )
        camera.sdk_camera = ControlledCamera(machine_configuration.camera_serial)
        machine = MachineRuntime(
            machine_config=machine_configuration,
            config=configuration,
            camera=camera,
            frequency_adapter=FrequencyAdapter(
                machine_configuration, configuration, publish_event
            ),
            text_recognizer=recognizer,
            database=SimpleNamespace(save_abnormal_event=Mock()),
            publish_event=publish_event,
            notify_cycle_progress=None,
            on_system_failure=failures.append,
            state_changed=asyncio.Event(),
            is_system_stopping=is_system_stopping,
        )
        machine.run_ocr_pipeline = AsyncMock(side_effect=recognize_frames)
        machine.store_cycle_result = AsyncMock(side_effect=save_result)
        machine.initialized = True
        machines[machine_id] = machine

    try:
        yield SimpleNamespace(
            machines=machines,
            clock=clock,
            allow_recognition=allow_recognition,
            allow_storage=allow_storage,
            is_system_stopping=is_system_stopping,
            failures=failures,
        )
    finally:
        # 放行测试后台任务并停止新的启动处理。
        allow_recognition.set()
        allow_storage.set()
        is_system_stopping.return_value = True
        for machine in machines.values():
            machine.accepting_starts = False
            machine.camera.sdk_camera.allow_stop.set()

        # 回收全部采集、超时、识别和数据库模拟任务。
        await asyncio.wait_for(
            asyncio.gather(
                *(machine.release_resources("测试结束") for machine in machines.values())
            ),
            3,
        )
        executor.shutdown(wait=True)


async def start_received_cycle(machine, received_time):
    """通过真实 START 入口启动采集，并等待第一帧。"""
    # 清除旧轮通知并创建本轮 START 事件。
    machine.camera.sdk_camera.frame_received.clear()
    event = RuntimeEvent(
        EventType.MACHINE_STARTED,
        machine.machine_config.machine_id,
        received_monotonic=received_time,
    )

    # 启动本轮采集并等待相机返回第一帧。
    await machine.handle_machine_start(event)
    context = machine.cycle_contexts[machine.active_cycle_id]
    assert await asyncio.to_thread(machine.camera.sdk_camera.frame_received.wait, 1)
    return context


async def close_received_cycle(machine, context):
    """关闭现场并等待采集任务与原有完成回调。"""
    # 向本轮真实事件入口提交现场 CLOSE。
    workflow = context.capture_workflow_task
    await machine.process_event(
        RuntimeEvent(
            EventType.MACHINE_CLOSED,
            machine.machine_config.machine_id,
            context.cycle.cycle_id,
        )
    )

    # 等待所属相机采集流程和完成回调退出。
    await asyncio.wait_for(workflow, 1)
    await asyncio.sleep(0)


async def consume_capture_events(machine):
    """消费相机结果并启动受控 OCR 后台任务。"""
    while not machine.queue.empty():
        event = machine.queue.get_nowait()
        try:
            await machine.process_event(event)
        finally:
            machine.discard_event_payload(event)
            machine.queue.task_done()
    await asyncio.sleep(0)


async def finish_saved_cycle(machine, context):
    """通过正式保存任务的完成回调释放一个周期容量。"""
    # 丢弃已交付的相机载荷并等待原有超时取消回调。
    machine.discard_pending_events()
    await asyncio.sleep(0)
    context.cycle.state = CycleState.COMMITTED

    # 使用已完成保存任务触发真实资源释放回调。
    storage_task = asyncio.create_task(asyncio.sleep(0))
    context.result_storage_task = storage_task
    await storage_task
    machine.handle_result_storage_finished(storage_task, context.cycle.cycle_id)


def collect_duration_records(caplog):
    """取得新增的周期耗时日志。"""
    return [
        record
        for record in caplog.records
        if record.name == machine_runtime_module.__name__
        and record.getMessage().startswith("下一周期可启动，从本周期收到启动信号到下一周期就绪：")
    ]


def collect_completion_records(caplog):
    """取得周期资源全部释放后输出的结束日志。"""
    return [
        record for record in caplog.records
        if record.name == machine_runtime_module.__name__
        and record.getMessage().startswith("周期结束，结果：")
    ]


@pytest.mark.asyncio
async def test_normal_close_logs_received_start_duration_once(timing_runtime, caplog):
    """正常关闭后沿用 START 接收时间，仅记录一次 INFO。"""
    caplog.set_level(logging.DEBUG, logger=machine_runtime_module.__name__)
    machine = timing_runtime.machines["1"]
    received_time = timing_runtime.clock.current - 0.4
    context = await start_received_cycle(machine, received_time)
    workflow = context.capture_workflow_task
    timing_runtime.clock.current = received_time + 5.12

    # 接收有效模拟频率，正常关闭仍保留最终频率业务结果。
    measurement = FrequencyMeasurement(
        context.cycle.cycle_id, machine.machine_config.frequency_meter_serial, 17.12573
    )
    await machine.process_event(RuntimeEvent(
        EventType.FREQUENCY_MEASURED,
        "1",
        context.cycle.cycle_id,
        FrequencyReading(measurement),
    ))

    # 通过真实 CLOSE 停流，核对耗时与现有日志格式化结果。
    await close_received_cycle(machine, context)
    records = collect_duration_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert records[0].getMessage() == (
        "下一周期可启动，从本周期收到启动信号到下一周期就绪：5120ms "
        f"machine_id=1 cycle_id={context.cycle.cycle_id}"
    )
    formatted_message = RuntimeLogFormatter().format(records[0])
    expected_message = (
        f"【机1·{context.cycle.cycle_id[:8]}】"
        "下一周期可启动，从本周期收到启动信号到下一周期就绪：5120ms"
    )
    assert expected_message in formatted_message
    assert not machine.camera.is_capturing
    assert machine.active_cycle is None

    # 关闭受理和实际停流分别记录一次，顺序保持现场执行顺序。
    phase_records = [
        record for record in caplog.records
        if record.getMessage().startswith(("现场关闭已受理", "现场阶段结束"))
    ]
    assert len(phase_records) == 2
    phase_messages = [RuntimeLogFormatter().format(record) for record in phase_records]
    prefix = f"【机1·{context.cycle.cycle_id[:8]}】"
    assert f"{prefix}现场关闭已受理，方式：正常关闭" in phase_messages[0]
    assert f"{prefix}现场阶段结束，相机：已停止采集" in phase_messages[1]
    assert all(record.levelno == logging.INFO for record in phase_records)

    # 日志不输出模拟频率数值或重复采集统计。
    assert context.cycle.final_frequency is measurement
    assert "17.12573" not in caplog.text
    for removed_message in ("频率读数，第", "频率采集结束", "现场采集统计"):
        assert removed_message not in caplog.text

    # 重复 CLOSE 和后台完成通知不再输出耗时。
    await machine.end_onsite_phase()
    machine.handle_capture_workflow_finished(workflow, context.cycle.cycle_id)
    machine.handle_frame_screening_finished(context.cycle.cycle_id)
    machine.log_cycle_ready_duration()
    assert len(collect_duration_records(caplog)) == 1
    assert timing_runtime.failures == []


@pytest.mark.asyncio
@pytest.mark.parametrize("background_stage", ["recognition", "storage"])
async def test_ready_duration_does_not_wait_for_background_processing(
    timing_runtime, caplog, background_stage
):
    """OCR 或正式保存仍在等待时，现场可启动即记录耗时。"""
    machine = timing_runtime.machines["1"]
    context = await start_received_cycle(machine, timing_runtime.clock.current)

    # 正式保存场景预先交付 OCR 结果，保留真实结果任务创建流程。
    if background_stage == "storage":
        context.cycle.ocr_state = OCRState.COMPLETED
        context.cycle.ocr_result = OCRResult(
            recognized_lines=("12345678",),
            selected_frames=(),
            line_frame_ids=((),),
        )
    timing_runtime.clock.current += 2.5
    await close_received_cycle(machine, context)
    await consume_capture_events(machine)

    # 对应后台任务未结束，耗时已独立输出。
    background_task = (
        context.recognition_task
        if background_stage == "recognition"
        else context.result_storage_task
    )
    assert background_task is not None and not background_task.done()
    records = collect_duration_records(caplog)
    assert len(records) == 1
    assert "下一周期可启动，从本周期收到启动信号到下一周期就绪：2500ms" in records[0].getMessage()

    # 后台任务未完成时，下一周期已就绪但本周期尚未结束。
    assert collect_completion_records(caplog) == []
    timing_runtime.clock.current += 1.75
    if background_stage == "recognition":
        timing_runtime.allow_recognition.set()
        await background_task
        await asyncio.sleep(0)
        await finish_saved_cycle(machine, context)
    else:
        timing_runtime.allow_storage.set()
        await background_task
        await asyncio.sleep(0)

    # 全部资源释放后记录独立的总耗时，不修改已输出的就绪耗时。
    completion_records = collect_completion_records(caplog)
    assert len(completion_records) == 1
    assert completion_records[0].getMessage() == (
        "周期结束，结果：成功，总耗时：4250ms "
        f"machine_id=1 cycle_id={context.cycle.cycle_id}"
    )
    assert context.cycle.cycle_id not in machine.cycle_contexts
    assert collect_duration_records(caplog) == records


@pytest.mark.asyncio
@pytest.mark.parametrize("system_stops", [False, True])
async def test_close_waits_for_safe_stop_and_observes_system_stop(
    timing_runtime, caplog, system_stops
):
    """相机停流未返回时不计时，期间系统停止则不补记。"""
    machine = timing_runtime.machines["1"]
    context = await start_received_cycle(machine, timing_runtime.clock.current)
    camera = machine.camera.sdk_camera
    camera.allow_stop.clear()

    # 将 CLOSE 暂停在 SDK 停流内，确认采集锁仍被占用。
    close_task = asyncio.create_task(machine.end_onsite_phase())
    assert await asyncio.to_thread(camera.stop_entered.wait, 1)
    timing_runtime.clock.current += 3
    assert camera.capture_lock.locked()
    assert machine.active_cycle is context.cycle
    assert collect_duration_records(caplog) == []

    # 现场关闭已受理，但相机仍未实际停流，不输出现场阶段结束。
    messages = [record.getMessage() for record in caplog.records]
    assert sum(message.startswith("现场关闭已受理") for message in messages) == 1
    assert not any(message.startswith("现场阶段结束") for message in messages)

    # 放行实际停流，读取关闭等待期间发生的系统停止状态。
    timing_runtime.is_system_stopping.return_value = system_stops
    camera.allow_stop.set()
    await asyncio.wait_for(close_task, 1)
    assert not camera.capture_lock.locked()
    assert len(collect_duration_records(caplog)) == int(not system_stops)

    # SDK 停流完成之后才记录现场阶段结束。
    messages = [record.getMessage() for record in caplog.records]
    assert sum(message.startswith("现场阶段结束") for message in messages) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("log_level", [logging.INFO, logging.DEBUG])
@pytest.mark.parametrize("camera_faulted", [False, True])
async def test_onsite_close_reports_stop_success_only_for_healthy_camera(
    timing_runtime, caplog, log_level, camera_faulted
):
    """验证正常停流保留 INFO，已有相机故障时不误报成功。"""
    # 启动真实采集后设置当前相机已有的故障状态。
    caplog.set_level(log_level, logger=machine_runtime_module.__name__)
    machine = timing_runtime.machines["1"]
    context = await start_received_cycle(machine, timing_runtime.clock.current)
    sdk_camera = machine.camera.sdk_camera
    sdk_camera.faulted = camera_faulted
    capture_task = context.capture_task

    # 正常执行原有关闭、停流、结果交付和锁释放。
    await close_received_cycle(machine, context)
    assert sdk_camera.stop_entered.is_set()
    assert sdk_camera.faulted is camera_faulted
    assert not sdk_camera.capture_lock.locked()
    assert capture_task.lock_released and capture_task.capture_finished.is_set()
    assert machine.camera.current_capture is None
    assert machine.active_cycle_id is None
    assert timing_runtime.failures == []

    # 只有相机仍健康时才输出肯定的停止采集描述。
    phase_records = [
        record for record in caplog.records
        if record.getMessage().startswith("现场阶段结束")
    ]
    assert len(phase_records) == int(not camera_faulted)
    if phase_records:
        assert phase_records[0].levelno == logging.INFO
        message = RuntimeLogFormatter(detailed=True).format(phase_records[0])
        assert "现场阶段结束，相机：已停止采集" in message
        assert f"machine_id=1 cycle_id={context.cycle.cycle_id}" in message


@pytest.mark.asyncio
@pytest.mark.parametrize("log_level", [logging.INFO, logging.DEBUG])
@pytest.mark.parametrize("error_type", [MvsError, RuntimeError])
async def test_stop_grabbing_failure_keeps_error_and_does_not_log_stop_success(
    timing_runtime, monkeypatch, caplog, log_level, error_type
):
    """验证停流失败仍通知结束和释放采集锁，且不记录停流成功。"""
    # 在真实 SDK 停流调用处模拟已分类或未分类异常。
    caplog.set_level(log_level, logger=machine_runtime_module.__name__)
    caplog.set_level(log_level, logger=camera_module.__name__)
    machine = timing_runtime.machines["1"]
    context = await start_received_cycle(machine, timing_runtime.clock.current)
    sdk_camera = machine.camera.sdk_camera
    capture_task = context.capture_task
    workflow_task = context.capture_workflow_task
    stop_error = error_type("模拟停止取流失败")
    stop_grabbing = sdk_camera.stop_grabbing

    def fail_stop_grabbing():
        stop_grabbing()
        raise stop_error

    monkeypatch.setattr(sdk_camera, "stop_grabbing", fail_stop_grabbing)

    # 原有现场等待仍会返回，采集流程继续传播原故障。
    await asyncio.wait_for(machine.end_onsite_phase(), 1)
    if error_type is MvsError:
        await asyncio.wait_for(workflow_task, 1)
    else:
        with pytest.raises(RuntimeError) as raised_error:
            await asyncio.wait_for(workflow_task, 1)
        assert raised_error.value is stop_error
    await asyncio.sleep(0)

    # 停流异常仍标记相机故障、释放锁并发送原有结束通知。
    assert sdk_camera.faulted
    assert not sdk_camera.capture_lock.locked()
    assert capture_task.lock_released and capture_task.capture_finished.is_set()
    assert machine.camera.current_capture is None
    assert machine.active_cycle_id is None
    assert not machine.camera.available

    # 原始停流异常保留堆栈，不再产生肯定的停流成功描述。
    stop_records = [
        record for record in caplog.records
        if record.getMessage().startswith("相机停止取流失败")
    ]
    assert len(stop_records) == 1
    assert stop_records[0].levelno == logging.ERROR
    assert stop_records[0].exc_info[1] is stop_error
    assert not any(
        "相机：已停止采集" in record.getMessage() for record in caplog.records
    )

    # 已分类错误交付原始失败事件，其他错误继续上报系统故障。
    if error_type is MvsError:
        event = machine.queue.get_nowait()
        assert event.event_type == EventType.CAPTURE_FAILED
        assert event.machine_id == "1" and event.cycle_id == context.cycle.cycle_id
        assert event.payload == str(stop_error)
        assert "MvsError: 模拟停止取流失败" in event.traceback_text
        machine.discard_event_payload(event)
        machine.queue.task_done()
        assert timing_runtime.failures == []
    else:
        assert stop_error in timing_runtime.failures
        assert machine.queue.empty()


@pytest.mark.asyncio
async def test_capacity_recovery_logs_waiting_cycle_once(timing_runtime, caplog):
    """后台容量已满时继续计时，旧周期保存完成后输出所属周期。"""
    machine = timing_runtime.machines["1"]
    machine.config = replace(machine.config, max_inflight_cycles=2)
    previous_context = await start_received_cycle(machine, timing_runtime.clock.current)
    await close_received_cycle(machine, previous_context)
    caplog.clear()

    # 第二轮正常关闭后，两轮后台均未释放，不能提前记录。
    context = await start_received_cycle(machine, timing_runtime.clock.current)
    timing_runtime.clock.current += 4
    await close_received_cycle(machine, context)
    assert len(machine.cycle_contexts) == 2
    assert not machine.waiting_cycle_reset
    assert collect_duration_records(caplog) == []

    # 第一轮完成保存并释放容量后，第二轮输出包含等待时间的耗时。
    timing_runtime.clock.current += 1.25
    await finish_saved_cycle(machine, previous_context)
    records = collect_duration_records(caplog)
    assert len(records) == 1
    assert records[0].getMessage() == (
        "下一周期可启动，从本周期收到启动信号到下一周期就绪：5250ms "
        f"machine_id=1 cycle_id={context.cycle.cycle_id}"
    )
    machine.release_finished_cycle(previous_context.cycle.cycle_id)
    machine.handle_frame_screening_finished(context.cycle.cycle_id)
    assert len(collect_duration_records(caplog)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reset_source", ["close", "baseline"])
async def test_removed_cycle_keeps_timing_until_reset_recovers(
    timing_runtime, caplog, reset_source
):
    """上下文先释放时保留旧周期起点，现场复位后再输出耗时。"""
    machine = timing_runtime.machines["1"]
    machine.config = replace(machine.config, max_inflight_cycles=1)
    context = await start_received_cycle(machine, timing_runtime.clock.current)
    timing_runtime.clock.current += 1
    await close_received_cycle(machine, context)

    # 容量拒收新的 START 后，正常保存释放上下文仍需等待复位。
    await machine.handle_machine_start()
    assert machine.waiting_cycle_reset
    await finish_saved_cycle(machine, context)
    assert context.cycle.cycle_id not in machine.cycle_contexts
    assert collect_duration_records(caplog) == []

    # 周期已经结束，但现场尚未复位时不能记录下一周期就绪。
    completion_records = collect_completion_records(caplog)
    assert len(completion_records) == 1
    assert completion_records[0].getMessage() == (
        "周期结束，结果：成功，总耗时：1000ms "
        f"machine_id=1 cycle_id={context.cycle.cycle_id}"
    )

    # 使用真实 CLOSE 或 CLOSED 基线恢复现场启动条件。
    timing_runtime.clock.current += 2
    if reset_source == "close":
        await machine.end_onsite_phase()
    else:
        machine.apply_io_baseline(False)
    records = collect_duration_records(caplog)
    assert len(records) == 1
    assert records[0].getMessage() == (
        "下一周期可启动，从本周期收到启动信号到下一周期就绪：3000ms "
        f"machine_id=1 cycle_id={context.cycle.cycle_id}"
    )
    assert collect_completion_records(caplog) == completion_records


@pytest.mark.asyncio
async def test_four_machines_keep_consecutive_cycle_time_and_identity(
    timing_runtime, caplog
):
    """四机连续两轮各自保留开始时间，旧回调不影响新周期。"""
    expected_messages = []
    all_contexts = []
    for round_number in range(2):
        # 并发启动四台相机，每台机器使用独立的 START 接收时间。
        started_contexts = await asyncio.gather(
            *(
                start_received_cycle(
                    machine, timing_runtime.clock.current - machine_number / 10
                )
                for machine_number, machine in enumerate(
                    timing_runtime.machines.values(), start=1
                )
            )
        )
        all_contexts.extend(started_contexts)
        timing_runtime.clock.current += 2 + round_number

        # 并发关闭现场，按每台机器和每轮的原始起点计算预期日志。
        for context in started_contexts:
            duration_ms = (
                timing_runtime.clock.current - context.cycle.capture_start_time
            ) * 1000
            expected_messages.append(
                f"下一周期可启动，从本周期收到启动信号到下一周期就绪：{duration_ms:.0f}ms "
                f"machine_id={context.cycle.machine_id} "
                f"cycle_id={context.cycle.cycle_id}"
            )
        await asyncio.gather(
            *(
                close_received_cycle(
                    timing_runtime.machines[context.cycle.machine_id], context
                )
                for context in started_contexts
            )
        )

        # 重复旧周期的完成通知，保留已输出日志的数量与归属。
        for context in started_contexts:
            machine = timing_runtime.machines[context.cycle.machine_id]
            machine.handle_frame_screening_finished(context.cycle.cycle_id)
        assert len(collect_duration_records(caplog)) == len(expected_messages)
    actual_messages = [
        record.getMessage() for record in collect_duration_records(caplog)
    ]
    assert sorted(actual_messages) == sorted(expected_messages)

    # 交错完成新旧周期保存，各轮总耗时沿用对应的 START 起点。
    expected_completion_messages = []
    for context in reversed(all_contexts):
        timing_runtime.clock.current += 0.75
        duration_ms = (
            timing_runtime.clock.current - context.cycle.capture_start_time
        ) * 1000
        expected_completion_messages.append(
            f"周期结束，结果：成功，总耗时：{duration_ms:.0f}ms "
            f"machine_id={context.cycle.machine_id} cycle_id={context.cycle.cycle_id}"
        )
        machine = timing_runtime.machines[context.cycle.machine_id]
        await finish_saved_cycle(machine, context)

    # 重复旧周期释放不补记结束日志，也不修改下一周期就绪日志。
    for context in all_contexts:
        machine = timing_runtime.machines[context.cycle.machine_id]
        machine.release_finished_cycle(context.cycle.cycle_id)
    completion_records = collect_completion_records(caplog)
    assert len(completion_records) == 8
    assert all(record.levelno == logging.INFO for record in completion_records)
    assert sorted(record.getMessage() for record in completion_records) == sorted(
        expected_completion_messages
    )
    assert sorted(
        record.getMessage() for record in collect_duration_records(caplog)
    ) == sorted(expected_messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_reason", ["failure", "interrupted", "shutdown"])
async def test_abnormal_or_shutdown_cycle_does_not_log_ready_duration(
    timing_runtime, caplog, stop_reason
):
    """机器故障、异常关闭和资源释放均不输出正常就绪耗时。"""
    machine = timing_runtime.machines["1"]
    context = await start_received_cycle(machine, timing_runtime.clock.current)
    timing_runtime.clock.current += 4

    # 分别执行机器故障、现场中断和监测资源释放。
    if stop_reason == "failure":
        await machine.handle_machine_failure(context.cycle, "测试相机故障")
        assert machine.get_cycle_start_rejection_reason() == "active_cycle"
        await machine.handle_machine_start()
        assert not machine.background_audit_tasks
    elif stop_reason == "interrupted":
        await machine.end_onsite_phase(interrupted=True)
    else:
        await machine.release_resources("监测停止")

    # 后续复位和旧周期完成通知也不能补记成功耗时。
    machine.machine_failure_reason = None
    machine.apply_io_baseline(False)
    machine.handle_frame_screening_finished(context.cycle.cycle_id)
    machine.log_cycle_ready_duration()
    assert collect_duration_records(caplog) == []


@pytest.mark.asyncio
async def test_io_interruption_cancels_timing_waiting_for_capacity(
    timing_runtime, caplog
):
    """正常 CLOSE 后等待容量期间发生 IO 中断，复位后不补记。"""
    machine = timing_runtime.machines["1"]
    machine.config = replace(machine.config, max_inflight_cycles=1)
    context = await start_received_cycle(machine, timing_runtime.clock.current)
    await close_received_cycle(machine, context)
    assert collect_duration_records(caplog) == []

    # 无现场活动周期时接收 IO 中断，再完成后台保存和基线恢复。
    await machine.process_event(RuntimeEvent(EventType.IO_INTERRUPTED, "1"))
    timing_runtime.clock.current += 4
    await finish_saved_cycle(machine, context)
    machine.apply_io_baseline(False)
    machine.log_cycle_ready_duration()
    assert collect_duration_records(caplog) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resource_guard",
    ["operation", "task_reference", "payload", "deadline", "screening"],
)
async def test_total_duration_waits_for_resource_release_and_finished_callback(
    timing_runtime, caplog, resource_guard
):
    """验证所有释放条件恢复并完成周期通知后才记录总耗时。"""
    # 完成真实采集和现场关闭，保留尚未消费的采集载荷。
    machine = timing_runtime.machines["1"]
    start_time = timing_runtime.clock.current
    context = await start_received_cycle(machine, start_time)
    timing_runtime.clock.current = start_time + 1
    await close_received_cycle(machine, context)
    cycle_id = context.cycle.cycle_id

    # 为已完成的周期保留一个真实释放条件。
    if resource_guard == "operation":
        machine.text_recognizer.has_pending_operation.return_value = True
    elif resource_guard in {"task_reference", "deadline"}:
        completed_task = asyncio.create_task(asyncio.sleep(0))
        await completed_task
        if resource_guard == "task_reference":
            context.recognition_task = completed_task
        else:
            context.deadline_tasks[EventType.OCR_TIMEOUT] = completed_task
    elif resource_guard == "payload":
        context.ocr_result_pending = True
    else:
        screening = SimpleNamespace(
            completion=asyncio.get_running_loop().create_future()
        )
        context.frame_screening = screening
        machine.frame_screening_worker = SimpleNamespace(
            release_context=Mock(), close=Mock()
        )

    # 终态和采集载荷已清理，剩余条件仍阻止周期结束日志。
    context.cycle.state = CycleState.COMMITTED
    machine.discard_pending_events()
    timing_runtime.clock.current = start_time + 3
    machine.release_finished_cycle(cycle_id)
    assert cycle_id in machine.cycle_contexts
    assert collect_completion_records(caplog) == []

    # 周期通知在资源释放后执行，并推进原日志输出前的计时终点。
    finished_cycles = []

    def notify_cycle_finished(cycle):
        assert cycle_id not in machine.cycle_contexts
        assert cycle.ocr_result is None
        assert collect_completion_records(caplog) == []
        timing_runtime.clock.current += 0.02
        finished_cycles.append(cycle)

    machine.notify_cycle_finished = notify_cycle_finished
    timing_runtime.clock.current = start_time + 4

    # 通过原有完成回调恢复各类资源条件。
    if resource_guard == "operation":
        machine.text_recognizer.has_pending_operation.return_value = False
        machine.handle_frame_screening_finished(cycle_id)
    elif resource_guard == "task_reference":
        machine.handle_recognition_task_finished(completed_task, cycle_id)
    elif resource_guard == "payload":
        machine.discard_event_payload(
            RuntimeEvent(EventType.OCR_COMPLETED, "1", cycle_id)
        )
    elif resource_guard == "deadline":
        machine.handle_deadline_finished(
            completed_task,
            cycle_id,
            EventType.OCR_TIMEOUT,
        )
    else:
        screening.completion.set_result(None)
        machine.handle_frame_screening_finished(cycle_id)
        machine.frame_screening_worker.release_context.assert_called_once_with(
            screening
        )

    # 总耗时包含通知回调的20ms，重复释放只保留原有一条 INFO。
    machine.release_finished_cycle(cycle_id)
    machine.handle_frame_screening_finished(cycle_id)
    records = collect_completion_records(caplog)
    assert len(records) == 1 and records[0].levelno == logging.INFO
    assert records[0].getMessage() == (
        f"周期结束，结果：成功，总耗时：4020ms machine_id=1 cycle_id={cycle_id}"
    )
    assert finished_cycles == [context.cycle]


@pytest.mark.asyncio
async def test_failed_cycle_total_duration_is_logged_after_audit_and_payload_release(
    timing_runtime, caplog
):
    """验证失败审计完成且图片载荷释放后，原周期仅记录一次失败总耗时。"""
    # 正常关闭后触发原有失败处理，图片载荷继续保留。
    machine = timing_runtime.machines["1"]
    start_time = timing_runtime.clock.current
    context = await start_received_cycle(machine, start_time)
    timing_runtime.clock.current = start_time + 1
    await close_received_cycle(machine, context)
    await machine.handle_cycle_failure(context.cycle, "测试周期失败")
    audit_task = context.failure_audit_task
    await audit_task
    await asyncio.sleep(0)

    # 审计回调已结束，但未消费的采集载荷阻止资源释放。
    assert context.cycle.state == CycleState.FAILED
    assert context.failure_audit_task is None and context.capture_result_pending
    assert context.cycle.cycle_id in machine.cycle_contexts
    assert collect_completion_records(caplog) == []

    # 丢弃真实采集结果后，释放入口记录从本轮 START 开始的总耗时。
    timing_runtime.clock.current = start_time + 6.25
    machine.discard_pending_events()
    machine.release_finished_cycle(context.cycle.cycle_id)
    machine.handle_failure_audit_finished(audit_task, context.cycle, None)
    records = collect_completion_records(caplog)
    assert len(records) == 1 and records[0].levelno == logging.INFO
    assert records[0].getMessage() == (
        "周期结束，结果：失败，总耗时：6250ms "
        f"machine_id=1 cycle_id={context.cycle.cycle_id}"
    )
    assert context.cycle.cycle_id not in machine.cycle_contexts
