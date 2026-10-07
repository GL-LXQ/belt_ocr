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
@pytest.mark.parametrize("recover_before_deadline", [False, True])
async def test_io_confirmation_includes_first_read_wait(
    tmp_path,
    monkeypatch,
    io_clock,
    recover_before_deadline,
):
    """验证首次请求等待计入失败期限，及时恢复或正式中断均保持原行为。

    Args:
        tmp_path: pytest 临时目录。
        monkeypatch: pytest 属性替换工具。
        io_clock: 可控制的 IO 单调时钟。
        recover_before_deadline: 是否在零点七秒时恢复完整有效 DI。

    Returns:
        返回示例：
            None  # 一点零五秒时中断一次，或零点七秒恢复后继续正常边沿判断
    """
    # 使用正式通信配置建立带 OPEN 基线的监听流程。
    runtime = SystemRuntime(AppConfig(
        database_path=tmp_path / "records.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        io_machine_channels={"1": 0},
        modbus_timeout_seconds=0.5,
        modbus_poll_interval_ms=50,
        modbus_reconnect_interval_ms=1000,
        io_failure_confirm_ms=1000,
    ))
    runtime.database.initialize()
    runtime.machines = {"1": SimpleNamespace(active_cycle=None)}
    runtime.io_status = "connected"
    runtime.notify_io_status = Mock()
    runtime.accepting_signals = True
    runtime.io_previous_states = {0: True}
    runtime.publish_event = AsyncMock()
    runtime.enqueue_machine_signal = AsyncMock()

    # 按请求开始、响应返回和有效状态安排真实耗时场景。
    if recover_before_deadline:
        readings = iter([
            (0.0, 0.5, None),
            (0.55, 0.7, [False]),
            (0.75, 0.9, [False]),
            (0.95, 1.0, [True]),
            (1.05, 1.2, [True]),
        ])
    else:
        readings = iter([
            (0.0, 0.5, None),
            (0.55, 1.05, None),
            (2.05, 2.55, None),
            (3.55, 3.6, [False]),
            (3.65, 3.7, [True]),
            (3.75, 3.9, [True]),
        ])
    observed_baselines = []
    observed_event_counts = []
    observed_io_statuses = []

    async def read_states(**arguments):
        """模拟请求等待，并记录上一轮监听处理的基线和事件数量。

        Args:
            arguments: DI 读取地址和通道数量。

        Returns:
            返回示例：
                None  # 请求超时或测试轮询结束
                [False]  # 请求完成后得到的有效 DI 状态
        """
        # 读取脚本耗尽后结束真实监听循环。
        try:
            started_time, finished_time, states = next(readings)
        except StopIteration:
            runtime.stopping = True
            return None

        # 核对当前请求开始时间。
        assert io_clock.monotonic.return_value == pytest.approx(started_time)

        # 保存上一轮已完成的基线和事件投递结果。
        observed_baselines.append(dict(runtime.io_previous_states))
        observed_event_counts.append(runtime.publish_event.await_count)
        observed_io_statuses.append(runtime.io_status)

        # 将单调时钟推进到当前请求返回的时刻。
        io_clock.monotonic.return_value = finished_time
        io_clock.time.return_value = 1000.0 + finished_time
        return states

    async def wait_for_next_read(delay):
        """将单调时钟推进本轮轮询或重连等待时间。

        Args:
            delay: 监听流程请求等待的秒数。

        Returns:
            返回示例：
                None  # 已推进单调时间，不执行真实等待
        """
        io_clock.monotonic.return_value += delay

    # 仅替换监听流程的等待，保留 pytest 事件循环的真实时间。
    monkeypatch.setattr(
        "src.runtime.system_runtime.asyncio",
        SimpleNamespace(sleep=wait_for_next_read, create_task=asyncio.create_task),
    )
    runtime.modbus_client = Mock(
        read_discrete_inputs=AsyncMock(side_effect=read_states),
    )
    await runtime.listen_io()

    # 等待独立异常落库，确认恢复后历史记录仍保留。
    await asyncio.gather(*runtime.io_interruption_tasks)
    abnormal_events = runtime.database.abnormal_event_repo.list_events()
    runtime.database.close()
    if recover_before_deadline:
        assert abnormal_events == []
    else:
        assert len(abnormal_events) == 1
        assert abnormal_events[0]["reason"] == "IO 通信中断"
        assert abnormal_events[0]["event_type"] == EventType.IO_INTERRUPTED
        assert abnormal_events[0]["machine_id"] == ""
        assert abnormal_events[0]["cycle_id"] is None
        assert abnormal_events[0]["create_time"] == 1001.05

    # 及时恢复时保留旧基线，两个真实边沿继续正常交付。
    if recover_before_deadline:
        assert observed_baselines == [
            {0: True}, {0: True}, {0: True}, {0: False}, {0: False},
        ]
        assert observed_event_counts == [0] * 5
        assert observed_io_statuses == ["connected"] * 5
        runtime.notify_io_status.assert_not_called()
        runtime.publish_event.assert_not_awaited()
        assert [
            call.args[0]
            for call in runtime.enqueue_machine_signal.await_args_list
        ] == [EventType.MACHINE_CLOSED, EventType.MACHINE_STARTED]
    else:
        # 第二次失败返回后已中断，后续失败不重复发送，恢复首读只建基线。
        assert observed_baselines == [
            {0: True}, {0: True}, {}, {}, {0: False}, {0: False},
        ]
        assert observed_event_counts == [0, 0, 1, 1, 2, 2]
        assert observed_io_statuses == [
            "connected",
            "connected",
            "disconnected",
            "disconnected",
            "connected",
            "connected",
        ]
        assert [
            call.args[0] for call in runtime.notify_io_status.call_args_list
        ] == ["disconnected", "connected"]
        assert [
            call.args[0].event_type
            for call in runtime.publish_event.await_args_list
        ] == [EventType.IO_INTERRUPTED, EventType.IO_BASELINE_RECEIVED]
        runtime.enqueue_machine_signal.assert_awaited_once_with(
            EventType.MACHINE_STARTED,
            "1",
        )
    assert runtime.io_previous_states == {0: True}
    assert runtime.io_status == "connected"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_times", [(0.0,), (0.0, 0.4, 0.79)])
@pytest.mark.parametrize(
    ("previous_state", "recovered_state", "expected_event"),
    [
        (True, True, None),
        (False, False, None),
        (True, False, EventType.MACHINE_CLOSED),
        (False, True, EventType.MACHINE_STARTED),
    ],
)
async def test_transient_io_failure_preserves_state_comparison(
    tmp_path,
    io_clock,
    caplog,
    failure_times,
    previous_state,
    recovered_state,
    expected_event,
):
    """验证短暂读取失败保留旧 DI 状态，恢复后正常判断真实边沿。

    Args:
        tmp_path: pytest 临时目录。
        io_clock: 可控制的 IO 单调时钟。
        caplog: pytest 日志捕获工具。
        failure_times: 一段短暂异常内各次读取失败的时刻。
        previous_state: 失败前保存的有效 DI 状态。
        recovered_state: 八百毫秒时恢复的有效 DI 状态。
        expected_event: 恢复时应产生的 START、CLOSE 或无事件。

    Returns:
        返回示例：
            None  # 未发送中断，旧基线保留，恢复后的真实边沿正常交付
    """
    # 建立带有效 DI 基线的单机轮询流程。
    runtime = SystemRuntime(AppConfig(
        database_path=tmp_path / "records.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        io_machine_channels={"1": 0},
        modbus_poll_interval_ms=1,
    ))
    runtime.machines = {"1": SimpleNamespace()}
    runtime.accepting_signals = True
    runtime.io_previous_states = {0: previous_state}
    runtime.publish_event = AsyncMock()
    runtime.enqueue_machine_signal = AsyncMock()
    caplog.set_level(logging.DEBUG, logger="src.runtime.system_runtime")

    # 观察短暂失败期间是否触发独立异常保存。
    runtime.database.save_abnormal_event = Mock()

    # 安排两段短暂失败，每段均在确认期限内恢复有效状态。
    readings = iter([
        *((reading_time, None) for reading_time in failure_times),
        (0.8, [recovered_state]),
        (0.951, [recovered_state]),
        (1.3, None),
        (1.6, None),
        (1.65, [recovered_state]),
    ])

    async def read_states(**arguments):
        """返回指定时刻的 DI 结果，并核对失败期间的旧基线。

        Args:
            arguments: DI 读取地址和通道数量。

        Returns:
            返回示例：
                None  # 本次读取失败或轮询结束
                [True]  # 本次完整有效的 DI 状态
        """
        # 读取脚本耗尽后结束真实监听循环。
        try:
            reading_time, states = next(readings)
        except StopIteration:
            runtime.stopping = True
            return None

        # 每段失败都保留之前的有效基线，不提前发送通信中断。
        expected_state = previous_state if reading_time <= 0.951 else recovered_state
        assert runtime.io_previous_states == {0: expected_state}
        runtime.publish_event.assert_not_awaited()
        if reading_time <= 0.951:
            runtime.enqueue_machine_signal.assert_not_awaited()

        # 返回指定单调时刻的 DI 状态。
        io_clock.monotonic.return_value = reading_time
        return states

    # 运行现有监听和状态比较流程，核对恢复后的边沿。
    input_reader = AsyncMock(side_effect=read_states)
    runtime.modbus_client = Mock(read_discrete_inputs=input_reader)
    await runtime.listen_io()
    runtime.publish_event.assert_not_awaited()
    runtime.database.save_abnormal_event.assert_not_called()
    assert runtime.io_previous_states == {0: recovered_state}
    if expected_event is None:
        runtime.enqueue_machine_signal.assert_not_awaited()
    else:
        runtime.enqueue_machine_signal.assert_awaited_once_with(expected_event, "1")

    # 每段短暂异常只记录一次调试日志和一次恢复提示。
    assert caplog.text.count("IO读取暂时失败") == 2
    assert "IO通信中断" not in caplog.text
    assert caplog.text.count("IO通信已恢复") == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("confirm_ms", [1000, 2000])
async def test_io_failure_confirms_once_at_configured_deadline(
    tmp_path,
    io_clock,
    caplog,
    confirm_ms,
):
    """验证连续无有效 DI 达到配置期限时只中断一次，恢复后重建基线。

    Args:
        tmp_path: pytest 临时目录。
        io_clock: 可控制的 IO 单调时钟。
        caplog: pytest 日志捕获工具。
        confirm_ms: IO 通信中断确认期限，毫秒。

    Returns:
        返回示例：
            None  # 达到期限才清空基线并中断一次，恢复首读不产生启停事件
    """
    # 建立使用指定确认期限和旧 OPEN 基线的轮询流程。
    runtime = SystemRuntime(AppConfig(
        database_path=tmp_path / "records.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        io_machine_channels={"1": 0},
        modbus_poll_interval_ms=1,
        modbus_reconnect_interval_ms=1,
        io_failure_confirm_ms=confirm_ms,
    ))
    runtime.machines = {"1": SimpleNamespace()}
    runtime.accepting_signals = True
    runtime.io_previous_states = {0: True}
    runtime.publish_event = AsyncMock()
    runtime.enqueue_machine_signal = AsyncMock()
    runtime.database.save_abnormal_event = Mock()
    caplog.set_level(logging.DEBUG, logger="src.runtime.system_runtime")

    # 在确认边界前后返回失败和短响应，再恢复 CLOSED 并产生真实 START。
    confirm_seconds = confirm_ms / 1000
    readings = iter([
        (0.0, None),
        (confirm_seconds - 0.001, None),
        (confirm_seconds, []),
        (confirm_seconds + 0.2, None),
        (confirm_seconds + 0.3, [False]),
        (confirm_seconds + 0.4, [True]),
        (confirm_seconds + 0.6, [True]),
    ])
    observed_baselines = []
    observed_event_counts = []

    async def read_states(**arguments):
        """记录上一轮处理结果，并返回指定时刻的通信响应。

        Args:
            arguments: DI 读取地址和通道数量。

        Returns:
            返回示例：
                None  # 通信失败或轮询结束
                []  # 不足以作为有效 DI 的短响应
                [False]  # 完整有效的恢复基线
        """
        # 读取脚本耗尽后结束真实监听循环。
        try:
            reading_time, states = next(readings)
        except StopIteration:
            runtime.stopping = True
            return None

        # 保存进入本轮读取时的旧基线和已投递事件数量。
        observed_baselines.append(dict(runtime.io_previous_states))
        observed_event_counts.append(runtime.publish_event.await_count)
        io_clock.monotonic.return_value = reading_time
        return states

    # 运行监听并核对确认边界前后的状态和事件数量。
    input_reader = AsyncMock(side_effect=read_states)
    runtime.modbus_client = Mock(read_discrete_inputs=input_reader)
    await runtime.listen_io()
    assert observed_baselines == [
        {0: True}, {0: True}, {0: True}, {}, {}, {0: False}, {0: False},
    ]
    assert observed_event_counts == [0, 0, 0, 1, 1, 2, 2]

    # 持续断线只保存一次系统级异常。
    await asyncio.gather(*runtime.io_interruption_tasks)
    runtime.database.save_abnormal_event.assert_called_once()

    # 持续失败只产生一次中断，恢复首读只投递基线事件。
    events = [call.args[0] for call in runtime.publish_event.await_args_list]
    assert [event.event_type for event in events] == [
        EventType.IO_INTERRUPTED,
        EventType.IO_BASELINE_RECEIVED,
    ]
    assert events[0].cycle_id is None
    assert events[1].payload is False
    runtime.enqueue_machine_signal.assert_awaited_once_with(
        EventType.MACHINE_STARTED,
        "1",
    )
    assert runtime.io_previous_states == {0: True}

    # 同一段持续中断只提示一次异常开始、正式中断和恢复。
    assert caplog.text.count("IO读取暂时失败") == 1
    assert caplog.text.count("IO通信中断，等待自动重连") == 1
    assert caplog.text.count("IO通信已恢复") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("first_state", [False, True])
async def test_first_io_read_only_establishes_baseline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first_state: bool,
    caplog: pytest.LogCaptureFixture,
    confirm_io_states,
) -> None:
    """确认首份 DI 只建立基线，初始 OPEN 等待真实 CLOSE 完成复位。

    Args:
        tmp_path: pytest 提供的临时目录。
        monkeypatch: pytest 提供的属性替换工具。
        first_state: 首份有效 DI 的 CLOSED 或 OPEN 电平。
        caplog: pytest 日志捕获工具。
        confirm_io_states: 回放稳定 DI 变化的测试工具。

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
    await confirm_io_states(runtime, [first_state])
    assert machine.waiting_cycle_reset is first_state
    assert machine.active_cycle is None
    assert runtime.io_previous_states == {0: first_state}
    runtime.enqueue_machine_signal.assert_not_awaited()

    # 相同电平继续保持基线，不产生重复事件。
    await confirm_io_states(runtime, [first_state])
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
        await confirm_io_states(runtime, [False])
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
    io_clock,
) -> None:
    """确认断线后首读只同步状态，后续边沿正常交付。

    Args:
        tmp_path: pytest 提供的临时目录。
        recovered_state: 通信恢复后的第一份 DI 状态。
        later_states: 恢复后继续读取的 DI 状态。
        expected_events: 恢复后应交付的边沿事件。
        caplog: pytest 捕获的日志。
        io_clock: 可控制的 IO 单调时钟。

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
    runtime.database.save_abnormal_event = Mock()
    runtime.accepting_signals = True
    # 每个真实变化回放两次同电平读数，稳定后再进入后续状态。
    stable_later_states = [
        state for state in later_states for reading_number in range(2)
    ]
    readings = iter((
        False, True, True, None, None, recovered_state, *stable_later_states,
    ))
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

        # 将相邻读取推进一秒，使连续失败达到中断确认期限。
        io_clock.monotonic.return_value += 1.0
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
async def test_initial_io_failure_logs_once_until_valid_recovery(
    tmp_path,
    caplog,
    io_clock,
):
    """验证首次连接持续失败可见，短响应不会误报恢复。

    Args:
        tmp_path: pytest 临时目录。
        caplog: pytest 日志捕获工具。
        io_clock: 可控制的 IO 单调时钟。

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
    runtime.database.save_abnormal_event = Mock()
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
            reading = next(readings)
        except StopIteration:
            runtime.stopping = True
            return None

        # 每次读取推进一秒，分别确认两段持续通信中断。
        io_clock.monotonic.return_value += 1.0
        return reading

    # 运行真实监听循环，业务状态处理使用测试替身。
    runtime.modbus_client = SimpleNamespace(read_discrete_inputs=read_states)
    await runtime.listen_io()
    messages = [record.getMessage() for record in caplog.records]
    assert [record.levelname for record in caplog.records] == ["WARNING", "INFO", "WARNING", "INFO"]
    assert messages[0].startswith("IO通信中断")
    assert messages[1].startswith("IO通信已恢复")
    assert messages[2:] == messages[:2]
    assert runtime.handle_io_states.await_count == 2

    # 恢复后再次断线分别保存一条独立异常。
    await asyncio.gather(*runtime.io_interruption_tasks)
    assert runtime.database.save_abnormal_event.call_count == 2

    # 空闲机器也按每段中断接收一次不绑定周期的事件。
    assert runtime.publish_event.await_count == 2
    for call in runtime.publish_event.await_args_list:
        event = call.args[0]
        assert event.event_type == EventType.IO_INTERRUPTED
        assert event.cycle_id is None
