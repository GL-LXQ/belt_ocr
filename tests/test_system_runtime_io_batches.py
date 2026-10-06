"""验证同一批 DI 信号的机器隔离和任务取消。"""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from src.config_util import AppConfig
from src.enums import EventType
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
async def test_di_queue_overflow_stops_without_waiting_for_slow_machine(batch_runtime):
    """验证慢机器队列积满时，DI 立即上报故障并正常回收全部 worker。

    Args:
        batch_runtime: 每机队列容量为一的真实运行时。

    Returns:
        返回示例：
            None  # 未放行业务阻塞即完成故障停机，无悬空监听任务
    """
    # 清除预置周期，仅暂停首机事件业务，保留真实 FIFO 与停机流程。
    runtime = batch_runtime
    for machine in runtime.machines.values():
        machine.cycle_contexts.clear()
        machine.active_cycle_id = None
        machine.camera.stop = AsyncMock()
    runtime.text_recognizer.close_async = AsyncMock()
    runtime.database.close = Mock()
    first_entered = asyncio.Event()
    first_release = asyncio.Event()

    async def process_after_release(event):
        """暂停首个事件的业务处理，等待停机取消。

        Args:
            event: 首机已从 FIFO 取出的事件。

        Returns:
            返回示例：
                None  # 测试放行时结束处理
        """
        first_entered.set()
        await first_release.wait()

    runtime.machines["1"].handle_event = AsyncMock(side_effect=process_after_release)
    read_count = 0

    async def read_states(**arguments):
        """让首机连续产生 CLOSE、START、CLOSE 以填满并溢出队列。

        Args:
            arguments: DI 读取地址和通道数量。

        Returns:
            返回示例：
                [False, True]  # 首机关闭，第二台电平不变
        """
        nonlocal read_count
        read_count += 1
        if read_count == 1:
            return [False, True]
        await first_entered.wait()
        return [read_count == 2, True]

    # 启动既有机器 worker 和真实 DI 轮询。
    runtime.modbus_client = Mock(
        read_discrete_inputs=AsyncMock(side_effect=read_states),
        disconnect=AsyncMock(),
    )

    # 持有隔离的真实设备锁，并记录系统故障通知。
    runtime.hardware_lock.path = runtime.config.database_path.parent / "test-owner.lock"
    runtime.hardware_lock.acquire()
    runtime.notify_system_failure = Mock()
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
        # 首机仍阻塞时，第三次读取触发满队列故障并自动安排停机。
        await asyncio.wait_for(runtime.failure_event.wait(), 1)
        assert str(runtime.failure) == "机器事件队列已满 machine_id=1"
        assert not first_release.is_set()
        assert not runtime.accepting_signals
        assert read_count == 3
        assert runtime.io_previous_states[0] is True

        # 不放行首机业务，直接等待现有停止流程取消全部 worker。
        await asyncio.wait_for(runtime.stop(), 1)
        assert all(task.done() for task in worker_tasks)
        assert not runtime.worker_tasks
        assert asyncio.all_tasks() == original_tasks
        runtime.modbus_client.disconnect.assert_awaited_once()
        runtime.database.close.assert_called_once()

        # 同一首因不追加清理诊断，正常收尾后释放真实设备锁。
        assert runtime.cleanup_diagnostics == []
        assert not runtime.cleanup_failed
        runtime.notify_system_failure.assert_called_once()
        assert all(
            call.args[0] is runtime.failure
            for call in runtime.handle_system_failure.call_args_list
        )
        assert runtime.hardware_lock.file is None
        runtime.hardware_lock.acquire()
        runtime.hardware_lock.release()
        for machine in runtime.machines.values():
            assert machine.queue.empty()
            await asyncio.wait_for(machine.queue.join(), 1)
    finally:
        first_release.set()
        await runtime.stop()
        runtime.hardware_lock.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_runtime", [(1, 2, 3)], indirect=True)
async def test_di_batch_overflow_preserves_original_failure_and_baseline(batch_runtime):
    """验证中途入队失败直接抛出原始故障，并保留整批变化前的基线。

    Args:
        batch_runtime: 每机队列容量为一的三机运行时。

    Returns:
        返回示例：
            None  # 第二台报错，第一台事件保留，第三台未投递，基线未推进
    """
    # 填满第二台队列，准备同批 CLOSE、START、CLOSE。
    runtime = batch_runtime
    runtime.io_previous_states = {
        0: True,
        1: False,
        2: True,
    }
    previous_states = dict(runtime.io_previous_states)
    existing_event = RuntimeEvent(EventType.MACHINE_STARTED, "2")
    await runtime.publish_event(existing_event)
    runtime.notify_system_failure = Mock()
    try:
        # 不启动消费者，直接核对抛出的异常身份和类型。
        with pytest.raises(RuntimeError, match="机器事件队列已满 machine_id=2") as caught:
            await runtime.handle_io_states([False, True, False])
        assert type(caught.value) is RuntimeError
        assert caught.value is runtime.failure
        assert isinstance(caught.value.__cause__, asyncio.QueueFull)
        assert not runtime.accepting_signals
        runtime.notify_system_failure.assert_called_once()
        assert runtime.io_previous_states == previous_states

        # 首台已投递的 CLOSE 不回滚，第三台不再接收本批事件。
        first_machine = runtime.machines["1"]
        first_event = first_machine.queue.get_nowait()
        assert first_event.event_type == EventType.MACHINE_CLOSED
        first_machine.queue.task_done()
        second_machine = runtime.machines["2"]
        assert second_machine.queue.get_nowait().event_id == existing_event.event_id
        second_machine.queue.task_done()
        assert runtime.machines["3"].queue.empty()

        # 现有停止流程完成后不产生包装异常或清理失败。
        await asyncio.wait_for(runtime.stop(), 1)
        assert runtime.cleanup_diagnostics == []
        assert not runtime.cleanup_failed
        runtime.notify_system_failure.assert_called_once()
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_worker_failure_after_enqueue_reaches_system_failure(batch_runtime):
    """确认 DI 投递结束后的机器异常仍进入系统故障流程。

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
    batch_worker = asyncio.create_task(runtime.handle_io_states([False, False]))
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
        first_machine.end_onsite_phase = AsyncMock()
        for machine in runtime.machines.values():
            await machine.release_resources("测试退出")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "slow_signal", [EventType.MACHINE_STARTED, EventType.MACHINE_CLOSED]
)
async def test_next_di_read_continues_during_machine_signal(batch_runtime, slow_signal):
    """验证首机启停阻塞期间，下一轮 DI 仍能发现并投递另一台的启动。

    Args:
        batch_runtime: 两台使用真实 FIFO 的机器运行时。
        slow_signal: 首机需要暂停的 START 或 CLOSE。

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
    second_machine.handle_machine_start = AsyncMock(side_effect=second_started.set)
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
        if read_count == 1:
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
async def test_mixed_di_batch_returns_after_all_events_are_queued(batch_runtime):
    """验证三台机器的混合启停信号入队后立即返回。

    Args:
        batch_runtime: 三台尚未启动 worker 的机器运行时。

    Returns:
        返回示例：
            None  # CLOSE、START、CLOSE 均已入队，没有等待业务执行
    """
    # 准备同一轮三个边沿，保持所有 worker 尚未启动。
    runtime = batch_runtime
    runtime.io_previous_states = {0: True, 1: False, 2: True}
    original_tasks = asyncio.all_tasks()
    await asyncio.wait_for(runtime.handle_io_states([False, True, False]), 1)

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
async def test_stop_reclaims_di_and_machine_workers(batch_runtime, application_exit):
    """验证启停投递解耦后，系统停止仍回收 DI 和各机 worker。

    Args:
        batch_runtime: 使用真实监听任务和停止流程的运行时。
        application_exit: 是否通过应用退出跳过正常周期排空等待。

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
        if read_count == 1:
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
