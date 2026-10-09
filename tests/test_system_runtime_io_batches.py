"""验证同一批 DI 信号的机器隔离和任务取消。"""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from src.config_util import AppConfig
from src.database import Database
from src.enums import CycleState, EventType
from src.models import Cycle, FrequencyMeasurement, RuntimeEvent
from src.runtime.machine_runtime import CycleContext
from src.runtime.system_runtime import SystemRuntime


@pytest.fixture
def batch_runtime(tmp_path, monkeypatch, request):
    """建立只替代设备与存储边界的多机运行时。

    Args:
        tmp_path: 隔离测试目录。
        monkeypatch: pytest 属性替换工具。
        request: 可选机器编号列表，默认建立两台机器。

    Returns:
        返回示例：
            SystemRuntime(...)  # 多台已打开周期的机器，没有真实硬件或数据库
    """
    # 初始化有界队列，并通过固定资料建立机器。
    machine_numbers = getattr(request, "param", (1, 2))
    runtime = SystemRuntime(AppConfig(
        database_path=tmp_path / "test.sqlite",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        io_machine_channels={str(number): number - 1 for number in machine_numbers},
        event_queue_capacity=1,
        modbus_reconnect_interval_ms=1,
    ))
    machine_rows = [{
        "id": number,
        "machine_name": f"machine-{number}",
        "camera_serial": f"camera-{number}",
        "frequency_meter_serial": f"meter-{number}",
    } for number in machine_numbers]
    monkeypatch.setattr("src.runtime.system_runtime.MachineRepo.list_enabled", Mock(return_value=machine_rows))
    runtime.initialize_machines()
    runtime.database.save_abnormal_event = Mock()
    runtime.accepting_signals = True
    runtime.io_previous_states = {number - 1: True for number in machine_numbers}

    # 为每台机器准备活动周期和关闭前的频率。
    for machine_id, machine in runtime.machines.items():
        cycle = Cycle(
            cycle_id=f"cycle-{machine_id}",
            machine_id=machine_id,
            camera_serial=f"camera-{machine_id}",
            frequency_meter_serial=f"meter-{machine_id}",
            capture_id=f"capture-{machine_id}",
            start_time="2026-10-05T00:00:00+00:00",
            capture_start_time=0.0,
        )
        cycle.measurement_frequencies.append(FrequencyMeasurement(cycle.cycle_id, f"meter-{machine_id}", 10.0))
        machine.cycle_contexts[cycle.cycle_id] = CycleContext(cycle)
        machine.active_cycle_id = cycle.cycle_id
        machine.frequency_adapter.active_cycle_id = cycle.cycle_id
        machine.camera.inform_capture_workflow_stop = AsyncMock()
    return runtime


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_times", [(0.0,), (0.0, 0.4, 0.79)])
async def test_transient_io_failure_keeps_all_active_cycles_running(
    batch_runtime,
    io_clock,
    failure_times,
):
    """验证短暂通信失败不会中断真实 FIFO 中正在运行的机器周期。

    Args:
        batch_runtime: 带两台活动机器和真实 FIFO 的运行时。
        io_clock: 可控制的 IO 单调时钟。
        failure_times: 连续短暂失败的读取时刻。

    Returns:
        返回示例：
            None  # 两台机器的周期和频率接收仍正常，未发出相机停流
    """
    # 保存两台机器的原活动周期。
    runtime = batch_runtime
    active_cycles = {
        machine_id: machine.active_cycle
        for machine_id, machine in runtime.machines.items()
    }

    # 记录真实事件投递。
    runtime.publish_event = AsyncMock(wraps=runtime.publish_event)

    # 安排短暂读取失败和恢复的 DI 序列。
    readings = iter([
        *((reading_time, None) for reading_time in failure_times),
        (0.8, [True, True]),
    ])

    async def read_states(**arguments):
        """返回短暂失败读数，并在八百毫秒时恢复原 OPEN 状态。

        Args:
            arguments: DI 读取地址和通道数量。

        Returns:
            返回示例：
                None  # 读取失败或测试轮询结束
                [True, True]  # 两台机器保持原来的 OPEN 状态
        """
        # 读取脚本耗尽后结束真实监听循环。
        try:
            reading_time, states = next(readings)
        except StopIteration:
            runtime.stopping = True
            return None

        # 将本轮读取时间交给通信失败检测。
        io_clock.monotonic.return_value = reading_time
        return states

    # 启动真实机器 worker，并执行通信失败和恢复读取。
    input_reader = AsyncMock(side_effect=read_states)
    runtime.modbus_client = Mock(read_discrete_inputs=input_reader)
    listeners = [
        asyncio.create_task(machine.listen_events())
        for machine in runtime.machines.values()
    ]
    try:
        await runtime.listen_io()
        runtime.publish_event.assert_not_awaited()
        assert runtime.io_previous_states == {0: True, 1: True}

        # 确认全部周期仍运行，频率接收和相机采集未被中断。
        for machine_id, machine in runtime.machines.items():
            await asyncio.wait_for(machine.queue.join(), 1)
            cycle = active_cycles[machine_id]
            assert machine.active_cycle is cycle
            assert cycle.state == CycleState.RUNNING
            assert cycle.errors == []
            assert cycle.capture_stop_time is None
            assert machine.frequency_adapter.active_cycle_id == cycle.cycle_id
            machine.camera.inform_capture_workflow_stop.assert_not_awaited()
        assert runtime.failure is None
    finally:
        # 回收测试 worker 和活动周期资源。
        for listener in listeners:
            listener.cancel()
        await asyncio.gather(*listeners, return_exceptions=True)
        for machine in runtime.machines.values():
            await machine.release_resources("测试退出")


@pytest.mark.asyncio
@pytest.mark.parametrize("signal_source", ["physical_close", "io_interruption"])
async def test_slow_first_capture_stop_does_not_delay_other_machine(
    batch_runtime,
    signal_source,
    io_clock,
    confirm_io_states,
):
    """确认同批 CLOSE 或断线中断不会被第一台机器的停流等待阻塞。

    Args:
        batch_runtime: 带两个活动周期的运行时。
        signal_source: 正常 DI 下降沿或 IO 断线。
        io_clock: 可控制的 IO 单调时钟。
        confirm_io_states: 回放稳定 DI 变化的测试工具。

    Returns:
        None  # 第二台机器及时停止归集频率，关闭后的读数没有进入最终结果
    """
    # 阻塞第一台机器的停流，并记录第二台机器已开始关闭。
    runtime = batch_runtime
    first_machine = runtime.machines["1"]
    second_machine = runtime.machines["2"]
    second_cycle = second_machine.active_cycle
    first_stop_entered = asyncio.Event()
    first_stop_release = asyncio.Event()
    second_close_entered = asyncio.Event()

    async def stop_after_release(capture_task):
        """等候放行后返回本轮停流完成。

        Args:
            capture_task: 第一台机器所属的采集任务。

        Returns:
            None  # 第一台机器停流已完成
        """
        first_stop_entered.set()
        await first_stop_release.wait()

    first_machine.camera.inform_capture_workflow_stop.side_effect = stop_after_release
    second_machine.notify_onsite_phase_closed = lambda *arguments: second_close_entered.set()
    listeners = [asyncio.create_task(machine.listen_events()) for machine in runtime.machines.values()]
    batch_task = None

    async def read_failed_states(**arguments):
        """推进失败持续时间并返回本次读取失败。

        Args:
            arguments: DI 读取地址和通道数量。

        Returns:
            返回示例：
                None  # 本次没有有效 DI 状态
        """
        io_clock.monotonic.return_value += 1.0
        return None

    try:
        # 从真实 DI 批次入口或 IO 断线入口产生两个关闭信号。
        if signal_source == "physical_close":
            batch_task = asyncio.create_task(confirm_io_states(runtime, [False, False]))
        else:
            runtime.modbus_client = Mock(
                read_discrete_inputs=AsyncMock(side_effect=read_failed_states),
            )
            batch_task = asyncio.create_task(runtime.listen_io())
        await asyncio.wait_for(first_stop_entered.wait(), 1)
        await asyncio.wait_for(second_close_entered.wait(), 5)

        # 第一台机器仍未完成时，第二台机器已冻结频率并发出停流通知。
        assert not first_stop_release.is_set()
        assert second_cycle.capture_stop_time is not None
        assert second_machine.frequency_adapter.active_cycle_id is None
        second_machine.camera.inform_capture_workflow_stop.assert_awaited_once()
        if signal_source == "physical_close":
            await asyncio.wait_for(batch_task, 1)
        else:
            assert not batch_task.done()

        # 后续读数仍由真实 FIFO 处理，不能覆盖关闭前的最终频率。
        await runtime.publish_event(RuntimeEvent(
            EventType.FREQUENCY_MEASURED,
            "2",
            second_cycle.cycle_id,
            FrequencyMeasurement(second_cycle.cycle_id, "meter-2", 99.0),
        ))
        await second_machine.queue.join()
        assert [measurement.value_hz for measurement in second_cycle.measurement_frequencies] == [10.0]
        if signal_source == "physical_close":
            assert second_cycle.final_frequency.value_hz == 10.0
        else:
            assert second_cycle.final_frequency is None

        # 放行第一台机器后，本批信号处理完整结束。
        runtime.stopping = True
        first_stop_release.set()
        await asyncio.wait_for(batch_task, 1)
        if signal_source == "physical_close":
            assert runtime.io_previous_states == {0: False, 1: False}
    finally:
        # 回收测试任务和未完成周期。
        first_stop_release.set()
        tasks = [*listeners, *([batch_task] if batch_task is not None else [])]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for machine in runtime.machines.values():
            await machine.release_resources("测试退出")


@pytest.mark.asyncio
async def test_io_recovery_baseline_follows_interruption_without_waiting_for_stop(
    batch_runtime,
    io_clock,
):
    """验证慢停流期间继续读取 DI，恢复基线按 FIFO 排在中断之后。

    Args:
        batch_runtime: 带两台活动机器和真实 FIFO 的运行时。
        io_clock: 可控制的 IO 单调时钟。

    Returns:
        返回示例：
            None  # 恢复后的 CLOSED 最终解除等待复位，未触发系统故障
    """
    # 使用真实临时数据库保存周期失败和独立 IO 中断异常。
    runtime = batch_runtime
    runtime.database.initialize()
    runtime.database.save_abnormal_event = Mock(
        wraps=Database.save_abnormal_event.__get__(runtime.database),
    )

    # 暂停第一台机器的中断停流，保留真实事件处理流程。
    first_machine = runtime.machines["1"]
    second_machine = runtime.machines["2"]
    stop_entered = asyncio.Event()
    stop_release = asyncio.Event()
    recovery_dispatched = asyncio.Event()
    polling_release = asyncio.Event()
    first_machine.handle_event = AsyncMock(wraps=first_machine.handle_event)

    async def stop_after_release(capture_task):
        """等待测试放行第一台机器停流。

        Args:
            capture_task: 本轮相机采集任务。

        Returns:
            返回示例：
                None  # 本轮停流结束
        """
        stop_entered.set()
        await stop_release.wait()

    first_machine.camera.inform_capture_workflow_stop.side_effect = stop_after_release
    read_count = 0

    async def read_states(**arguments):
        """连续失败达到确认期限后，在停流期间返回 CLOSED。

        Args:
            arguments: DI 读取地址与数量。

        Returns:
            返回示例：
                None  # 连续读取失败
                [False, False]  # 两台机器恢复后的 CLOSED 基线
        """
        nonlocal read_count
        read_count += 1
        io_clock.monotonic.return_value += 1.0
        if read_count <= 2:
            return None
        if read_count == 3:
            await stop_entered.wait()
            return [False, False]
        recovery_dispatched.set()
        await polling_release.wait()
        return [False, False]

    # 启动现有机器 worker 和真实 DI 监听。
    runtime.modbus_client = Mock(
        read_discrete_inputs=AsyncMock(side_effect=read_states),
        disconnect=AsyncMock(),
    )
    runtime.worker_tasks = [
        asyncio.create_task(runtime.run_worker(machine_id, machine.listen_events))
        for machine_id, machine in runtime.machines.items()
    ]
    runtime.worker_tasks.append(
        asyncio.create_task(runtime.run_worker("DI", runtime.listen_io))
    )
    try:
        # 第一台仍在停流时，恢复读取和基线投递已经完成。
        await asyncio.wait_for(recovery_dispatched.wait(), 1)
        assert read_count >= 3
        assert not stop_release.is_set()
        assert first_machine.queue.qsize() == 1
        assert first_machine.waiting_cycle_reset
        assert runtime.io_previous_states == {0: False, 1: False}

        # 第二台先完成中断和恢复，不等待第一台停流。
        await asyncio.wait_for(second_machine.queue.join(), 1)
        assert second_machine.active_cycle_id is None
        assert not second_machine.waiting_cycle_reset
        assert runtime.failure is None

        # 活动周期中断的同时保留一条不关联周期的 IO 异常。
        await asyncio.gather(*runtime.io_interruption_tasks)
        abnormal_events = runtime.database.abnormal_event_repo.list_events()
        io_interruptions = [
            event for event in abnormal_events
            if event["event_type"] == EventType.IO_INTERRUPTED
            and event["cycle_id"] is None
        ]
        assert len(io_interruptions) == 1
        assert io_interruptions[0]["reason"] == "IO 通信中断"
        assert io_interruptions[0]["machine_id"] == ""
        assert runtime.accepting_signals
        assert runtime.shutdown_task is None

        # 放行停流后，第一台按观察顺序应用中断与恢复基线。
        stop_release.set()
        await asyncio.wait_for(first_machine.queue.join(), 1)
        await runtime.wait_until_idle(1)
        assert [
            call.args[0].event_type
            for call in first_machine.handle_event.await_args_list
        ] == [EventType.IO_INTERRUPTED, EventType.IO_BASELINE_RECEIVED]
        assert first_machine.active_cycle_id is None
        assert not first_machine.waiting_cycle_reset
        assert first_machine.pending_reset_cycle_id is None
        assert runtime.failure is None

        # 周期失败记录与系统级中断记录同时保留。
        abnormal_events = runtime.database.abnormal_event_repo.list_events()
        failed_cycle_ids = {
            event["cycle_id"] for event in abnormal_events
            if event["reason"] == "IO 通信中断"
            and event["cycle_id"] is not None
        }
        assert failed_cycle_ids == {"cycle-1", "cycle-2"}
    finally:
        # 放行测试等待并沿原停止流程回收全部资源。
        runtime.stopping = True
        stop_release.set()
        polling_release.set()
        await runtime.stop()


@pytest.mark.asyncio
async def test_di_queue_overflow_isolates_without_waiting_for_slow_machine(
    batch_runtime,
    io_clock,
):
    """验证首机关闭阻塞且队列溢出后，后续 DI 仍能启动另一台机器。

    Args:
        batch_runtime: 每机队列容量为一的真实运行时。
        io_clock: 可控制的 IO 单调时钟。

    Returns:
        返回示例：
            None  # 首机失败收尾，另一台继续运行，正常停止释放设备锁
    """
    from src.enums import CycleState

    # 保留首机真实关闭流程，第二台等待后续 DI 启动。
    runtime = batch_runtime
    first_machine = runtime.machines["1"]
    cycle = first_machine.active_cycle
    second_machine = runtime.machines["2"]
    second_machine.cycle_contexts.clear()
    second_machine.active_cycle_id = None
    runtime.io_previous_states[1] = False
    for machine in runtime.machines.values():
        machine.camera.stop = AsyncMock()
    runtime.text_recognizer.close_async = AsyncMock()
    runtime.text_recognizer.request_abort = Mock()
    runtime.database.close = Mock()
    close_entered = asyncio.Event()
    close_release = asyncio.Event()
    second_started = asyncio.Event()
    second_machine.handle_machine_start = AsyncMock(
        side_effect=lambda event: second_started.set()
    )

    async def stop_after_release(capture_task):
        """暂停首机的实际停流等待。

        Args:
            capture_task: 当前周期的相机采集任务。

        Returns:
            返回示例：
                None  # 测试放行后完成停流
        """
        close_entered.set()
        await close_release.wait()

    first_machine.camera.inform_capture_workflow_stop.side_effect = stop_after_release
    read_count = 0

    async def read_states(**arguments):
        """先让首机溢出，再在下一轮读取第二台的 START。

        Args:
            arguments: DI 读取地址和通道数量。

        Returns:
            返回示例：
                [False, True]  # 首机保持关闭，第二台启动
        """
        nonlocal read_count
        read_count += 1
        io_clock.monotonic.return_value += 0.2
        if read_count <= 2:
            return [False, False]
        await close_entered.wait()
        return [read_count <= 4, read_count >= 6]

    # 启动真实 DI 和机器 worker，并持有测试设备锁。
    runtime.modbus_client = Mock(
        read_discrete_inputs=AsyncMock(side_effect=read_states),
        disconnect=AsyncMock(),
    )
    runtime.hardware_lock.path = runtime.config.database_path.parent / "test-owner.lock"
    runtime.hardware_lock.acquire()
    runtime.handle_system_failure = Mock(wraps=runtime.handle_system_failure)
    original_tasks = asyncio.all_tasks()
    runtime.worker_tasks = [
        asyncio.create_task(runtime.run_worker(machine_id, machine.listen_events))
        for machine_id, machine in runtime.machines.items()
    ]
    runtime.worker_tasks.append(
        asyncio.create_task(runtime.run_worker("DI", runtime.listen_io))
    )
    worker_tasks = list(runtime.worker_tasks)
    try:
        # 首机相机仍阻塞时，第二台的稳定 START 已执行。
        await asyncio.wait_for(second_started.wait(), 1)
        reason = "机器事件队列已满 machine_id=1"
        assert first_machine.machine_failure_reason == reason
        assert not close_release.is_set()
        assert read_count >= 7
        assert runtime.failure is None
        assert runtime.shutdown_task is None
        assert runtime.accepting_signals
        assert runtime.io_previous_states == {0: False, 1: True}
        runtime.text_recognizer.request_abort.assert_not_called()
        runtime.handle_system_failure.assert_not_called()
        second_machine.handle_machine_start.assert_awaited_once()

        # 停流结束后首机只做失败收尾，积压 START 不会再启动周期。
        close_release.set()
        await asyncio.wait_for(first_machine.queue.join(), 1)
        await runtime.wait_until_idle(1)
        assert cycle.state == CycleState.FAILED
        assert cycle.errors == [reason]
        assert first_machine.active_cycle_id is None
        assert not first_machine.cycle_contexts
        assert not runtime.worker_tasks[0].done()

        # 正常停止仍回收全部 worker 和硬件锁，不追加系统故障。
        await asyncio.wait_for(runtime.stop(), 1)
        assert all(task.done() for task in worker_tasks)
        assert not runtime.worker_tasks
        assert asyncio.all_tasks() == original_tasks
        assert runtime.failure is None
        assert runtime.cleanup_diagnostics == []
        assert not runtime.cleanup_failed
        runtime.handle_system_failure.assert_not_called()
        runtime.modbus_client.disconnect.assert_awaited_once()
        runtime.database.close.assert_called_once()
        assert runtime.hardware_lock.file is None
        runtime.hardware_lock.acquire()
        runtime.hardware_lock.release()
    finally:
        close_release.set()
        await runtime.stop()
        runtime.hardware_lock.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_runtime", [(1, 2, 3)], indirect=True)
@pytest.mark.parametrize("overflow_machine_id", ["1", "2"])
async def test_di_batch_overflow_continues_other_machines_and_updates_baseline(
    batch_runtime, overflow_machine_id,
    confirm_io_states,
):
    """验证首台或中间机器队列满不打断批次，已观察到的基线正常推进。

    Args:
        batch_runtime: 每机队列容量为一的三机运行时。
        overflow_machine_id: 预先填满队列的机器编号。
        confirm_io_states: 回放稳定 DI 变化的测试工具。

    Returns:
        返回示例：
            None  # 故障机已隔离，其他机器成功入队，同一电平不重复投递
    """
    # 填满指定机器队列，准备同批 START、START、CLOSE。
    runtime = batch_runtime
    runtime.io_previous_states = {0: False, 1: False, 2: True}
    existing_event = RuntimeEvent(EventType.MACHINE_STARTED, overflow_machine_id)
    await runtime.publish_event(existing_event)
    runtime.notify_system_failure = Mock()
    try:
        # 投递不中断，故障机和正常机器的已观察状态均更新。
        await confirm_io_states(runtime, [True, True, False])
        failed_machine = runtime.machines[overflow_machine_id]
        assert failed_machine.event_queue_failed
        assert runtime.failure is None
        assert runtime.shutdown_task is None
        assert runtime.accepting_signals
        assert runtime.io_previous_states == {0: True, 1: True, 2: False}
        runtime.notify_system_failure.assert_not_called()

        # 再次读取同样电平不会重复投递或使正常机器溢出。
        await confirm_io_states(runtime, [True, True, False])
        for machine_id, machine in runtime.machines.items():
            event = machine.queue.get_nowait()
            machine.queue.task_done()
            assert machine.queue.empty()
            if machine_id == overflow_machine_id:
                assert event.event_id == existing_event.event_id
            else:
                expected_type = (
                    EventType.MACHINE_CLOSED if machine_id == "3"
                    else EventType.MACHINE_STARTED
                )
                assert event.event_type == expected_type
                assert machine.machine_failure_reason is None
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_worker_failure_after_enqueue_reaches_system_failure(
    batch_runtime,
    confirm_io_states,
):
    """确认 DI 投递结束后的机器异常仍进入系统故障流程。

    Args:
        batch_runtime: 两机 DI 运行时。
        confirm_io_states: 回放稳定 DI 变化的测试工具。

    Returns:
        None  # 原始错误保留在系统故障中，批次发送任务已经全部结束
    """
    # 保留真实 worker 故障登记，仅替代资源清理入口和相机停流。
    runtime = batch_runtime
    first_machine = runtime.machines["1"]
    second_machine = runtime.machines["2"]
    original_error = RuntimeError("原始机器处理失败")
    failure_allowed = asyncio.Event()

    async def fail_after_release(**arguments):
        """等待 DI 返回后抛出机器关闭异常。

        Args:
            arguments: 关闭当前周期使用的参数。

        Returns:
            返回示例：
                无正常返回值  # 抛出原始机器处理异常
        """
        await failure_allowed.wait()
        raise original_error

    first_machine.end_onsite_phase = AsyncMock(side_effect=fail_after_release)
    runtime._shutdown_system_and_release_resources = AsyncMock()
    second_stop_release = asyncio.Event()
    second_stop_entered = asyncio.Event()

    async def stop_after_release(capture_task):
        """将第二台机器停流暂停到测试清理阶段。

        Args:
            capture_task: 第二台机器的采集任务。

        Returns:
            None  # 测试已允许第二台机器停流结束
        """
        second_stop_entered.set()
        await second_stop_release.wait()

    second_machine.camera.inform_capture_workflow_stop.side_effect = stop_after_release
    original_tasks = asyncio.all_tasks()
    listeners = [
        asyncio.create_task(runtime.run_worker(f"machine-{machine_id}", machine.listen_events))
        for machine_id, machine in runtime.machines.items()
    ]
    batch_worker = asyncio.create_task(confirm_io_states(runtime, [False, False]))
    try:
        # 两台机器仍在处理时，DI 已完成投递并更新边沿基线。
        await asyncio.wait_for(batch_worker, 1)
        await asyncio.wait_for(second_stop_entered.wait(), 1)
        assert runtime.failure is None
        assert runtime.io_previous_states == {0: False, 1: False}

        # 放行第一台的关闭异常，由机器 worker 上报原始故障。
        failure_allowed.set()
        await asyncio.wait_for(runtime.failure_event.wait(), 1)
        await runtime.shutdown_task
        assert runtime.failure is original_error
        assert not runtime.accepting_signals

        # 批次没有遗留发送协程，第二台事件消费者可由停止流程正常取消。
        assert asyncio.all_tasks() - original_tasks <= set(listeners) | {runtime.system_failure_audit_task}
        assert listeners[0].done()
        assert not listeners[1].done()
    finally:
        # 结束机器任务，并回收测试周期。
        runtime.stopping = True
        second_stop_release.set()
        cleanup_tasks = [*listeners, batch_worker, runtime.system_failure_audit_task]
        for task in cleanup_tasks:
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*cleanup_tasks, return_exceptions=True)
        first_machine.end_onsite_phase = AsyncMock()
        for machine in runtime.machines.values():
            await machine.release_resources("测试退出")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "slow_signal", [EventType.MACHINE_STARTED, EventType.MACHINE_CLOSED]
)
async def test_next_di_read_continues_during_machine_signal(
    batch_runtime,
    slow_signal,
    io_clock,
):
    """验证首机启停阻塞期间，下一轮 DI 仍能发现并投递另一台的启动。

    Args:
        batch_runtime: 两台使用真实 FIFO 的机器运行时。
        slow_signal: 首机需要暂停的 START 或 CLOSE。
        io_clock: 可控制的 IO 单调时钟。

    Returns:
        返回示例：
            None  # 首机尚未结束，第二台已收到下一轮 START
    """
    # 设置两台机器的原始电平和首机业务阻塞点。
    runtime = batch_runtime
    first_machine = runtime.machines["1"]
    second_machine = runtime.machines["2"]
    first_entered = asyncio.Event()
    first_release = asyncio.Event()
    second_started = asyncio.Event()
    first_state = slow_signal == EventType.MACHINE_STARTED
    runtime.io_previous_states = {0: not first_state, 1: False}

    async def wait_for_release(*arguments):
        """暂停首机的启动或相机停流。

        Args:
            arguments: 当前业务操作的参数。

        Returns:
            返回示例：
                None  # 测试已放行首机业务
        """
        first_entered.set()
        await first_release.wait()

    # CLOSE 使用真实周期关闭，START 在机器业务入口等待放行。
    if first_state:
        first_machine.handle_machine_start = AsyncMock(side_effect=wait_for_release)
    else:
        first_machine.camera.inform_capture_workflow_stop.side_effect = wait_for_release
    second_machine.handle_machine_start = AsyncMock(
        side_effect=lambda event: second_started.set()
    )
    read_count = 0

    async def read_states(**arguments):
        """在首机业务开始后返回第二台的新启动电平。

        Args:
            arguments: Modbus 读取地址和数量。

        Returns:
            返回示例：
                [False, True]  # 首机关闭、第二台启动
        """
        nonlocal read_count
        read_count += 1
        io_clock.monotonic.return_value += 0.2
        if read_count <= 2:
            return [first_state, False]
        await first_entered.wait()
        return [first_state, True]

    # 启动真实 DI 循环和各机事件消费者。
    runtime.modbus_client = Mock()
    runtime.modbus_client.read_discrete_inputs = AsyncMock(side_effect=read_states)
    listeners = [
        asyncio.create_task(machine.listen_events())
        for machine in runtime.machines.values()
    ]
    polling_task = asyncio.create_task(runtime.listen_io())
    try:
        await asyncio.wait_for(second_started.wait(), 1)
        assert first_entered.is_set()
        assert not first_release.is_set()
        assert read_count >= 2
        second_machine.handle_machine_start.assert_awaited_once()
    finally:
        # 停止监听并回收测试周期。
        runtime.stopping = True
        first_release.set()
        for task in [polling_task, *listeners]:
            task.cancel()
        await asyncio.gather(polling_task, *listeners, return_exceptions=True)
        for machine in runtime.machines.values():
            await machine.release_resources("测试退出")


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_runtime", [(1, 2, 3)], indirect=True)
async def test_mixed_di_batch_returns_after_all_events_are_queued(
    batch_runtime,
    confirm_io_states,
):
    """验证三台机器的混合启停信号入队后立即返回。

    Args:
        batch_runtime: 三台尚未启动 worker 的机器运行时。
        confirm_io_states: 回放稳定 DI 变化的测试工具。

    Returns:
        返回示例：
            None  # CLOSE、START、CLOSE 均已入队，没有等待业务执行
    """
    # 准备同一轮三个边沿，保持所有 worker 尚未启动。
    runtime = batch_runtime
    runtime.io_previous_states = {0: True, 1: False, 2: True}
    original_tasks = asyncio.all_tasks()
    await asyncio.wait_for(confirm_io_states(runtime, [False, True, False]), 1)

    # 核对各机独立收到无回执的现场信号。
    expected_types = [
        EventType.MACHINE_CLOSED,
        EventType.MACHINE_STARTED,
        EventType.MACHINE_CLOSED,
    ]
    for machine, event_type in zip(runtime.machines.values(), expected_types):
        event = machine.queue.get_nowait()
        assert event.event_type == event_type
        assert event.acknowledgement is None
        assert event.cycle_id is None
        machine.queue.task_done()
    assert runtime.io_previous_states == {0: False, 1: True, 2: False}
    assert asyncio.all_tasks() == original_tasks

    # 回收测试预置周期。
    for machine in runtime.machines.values():
        await machine.release_resources("测试退出")


@pytest.mark.asyncio
@pytest.mark.parametrize("application_exit", [False, True])
async def test_stop_reclaims_di_and_machine_workers(
    batch_runtime,
    application_exit,
    io_clock,
):
    """验证启停投递解耦后，系统停止仍回收 DI 和各机 worker。

    Args:
        batch_runtime: 使用真实监听任务和停止流程的运行时。
        application_exit: 是否通过应用退出跳过正常周期排空等待。
        io_clock: 可控制的 IO 单调时钟。

    Returns:
        返回示例：
            None  # 信号入口关闭，监听任务退出，队列排空且无遗留任务
    """
    # 清除预置周期，替代硬件与数据库关闭边界。
    runtime = batch_runtime
    for machine in runtime.machines.values():
        machine.cycle_contexts.clear()
        machine.active_cycle_id = None
        machine.camera.stop = AsyncMock()
    runtime.text_recognizer.close_async = AsyncMock()
    runtime.database.close = Mock()
    close_entered = asyncio.Event()
    close_release = asyncio.Event()
    next_read_entered = asyncio.Event()

    async def close_after_release(**arguments):
        """将首机关闭暂停到正常停止或取消收尾阶段。

        Args:
            arguments: 现场关闭操作的参数。

        Returns:
            返回示例：
                None  # 当前关闭等待已结束
        """
        close_entered.set()
        await close_release.wait()

    runtime.machines["1"].end_onsite_phase = AsyncMock(side_effect=close_after_release)
    read_count = 0

    async def read_states(**arguments):
        """投递首轮关闭后暂停下一轮读取，等待退出取消。

        Args:
            arguments: Modbus 请求地址和数量。

        Returns:
            返回示例：
                [False, False]  # 两台机器均收到关闭边沿
        """
        nonlocal read_count
        read_count += 1
        io_clock.monotonic.return_value += 0.2
        if read_count <= 2:
            return [False, False]
        next_read_entered.set()
        await asyncio.Event().wait()

    # 登记真实机器和 DI worker，交由既有停止流程管理。
    runtime.modbus_client = Mock(
        read_discrete_inputs=AsyncMock(side_effect=read_states),
        disconnect=AsyncMock(),
    )
    original_tasks = asyncio.all_tasks()
    runtime.worker_tasks = [
        asyncio.create_task(runtime.run_worker(machine_id, machine.listen_events))
        for machine_id, machine in runtime.machines.items()
    ]
    runtime.worker_tasks.append(
        asyncio.create_task(runtime.run_worker("DI", runtime.listen_io))
    )
    worker_tasks = list(runtime.worker_tasks)
    stop_task = None
    try:
        await asyncio.wait_for(close_entered.wait(), 1)
        await asyncio.wait_for(next_read_entered.wait(), 1)
        if application_exit:
            runtime.application_exit_requested.set()
        stop_task = asyncio.create_task(runtime.stop())

        # 停止入口关闭后拒绝新的机器信号。
        async with asyncio.timeout(1):
            while runtime.accepting_signals:
                await asyncio.sleep(0)
        with pytest.raises(RuntimeError, match="监测系统当前未接收信号"):
            await runtime.enqueue_machine_signal(EventType.MACHINE_STARTED, "1")

        # 正常停止等待已有关闭，应用退出可取消已有关闭。
        close_release.set()
        await asyncio.wait_for(stop_task, 1)
        assert all(task.done() for task in worker_tasks)
        assert not runtime.worker_tasks
        assert runtime.failure is None
        assert asyncio.all_tasks() == original_tasks
        runtime.modbus_client.disconnect.assert_awaited_once()
        runtime.database.close.assert_called_once()
        for machine in runtime.machines.values():
            assert machine.queue.empty()
            await asyncio.wait_for(machine.queue.join(), 1)
    finally:
        # 即使断言失败也放行关闭并等待统一收尾。
        close_release.set()
        await runtime.stop()
        if stop_task is not None:
            await asyncio.gather(stop_task, return_exceptions=True)
