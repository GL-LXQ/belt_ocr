"""验证 IO 断线后的状态失效和恢复同步。"""

import asyncio
import logging
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.config_util import AppConfig
from src.enums import EventType
from src.models import RuntimeEvent
from src.runtime.machine_runtime import MachineRuntime
from src.runtime.system_runtime import SystemRuntime


@pytest.mark.asyncio
@pytest.mark.parametrize("first_state", [False, True])
async def test_first_io_read_only_establishes_baseline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first_state: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """确认首份 DI 只建立基线，初始 OPEN 等待真实 CLOSE 完成复位。

    Args:
        tmp_path: pytest 提供的临时目录。
        monkeypatch: pytest 提供的属性替换工具。
        first_state: 首份有效 DI 的 CLOSED 或 OPEN 电平。
        caplog: pytest 日志捕获工具。

    Returns:
        返回示例：
            None  # 首读未发送启停事件，OPEN 后的真实 CLOSE 已解除等待复位
    """
    caplog.set_level(logging.INFO)

    # 建立绑定单个 DI 通道的运行对象。
    config = AppConfig(
        database_path=tmp_path / "measurements.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        io_machine_channels={"1": 0},
    )
    runtime = SystemRuntime(config)

    # 准备当前启用机器的记录。
    machine_record = {
        "id": 1,
        "machine_name": "1号皮带机",
        "camera_serial": "camera-1",
        "frequency_meter_serial": "meter-1",
    }
    monkeypatch.setattr(
        "src.runtime.system_runtime.MachineRepo.list_enabled",
        Mock(return_value=[machine_record]),
    )

    # 建立机器运行对象并设置启动时的等待复位状态。
    runtime.initialize_machines()
    machine = runtime.machines["1"]
    machine.waiting_cycle_reset = True

    # 首份 DI 到来前，等待复位状态阻止创建新的周期。
    await machine.handle_machine_start()
    assert machine.active_cycle is None
    assert machine.waiting_cycle_reset

    async def deliver_signal(event_type: EventType, machine_id: str) -> None:
        """将 IO 边沿事件直接交给对应机器处理。

        Args:
            event_type: IO 产生的机器事件类型。
            machine_id: 事件归属的机器编号。

        Returns:
            返回示例：
                None  # 机器已完成本次边沿事件处理
        """
        await machine.handle_event(RuntimeEvent(event_type, machine_id))

    # 首读更新复位状态，不发送 START 或 CLOSE，也不创建周期。
    runtime.enqueue_machine_signal = AsyncMock(side_effect=deliver_signal)
    await runtime.handle_io_states([first_state])
    assert machine.waiting_cycle_reset is first_state
    assert machine.active_cycle is None
    assert runtime.io_previous_states == {0: first_state}
    runtime.enqueue_machine_signal.assert_not_awaited()

    # 相同电平继续保持基线，不产生重复事件。
    await runtime.handle_io_states([first_state])
    runtime.enqueue_machine_signal.assert_not_awaited()

    # 初始状态只记录一次，并明确是否需要复位。
    assert caplog.text.count("DI初始状态已确认") == 1
    baseline_message = caplog.records[-1].getMessage()
    assert "machine_id=1 channel=0" in baseline_message
    assert f"state={'OPEN' if first_state else 'CLOSED'}" in baseline_message
    assert baseline_message.endswith("等待现场关闭复位" if first_state else "无需等待现场关闭复位")
    assert "现场关闭复位完成" not in caplog.text

    # 初始 OPEN 后的真实下降沿发送 CLOSE 并解除等待复位。
    if first_state:
        await runtime.handle_io_states([False])
        runtime.enqueue_machine_signal.assert_awaited_once_with(
            EventType.MACHINE_CLOSED, "1"
        )
        assert not machine.waiting_cycle_reset
        assert machine.active_cycle is None

        # 重复 CLOSE 不重复记录已解除的复位等待。
        await machine.end_onsite_phase()
        assert caplog.text.count("现场关闭复位完成 machine_id=1") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("recovered_state", "later_states", "expected_events"),
    [
        (True, (False, True), (EventType.MACHINE_CLOSED, EventType.MACHINE_STARTED)),
        (False, (True,), (EventType.MACHINE_STARTED,)),
    ],
)
async def test_io_recovery_only_uses_first_read_as_baseline(
    tmp_path: Path,
    recovered_state: bool,
    later_states: tuple[bool, ...],
    expected_events: tuple[EventType, ...],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """确认断线后首读只同步状态，后续边沿正常交付。

    Args:
        tmp_path: pytest 提供的临时目录。
        recovered_state: 通信恢复后的第一份 DI 状态。
        later_states: 恢复后继续读取的 DI 状态。
        expected_events: 恢复后应交付的边沿事件。
        caplog: pytest 捕获的日志。

    Returns:
        返回示例：
            None  # 断线仅通知一次且恢复首读未触发机器事件
    """
    # 记录 DI 初始状态和电平变化日志。
    caplog.set_level(logging.DEBUG)

    # 建立单机运行对象和轮询读数序列。
    config = AppConfig(
        database_path=tmp_path / "measurements.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        io_machine_channels={"1": 0},
        modbus_poll_interval_ms=1,
        modbus_reconnect_interval_ms=1,
    )
    runtime = SystemRuntime(config)
    machine = SimpleNamespace(
        machine_config=SimpleNamespace(machine_name="1号皮带机"),
        waiting_cycle_reset=False,
        active_cycle=None,
    )
    runtime.machines = {"1": machine}
    machine.apply_io_baseline = MethodType(MachineRuntime.apply_io_baseline, machine)
    runtime.accepting_signals = True
    readings = iter((False, True, None, None, recovered_state, *later_states))
    delivered_events = []

    async def read_discrete_inputs(address: int, count: int) -> list[bool] | None:
        """按顺序返回 DI 读数并在末尾停止轮询。

        Args:
            address: DI 起始地址。
            count: 本轮读取的 DI 数量。

        Returns:
            返回示例：
                [True]  # 本轮有效的 DI 状态
                None  # 本轮读取失败或轮询已结束
        """
        try:
            reading = next(readings)
        except StopIteration:
            runtime.stopping = True
            return None
        return None if reading is None else [reading]

    async def record_signal(
        event_type: EventType,
        machine_id: str,
        payload: object = None,
    ) -> None:
        """登记机器事件并模拟机器复位标志变化。

        Args:
            event_type: 本轮交付的机器事件类型。
            machine_id: 接收事件的机器编号。
            payload: 事件携带的现场状态。

        Returns:
            返回示例：
                None  # 事件已登记且机器复位标志已更新
        """
        # 恢复基线只同步复位状态，不计作启动或关闭业务事件。
        if event_type == EventType.IO_BASELINE_RECEIVED:
            machine.apply_io_baseline(payload)
            return

        # 模拟机器 worker 按顺序处理业务事件。
        delivered_events.append(event_type)
        if event_type == EventType.MACHINE_STARTED:
            machine.active_cycle = SimpleNamespace(
                cycle_id="test-cycle", capture_stop_time=None,
            )
        elif event_type == EventType.IO_INTERRUPTED:
            machine.active_cycle = None
            machine.waiting_cycle_reset = True
        elif event_type == EventType.MACHINE_CLOSED:
            machine.waiting_cycle_reset = False

    # 运行轮询并核对断线与恢复前后的事件顺序。
    runtime.modbus_client = SimpleNamespace(
        read_discrete_inputs=read_discrete_inputs,
        disconnect=AsyncMock(),
    )
    runtime.publish_event = lambda event: record_signal(
        event.event_type, event.machine_id, event.payload,
    )
    runtime.enqueue_machine_signal = record_signal
    await asyncio.wait_for(runtime.listen_io(), timeout=1)
    assert delivered_events == [
        EventType.MACHINE_STARTED,
        EventType.IO_INTERRUPTED,
        *expected_events,
    ]
    assert runtime.io_previous_states == {0: later_states[-1]}
    runtime.modbus_client.disconnect.assert_not_awaited()

    # 核对首读只记录初始状态，首个边沿同时记录电平变化。
    assert (
        "DI初始状态已确认，本次不触发启动或关闭 "
        "machine_id=1 channel=0 state=CLOSED"
    ) in caplog.text
    assert (
        "DI状态变化，将发送机器启动信号 "
        "machine_id=1 channel=0 previous=False current=True"
    ) in caplog.text

    # 核对每次 DI 电平变化产生一条日志和一条机器信号，正常轮询不产生日志。
    edge_logs = [record for record in caplog.records if "DI状态变化" in record.getMessage()]
    machine_signal_events = [
        event_type
        for event_type in delivered_events
        if event_type in {EventType.MACHINE_STARTED, EventType.MACHINE_CLOSED}
    ]
    assert len(edge_logs) == len(machine_signal_events)

    # 核对断线前后的两份首读各记录一条初始状态日志。
    baseline_logs = [
        record for record in caplog.records
        if "DI初始状态已确认" in record.getMessage()
    ]
    assert len(baseline_logs) == 2

    # 一段连续失败只产生一次告警，恢复时只提示一次。
    assert caplog.text.count("IO通信中断，等待自动重连") == 1
    assert caplog.text.count("IO通信已恢复") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("first_state", [False, True])
@pytest.mark.parametrize("active_cycle", [False, True])
async def test_io_baseline_preserves_only_open_active_reset_owner(tmp_path, first_state, active_cycle):
    """验证首次及恢复首读按现场周期保留或清除原复位归属。

    Args:
        tmp_path: pytest 提供的临时目录。
        first_state: 首份有效 DI 的电平。
        active_cycle: 是否仍有活动周期。

    Returns:
        返回示例：
            None  # 首读未启停周期，复位归属符合原条件
    """
    from test_machine_direct_storage import create_storage_runtime

    # 使用真实机器处理基线，保留后台周期和独立的旧复位归属。
    runtime, machine, cycle = create_storage_runtime(tmp_path)
    if not active_cycle:
        machine.active_cycle_id = None
    original_cycles = dict(machine.cycle_contexts)
    runtime.enqueue_machine_signal = AsyncMock()
    try:
        # 首读与恢复首读均从没有旧 DI 基线的状态进入。
        for baseline_number in range(2):
            runtime.io_previous_states.clear()
            machine.waiting_cycle_reset = not first_state
            machine.pending_reset_cycle_id = f"previous-session-{baseline_number}"
            original_owner = machine.pending_reset_cycle_id

            # 核对 OPEN 保留旧归属，CLOSED 或无现场周期清空归属。
            await runtime.handle_io_states([first_state])
            assert machine.waiting_cycle_reset is first_state
            expected_owner = original_owner if first_state and active_cycle else None
            assert machine.pending_reset_cycle_id == expected_owner
            assert machine.active_cycle is (cycle if active_cycle else None)
            assert machine.cycle_contexts == original_cycles

            # 基线只更新复位状态，不交付启停信号或操作采集。
            runtime.enqueue_machine_signal.assert_not_awaited()
            machine.camera.start_capture.assert_not_called()
            machine.camera.inform_capture_workflow_stop.assert_not_awaited()
            assert cycle.capture_stop_time is None
            assert runtime.io_previous_states == {0: first_state}
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_initial_io_failure_logs_once_until_valid_recovery(tmp_path, caplog):
    """验证首次连接持续失败可见，短响应不会误报恢复。

    Args:
        tmp_path: pytest 临时目录。
        caplog: pytest 日志捕获工具。

    Returns:
        None  # 两段中断各告警一次，仅完整 DI 数据产生恢复提示
    """
    # 使用无设备运行时和固定 DI 序列模拟两次中断。
    config = AppConfig(
        database_path=tmp_path / "records.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        io_machine_channels={"1": 0},
        modbus_reconnect_interval_ms=1,
        modbus_poll_interval_ms=1,
    )
    runtime = SystemRuntime(config)
    runtime.machines = {"1": SimpleNamespace(active_cycle=None)}
    runtime.accepting_signals = True
    runtime.handle_io_states = AsyncMock()
    runtime.publish_event = AsyncMock()
    readings = iter([None, None, [], None, [False], None, None, [True]])
    caplog.set_level(logging.INFO)

    async def read_states(**arguments):
        """依次返回通信结果，耗尽后停止监听。

        Args:
            arguments: 当前读取请求的地址和数量。

        Returns:
            [False]  # 完整 DI 数据；空列表为短响应，None 为通信失败
        """
        try:
            return next(readings)
        except StopIteration:
            runtime.stopping = True
            return None

    # 运行真实监听循环，业务状态处理使用测试替身。
    runtime.modbus_client = SimpleNamespace(read_discrete_inputs=read_states)
    await runtime.listen_io()
    messages = [record.getMessage() for record in caplog.records]
    assert [record.levelname for record in caplog.records] == ["WARNING", "INFO", "WARNING", "INFO"]
    assert messages[0].startswith("IO通信中断")
    assert messages[1].startswith("IO通信已恢复")
    assert messages[2:] == messages[:2]
    assert runtime.handle_io_states.await_count == 3

    # 空闲机器也按每段中断接收一次不绑定周期的事件。
    assert runtime.publish_event.await_count == 2
    for call in runtime.publish_event.await_args_list:
        event = call.args[0]
        assert event.event_type == EventType.IO_INTERRUPTED
        assert event.cycle_id is None
