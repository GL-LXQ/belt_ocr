"""验证局部 OCR 故障的周期记录、暂停接收和合并告警。"""

import asyncio
import time
from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from src.config_util import AppConfig, MachineConfig
from src.database import initialize_database_schema
from src.enums import AbnormalHandlingStatus, CycleState, EventType, OCRState
from src.exceptions import OcrProcessError
from src.frequency_adapter import FrequencyAdapter
from src.models import Cycle, RuntimeEvent
from src.ocr_pipeline.ocr_subprocess import OcrProcess
from src.ocr_pipeline import ocr_worker_pool as pool_module
from src.runtime.machine_runtime import CycleContext, MachineRuntime
from src.runtime.runtime_host import RuntimeHost
from src.runtime.system_runtime import SystemRuntime
from src.runtime import system_runtime as runtime_module
from test_ocr_worker_recovery import ControlledWorker, wait_until


@pytest_asyncio.fixture
async def recovery_runtime(tmp_path):
    """创建共用真实数据库的三台机器，替换相机硬件操作。"""
    configuration = AppConfig(
        database_path=tmp_path / "runtime.db",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
    )
    initialize_database_schema(configuration.database_path)
    runtime = SystemRuntime(configuration)
    runtime.has_started = True
    runtime.accepting_signals = True

    # 每台机器保留真实周期处理与异常保存流程。
    for machine_id in ("1", "2", "3"):
        machine_configuration = MachineConfig(
            machine_id, f"机器{machine_id}", f"CAM{machine_id}", f"FREQ{machine_id}"
        )
        camera = SimpleNamespace(
            available=True,
            is_capturing=False,
            unfinished_capture_workflow_tasks=set(),
            inform_capture_workflow_stop=AsyncMock(),
            current_capture=None,
            stop=AsyncMock(),
        )
        machine = MachineRuntime(
            machine_configuration,
            configuration,
            camera,
            FrequencyAdapter(
                machine_configuration, configuration, runtime.publish_event
            ),
            runtime.text_recognizer,
            runtime.database,
            runtime.publish_event,
            None,
            runtime.handle_system_failure,
            runtime.state_changed,
            notify_machine_warning=Mock(),
        )
        runtime.machines[machine_id] = machine
    yield runtime

    # 等待本次中断的最终数量保存，避免后台任务跨测试保留。
    if runtime.ocr_interruption is not None:
        runtime.ocr_interruption.finished = True
        runtime.ocr_interruption.changed.set()
    await asyncio.gather(*tuple(runtime.ocr_interruption_tasks))
    runtime.database.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("timed_out", [False, True])
async def test_cycle_failure_is_saved_once_without_stopping_other_machines(
    recovery_runtime, timed_out
):
    """重复进程故障只写一次源周期异常，其他周期保持运行。"""
    runtime = recovery_runtime
    cycles = {}
    for machine_id, machine in runtime.machines.items():
        cycle = Cycle(
            cycle_id=f"cycle-{machine_id}",
            machine_id=machine_id,
            camera_serial=f"CAM{machine_id}",
            frequency_meter_serial=f"FREQ{machine_id}",
            capture_id=f"capture-{machine_id}",
            start_time="2026-10-24T00:00:00+00:00",
            capture_start_time=time.monotonic(),
            ocr_state=OCRState.RUNNING,
        )
        machine.cycle_contexts[cycle.cycle_id] = CycleContext(cycle)
        machine.active_cycle_id = cycle.cycle_id
        cycles[machine_id] = cycle

    # 故障回调重复到达时，原周期只执行一次失败收尾。
    error = OcrProcessError(
        "模型故障", machine_id="1", cycle_id="cycle-1",
        timed_out=timed_out, traceback_text="原始模型堆栈",
    )
    runtime.handle_worker_failure(error)
    runtime.handle_worker_failure(error)
    await asyncio.gather(*tuple(runtime.worker_failure_tasks))
    context = runtime.machines["1"].cycle_contexts["cycle-1"]
    if context.failure_audit_task is not None:
        await context.failure_audit_task
    await asyncio.sleep(0)

    # 源周期失败不会改变系统入口、其他周期或机器可用状态。
    assert cycles["1"].state == CycleState.FAILED
    assert cycles["1"].ocr_state == (
        OCRState.TIMED_OUT if timed_out else OCRState.FAILED
    )
    assert cycles["2"].state == cycles["3"].state == CycleState.RUNNING
    assert runtime.failure is None
    assert runtime.shutdown_task is None
    assert runtime.accepting_signals
    assert all(
        machine.machine_failure_reason is None for machine in runtime.machines.values()
    )
    events = runtime.database.abnormal_event_repo.list_events()
    assert len(events) == 1
    assert events[0]["cycle_id"] == "cycle-1"

    # 迟到成功结果不能覆盖已失败的周期，也不增加异常记录。
    await runtime.machines["1"].process_event(
        RuntimeEvent(EventType.OCR_COMPLETED, "1", "cycle-1", payload=None)
    )
    runtime.handle_worker_failure(error)
    assert cycles["1"].state == CycleState.FAILED
    assert len(runtime.database.abnormal_event_repo.list_events()) == 1


@pytest.mark.asyncio
async def test_paused_runtime_rejects_start_but_receives_close_and_resumes(
    recovery_runtime
):
    """全部 Worker 不可用时拒收 START，保留 CLOSE，恢复后可开始下一轮。"""
    runtime = recovery_runtime
    machine = runtime.machines["1"]
    runtime.update_ocr_availability(0)
    assert runtime.ocr_paused
    assert runtime.accepting_signals
    assert all(current.ocr_paused for current in runtime.machines.values())

    # START 入队后立即恢复，队列中的旧 START 仍必须跳过。
    await runtime.enqueue_machine_signal(EventType.MACHINE_STARTED, "1")
    runtime.update_ocr_availability(1)
    assert not runtime.ocr_paused
    start_event = machine.queue.get_nowait()
    await machine.process_event(start_event)
    machine.queue.task_done()
    await asyncio.gather(*tuple(runtime.ocr_interruption_tasks))
    assert not machine.cycle_contexts
    assert machine.waiting_cycle_reset
    machine.notify_machine_warning.assert_called_once()
    events = runtime.database.abnormal_event_repo.list_events()
    assert len(events) == 1
    assert "全部 OCR Worker 不可用" in events[0]["reason"]
    assert "机器 1：1" in events[0]["detail"]
    assert not machine.background_audit_tasks

    # 恢复后不补采仍处于高电平的启动，收到关闭后才能受理下一轮。
    assert machine.get_cycle_start_rejection_reason() == "waiting_reset"
    await runtime.enqueue_machine_signal(EventType.MACHINE_STARTED, "1")
    repeated_start = machine.queue.get_nowait()
    assert not machine.can_start_new_cycle(repeated_start)
    machine.queue.task_done()
    await runtime.enqueue_machine_signal(EventType.MACHINE_CLOSED, "1")
    close_event = machine.queue.get_nowait()
    await machine.process_event(close_event)
    machine.queue.task_done()
    await runtime.enqueue_machine_signal(EventType.MACHINE_STARTED, "1")
    next_start = machine.queue.get_nowait()
    assert machine.can_start_new_cycle(next_start)
    machine.queue.task_done()
    assert runtime.failure is None

    # 用户停止后到达的恢复通知不能重新开放新周期。
    runtime.update_ocr_availability(0)
    runtime.stop_requested.set()
    runtime.update_ocr_availability(1)
    assert runtime.ocr_paused


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_notification_count", [0, 1])
async def test_status_retry_restores_runtime_pause_without_duplicate_events(
    recovery_runtime, monkeypatch, failed_notification_count, tmp_path
):
    """暂停或恢复通知失败后，重试同步真实运行状态且不重复写中断事件。"""
    runtime = recovery_runtime
    workers = []
    allow_initialization = asyncio.Event()
    notification_failed = False

    def create_worker(config_path, **arguments):
        worker = ControlledWorker(config_path, **arguments)
        if workers:
            worker.allow_initialization = allow_initialization
        workers.append(worker)
        return worker

    def notify_availability(healthy_worker_count):
        nonlocal notification_failed
        if (
            healthy_worker_count == failed_notification_count
            and not notification_failed
        ):
            notification_failed = True
            raise RuntimeError("运行状态通知暂时失败")
        runtime.update_ocr_availability(healthy_worker_count)

    # 使用真实运行状态和异常保存流程，控制进程初始化与通知失败时机。
    monkeypatch.setattr(pool_module, "OcrProcess", create_worker)
    monkeypatch.setattr(pool_module, "AVAILABILITY_RETRY_SECONDS", (0.01,))
    worker_pool = pool_module.OcrWorkerPool(tmp_path / "ocr.yaml", 1)
    runtime.text_recognizer.ocr_pool = worker_pool
    worker_pool.set_failure_handler(runtime.handle_worker_failure)
    worker_pool.set_recovery_handlers(
        notify_availability, runtime.save_worker_failure
    )
    await worker_pool.initialize_async()
    try:
        workers[0].fail()
        await wait_until(lambda: runtime.ocr_paused)
        assert all(machine.ocr_paused for machine in runtime.machines.values())

        # 模型就绪后恢复通知可独立重试，进程仍保持可用。
        allow_initialization.set()
        await wait_until(lambda: not runtime.ocr_paused)
        await wait_until(lambda: worker_pool._availability_retry_task is None)
        assert notification_failed
        assert len(workers) == 2
        assert worker_pool._healthy_workers == {workers[1]}
        assert list(worker_pool._available) == [workers[1]]
        assert not workers[1].aborted
        assert not any(machine.ocr_paused for machine in runtime.machines.values())

        # 本次中断只保存一条异常，恢复通知重试不新增异常事件。
        await asyncio.gather(*tuple(runtime.ocr_interruption_tasks))
        events = runtime.database.abnormal_event_repo.list_events()
        assert len(events) == 1
        assert "全部 OCR Worker 不可用" in events[0]["reason"]
        assert runtime.failure is None
    finally:
        await worker_pool.close_async()


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_monitoring", [False, True])
async def test_interruption_keeps_all_counts_while_first_write_is_pending(
    recovery_runtime, monkeypatch, stop_monitoring
):
    """首次保存未完成时累计多机跳过数量，恢复或停止均保存最终结果。"""
    runtime = recovery_runtime
    save_started = asyncio.Event()
    allow_save = asyncio.Event()
    run_operation = runtime_module.run_blocking_operation

    async def delay_interruption_save(callback, *arguments, **keywords):
        if callback == runtime.database.save_abnormal_event:
            save_started.set()
            await allow_save.wait()
        return await run_operation(callback, *arguments, **keywords)

    monkeypatch.setattr(
        runtime_module, "run_blocking_operation", delay_interruption_save
    )
    runtime.update_ocr_availability(0)
    await asyncio.wait_for(save_started.wait(), 1)
    runtime.update_ocr_availability(0)

    # 多台机器到达 START，重复 START 不增加次数，CLOSE 后才累计下一轮。
    for machine_id in ("1", "1", "2", "3"):
        await runtime.enqueue_machine_signal(EventType.MACHINE_STARTED, machine_id)
    await runtime.enqueue_machine_signal(EventType.MACHINE_CLOSED, "1")
    await runtime.enqueue_machine_signal(EventType.MACHINE_STARTED, "1")
    assert runtime.ocr_interruption.skipped_cycles == {"1": 2, "2": 1, "3": 1}

    # 写入尚未完成时触发恢复或停止，旧 START 始终保持跳过标志。
    shutdown_task = None
    if stop_monitoring:
        runtime.request_stop()
        shutdown_task = asyncio.create_task(runtime.stop())
        await asyncio.sleep(0)
        assert not shutdown_task.done()
    else:
        runtime.update_ocr_availability(1)
        for machine in runtime.machines.values():
            while not machine.queue.empty():
                event = machine.queue.get_nowait()
                await machine.process_event(event)
                machine.queue.task_done()
            assert not machine.cycle_contexts
            assert machine.waiting_cycle_reset

    # 解除慢写入后，所有数量落在同一条异常中。
    allow_save.set()
    if shutdown_task is not None:
        await asyncio.wait_for(shutdown_task, 1)
    await asyncio.wait_for(
        asyncio.gather(*tuple(runtime.ocr_interruption_tasks)), 1
    )
    events = runtime.database.abnormal_event_repo.list_events()
    assert len(events) == 1
    assert events[0]["detail"] == "跳过周期数：机器 1：2；机器 2：1；机器 3：1"
    assert not runtime.ocr_interruption_tasks
    assert runtime.failure is None


@pytest.mark.asyncio
async def test_interruption_updates_existing_record_and_preserves_handling(
    recovery_runtime
):
    """没有 START 也立即记录中断，后续累计保留首次时间和人工处理状态。"""
    runtime = recovery_runtime
    runtime.update_ocr_availability(0)
    async with asyncio.timeout(1):
        while not runtime.database.abnormal_event_repo.list_events():
            await asyncio.sleep(0.01)
    original_event = runtime.database.abnormal_event_repo.list_events()[0]
    assert original_event["detail"] == "跳过周期数：机器 1：0；机器 2：0；机器 3：0"
    event_id = original_event["abnormal_event_id"]
    runtime.database.set_abnormal_event_handling(
        event_id, AbnormalHandlingStatus.HANDLED, time.time()
    )

    # 手动 START 入口同样固定跳过决定，并正常返回处理回执。
    machine = runtime.machines["2"]
    start_task = asyncio.create_task(runtime.handle_start("2"))
    await asyncio.sleep(0)
    assert not start_task.done()
    runtime.update_ocr_availability(1)
    listener = asyncio.create_task(machine.listen_events())
    try:
        await asyncio.wait_for(start_task, 1)
        assert machine.waiting_cycle_reset
        assert not machine.cycle_contexts
        await runtime.send_signal(EventType.MACHINE_CLOSED, "2")
        assert machine.can_start_new_cycle()
    finally:
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)

    # 后续写入只更新原记录，恢复不额外生成异常。
    await asyncio.gather(*tuple(runtime.ocr_interruption_tasks))
    events = runtime.database.abnormal_event_repo.list_events()
    assert len(events) == 1
    assert events[0]["abnormal_event_id"] == event_id
    assert events[0]["create_time"] == original_event["create_time"]
    assert events[0]["handling_status"] == AbnormalHandlingStatus.HANDLED.value
    assert "机器 2：1" in events[0]["detail"]


@pytest.mark.asyncio
async def test_successive_interruptions_keep_separate_counts(recovery_runtime):
    """连续两次中断分别记录，前次未 CLOSE 的重复启动不重复计算。"""
    runtime = recovery_runtime
    runtime.update_ocr_availability(0)
    await runtime.enqueue_machine_signal(EventType.MACHINE_STARTED, "1")
    runtime.update_ocr_availability(1)

    # 前次保存尚未开始就再次中断，各自保留自己的计数。
    runtime.update_ocr_availability(0)
    await runtime.enqueue_machine_signal(EventType.MACHINE_STARTED, "1")
    await runtime.enqueue_machine_signal(EventType.MACHINE_CLOSED, "1")
    await runtime.enqueue_machine_signal(EventType.MACHINE_STARTED, "1")
    await runtime.enqueue_machine_signal(EventType.MACHINE_STARTED, "2")
    runtime.update_ocr_availability(1)
    await asyncio.gather(*tuple(runtime.ocr_interruption_tasks))

    # 每次中断只有一条记录，当前恢复不会修改前次计数。
    events = runtime.database.abnormal_event_repo.list_events()
    assert len(events) == 2
    assert {event["detail"] for event in events} == {
        "跳过周期数：机器 1：1；机器 2：0；机器 3：0",
        "跳过周期数：机器 1：1；机器 2：1；机器 3：0",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("is_open", [False, True])
async def test_io_recovery_resets_skip_count_only_with_closed_level(
    recovery_runtime, is_open
):
    """IO 恢复的关闭电平允许累计下一轮，启动电平不重复累计。"""
    runtime = recovery_runtime
    machine = runtime.machines["1"]
    runtime.update_ocr_availability(0)
    await runtime.enqueue_machine_signal(EventType.MACHINE_STARTED, "1")
    await runtime.publish_event(RuntimeEvent(
        EventType.IO_BASELINE_RECEIVED, "1", payload=is_open
    ))
    await runtime.enqueue_machine_signal(EventType.MACHINE_STARTED, "1")
    runtime.update_ocr_availability(1)

    # 恢复后的旧信号仍按现场顺序复位或跳过，不创建采集周期。
    while not machine.queue.empty():
        event = machine.queue.get_nowait()
        await machine.process_event(event)
        machine.queue.task_done()
    await asyncio.gather(*tuple(runtime.ocr_interruption_tasks))
    assert not machine.cycle_contexts
    assert machine.waiting_cycle_reset
    events = runtime.database.abnormal_event_repo.list_events()
    assert len(events) == 1
    expected_count = 1 if is_open else 2
    assert f"机器 1：{expected_count}" in events[0]["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["进程故障", "重建失败"])
async def test_worker_failure_records_identity_and_actual_error(recovery_runtime, stage):
    """Worker 告警记录身份和真实错误，不关联虚构周期或累计重试次数。"""
    runtime = recovery_runtime
    error = OcrProcessError("模型文件无法加载", traceback_text="真实模型错误堆栈")
    await runtime.save_worker_failure(1, stage, error)
    events = runtime.database.abnormal_event_repo.list_events()
    assert len(events) == 1
    assert events[0]["reason"] == f"OCR Worker 2 {stage}"
    assert events[0]["detail"] == str(error)
    assert events[0]["cycle_id"] is None
    saved_event = runtime.database.abnormal_event_repo.get_event(
        events[0]["abnormal_event_id"]
    )
    assert saved_event["traceback_text"] == error.traceback_text


@pytest.mark.asyncio
async def test_failed_last_rebuild_finishes_queued_cycle_and_keeps_close(
    recovery_runtime, monkeypatch, tmp_path
):
    """最后一次重建失败后排队周期明确失败，暂停入口仍处理 CLOSE。"""
    runtime = recovery_runtime
    workers = []
    allow_initialization = asyncio.Event()

    def create_worker(config_path, **arguments):
        worker = ControlledWorker(config_path, **arguments)
        if workers:
            worker.allow_initialization = allow_initialization
            worker.initialize_error = RuntimeError("模型加载失败")
        workers.append(worker)
        return worker

    # 接入真实周期记录、排队和重建失败告警流程。
    monkeypatch.setattr(pool_module, "OcrProcess", create_worker)
    worker_pool = pool_module.OcrWorkerPool(tmp_path / "ocr.yaml", 1)
    runtime.text_recognizer.ocr_pool = worker_pool
    worker_pool.set_failure_handler(runtime.handle_worker_failure)
    worker_pool.set_recovery_handlers(
        runtime.update_ocr_availability, runtime.save_worker_failure
    )
    await worker_pool.initialize_async()
    cycle = Cycle(
        cycle_id="queued-cycle",
        machine_id="2",
        camera_serial="CAM2",
        frequency_meter_serial="FREQ2",
        capture_id="capture-2",
        start_time="2026-10-25T00:00:00+00:00",
        capture_start_time=time.monotonic(),
        capture_stop_time=time.monotonic(),
        ocr_state=OCRState.RUNNING,
    )
    machine = runtime.machines["2"]
    context = CycleContext(cycle)
    machine.cycle_contexts[cycle.cycle_id] = context
    monkeypatch.setattr(
        runtime.text_recognizer, "prepare_frames_for_ocr",
        Mock(return_value=((object(),), (object(),))),
    )
    listener = asyncio.create_task(machine.listen_events())
    try:
        async with worker_pool.acquire() as original_worker:
            context.recognition_task = asyncio.create_task(
                machine.run_ocr_pipeline(cycle, ())
            )
            context.recognition_task.add_done_callback(
                lambda task: machine.handle_recognition_task_finished(task, cycle.cycle_id)
            )
            original_worker.fail()
            await wait_until(lambda: runtime.ocr_paused and len(workers) == 2)
            assert not context.recognition_task.done()
            allow_initialization.set()
            await runtime.wait_until_idle(1)

        # 所有重建失败后维持暂停，排队周期只写一次失败。
        assert cycle.state == CycleState.FAILED
        assert runtime.ocr_paused
        assert not worker_pool._recovery_tasks
        events = runtime.database.abnormal_event_repo.list_events(cycle_id=cycle.cycle_id)
        assert len(events) == 1
        assert "全部 OCR Worker 不可用" in events[0]["detail"]
        failures = runtime.database.abnormal_event_repo.list_events()
        assert sum(event["reason"] == "OCR Worker 1 重建失败" for event in failures) == 1

        # 现场新周期跳过，关闭信号正常复位，不触发新重建。
        await runtime.send_signal(EventType.MACHINE_STARTED, "2")
        assert machine.waiting_cycle_reset
        await runtime.send_signal(EventType.MACHINE_CLOSED, "2")
        assert not machine.waiting_cycle_reset
        assert len(workers) == 2
        assert runtime.failure is None
    finally:
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)
        await worker_pool.close_async()


def test_runtime_snapshot_publishes_pause_changes(tmp_path):
    """只有暂停标志变化时也应发布快照，运行资源仍保持占用。"""
    host = RuntimeHost(tmp_path, lambda: {"machines": []})
    host.status = "running"
    host.publish_snapshot = Mock()
    host.receive_runtime_snapshot([], [], True)
    assert host.snapshot()["ocr_paused"] is True
    assert host.status == "running"
    host.receive_runtime_snapshot([], [], False)
    assert host.snapshot()["ocr_paused"] is False
    assert host.publish_snapshot.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("stopping", [False, True])
@pytest.mark.parametrize("callback_first", [False, True])
async def test_pipeline_process_exception_does_not_reenter_system_failure(
    recovery_runtime, monkeypatch, stopping, callback_first
):
    """停止前后两条故障处理路径先后到达，都只保存一次周期异常。"""
    runtime = recovery_runtime
    runtime.runtime_loop = asyncio.get_running_loop()
    runtime.stopping = stopping
    machine = runtime.machines["1"]
    cycle = Cycle(
        cycle_id="pipeline-cycle",
        machine_id="1",
        camera_serial="CAM1",
        frequency_meter_serial="FREQ1",
        capture_id="capture-1",
        start_time="2026-10-24T00:00:00+00:00",
        capture_start_time=time.monotonic(),
        ocr_state=OCRState.RUNNING,
    )
    machine.cycle_contexts[cycle.cycle_id] = CycleContext(cycle)
    machine.active_cycle_id = cycle.cycle_id

    # 替换图片准备和模型调用，保留机器主流程与完成回调。
    monkeypatch.setattr(
        runtime.text_recognizer, "prepare_frames_for_ocr",
        Mock(return_value=((object(),), (object(),))),
    )
    monkeypatch.setattr(
        runtime.text_recognizer, "request_ocr", lambda *arguments: nullcontext()
    )

    @asynccontextmanager
    async def acquire_worker():
        yield SimpleNamespace(process_id=100)

    async def fail_inference(*arguments):
        error = OcrProcessError(
            "模型执行失败", machine_id="1", cycle_id=cycle.cycle_id,
            traceback_text="模型执行原始堆栈",
        )
        if callback_first:
            runtime.handle_worker_failure(error)
            await asyncio.sleep(0)
        else:
            runtime.post_ocr_failure(error)
        raise error

    monkeypatch.setattr(
        runtime.text_recognizer, "acquire_ocr_access", acquire_worker
    )
    monkeypatch.setattr(
        runtime.text_recognizer, "recognize_qualified_frames_async", fail_inference
    )

    # 等待识别完成和原周期的失败记录保存。
    recognition_task = asyncio.create_task(machine.run_ocr_pipeline(cycle, ()))
    machine.cycle_contexts[cycle.cycle_id].recognition_task = recognition_task
    recognition_task.add_done_callback(
        lambda task: machine.handle_recognition_task_finished(task, cycle.cycle_id)
    )
    await asyncio.gather(recognition_task, return_exceptions=True)
    await asyncio.sleep(0)
    await asyncio.gather(*tuple(runtime.worker_failure_tasks))
    audit_task = machine.cycle_contexts[cycle.cycle_id].failure_audit_task
    if audit_task is not None:
        await audit_task
    assert cycle.state == CycleState.FAILED
    assert runtime.failure is None
    assert runtime.shutdown_task is None
    events = runtime.database.abnormal_event_repo.list_events()
    assert len(events) == 1
    assert events[0]["reason"] == "模型执行失败"
    saved_event = runtime.database.abnormal_event_repo.get_event(
        events[0]["abnormal_event_id"]
    )
    assert saved_event["traceback_text"] == "模型执行原始堆栈"
    if not callback_first:
        assert not recognition_task.cancelled()
        assert recognition_task.exception() is None
    machine.camera.inform_capture_workflow_stop.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("stopping", [False, True])
async def test_worker_failure_before_request_registration_finishes_cycle(
    recovery_runtime, monkeypatch, stopping, tmp_path
):
    """Worker 登记周期前退出时，识别流程仍结束当前周期并释放容量。"""
    runtime = recovery_runtime
    runtime.runtime_loop = asyncio.get_running_loop()
    runtime.stopping = stopping
    machine = runtime.machines["1"]
    cycle = Cycle(
        cycle_id="unregistered-cycle",
        machine_id="1",
        camera_serial="CAM1",
        frequency_meter_serial="FREQ1",
        capture_id="capture-1",
        start_time="2026-10-24T00:00:00+00:00",
        capture_start_time=time.monotonic(),
        capture_stop_time=time.monotonic(),
        ocr_state=OCRState.RUNNING,
    )
    context = CycleContext(cycle)
    machine.cycle_contexts[cycle.cycle_id] = context

    # 在真实请求入口登记周期前报告进程退出。
    process = OcrProcess(tmp_path / "ocr.yaml")
    process.on_failure = runtime.post_ocr_failure

    def fail_before_request_registration(worker, machine_id, cycle_id, timeout):
        worker._report_failure(OcrProcessError(
            "进程提前退出", phase="idle", traceback_text="进程退出原始堆栈"
        ))
        return worker.request(machine_id, cycle_id, timeout)

    @asynccontextmanager
    async def acquire_worker():
        yield process

    # 保留识别主流程和真实请求检查，仅替换图片准备和 Worker 获取。
    monkeypatch.setattr(
        runtime.text_recognizer, "prepare_frames_for_ocr",
        Mock(return_value=((object(),), (object(),))),
    )
    monkeypatch.setattr(
        runtime.text_recognizer, "acquire_ocr_access", acquire_worker
    )
    monkeypatch.setattr(
        runtime.text_recognizer, "request_ocr", fail_before_request_registration
    )
    recognition_task = asyncio.create_task(machine.run_ocr_pipeline(cycle, ()))
    context.recognition_task = recognition_task
    recognition_task.add_done_callback(
        lambda task: machine.handle_recognition_task_finished(task, cycle.cycle_id)
    )
    await recognition_task
    await runtime.wait_until_idle(1)

    # 周期保存自身身份，原进程故障对象不被改写。
    assert process.failure.cycle_id is None
    assert context.ocr_failure.cycle_id == cycle.cycle_id
    assert context.ocr_failure.machine_id == cycle.machine_id
    assert cycle.state == CycleState.FAILED
    assert cycle.ocr_state == OCRState.FAILED
    assert not machine.cycle_contexts
    assert runtime.failure is None
    assert runtime.shutdown_task is None
    events = runtime.database.abnormal_event_repo.list_events()
    assert len(events) == 1
    assert events[0]["cycle_id"] == cycle.cycle_id
    assert events[0]["reason"] == str(process.failure)
    saved_event = runtime.database.abnormal_event_repo.get_event(
        events[0]["abnormal_event_id"]
    )
    assert saved_event["traceback_text"] == "进程退出原始堆栈"


@pytest.mark.asyncio
@pytest.mark.parametrize("timed_out", [False, True])
async def test_worker_failure_during_stop_preserves_reason_and_finishes_drain(
    recovery_runtime, timed_out
):
    """停止期间的真实故障立即结束后台周期，不等待退出超时。"""
    runtime = recovery_runtime
    runtime.request_stop()
    runtime.stopping = True
    machine = runtime.machines["1"]
    cycle = Cycle(
        cycle_id="stopping-cycle",
        machine_id="1",
        camera_serial="CAM1",
        frequency_meter_serial="FREQ1",
        capture_id="capture-1",
        start_time="2026-10-24T00:00:00+00:00",
        capture_start_time=time.monotonic(),
        capture_stop_time=time.monotonic(),
        ocr_state=OCRState.RUNNING,
    )
    machine.cycle_contexts[cycle.cycle_id] = CycleContext(cycle)

    # 停止等待期间重复收到同一个进程故障。
    error = OcrProcessError(
        "停止期间 OCR 超时" if timed_out else "停止期间模型异常",
        machine_id="1", cycle_id=cycle.cycle_id,
        timed_out=timed_out, traceback_text="停止期间原始堆栈",
    )
    runtime.handle_worker_failure(error)
    runtime.handle_worker_failure(error)
    await runtime.wait_until_idle(1)

    # 原周期结束后容量和保存任务均释放，保留真实原因与超时状态。
    assert cycle.state == CycleState.FAILED
    assert cycle.ocr_state == (
        OCRState.TIMED_OUT if timed_out else OCRState.FAILED
    )
    assert not machine.cycle_contexts
    assert not runtime.worker_failure_tasks
    assert runtime.failure is None
    events = runtime.database.abnormal_event_repo.list_events()
    assert len(events) == 1
    assert events[0]["reason"] == str(error)
    saved_event = runtime.database.abnormal_event_repo.get_event(
        events[0]["abnormal_event_id"]
    )
    assert saved_event["traceback_text"] == error.traceback_text
