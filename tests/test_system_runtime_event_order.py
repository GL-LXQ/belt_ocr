"""验证有界事件队列中的接收顺序、取消和退出行为。"""

import asyncio
import sqlite3
import threading
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from src.config_util import AppConfig
from src.enums import EventType, FrequencyState
from src.models import FrequencyMeasurement, Cycle, RuntimeEvent
from src.runtime.machine_runtime import CycleContext
from src.runtime.system_runtime import SystemRuntime
from src.ocr.process import OcrProcessError


@pytest.fixture
def event_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SystemRuntime:
    """建立两台使用单格事件队列的测试机器。

    Args:
        tmp_path: pytest 提供的临时目录。
        monkeypatch: pytest 提供的属性替换工具。

    Returns:
        返回示例：
            SystemRuntime(...)  # 已建立机器，没有启动设备和数据库
    """
    # 使用最小有界队列建立运行时。
    runtime = SystemRuntime(AppConfig(
        database_path=tmp_path / "measurements.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        event_queue_capacity=1,
    ))

    # 用固定机器配置替代数据库读取。
    machine_rows = [
        {
            "id": machine_id,
            "machine_name": f"{machine_id}号皮带机",
            "camera_serial": f"camera-{machine_id}",
            "frequency_meter_serial": f"meter-{machine_id}",
        }
        for machine_id in (1, 2)
    ]
    monkeypatch.setattr("src.runtime.system_runtime.MachineRepo.list_enabled", Mock(return_value=machine_rows))
    runtime.initialize_machines()

    # 替代外部存储和相机停止操作，保留真实事件处理。
    runtime.database.save_abnormal_event = Mock()
    for machine in runtime.machines.values():
        machine.camera.inform_capture_workflow_stop = AsyncMock()
    return runtime


@pytest.mark.asyncio
@pytest.mark.parametrize("earlier_failure", [False, True])
async def test_ocr_failure_binding_precedes_queued_cycle_timeout(tmp_path, earlier_failure):
    """确认排队中的周期超时不会覆盖已保存的 OCR 故障或此前的失败结果。

    Args:
        tmp_path: 临时数据库目录。
        earlier_failure: 是否先完成原有周期失败。

    Returns:
        None  # 首因和审计次数符合接收顺序
    """
    from src.enums import OCRState, CycleState
    from test_machine_direct_storage import create_storage_runtime, read_abnormal_events

    runtime, machine, cycle = create_storage_runtime(tmp_path)
    cycle_context = machine.cycle_contexts[cycle.cycle_id]
    original_shutdown = runtime._shutdown_system_and_release_resources
    runtime._shutdown_system_and_release_resources = AsyncMock()
    root = OcrProcessError("OCR 硬超时首因", machine_id="1", cycle_id=cycle.cycle_id, timed_out=True)
    try:
        if earlier_failure:
            await machine.handle_cycle_failure(cycle, "此前已失败")
            await cycle_context.failure_audit_task

        # 先让超时真正入队，再同步接收 OCR 故障，随后交还循环消费。
        machine.queue.put_nowait(RuntimeEvent(EventType.CYCLE_TIMEOUT, "1", cycle.cycle_id))
        runtime.handle_system_failure(root)
        if not earlier_failure:
            assert cycle_context.ocr_failure is root
            assert cycle.ocr_state == OCRState.TIMED_OUT
        await asyncio.wait_for(machine.queue.join(), 2)
        await runtime.ocr_failure_task
        if cycle_context.failure_audit_task is not None:
            await cycle_context.failure_audit_task

        # 核对周期失败原因及数据库中的异常记录。
        reasons = [event[2] for event in read_abnormal_events(runtime.database)]
        assert cycle.state == CycleState.FAILED
        if earlier_failure:
            assert cycle.errors == ["此前已失败"]
            assert reasons == ["此前已失败", "OCR 硬超时首因"]
        else:
            assert cycle.errors == ["OCR 硬超时首因"]
            assert reasons == ["OCR 硬超时首因"]
        assert runtime.failure is root
    finally:
        await runtime.shutdown_task
        runtime.shutdown_task = None
        runtime._shutdown_system_and_release_resources = original_shutdown
        await runtime.stop()


@pytest.mark.asyncio
async def test_frequency_cannot_overtake_queued_close(event_runtime):
    """确认先入队的关闭事件先于迟到频率执行。

    Args:
        event_runtime: 使用真实机器事件处理的运行时。

    Returns:
        返回示例：
            None  # 最终频率为关闭前的 10 Hz，迟到的 99 Hz 已隔离
    """
    # 准备可以容纳三条事件的队列和正在等待 OCR 的周期。
    machine = event_runtime.machines["1"]
    machine.queue = asyncio.Queue(3)
    cycle = Cycle(
        cycle_id="session-1",
        machine_id="1",
        camera_serial="camera-1",
        frequency_meter_serial="meter-1",
        capture_id="capture-1",
        start_time="2026-10-02T00:00:00+00:00",
        capture_start_time=0.0,
    )
    machine.cycle_contexts[cycle.cycle_id] = CycleContext(cycle)
    machine.active_cycle_id = cycle.cycle_id

    # 消费前依次投递有效频率、关闭事件和迟到频率。
    events = [
        RuntimeEvent(
            EventType.FREQUENCY_MEASURED,
            "1",
            cycle.cycle_id,
            FrequencyMeasurement(cycle.cycle_id, "meter-1", 10.0),
        ),
        RuntimeEvent(EventType.MACHINE_CLOSED, "1", cycle.cycle_id),
        RuntimeEvent(
            EventType.FREQUENCY_MEASURED,
            "1",
            cycle.cycle_id,
            FrequencyMeasurement(cycle.cycle_id, "meter-1", 99.0),
        ),
    ]
    for event in events:
        await event_runtime.publish_event(event)
    assert machine.queue.full()

    # 使用真实 worker 排空队列，核对最终频率与关闭截止时间。
    machine.handle_event = AsyncMock(wraps=machine.handle_event)
    listener = asyncio.create_task(machine.listen_events())
    try:
        await asyncio.wait_for(machine.queue.join(), 1)
        delivered_events = [
            call.args[0] for call in machine.handle_event.await_args_list
        ]
        assert [event.event_id for event in delivered_events] == [
            event.event_id for event in events
        ]
        assert cycle.final_frequency.value_hz == 10.0
        assert cycle.frequency_state == FrequencyState.SUCCESS
        assert cycle.capture_stop_time == delivered_events[1].received_monotonic
        assert [reading.value_hz for reading in cycle.measurement_frequencies] == [10.0]
        await asyncio.gather(*tuple(machine.background_audit_tasks))
        event_runtime.database.save_abnormal_event.assert_called_once()
    finally:
        # 取消消费者并回收测试周期。
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)
        await machine.release_resources("测试退出")


@pytest.mark.asyncio
@pytest.mark.parametrize("earlier_failure", [None, "相机采集失败"])
@pytest.mark.parametrize(
    "event_type",
    [EventType.MACHINE_STARTED, EventType.MACHINE_CLOSED, EventType.CAPTURE_COMPLETED],
)
async def test_full_queue_isolates_machine_and_reclaims_events(
    event_runtime,
    event_type,
    earlier_failure,
):
    """验证队列满只隔离所属机器，原 worker 丢弃积压并失败收尾。

    Args:
        event_runtime: 事件队列容量为一的运行时。
        event_type: 无法进入满队列的事件类型。
        earlier_failure: QueueFull 之前的机器故障原因。

    Returns:
        返回示例：
            None  # 故障机持续 fault，其他机器运行，周期和回执正常回收
    """
    from src.enums import CycleState, MachineOverallStatus

    # 建立活动周期并填满本机队列。
    runtime = event_runtime
    runtime.accepting_signals = True
    machine = runtime.machines["1"]
    machine.initialized = True
    machine.machine_failure_reason = earlier_failure
    machine.notify_machine_status = Mock()
    machine.handle_event = AsyncMock(wraps=machine.handle_event)
    cycle = Cycle(
        cycle_id="overflow", machine_id="1", camera_serial="camera-1",
        frequency_meter_serial="meter-1", capture_id="capture-1",
        start_time="2026-10-06T00:00:00+00:00", capture_start_time=0.0,
    )
    context = CycleContext(cycle, capture_result_pending=True)
    machine.cycle_contexts[cycle.cycle_id] = context
    machine.active_cycle_id = cycle.cycle_id
    queued_receipt = asyncio.get_running_loop().create_future()
    rejected_receipt = asyncio.get_running_loop().create_future()
    await runtime.publish_event(RuntimeEvent(
        EventType.CAPTURE_COMPLETED, "1", cycle.cycle_id,
        acknowledgement=queued_receipt,
    ))
    rejected_event = RuntimeEvent(
        event_type, "1", cycle.cycle_id, acknowledgement=rejected_receipt,
    )
    machine.discard_event_payload = Mock(wraps=machine.discard_event_payload)
    runtime.text_recognizer.request_abort = Mock()
    try:
        # 消费者未运行时立即返回，仅登记本机故障并结束未入队回执。
        await runtime.publish_event(rejected_event)
        reason = "机器事件队列已满 machine_id=1"
        assert machine.machine_failure_reason == (earlier_failure or reason)
        assert machine.event_queue_failed
        assert machine.overall_status == MachineOverallStatus.FAULT
        machine.notify_machine_status.assert_called_once_with("1", "fault")
        assert runtime.failure is None
        assert runtime.accepting_signals
        assert runtime.shutdown_task is None
        runtime.text_recognizer.request_abort.assert_not_called()
        assert machine.queue.qsize() == 1
        assert not queued_receipt.done()
        assert rejected_receipt.cancelled()
        assert machine.discard_event_payload.call_args.args[0].event_id == (
            rejected_event.event_id
        )

        # 故障机后续信号和迟到结果全部隔离，其他机器仍正常入队。
        for late_type in (
            EventType.MACHINE_STARTED, EventType.MACHINE_CLOSED,
            EventType.CAPTURE_COMPLETED, EventType.OCR_COMPLETED,
            EventType.FREQUENCY_MEASURED,
        ):
            context.ocr_result_pending = late_type == EventType.OCR_COMPLETED
            receipt = asyncio.get_running_loop().create_future()
            await runtime.publish_event(RuntimeEvent(
                late_type, "1", cycle.cycle_id, acknowledgement=receipt,
            ))
            assert receipt.cancelled()
            assert not context.ocr_result_pending
            assert machine.queue.qsize() == 1
        await runtime.enqueue_machine_signal(EventType.MACHINE_STARTED, "2")
        other_machine = runtime.machines["2"]
        assert other_machine.queue.get_nowait().event_type == EventType.MACHINE_STARTED
        other_machine.queue.task_done()

        # 原 worker 只释放积压事件，再按现有周期失败流程收尾。
        runtime.worker_tasks = [
            asyncio.create_task(runtime.run_worker(machine_id, current.listen_events))
            for machine_id, current in runtime.machines.items()
        ]
        await asyncio.wait_for(machine.queue.join(), 1)
        await runtime.wait_until_idle(1)
        assert queued_receipt.cancelled()
        assert not context.capture_result_pending
        machine.handle_event.assert_not_awaited()
        assert cycle.state == CycleState.FAILED
        assert cycle.errors == [reason]
        assert machine.active_cycle_id is None
        assert not machine.cycle_contexts
        assert machine.overall_status == MachineOverallStatus.FAULT
        assert not runtime.worker_tasks[0].done()
        saved_reasons = [
            call.args[0] for call in runtime.database.save_abnormal_event.call_args_list
        ]
        assert saved_reasons.count("机器事件队列已满") == 1
        assert saved_reasons.count(reason) == 1
        assert len(saved_reasons) == 2

        # 后来的机器故障也不覆盖既有首因。
        await machine.handle_machine_failure(cycle, "后来的相机故障")
        assert machine.machine_failure_reason == (earlier_failure or reason)
        assert cycle.errors == [reason]

        # 操作员正常停止时，故障机取消的停止回执不影响资源释放。
        await asyncio.wait_for(runtime.stop(), 1)
        assert runtime.failure is None
        assert not runtime.cleanup_failed
        assert runtime.cleanup_diagnostics == []
        assert not runtime.worker_tasks
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_full_queue_without_cycle_persists_independent_audit(
    event_runtime,
    monkeypatch,
):
    """没有活动周期时仍保存一次独立 QueueFull 异常及触发事件身份。

    Args:
        event_runtime: 每机队列容量为一的双机运行时。
        monkeypatch: pytest 提供的属性替换工具。

    Returns:
        返回示例：
            None  # 真实异常库保存队列故障，后续事件不重复登记
    """
    from src.enums import MachineOverallStatus

    # 启用真实异常数据库，保持机器没有活动周期和后台周期。
    runtime = event_runtime
    monkeypatch.delattr(runtime.database, "save_abnormal_event")
    runtime.database.initialize()
    machine = runtime.machines["1"]
    machine.initialized = True
    assert machine.active_cycle_id is None
    assert not machine.cycle_contexts
    assert not machine.event_queue_failed

    # 填满本机队列，再提交带回执的事件触发 QueueFull。
    await runtime.publish_event(RuntimeEvent(EventType.MACHINE_STARTED, "1"))
    receipt = asyncio.get_running_loop().create_future()
    rejected_event = RuntimeEvent(
        EventType.MACHINE_CLOSED,
        "1",
        acknowledgement=receipt,
    )
    try:
        await runtime.publish_event(rejected_event)
        assert receipt.cancelled()
        assert machine.event_queue_failed
        assert machine.overall_status == MachineOverallStatus.FAULT
        assert runtime.failure is None
        assert runtime.shutdown_task is None

        # 队列故障后的新事件直接隔离，不重复创建审计。
        await runtime.publish_event(RuntimeEvent(EventType.MACHINE_STARTED, "1"))
        assert len(machine.background_audit_tasks) == 1
        await asyncio.gather(*tuple(machine.background_audit_tasks))
        records = runtime.database.abnormal_event_repo.list_events()
        assert len(records) == 1
        record = records[0]
        assert record["reason"] == "机器事件队列已满"
        assert record["machine_id"] == "1"
        assert record["cycle_id"] is None
        assert record["event_type"] == EventType.MACHINE_CLOSED.value
        assert record["event_id"] == rejected_event.event_id
        assert record["detail"] == "事件队列容量：1"
        assert not machine.background_audit_tasks
        assert runtime.failure is None
    finally:
        # 等待后台审计并关闭运行时及测试数据库。
        await runtime.stop()


@pytest.mark.asyncio
async def test_slow_queue_full_audit_allows_ingress_and_waits_on_stop(event_runtime):
    """队列故障审计阻塞时入口已返回，其它机器可入队，停止等待审计完成。

    Args:
        event_runtime: 每机队列容量为一的双机运行时。

    Returns:
        返回示例：
            None  # 入口没有等待写库，后台审计结束后停止流程才返回
    """
    from src.enums import MachineOverallStatus

    # 保持异常保存在线程中等待测试放行。
    runtime = event_runtime
    machine = runtime.machines["1"]
    machine.initialized = True
    event_loop = asyncio.get_running_loop()
    audit_started = asyncio.Event()
    audit_release = threading.Event()

    def save_after_release(*arguments, **keyword_arguments):
        """通知审计开始并等待测试放行。

        Args:
            arguments: 异常原因等位置参数。
            keyword_arguments: 触发事件身份及队列容量字段。

        Returns:
            返回示例：
                None  # 模拟异常记录已保存
        """
        event_loop.call_soon_threadsafe(audit_started.set)
        assert audit_release.wait(5)

    runtime.database.save_abnormal_event.side_effect = save_after_release
    stop_started = asyncio.Event()
    machine.camera.stop = AsyncMock(side_effect=stop_started.set)
    shutdown_task = None
    try:
        # QueueFull 入口必须在实际审计写入未完成时返回。
        await runtime.publish_event(RuntimeEvent(EventType.MACHINE_STARTED, "1"))
        rejected_event = RuntimeEvent(EventType.MACHINE_CLOSED, "1", "old-cycle")
        await asyncio.wait_for(runtime.publish_event(rejected_event), 1)
        await asyncio.wait_for(audit_started.wait(), 1)
        assert machine.overall_status == MachineOverallStatus.FAULT
        assert machine.has_pending_work()
        assert not audit_release.is_set()
        audit_tasks = tuple(machine.background_audit_tasks)
        assert len(audit_tasks) == 1
        assert not audit_tasks[0].done()

        # 故障机后续事件被隔离，其它机器仍可正常接收事件。
        await runtime.publish_event(RuntimeEvent(EventType.OCR_COMPLETED, "1"))
        other_event = RuntimeEvent(EventType.MACHINE_STARTED, "2")
        await asyncio.wait_for(runtime.publish_event(other_event), 1)
        other_machine = runtime.machines["2"]
        assert other_machine.queue.get_nowait().event_id == other_event.event_id
        other_machine.queue.task_done()
        assert not other_machine.event_queue_failed
        assert other_machine.machine_failure_reason is None
        assert runtime.failure is None
        runtime.database.save_abnormal_event.assert_called_once()

        # 正常停止已开始清理设备，但后台审计未完成时不能结束。
        shutdown_task = asyncio.create_task(runtime.stop())
        await asyncio.wait_for(stop_started.wait(), 1)
        assert not shutdown_task.done()
        assert not audit_tasks[0].done()
        audit_release.set()
        await asyncio.wait_for(shutdown_task, 1)
        assert not machine.background_audit_tasks
        assert not machine.has_pending_work()
        assert runtime.failure is None
    finally:
        # 放行保存线程并回收本次监测资源。
        audit_release.set()
        await runtime.stop()
        if shutdown_task is not None:
            await asyncio.gather(shutdown_task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [sqlite3.OperationalError, RuntimeError])
async def test_queue_full_audit_failure_reaches_system_failure(
    event_runtime,
    error_type,
):
    """QueueFull 后台审计失败时向现有系统故障入口上报原始异常。

    Args:
        event_runtime: 每机队列容量为一的双机运行时。
        error_type: 异常数据库保存抛出的错误类型。

    Returns:
        返回示例：
            None  # 保存异常已上报，系统停止并回收审计任务
    """
    # 将 QueueFull 独立审计的写入替换为真实异常对象。
    runtime = event_runtime
    machine = runtime.machines["1"]
    write_error = error_type("队列故障审计写入失败")
    runtime.database.save_abnormal_event.side_effect = write_error
    machine.on_system_failure = Mock(wraps=runtime.handle_system_failure)
    try:
        # 实时入口返回后，由后台审计完成回调上报写入故障。
        await runtime.publish_event(RuntimeEvent(EventType.MACHINE_STARTED, "1"))
        await runtime.publish_event(RuntimeEvent(EventType.MACHINE_CLOSED, "1"))
        results = await asyncio.gather(
            *tuple(machine.background_audit_tasks), return_exceptions=True
        )
        assert results == [write_error]
        machine.on_system_failure.assert_called_once_with(write_error)
        assert runtime.failure is write_error

        # 系统故障收尾结束后，独立审计任务引用已清除。
        await runtime.stop()
        assert not machine.background_audit_tasks
        assert not machine.has_pending_work()
        assert runtime.failure is write_error
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_overflow_worker_discards_fifo_before_slow_failure_cleanup(event_runtime):
    """验证积压按 FIFO 释放，慢故障收尾不保留积压载荷。

    Args:
        event_runtime: 使用真实队列和周期失败流程的运行时。

    Returns:
        返回示例：
            None  # 运行中周期各失败一次，已开始的正式保存不被改为失败
    """
    from src.enums import CycleState

    # 建立现场周期、后台周期和已进入正式保存的周期。
    runtime = event_runtime
    machine = runtime.machines["1"]
    machine.queue = asyncio.Queue(3)
    cycles = []
    for cycle_id in ("onsite", "background", "saving"):
        cycle = Cycle(
            cycle_id=cycle_id, machine_id="1", camera_serial="camera-1",
            frequency_meter_serial="meter-1", capture_id=cycle_id,
            start_time="2026-10-06T00:00:00+00:00", capture_start_time=0.0,
            capture_stop_time=None if cycle_id == "onsite" else 1.0,
        )
        machine.cycle_contexts[cycle_id] = CycleContext(cycle)
        cycles.append(cycle)
    machine.active_cycle_id = "onsite"
    cycles[2].state = CycleState.SAVING_RESULT
    machine.cycle_contexts["background"].ocr_result_pending = True

    # 按 FIFO 填入三种事件，再用第四条事件触发本机故障。
    queued_events = [
        RuntimeEvent(EventType.MACHINE_STARTED, "1"),
        RuntimeEvent(EventType.OCR_COMPLETED, "1", "background"),
        RuntimeEvent(EventType.MACHINE_CLOSED, "1"),
    ]
    for event in queued_events:
        await runtime.publish_event(event)
    await runtime.publish_event(RuntimeEvent(EventType.MACHINE_STARTED, "1"))
    machine.discard_event_payload = Mock(wraps=machine.discard_event_payload)
    machine.handle_event = AsyncMock(wraps=machine.handle_event)
    stop_entered = asyncio.Event()
    stop_release = asyncio.Event()

    async def stop_after_release(capture_task):
        """将故障周期的相机停止暂停到测试放行。

        Args:
            capture_task: 所属现场周期的采集任务。

        Returns:
            返回示例：
                None  # 停流已放行
        """
        stop_entered.set()
        await stop_release.wait()

    machine.camera.inform_capture_workflow_stop.side_effect = stop_after_release
    listener = asyncio.create_task(
        runtime.run_worker("machine-1", machine.listen_events)
    )
    try:
        # 相机故障收尾仍阻塞时，全部积压已按 FIFO 释放并完成 task_done。
        await asyncio.wait_for(stop_entered.wait(), 1)
        await asyncio.wait_for(machine.queue.join(), 1)
        assert [
            call.args[0].event_id
            for call in machine.discard_event_payload.call_args_list
        ] == [event.event_id for event in queued_events]
        machine.handle_event.assert_not_awaited()
        assert not machine.cycle_contexts["background"].ocr_result_pending
        assert runtime.failure is None

        # 现场停流结束后，后台运行周期也失败，正式保存中的周期保留原状态。
        stop_release.set()
        async with asyncio.timeout(1):
            while (
                "onsite" in machine.cycle_contexts
                or "background" in machine.cycle_contexts
            ):
                await asyncio.sleep(0)
        for cycle in cycles[:2]:
            assert cycle.state == CycleState.FAILED
            assert cycle.errors == ["机器事件队列已满 machine_id=1"]
        assert cycles[2].state == CycleState.SAVING_RESULT
        assert cycles[2].errors == []
        assert runtime.database.save_abnormal_event.call_count == 3
        assert not listener.done()
        assert runtime.failure is None
    finally:
        # 模拟正式保存完成，并回收测试 worker 与周期。
        stop_release.set()
        cycles[2].state = CycleState.COMMITTED
        runtime.stopping = True
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)
        await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("background_kind", ["cycle", "delivery", "refusal_audit"])
async def test_idle_waits_for_background_work_without_active_cycle(
    event_runtime: SystemRuntime,
    background_kind: str,
) -> None:
    """确认现场空闲时仍等待所有后台周期和实际任务。

    Args:
        event_runtime: 不连接设备的真实系统运行时。
        background_kind: 尚未结束的后台工作类型。

    Returns:
        返回示例：
            None  # 后台资源收尾后才报告 idle
    """
    from src.enums import CycleState

    # 创建一个等待测试放行的后台任务。
    machine = event_runtime.machines["1"]
    release = asyncio.Event()
    background_task = asyncio.create_task(release.wait())
    cycle = Cycle(
        cycle_id="background",
        machine_id="1",
        camera_serial="camera-1",
        frequency_meter_serial="meter-1",
        capture_id="capture-1",
        start_time="2026-10-03T00:00:00+00:00",
        capture_start_time=0.0,
        capture_stop_time=1.0,
        state=CycleState.FAILED,
    )

    # 分别模拟尚未完成的识别、采集结果发送和启动拒绝记录写入。
    if background_kind == "cycle":
        machine.cycle_contexts[cycle.cycle_id] = CycleContext(
            cycle,
            recognition_task=background_task,
        )
        background_task.add_done_callback(
            lambda task: machine.handle_recognition_task_finished(task, cycle.cycle_id)
        )
    elif background_kind == "delivery":
        machine.camera.unfinished_delivery_tasks.add(background_task)
        background_task.add_done_callback(
            lambda task: machine.camera.unfinished_delivery_tasks.discard(task)
        )
        background_task.add_done_callback(
            lambda task: machine.handle_delivery_finished(task, cycle.cycle_id)
        )
    else:
        machine.background_audit_tasks.add(background_task)
        background_task.add_done_callback(machine.handle_background_audit_finished)

    # 没有现场活动周期时，等待也不能提前完成。
    waiting = asyncio.create_task(event_runtime.wait_until_idle(1))
    try:
        await asyncio.sleep(0)
        assert machine.active_cycle_id is None
        assert not waiting.done()

        # 放行后台任务后，运行时才可报告空闲。
        release.set()
        await background_task
        await asyncio.wait_for(waiting, 1)
        assert not machine.cycle_contexts
        assert event_runtime.failure is None
    finally:
        release.set()
        await asyncio.gather(background_task, waiting, return_exceptions=True)


@pytest.mark.asyncio
async def test_frequency_keeps_generated_cycle_across_close_and_next_start(
    event_runtime: SystemRuntime,
) -> None:
    """确认常驻频率监听的旧读数保留生成时归属且不会写入新轮。

    Args:
        event_runtime: 使用真实机器事件入口的测试系统。

    Returns:
        返回示例：
            None  # 旧读数未改变关闭后频率，新读数只进入新 Session
    """
    from dataclasses import replace
    from src.frequency_adapter import FrequencyAdapter

    # 建立已关闭的旧轮和活动的新轮。
    machine = event_runtime.machines["1"]
    first = Cycle(
        cycle_id="first", machine_id="1", camera_serial="camera-1",
        frequency_meter_serial="meter-1", capture_id="capture-1",
        start_time="2026-10-03T00:00:00+00:00", capture_start_time=0.0,
        capture_stop_time=1.0, frequency_state=FrequencyState.SUCCESS,
        final_frequency=FrequencyMeasurement("first", "meter-1", 10.0),
    )
    second = replace(first, cycle_id="second", capture_stop_time=None,
                     frequency_state=FrequencyState.RUNNING, final_frequency=None,
                     measurement_frequencies=[])
    machine.cycle_contexts = {
        first.cycle_id: CycleContext(first),
        second.cycle_id: CycleContext(second),
    }
    machine.active_cycle_id = second.cycle_id
    reading_generated = asyncio.Event()
    deliver_reading = asyncio.Event()
    delivered = asyncio.Queue()

    async def deliver_after_release(event):
        """阻塞已生成的旧读数并交给所属周期。

        Args:
            event: 生成时已经携带 周期编号 的频率事件。

        Returns:
            返回示例：
                None  # 读数按原身份交付且测试已获通知
        """
        if event.cycle_id == first.cycle_id:
            reading_generated.set()
            await deliver_reading.wait()
        await machine.handle_event(event)
        delivered.put_nowait(event)

    # 启动旧轮频率监听，并暂停已生成读数的发送。
    adapter = FrequencyAdapter(machine.machine_config,
                               replace(event_runtime.config, frequency_interval_ms=1),
                               deliver_after_release)
    adapter.active_cycle_id = first.cycle_id
    listener = asyncio.create_task(adapter.listen_measurements())
    try:
        # 切换到新轮后放行旧读数，核对它仍属于旧轮。
        await asyncio.wait_for(reading_generated.wait(), 1)
        adapter.active_cycle_id = second.cycle_id
        machine.frequency_adapter = adapter
        deliver_reading.set()
        old_event = await asyncio.wait_for(delivered.get(), 1)
        assert old_event.cycle_id == first.cycle_id
        assert old_event.payload.cycle_id == first.cycle_id
        assert first.final_frequency.value_hz == 10.0
        assert first.measurement_frequencies == []

        # 后续新读数仅写入新轮，旧读数单独记录为异常。
        new_event = await asyncio.wait_for(delivered.get(), 1)
        assert new_event.cycle_id == second.cycle_id
        assert all(
            reading.cycle_id == second.cycle_id
            for reading in second.measurement_frequencies
        )
        event_runtime.database.save_abnormal_event.assert_called_once()
    finally:
        deliver_reading.set()
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)


@pytest.mark.asyncio
async def test_io_interruption_targets_only_active_cycle(event_runtime: SystemRuntime):
    """确认 IO 中断只定位现场周期，旧周期中断事件不触碰新轮。

    Args:
        event_runtime: 使用真实信号入口的测试系统。

    Returns:
        返回示例：
            None  # 现场轮失败收尾，已 CLOSE 的后台轮继续等待识别
    """
    from dataclasses import replace
    from src.enums import CycleState

    # 同时保留一个正常 CLOSE 后台周期和一个现场活动周期。
    machine = event_runtime.machines["1"]
    old = Cycle(
        cycle_id="old", machine_id="1", camera_serial="camera-1",
        frequency_meter_serial="meter-1", capture_id="capture-1",
        start_time="2026-10-03T00:00:00+00:00", capture_start_time=0.0,
        capture_stop_time=1.0,
    )
    current = replace(old, cycle_id="current", capture_stop_time=None, errors=[])
    machine.cycle_contexts = {
        old.cycle_id: CycleContext(old),
        current.cycle_id: CycleContext(current),
    }
    machine.active_cycle_id = current.cycle_id
    machine.frequency_adapter.active_cycle_id = current.cycle_id
    await machine.handle_event(RuntimeEvent(
        EventType.IO_INTERRUPTED, "1", old.cycle_id,
    ))
    assert machine.active_cycle is current
    assert not machine.waiting_cycle_reset
    machine.camera.inform_capture_workflow_stop.assert_not_awaited()

    async def handle_and_acknowledge(event):
        """接收系统定位的中断事件并完成回执。

        Args:
            event: 带现场周期编号的中断事件。

        Returns:
            返回示例：
                None  # 所属现场周期已中断，回执已完成
        """
        assert event.cycle_id == current.cycle_id
        await machine.handle_event(event)
        event.acknowledgement.set_result(None)

    # 真实 send_signal 使用 active_cycle_id，后台旧轮不参与中断。
    event_runtime.accepting_signals = True
    event_runtime.publish_event = handle_and_acknowledge
    await event_runtime.send_signal(EventType.IO_INTERRUPTED, "1")
    audits = [
        cycle_context.failure_audit_task for cycle_context in machine.cycle_contexts.values()
        if cycle_context.failure_audit_task is not None
    ]
    await asyncio.gather(*audits)
    assert current.state == CycleState.FAILED
    assert current.errors == ["IO 通信中断"]
    assert machine.active_cycle_id is None
    assert machine.frequency_adapter.active_cycle_id is None
    assert machine.waiting_cycle_reset
    assert old.state == CycleState.RUNNING
    assert old.errors == []
    assert machine.cycle_contexts[old.cycle_id].cycle is old
    machine.camera.inform_capture_workflow_stop.assert_awaited_once_with(None)


@pytest.fixture
def reset_runtime(event_runtime: SystemRuntime) -> SystemRuntime:
    """建立保留真实信号队列、可立即停流的单机复位测试环境。

    Args:
        event_runtime: 没有连接外部设备的真实系统运行时。

    Returns:
        返回示例：
            SystemRuntime(...)  # 旧轮占用现场，新轮采集由测试相机接收
    """
    from dataclasses import replace
    from types import SimpleNamespace
    from src.camera.camera import CaptureTask

    # 固定单机 DI 基线，并允许超时和 CLOSE 同时等待消费。
    machine = event_runtime.machines["1"]
    event_runtime.machines = {"1": machine}
    event_runtime.config = replace(event_runtime.config, io_machine_channels={"1": 0})
    event_runtime.io_previous_states = {0: True}
    event_runtime.accepting_signals = True
    machine.queue = asyncio.Queue(128)

    # 登记现场旧轮，保留真实失败审计与上下文回收流程。
    cycle = Cycle(
        cycle_id="old", machine_id="1", camera_serial="camera-1",
        frequency_meter_serial="meter-1", capture_id="capture-1",
        start_time="2026-10-03T00:00:00+00:00", capture_start_time=0.0,
    )
    machine.cycle_contexts[cycle.cycle_id] = CycleContext(cycle)
    machine.active_cycle_id = cycle.cycle_id
    machine.frequency_adapter.active_cycle_id = cycle.cycle_id

    def start_capture(cycle_id: str, capture_start_time: float):
        """接收新轮采集并返回已停流的测试任务。

        Args:
            cycle_id: 新轮周期编号。
            capture_start_time: 新轮采集开始时间。

        Returns:
            返回示例：
                (
                    CaptureTask(...),  # 已完成现场停流
                    Future(...),  # 已结束的相机交付
                )
        """
        capture = CaptureTask(None, capture_start_time, 1.0, 50)
        capture.capture_finished.set()
        delivery = asyncio.get_running_loop().create_future()
        delivery.set_result(None)
        return capture, delivery

    # 只替换设备边界，不替换机器事件、周期或复位处理。
    machine.camera = SimpleNamespace(
        available=True, is_capturing=False, unfinished_delivery_tasks=set(),
        start_capture=Mock(side_effect=start_capture),
        inform_capture_workflow_stop=AsyncMock(), stop=AsyncMock(),
    )
    return event_runtime


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_cycle_pending_close", [False, True])
async def test_io_interruption_targets_cycle_created_by_queued_start(
    reset_runtime: SystemRuntime,
    previous_cycle_pending_close: bool,
    io_clock,
    confirm_io_states,
) -> None:
    """验证尚未消费的 START 不会漏掉其后观察到的 IO 中断。

    Args:
        reset_runtime: 使用真实 DI、机器 FIFO 和周期处理的测试运行时。
        previous_cycle_pending_close: 是否先排入旧周期 CLOSE 再排入新 START。
        io_clock: 可控制的 IO 单调时钟。
        confirm_io_states: 回放稳定 DI 变化的测试工具。

    Returns:
        返回示例：
            None  # 新周期被中断一次，恢复 CLOSED 按 FIFO 解除复位等待
    """
    from dataclasses import replace
    from src.enums import CycleState

    # 暂不启动 worker，按现场顺序排入 CLOSE 和 START。
    runtime = reset_runtime
    machine = runtime.machines["1"]
    previous_cycle = machine.active_cycle
    runtime.config = replace(
        runtime.config, modbus_poll_interval_ms=1, modbus_reconnect_interval_ms=1,
    )
    if previous_cycle_pending_close:
        await confirm_io_states(runtime, [False])
    else:
        machine.cycle_contexts.clear()
        machine.active_cycle_id = None
        machine.frequency_adapter.active_cycle_id = None
        runtime.io_previous_states = {0: False}
    await confirm_io_states(runtime, [True])

    # 连续断线两次后恢复 CLOSED，整个读取过程不启动机器 worker。
    readings = iter((None, None, [False]))

    async def read_states(**arguments):
        """返回断线与恢复读数，并在读完后结束本次轮询。

        Args:
            arguments: Modbus 读取地址和数量。

        Returns:
            返回示例：
                None  # 通信中断或测试读取结束
                [False]  # 通信恢复时机器为 CLOSED
        """
        try:
            reading = next(readings)
        except StopIteration:
            runtime.stopping = True
            return None

        # 相邻失败读取推进一秒，确认真实中断后再返回恢复基线。
        io_clock.monotonic.return_value += 1.0
        return reading

    runtime.modbus_client = Mock(read_discrete_inputs=AsyncMock(side_effect=read_states))
    await asyncio.wait_for(runtime.listen_io(), 1)
    assert machine.active_cycle is (previous_cycle if previous_cycle_pending_close else None)
    runtime.stopping = False

    # 使用真实 worker 消费已观察到的完整事件序列。
    machine.handle_event = AsyncMock(wraps=machine.handle_event)
    listener = asyncio.create_task(runtime.run_worker("machine-1", machine.listen_events))
    try:
        await asyncio.wait_for(machine.queue.join(), 1)
        new_cycle_id = machine.camera.start_capture.call_args.args[0]
        new_context = machine.cycle_contexts[new_cycle_id]
        assert new_context.cycle.state == CycleState.FAILED
        assert new_context.cycle.errors == ["IO 通信中断"]
        assert machine.active_cycle_id is None
        assert not machine.waiting_cycle_reset
        assert machine.pending_reset_cycle_id is None

        # 中断只出现一次，不携带入队时尚未可靠确定的周期编号。
        handled_events = [call.args[0] for call in machine.handle_event.await_args_list]
        expected_types = [EventType.MACHINE_CLOSED] if previous_cycle_pending_close else []
        expected_types.extend([
            EventType.MACHINE_STARTED,
            EventType.IO_INTERRUPTED,
            EventType.IO_BASELINE_RECEIVED,
        ])
        assert [event.event_type for event in handled_events] == expected_types
        assert handled_events[-2].cycle_id is None
        assert runtime.io_previous_states == {0: False}

        # 已正常 CLOSE 的旧周期仍保留原来的后台处理状态。
        if previous_cycle_pending_close:
            assert previous_cycle.state == CycleState.RUNNING
            assert "IO 通信中断" not in previous_cycle.errors
        if new_context.failure_audit_task is not None:
            await new_context.failure_audit_task

        # 核对系统中断和新周期中断各保存一条异常。
        await asyncio.gather(*runtime.io_interruption_tasks)
        audit_calls = runtime.database.save_abnormal_event.call_args_list
        assert len(audit_calls) == 2
        assert [
            audit_call.kwargs.get("cycle_id") for audit_call in audit_calls
        ] == [None, new_cycle_id]
        assert runtime.failure is None
        assert runtime.shutdown_task is None
        assert runtime.accepting_signals
    finally:
        # 回收测试 worker 和相机替身保留的周期资源。
        runtime.stopping = True
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)
        await machine.release_resources("测试结束")


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_mode", ["immediate", "delayed", "reconnected"])
@pytest.mark.parametrize("interruption", [EventType.CYCLE_TIMEOUT, EventType.IO_INTERRUPTED])
async def test_queued_physical_close_resets_interrupted_cycle(
    reset_runtime: SystemRuntime, stop_mode: str, interruption: EventType,
    confirm_io_states,
) -> None:
    """确认中断后的同轮真实 CLOSE 解除复位等待并受理下一次 DI 启动。

    Args:
        reset_runtime: 使用真实 DI 入口及 FIFO 的单机运行时。
        stop_mode: 立即停流、延迟停流或停流期间重新建立 IO 基线。
        interruption: 先于真实 CLOSE 排队的周期中断事件。
        confirm_io_states: 回放稳定 DI 变化的测试工具。

    Returns:
        返回示例：
            None  # 旧轮只失败一次，后续真实 START 已创建新轮采集
    """
    # 用明确的入队和停流通知控制两种事件交错。
    runtime = reset_runtime
    machine = runtime.machines["1"]
    old = machine.active_cycle
    stop_entered = asyncio.Event()
    release_stop = asyncio.Event()
    close_queued = asyncio.Event()
    original_publish = runtime.publish_event
    delayed_stop = stop_mode != "immediate"
    listener = None
    closing = None

    async def stop_after_release(capture_task):
        """等待测试放行后完成本轮停流。

        Args:
            capture_task: 需要停流的所属采集任务。

        Returns:
            返回示例：
                None  # 停流等待已结束
        """
        stop_entered.set()
        await release_stop.wait()

    async def publish_and_notify(event):
        """保留真实事件路由并通知 CLOSE 已入队。

        Args:
            event: 待入队的机器事件。

        Returns:
            返回示例：
                None  # 机器级 CLOSE 已入队，由 worker 按 FIFO 处理
        """
        await original_publish(event)
        if event.event_type == EventType.MACHINE_CLOSED:
            assert event.cycle_id is None
            close_queued.set()

    runtime.publish_event = publish_and_notify
    if delayed_stop:
        machine.camera.inform_capture_workflow_stop.side_effect = stop_after_release
    try:
        # 即时停流时先排入两事件；延迟停流时在中断处理期间排入 CLOSE。
        await runtime.publish_event(RuntimeEvent(interruption, "1", old.cycle_id))
        if delayed_stop:
            listener = asyncio.create_task(machine.listen_events())
            await asyncio.wait_for(stop_entered.wait(), 1)
        if stop_mode == "reconnected":
            # 停流期间重新读到 OPEN，下一次下降沿仍属于尚未释放的现场轮。
            runtime.io_previous_states.clear()
            await confirm_io_states(runtime, [True])
        closing = asyncio.create_task(confirm_io_states(runtime, [False]))
        await asyncio.wait_for(close_queued.wait(), 1)
        assert machine.queue.qsize() == (1 if delayed_stop else 2)
        if listener is None:
            listener = asyncio.create_task(machine.listen_events())
        release_stop.set()
        await asyncio.wait_for(closing, 1)
        await asyncio.wait_for(machine.queue.join(), 1)

        # 真实下降沿完成复位，旧轮审计及回收不会改变复位结果。
        assert machine.active_cycle_id is None
        assert not machine.waiting_cycle_reset
        await runtime.wait_until_idle(1)
        assert not machine.cycle_contexts
        assert len(old.errors) == 1
        runtime.database.save_abnormal_event.assert_called_once()

        # 下一个真实上升沿立即创建新轮，不需要额外 CLOSE。
        await confirm_io_states(runtime, [True])
        await asyncio.wait_for(machine.queue.join(), 1)
        assert machine.active_cycle_id != old.cycle_id
        assert machine.active_cycle_id is not None
        machine.camera.start_capture.assert_called_once()
        assert runtime.io_previous_states == {0: True}
        assert runtime.failure is None
    finally:
        release_stop.set()
        if closing is not None and not closing.done():
            closing.cancel()
        if listener is not None:
            listener.cancel()
        await asyncio.gather(*(task for task in (closing, listener) if task is not None), return_exceptions=True)
        await machine.release_resources("测试结束")


@pytest.mark.asyncio
@pytest.mark.parametrize("new_state", ["active", "capacity", "camera", "io_baseline", "io_interruption"])
async def test_old_close_does_not_reset_new_physical_cycle(
    reset_runtime: SystemRuntime, new_state: str,
) -> None:
    """确认旧轮 CLOSE 不关闭新轮或解除新一轮的拒收与 IO 复位等待。

    Args:
        reset_runtime: 可接受新轮采集的单机运行时。
        new_state: 旧轮复位后建立的新现场状态。

    Returns:
        返回示例：
            None  # 旧 CLOSE 被隔离，无周期编号的真实 CLOSE 仍能正常复位
    """
    from dataclasses import replace

    # 中断旧轮并等待其上下文回收，复位归属仍须保留。
    runtime = reset_runtime
    machine = runtime.machines["1"]
    old = machine.active_cycle
    old_close = RuntimeEvent(EventType.MACHINE_CLOSED, "1", old.cycle_id)
    try:
        await machine.handle_event(RuntimeEvent(EventType.CYCLE_TIMEOUT, "1", old.cycle_id))
        await runtime.wait_until_idle(1)
        assert not machine.cycle_contexts
        assert machine.waiting_cycle_reset
        if new_state not in {"io_baseline", "io_interruption"}:
            await machine.handle_event(old_close)
            assert not machine.waiting_cycle_reset

        # 分别建立新轮现场占用、容量拒收、相机拒收和重连初始 OPEN。
        if new_state == "capacity":
            machine.config = replace(machine.config, max_inflight_cycles=1)
            machine.cycle_contexts["background"] = CycleContext(replace(old, cycle_id="background"))
        elif new_state == "camera":
            machine.camera.available = False
        elif new_state == "io_baseline":
            runtime.io_previous_states.clear()
            await runtime.handle_io_states([True])
        elif new_state == "io_interruption":
            await machine.handle_event(RuntimeEvent(EventType.IO_INTERRUPTED, "1"))
        if new_state not in {"io_baseline", "io_interruption"}:
            await machine.handle_machine_start()
        current = machine.active_cycle
        assert machine.waiting_cycle_reset is (new_state != "active")
        stop_count = machine.camera.inform_capture_workflow_stop.await_count

        # 重复旧 CLOSE 保留新现场状态，不触发新轮停流。
        await machine.handle_event(old_close)
        assert machine.active_cycle is current
        assert machine.waiting_cycle_reset is (new_state != "active")
        assert machine.camera.inform_capture_workflow_stop.await_count == stop_count
        if new_state == "active":
            assert current.capture_stop_time is None
            assert machine.frequency_adapter.active_cycle_id == current.cycle_id
        else:
            await machine.handle_machine_start()
            machine.camera.start_capture.assert_not_called()

            # 无所属周期的真实 CLOSE 仍可解除当前拒收或基线复位等待。
            await machine.handle_event(RuntimeEvent(EventType.MACHINE_CLOSED, "1"))
            assert not machine.waiting_cycle_reset
    finally:
        await machine.release_resources("测试结束")


@pytest.mark.asyncio
async def test_queued_di_cycles_keep_fifo_and_close_the_correct_cycle(
    reset_runtime,
    confirm_io_states,
):
    """验证连续启停按 FIFO 执行，排队中的 CLOSE 关闭对应的新周期。

    Args:
        reset_runtime: 使用真实机器业务和测试相机的运行时。
        confirm_io_states: 回放稳定 DI 变化的测试工具。

    Returns:
        返回示例：
            None  # 两轮依次启动和关闭，旧 CLOSE 完成前新 START 未执行
    """
    # 清除预置旧轮，从空闲现场开始接收真实 DI 边沿。
    runtime = reset_runtime
    machine = runtime.machines["1"]
    machine.cycle_contexts.clear()
    machine.active_cycle_id = None
    runtime.io_previous_states = {0: False}
    first_close_entered = asyncio.Event()
    first_close_release = asyncio.Event()

    async def stop_after_release(capture_task):
        """暂停首轮停流，后续停流直接通过。

        Args:
            capture_task: 当前周期的相机采集任务。

        Returns:
            返回示例：
                None  # 首轮已放行，当前相机停流完成
        """
        first_close_entered.set()
        await first_close_release.wait()

    # 保留真实事件处理，记录串行调用顺序。
    machine.camera.inform_capture_workflow_stop.side_effect = stop_after_release
    machine.handle_event = AsyncMock(wraps=machine.handle_event)
    listener = asyncio.create_task(machine.listen_events())
    try:
        # 首轮关闭阻塞时继续投递下一轮 START 和 CLOSE。
        await confirm_io_states(runtime, [True])
        await confirm_io_states(runtime, [False])
        await asyncio.wait_for(first_close_entered.wait(), 1)
        first_cycle = machine.active_cycle
        await asyncio.wait_for(confirm_io_states(runtime, [True]), 1)
        await asyncio.wait_for(confirm_io_states(runtime, [False]), 1)
        assert machine.queue.qsize() == 2
        assert machine.active_cycle is first_cycle
        machine.camera.start_capture.assert_called_once()

        # 放行后按顺序完成两轮启停，第二轮 CLOSE 未绑定旧轮编号。
        first_close_release.set()
        await asyncio.wait_for(machine.queue.join(), 1)
        assert machine.camera.start_capture.call_count == 2
        assert machine.camera.inform_capture_workflow_stop.await_count == 2
        assert machine.active_cycle is None
        assert [
            call.args[0].event_type for call in machine.handle_event.await_args_list
        ] == [
            EventType.MACHINE_STARTED,
            EventType.MACHINE_CLOSED,
            EventType.MACHINE_STARTED,
            EventType.MACHINE_CLOSED,
        ]
    finally:
        # 取消消费者并回收两轮任务。
        first_close_release.set()
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)
        await machine.release_resources("测试退出")
