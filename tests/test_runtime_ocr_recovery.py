"""验证局部 OCR 故障的周期记录、暂停接收和合并告警。"""

import asyncio
import time
from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.config_util import AppConfig, MachineConfig
from src.database import initialize_database_schema
from src.enums import AbnormalHandlingStatus, CycleState, EventType, OCRState
from src.exceptions import OcrProcessError
from src.frequency_adapter import FrequencyAdapter
from src.models import Cycle, RuntimeEvent
from src.runtime.machine_runtime import CycleContext, MachineRuntime
from src.runtime.runtime_host import RuntimeHost
from src.runtime.system_runtime import SystemRuntime


@pytest.fixture
def recovery_runtime(tmp_path):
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
            inform_capture_workflow_stop=AsyncMock(),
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
    return runtime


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

    # 现场启动仍按 FIFO 进入机器流程，并明确记录本次没有采集。
    await runtime.enqueue_machine_signal(EventType.MACHINE_STARTED, "1")
    start_event = machine.queue.get_nowait()
    await machine.process_event(start_event)
    machine.queue.task_done()
    await asyncio.gather(*tuple(machine.background_audit_tasks))
    assert not machine.cycle_contexts
    assert machine.waiting_cycle_reset
    machine.notify_machine_warning.assert_called_once()
    events = runtime.database.abnormal_event_repo.list_events()
    assert len(events) == 1
    assert "本次启动未采集" in events[0]["reason"]

    # 恢复后不补采仍处于高电平的启动，收到关闭后才能受理下一轮。
    runtime.update_ocr_availability(1)
    assert not runtime.ocr_paused
    assert machine.get_cycle_start_rejection_reason() == "waiting_reset"
    await runtime.enqueue_machine_signal(EventType.MACHINE_CLOSED, "1")
    close_event = machine.queue.get_nowait()
    await machine.process_event(close_event)
    machine.queue.task_done()
    assert machine.can_start_new_cycle()
    assert runtime.failure is None

    # 用户停止后到达的恢复通知不能重新开放新周期。
    runtime.update_ocr_availability(0)
    runtime.stop_requested.set()
    runtime.update_ocr_availability(1)
    assert runtime.ocr_paused


@pytest.mark.asyncio
async def test_persistent_recovery_alert_updates_one_record(recovery_runtime):
    """连续重建失败更新同一条事件，保留首次时间和人工处理结果。"""
    runtime = recovery_runtime
    changes = []
    runtime.database.abnormal_event_repo.notify_change = changes.append
    event_id = await runtime.save_worker_recovery_failure(
        0, 5, RuntimeError("第一次持续失败"), None
    )
    original_event = runtime.database.abnormal_event_repo.list_events()[0]
    runtime.database.set_abnormal_event_handling(
        event_id, AbnormalHandlingStatus.HANDLED, time.time()
    )

    # 后续重试更新已有详情，不追加事件或清除人工处理状态。
    returned_event_id = await runtime.save_worker_recovery_failure(
        0, 6, RuntimeError("最新模型错误"), event_id
    )
    events = runtime.database.abnormal_event_repo.list_events()
    assert returned_event_id == event_id
    assert len(events) == 1
    assert events[0]["create_time"] == original_event["create_time"]
    assert events[0]["handling_status"] == AbnormalHandlingStatus.HANDLED.value
    assert "6 次" in events[0]["detail"]
    assert "最新模型错误" in events[0]["detail"]
    assert changes[0] == event_id
    assert changes[-1] is None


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
async def test_pipeline_process_exception_does_not_reenter_system_failure(
    recovery_runtime, monkeypatch
):
    """真实识别主流程收到进程异常后，不再经任务回调触发全局停止。"""
    runtime = recovery_runtime
    runtime.runtime_loop = asyncio.get_running_loop()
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
            "模型执行失败", machine_id="1", cycle_id=cycle.cycle_id
        )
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
    await recognition_task
    await asyncio.sleep(0)
    await asyncio.gather(*tuple(runtime.worker_failure_tasks))
    audit_task = machine.cycle_contexts[cycle.cycle_id].failure_audit_task
    if audit_task is not None:
        await audit_task
    assert cycle.state == CycleState.FAILED
    assert runtime.failure is None
    assert runtime.shutdown_task is None
    assert len(runtime.database.abnormal_event_repo.list_events()) == 1
