import asyncio
import time
from pathlib import Path

import pytest

from src.config_util import AppConfig, MachineConfig
from src.enums import CycleState, EventType, FrequencyState, OCRState
from src.frequency_adapter import FrequencyAdapter, FrequencyReading
from src.models import Cycle, FrequencyMeasurement, OCRResult, RuntimeEvent
from src.runtime.machine_runtime import CycleContext, MachineRuntime
from src.runtime.system_runtime import SystemRuntime


class FakeCamera:
    def __init__(self) -> None:
        self.available = True
        self.is_capturing = False
        self.unfinished_capture_workflow_tasks: set[asyncio.Task] = set()

    async def inform_capture_workflow_stop(self, capture_task) -> None:
        return None

    async def stop(self) -> None:
        return None


class FakeRecognizer:
    def has_pending_operation(self, machine_id: str, cycle_id: str) -> bool:
        return False


class FakeDatabase:
    def __init__(self) -> None:
        self.saved_events: list[str] = []
        self.save_event_started = asyncio.Event()
        self.allow_save = asyncio.Event()

    def save_abnormal_event(self, reason: str, **kwargs) -> int:
        self.saved_events.append(reason)
        self.save_event_started.set()
        if reason == "迟到的频率读数":
            while not self.allow_save.is_set():
                # 阻塞式数据库保存通过线程执行，这里用短暂等待模拟慢写入。
                time.sleep(0.001)
        return len(self.saved_events)


def make_config(tmp_path: Path, shutdown_timeout_ms: int = 100) -> AppConfig:
    return AppConfig(
        database_path=tmp_path / "runtime.db",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        shutdown_timeout_ms=shutdown_timeout_ms,
    )


def make_machine(
    config: AppConfig,
    database,
    finished_cycles: list[Cycle] | None = None,
) -> MachineRuntime:
    machine_config = MachineConfig("machine-1", "测试机器", "camera-1", "meter-1")
    camera = FakeCamera()
    frequency_adapter = FrequencyAdapter(machine_config, config, lambda event: asyncio.sleep(0))
    machine = MachineRuntime(
        machine_config,
        config,
        camera,
        frequency_adapter,
        FakeRecognizer(),
        database,
        lambda event: asyncio.sleep(0),
        None,
        lambda error: None,
        asyncio.Event(),
        notify_cycle_finished=(finished_cycles.append if finished_cycles is not None else None),
    )
    machine.initialized = True
    return machine


def make_cycle() -> Cycle:
    return Cycle(
        cycle_id="cycle-1",
        machine_id="machine-1",
        camera_serial="camera-1",
        frequency_meter_serial="meter-1",
        capture_id="capture-1",
        start_time="2026-10-11T00:00:00+00:00",
        capture_start_time=1.0,
        ocr_state=OCRState.RUNNING,
        frequency_state=FrequencyState.RUNNING,
    )


@pytest.mark.asyncio
async def test_shutdown_and_late_events_are_fifo_and_queue_drains(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    handled_events: list[EventType] = []
    machine = make_machine(config, FakeDatabase())

    async def record_event(event: RuntimeEvent) -> None:
        handled_events.append(event.event_type)

    machine.process_event = record_event
    worker = asyncio.create_task(machine.listen_events())
    await machine.queue.put(RuntimeEvent(EventType.SHUTDOWN, "machine-1"))
    await machine.queue.put(RuntimeEvent(EventType.CAPTURE_COMPLETED, "machine-1", "cycle-1"))
    await machine.queue.put(RuntimeEvent(EventType.FREQUENCY_MEASURED, "machine-1", "cycle-1"))
    await machine.queue.join()
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)

    assert handled_events == [
        EventType.SHUTDOWN,
        EventType.CAPTURE_COMPLETED,
        EventType.FREQUENCY_MEASURED,
    ]
    assert machine.queue.empty()


@pytest.mark.asyncio
async def test_event_error_clears_payload_before_setting_acknowledgement(
    tmp_path: Path,
) -> None:
    machine = make_machine(make_config(tmp_path), FakeDatabase())
    cycle = make_cycle()
    cycle_context = CycleContext(cycle, capture_result_pending=True)
    machine.cycle_contexts[cycle.cycle_id] = cycle_context

    async def raise_event_error(event: RuntimeEvent) -> None:
        raise RuntimeError("事件处理失败")

    machine.process_event = raise_event_error
    acknowledgement = asyncio.get_running_loop().create_future()
    event = RuntimeEvent(
        EventType.CAPTURE_COMPLETED,
        "machine-1",
        cycle.cycle_id,
        acknowledgement=acknowledgement,
    )
    worker = asyncio.create_task(machine.listen_events())
    await machine.queue.put(event)

    with pytest.raises(RuntimeError, match="事件处理失败"):
        await worker

    await machine.queue.join()
    assert not cycle_context.capture_result_pending
    with pytest.raises(RuntimeError, match="事件处理失败"):
        acknowledgement.result()


@pytest.mark.asyncio
async def test_event_cancellation_clears_payload_and_cancels_acknowledgement(
    tmp_path: Path,
) -> None:
    machine = make_machine(make_config(tmp_path), FakeDatabase())
    cycle = make_cycle()
    cycle_context = CycleContext(cycle, capture_result_pending=True)
    machine.cycle_contexts[cycle.cycle_id] = cycle_context
    processing_started = asyncio.Event()

    async def wait_for_cancellation(event: RuntimeEvent) -> None:
        processing_started.set()
        await asyncio.Future()

    machine.process_event = wait_for_cancellation
    acknowledgement = asyncio.get_running_loop().create_future()
    event = RuntimeEvent(
        EventType.CAPTURE_COMPLETED,
        "machine-1",
        cycle.cycle_id,
        acknowledgement=acknowledgement,
    )
    worker = asyncio.create_task(machine.listen_events())
    await machine.queue.put(event)
    await processing_started.wait()

    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker

    await machine.queue.join()
    assert not cycle_context.capture_result_pending
    assert acknowledgement.cancelled()


@pytest.mark.asyncio
async def test_late_ocr_after_shutdown_can_commit_normally(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    database = FakeDatabase()
    finished_cycles: list[Cycle] = []
    machine = make_machine(config, database, finished_cycles)
    cycle = make_cycle()
    machine.active_cycle_id = cycle.cycle_id
    machine.cycle_contexts[cycle.cycle_id] = CycleContext(cycle)
    cycle.ocr_result = OCRResult((), (), ())

    async def store_result(cycle, record, evidence_frames) -> None:
        cycle.state = CycleState.COMMITTED

    machine.store_cycle_result = store_result
    worker = asyncio.create_task(machine.listen_events())
    await machine.queue.put(RuntimeEvent(EventType.MACHINE_CLOSED, "machine-1", cycle.cycle_id))
    await machine.queue.put(RuntimeEvent(EventType.SHUTDOWN, "machine-1"))
    await machine.queue.put(
        RuntimeEvent(
            EventType.OCR_COMPLETED,
            "machine-1",
            cycle.cycle_id,
            OCRResult((), (), ()),
        )
    )
    await machine.queue.join()
    await asyncio.sleep(0)
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)

    assert finished_cycles
    assert finished_cycles[0].state is CycleState.COMMITTED
    assert not machine.cycle_contexts


@pytest.mark.asyncio
async def test_late_frequency_audit_can_timeout_only_while_database_save_is_slow(tmp_path: Path) -> None:
    config = make_config(tmp_path, shutdown_timeout_ms=20)
    database = FakeDatabase()
    machine = make_machine(config, database)
    cycle = make_cycle()
    machine.active_cycle_id = cycle.cycle_id
    machine.cycle_contexts[cycle.cycle_id] = CycleContext(cycle)
    worker = asyncio.create_task(machine.listen_events())
    await machine.queue.put(RuntimeEvent(EventType.MACHINE_CLOSED, "machine-1", cycle.cycle_id))
    await machine.queue.put(RuntimeEvent(EventType.SHUTDOWN, "machine-1"))
    await machine.queue.put(
        RuntimeEvent(
            EventType.FREQUENCY_MEASURED,
            "machine-1",
            cycle.cycle_id,
            FrequencyReading(FrequencyMeasurement(cycle.cycle_id, "meter-1", 12.0)),
        )
    )
    await database.save_event_started.wait()

    runtime = SystemRuntime(config)
    runtime.machines[machine.machine_config.machine_id] = machine
    with pytest.raises(asyncio.TimeoutError):
        await runtime.wait_until_idle(0.02)

    database.allow_save.set()
    await machine.queue.join()
    await asyncio.gather(*tuple(machine.background_audit_tasks))
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)
    assert database.saved_events == ["迟到的频率读数"]


@pytest.mark.asyncio
async def test_system_publish_event_accepts_late_events_until_resources_release(tmp_path: Path) -> None:
    runtime = SystemRuntime(make_config(tmp_path))
    machine = make_machine(runtime.config, FakeDatabase())
    runtime.machines[machine.machine_config.machine_id] = machine
    runtime.accepting_signals = False

    await runtime.publish_event(RuntimeEvent(EventType.SHUTDOWN, "machine-1"))
    await runtime.publish_event(RuntimeEvent(EventType.OCR_COMPLETED, "machine-1", "cycle-1"))
    assert [event.event_type for event in list(machine.queue._queue)] == [
        EventType.SHUTDOWN,
        EventType.OCR_COMPLETED,
    ]

    runtime.releasing_resources = True
    await runtime.publish_event(RuntimeEvent(EventType.CAPTURE_COMPLETED, "machine-1", "cycle-1"))
    assert [event.event_type for event in list(machine.queue._queue)] == [
        EventType.SHUTDOWN,
        EventType.OCR_COMPLETED,
    ]


@pytest.mark.asyncio
async def test_two_machines_drain_shutdown_and_late_events_independently(tmp_path: Path) -> None:
    runtime = SystemRuntime(make_config(tmp_path))
    first_machine = make_machine(runtime.config, FakeDatabase())
    second_machine = make_machine(runtime.config, FakeDatabase())
    second_machine.machine_config = MachineConfig("machine-2", "测试机器二", "camera-2", "meter-2")
    runtime.machines = {
        "machine-1": first_machine,
        "machine-2": second_machine,
    }
    workers = [
        asyncio.create_task(first_machine.listen_events()),
        asyncio.create_task(second_machine.listen_events()),
    ]
    await runtime.publish_event(RuntimeEvent(EventType.CAPTURE_COMPLETED, "machine-1", "cycle-1"))
    await runtime.publish_event(RuntimeEvent(EventType.OCR_COMPLETED, "machine-2", "cycle-2"))

    await runtime._drain_pending_work()

    assert first_machine.queue.empty()
    assert second_machine.queue.empty()
    for worker in workers:
        worker.cancel()
    await asyncio.gather(*workers, return_exceptions=True)

