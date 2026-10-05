"""验证同一批 DI 信号的机器隔离和任务取消。"""

import asyncio
from functools import partial
from unittest.mock import AsyncMock, Mock

import pytest

from src.config_util import AppConfig
from src.enums import EventType
from src.models import Cycle, FrequencyMeasurement, RuntimeEvent
from src.runtime.machine_runtime import CycleContext
from src.runtime.system_runtime import SystemRuntime


@pytest.fixture
def batch_runtime(tmp_path, monkeypatch):
    """建立两台只替代设备与存储边界的运行时。

    Args:
        tmp_path: 隔离测试目录。
        monkeypatch: pytest 属性替换工具。

    Returns:
        SystemRuntime(...)  # 两台已打开周期的机器，没有真实硬件或数据库
    """
    # 初始化有界队列，并通过固定资料建立机器。
    runtime = SystemRuntime(AppConfig(
        database_path=tmp_path / "test.sqlite",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        io_machine_channels={"1": 0, "2": 1},
        event_queue_capacity=1,
        modbus_reconnect_interval_ms=1,
    ))
    machine_rows = [{
        "id": number,
        "machine_name": f"machine-{number}",
        "camera_serial": f"camera-{number}",
        "frequency_meter_serial": f"meter-{number}",
    } for number in (1, 2)]
    monkeypatch.setattr("src.runtime.system_runtime.MachineRepo.list_enabled", Mock(return_value=machine_rows))
    runtime.initialize_machines()
    runtime.database.save_abnormal_event = Mock()
    runtime.accepting_signals = True
    runtime.io_previous_states = {0: True, 1: True}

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
@pytest.mark.parametrize("signal_source", ["physical_close", "io_interruption"])
async def test_slow_first_capture_stop_does_not_delay_other_machine(batch_runtime, signal_source):
    """确认同批 CLOSE 或断线中断不会被第一台机器的停流等待阻塞。

    Args:
        batch_runtime: 带两个活动周期的运行时。
        signal_source: 正常 DI 下降沿或 IO 断线。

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
    try:
        # 从真实 DI 批次入口或 IO 断线入口产生两个关闭信号。
        if signal_source == "physical_close":
            batch_task = asyncio.create_task(runtime.handle_io_states([False, False]))
        else:
            runtime.modbus_client = Mock(read_discrete_inputs=AsyncMock(return_value=None))
            batch_task = asyncio.create_task(runtime.listen_io())
        await asyncio.wait_for(first_stop_entered.wait(), 1)
        await asyncio.wait_for(second_close_entered.wait(), 0.2)

        # 第一台机器仍未完成时，第二台机器已冻结频率并发出停流通知。
        assert not first_stop_release.is_set()
        assert second_cycle.capture_stop_time is not None
        assert second_machine.frequency_adapter.active_cycle_id is None
        second_machine.camera.inform_capture_workflow_stop.assert_awaited_once()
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
async def test_saturated_first_machine_does_not_block_other_di_close(batch_runtime):
    """确认第一台机器等待队列空位时，第二台机器仍及时收到同批 CLOSE。

    Args:
        batch_runtime: 单格队列的两机运行时。

    Returns:
        None  # 第二台机器关闭完成，第一台机器随后按 FIFO 完成关闭
    """
    # 填满第一台队列，仅启动第二台机器的事件消费。
    runtime = batch_runtime
    first_machine = runtime.machines["1"]
    second_machine = runtime.machines["2"]
    first_cycle = first_machine.active_cycle
    second_closed = asyncio.Event()
    second_machine.notify_onsite_phase_closed = lambda *arguments: second_closed.set()
    await runtime.publish_event(RuntimeEvent(
        EventType.FREQUENCY_MEASURED,
        "1",
        first_cycle.cycle_id,
        FrequencyMeasurement(first_cycle.cycle_id, "meter-1", 20.0),
    ))
    listeners = [asyncio.create_task(second_machine.listen_events())]
    batch_task = asyncio.create_task(runtime.handle_io_states([False, False]))
    try:
        # 第一台队列没有空位时，第二台关闭已独立完成。
        await asyncio.wait_for(second_closed.wait(), 0.2)
        assert first_cycle.capture_stop_time is None
        assert first_machine.queue.full()
        assert not batch_task.done()
        assert second_machine.active_cycle_id is None

        # 恢复第一台消费后，先前频率按原有 FIFO 进入结算。
        listeners.append(asyncio.create_task(first_machine.listen_events()))
        await asyncio.wait_for(batch_task, 1)
        assert first_cycle.final_frequency.value_hz == 20.0
        assert runtime.io_previous_states == {0: False, 1: False}
    finally:
        # 回收批次任务及两台机器上下文。
        for task in [*listeners, batch_task]:
            if not task.done():
                task.cancel()
        await asyncio.gather(*listeners, batch_task, return_exceptions=True)
        for machine in runtime.machines.values():
            await machine.release_resources("测试退出")


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["parent_cancel", "signal_error"])
async def test_di_batch_drains_signal_tasks_on_cancellation_or_failure(batch_runtime, ending):
    """确认父任务取消或单个信号失败时，同批发送任务全部结束。

    Args:
        batch_runtime: 两机 DI 运行时。
        ending: 取消整个批次或让一个信号处理失败。

    Returns:
        None  # 没有遗留发送任务，失败不登记新的边沿基线
    """
    # 将两个信号处理暂停在相同批次内，并保留原始故障对象。
    runtime = batch_runtime
    both_entered = asyncio.Event()
    raise_error = asyncio.Event()
    entered_tasks = []
    finished_machines = []
    original_error = RuntimeError("原始机器处理失败")

    async def deliver_signal(machine_id):
        """登记当前发送任务，等候取消或首个信号故障。

        Args:
            machine_id: 当前信号所属机器。

        Returns:
            None  # 当前任务以取消或异常结束
        """
        entered_tasks.append(asyncio.current_task())
        if len(entered_tasks) == 2:
            both_entered.set()
        try:
            await raise_error.wait()
            if machine_id == "1":
                raise original_error
            await asyncio.Event().wait()
        finally:
            finished_machines.append(machine_id)

    runtime.handle_close = deliver_signal
    batch_task = asyncio.create_task(runtime.handle_io_states([False, False]))
    try:
        # 两台机器的发送任务均已启动，尚未修改成功后的边沿基线。
        await asyncio.wait_for(both_entered.wait(), 0.2)
        assert runtime.io_previous_states == {0: True, 1: True}
        if ending == "parent_cancel":
            batch_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await batch_task
        else:
            raise_error.set()
            with pytest.raises(ExceptionGroup) as caught:
                await batch_task
            assert caught.value.exceptions == (original_error,)

        # 批次结束前已等待所有子任务收尾。
        assert sorted(finished_machines) == ["1", "2"]
        assert all(task.done() for task in entered_tasks)
        assert runtime.io_previous_states == {0: True, 1: True}
    finally:
        # 取消失败断言可能留下的批次，并回收人工准备的周期。
        if not batch_task.done():
            batch_task.cancel()
        await asyncio.gather(batch_task, return_exceptions=True)
        for machine in runtime.machines.values():
            await machine.release_resources("测试退出")


@pytest.mark.asyncio
async def test_machine_worker_failure_remains_first_cause_of_di_batch(batch_runtime):
    """确认机器处理的原始异常不会被同批发送的 ExceptionGroup 覆盖。

    Args:
        batch_runtime: 两机 DI 运行时。

    Returns:
        None  # 原始错误保留在系统故障中，批次发送任务已经全部结束
    """
    # 保留真实 worker 故障登记，仅替代资源清理入口和相机停流。
    runtime = batch_runtime
    first_machine = runtime.machines["1"]
    second_machine = runtime.machines["2"]
    original_error = RuntimeError("原始机器处理失败")
    first_machine.handle_machine_close = AsyncMock(side_effect=original_error)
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
    batch_worker = asyncio.create_task(runtime.run_worker("test-io", partial(runtime.handle_io_states, [False, False])))
    try:
        # 首台机器失败后，同批处理结束；第二台已入队的事件仍属于机器 worker。
        await asyncio.wait_for(batch_worker, 1)
        await asyncio.wait_for(second_stop_entered.wait(), 1)
        await runtime.shutdown_task
        assert runtime.failure is original_error
        assert not runtime.accepting_signals
        assert runtime.io_previous_states == {0: True, 1: True}

        # 批次没有遗留发送协程，第二台事件消费者可由停止流程正常取消。
        assert asyncio.all_tasks() - original_tasks <= set(listeners)
        assert listeners[0].done()
        assert not listeners[1].done()
    finally:
        # 结束机器任务，并回收测试周期。
        runtime.stopping = True
        second_stop_release.set()
        for task in [*listeners, batch_worker]:
            if not task.done():
                task.cancel()
        await asyncio.gather(*listeners, batch_worker, return_exceptions=True)
        first_machine.handle_machine_close = AsyncMock()
        for machine in runtime.machines.values():
            await machine.release_resources("测试退出")
