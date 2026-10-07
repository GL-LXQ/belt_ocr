"""验证各 DI 通道按稳定时间确认启停变化。"""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

from src.config_util import AppConfig
from src.enums import EventType
from src.runtime.system_runtime import SystemRuntime


@pytest.fixture
def debounce_runtime(tmp_path):
    """建立两通道 DI 运行时并替代事件输出边界。

    Args:
        tmp_path: pytest 临时目录。

    Returns:
        返回示例：
            SystemRuntime(...)  # 默认去抖为 150ms 的双机运行时
    """
    # 创建两个独立 DI 通道的配置。
    runtime = SystemRuntime(AppConfig(
        database_path=tmp_path / "test.sqlite",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        io_machine_channels={"1": 0, "2": 1},
    ))

    # 替代基线应用和事件输出，不连接真实硬件。
    runtime.machines = {
        "1": SimpleNamespace(apply_io_baseline=Mock()),
        "2": SimpleNamespace(apply_io_baseline=Mock()),
    }
    runtime.accepting_signals = True
    runtime.enqueue_machine_signal = AsyncMock()
    runtime.publish_event = AsyncMock()
    runtime.save_io_interruption = AsyncMock()
    return runtime


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_state", [False, True])
@pytest.mark.parametrize("debounce_ms", [150, 250])
async def test_stable_di_transition_emits_once(
    debounce_runtime,
    io_clock,
    initial_state,
    debounce_ms,
):
    """验证启停都等待稳定期限，达到边界后只发送一次信号。

    Args:
        debounce_runtime: 双通道测试运行时。
        io_clock: 可控制的单调时钟。
        initial_state: 第一通道的初始电平。
        debounce_ms: 本轮使用的默认或自定义去抖期限。

    Returns:
        返回示例：
            None  # 未到期限不发送，稳定后只发送一次 START 或 CLOSE
    """
    # 建立现场基线并观察首次变化。
    runtime = debounce_runtime
    runtime.config = replace(runtime.config, di_debounce_ms=debounce_ms)
    debounce_seconds = debounce_ms / 1000
    await runtime.handle_io_states([initial_state, False])
    await runtime.handle_io_states([not initial_state, False])
    assert runtime.io_previous_states[0] is initial_state
    runtime.enqueue_machine_signal.assert_not_awaited()

    # 大量相同读数仍按经过时间判断。
    io_clock.monotonic.return_value = debounce_seconds - 0.001
    for reading_number in range(10):
        await runtime.handle_io_states([not initial_state, False])
    runtime.enqueue_machine_signal.assert_not_awaited()

    # 正好达到期限后确认，再次读取不重复发送。
    io_clock.monotonic.return_value = debounce_seconds
    await runtime.handle_io_states([not initial_state, False])
    io_clock.monotonic.return_value = 1.0
    await runtime.handle_io_states([not initial_state, False])
    event_type = (
        EventType.MACHINE_CLOSED if initial_state else EventType.MACHINE_STARTED
    )
    runtime.enqueue_machine_signal.assert_awaited_once_with(event_type, "1")
    assert runtime.io_previous_states[0] is not initial_state
    assert runtime.io_candidate_states == {}
    assert runtime.io_candidate_since == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("settle_open", [False, True])
async def test_di_bounces_cancel_and_restart_timer(
    debounce_runtime,
    io_clock,
    settle_open,
):
    """验证短暂和多次抖动取消候选，最后稳定时重新计时。

    Args:
        debounce_runtime: 双通道测试运行时。
        io_clock: 可控制的单调时钟。
        settle_open: 最后是否保持 OPEN 并达到稳定期限。

    Returns:
        返回示例：
            None  # 未稳定时没有事件，最后稳定时只有一次 START
    """
    # 按时间回放短暂及重复抖动。
    runtime = debounce_runtime
    readings = [(0.0, False), (0.05, True), (0.1, False), (0.15, True)]
    readings += [(0.2, True), (0.25, True), (0.3, True)] if settle_open else [
        (0.2, False), (0.25, True), (0.3, False),
    ]
    for reading_time, reading_state in readings:
        io_clock.monotonic.return_value = reading_time
        await runtime.handle_io_states([reading_state, False])
        if reading_time < 0.3:
            runtime.enqueue_machine_signal.assert_not_awaited()

    # 核对最后的确认状态和候选清理。
    expected_calls = [call(EventType.MACHINE_STARTED, "1")] if settle_open else []
    assert runtime.enqueue_machine_signal.await_args_list == expected_calls
    assert runtime.io_previous_states == {0: settle_open, 1: False}
    assert runtime.io_candidate_states == {}
    assert runtime.io_candidate_since == {}


@pytest.mark.asyncio
async def test_di_channels_keep_independent_timers(debounce_runtime, io_clock):
    """验证一台机器取消候选不影响另一台机器的计时。

    Args:
        debounce_runtime: 双通道测试运行时。
        io_clock: 可控制的单调时钟。

    Returns:
        返回示例：
            None  # 两台机器分别按自身候选起点产生一次 START
    """
    # 两通道同时变化，首通道抖回后重新计时。
    runtime = debounce_runtime
    readings = [
        (0.0, [False, False]),
        (0.0, [True, True]),
        (0.05, [False, True]),
        (0.1, [True, True]),
        (0.15, [True, True]),
    ]
    for reading_time, reading_states in readings:
        io_clock.monotonic.return_value = reading_time
        await runtime.handle_io_states(reading_states)

    # 第二通道先确认，第一通道候选仍从零点一秒开始。
    runtime.enqueue_machine_signal.assert_awaited_once_with(
        EventType.MACHINE_STARTED, "2"
    )
    assert runtime.io_previous_states == {0: False, 1: True}
    assert runtime.io_candidate_states == {0: True}
    assert runtime.io_candidate_since == {0: 0.1}

    # 第一通道达到自己的期限后才确认。
    io_clock.monotonic.return_value = 0.25
    await runtime.handle_io_states([True, True])
    assert runtime.enqueue_machine_signal.await_args_list == [
        call(EventType.MACHINE_STARTED, "2"),
        call(EventType.MACHINE_STARTED, "1"),
    ]


@pytest.mark.asyncio
async def test_initial_and_recovery_di_reset_candidates(debounce_runtime, io_clock):
    """验证初始 OPEN 和恢复首读都只建立基线并清理旧候选。

    Args:
        debounce_runtime: 双通道测试运行时。
        io_clock: 可控制的单调时钟。

    Returns:
        返回示例：
            None  # 首读和恢复仅同步基线，没有 START 或 CLOSE
    """
    # 首读 OPEN 后长时间维持相同电平。
    runtime = debounce_runtime
    await runtime.handle_io_states([True, False])
    io_clock.monotonic.return_value = 10.0
    await runtime.handle_io_states([True, False])
    runtime.machines["1"].apply_io_baseline.assert_called_once_with(True)
    runtime.enqueue_machine_signal.assert_not_awaited()

    # 建立旧候选，模拟中断清空已确认状态。
    await runtime.handle_io_states([False, True])
    assert runtime.io_candidate_states == {0: False, 1: True}
    runtime.io_previous_states.clear()
    io_clock.monotonic.return_value = 20.0
    await runtime.handle_io_states([False, True], recovery_baseline=True)

    # 恢复首读经 FIFO 同步基线并清除全部候选。
    assert runtime.io_previous_states == {0: False, 1: True}
    assert runtime.io_candidate_states == {}
    assert runtime.io_candidate_since == {}
    assert [
        recorded_call.args[0].event_type
        for recorded_call in runtime.publish_event.await_args_list
    ] == [EventType.IO_BASELINE_RECEIVED, EventType.IO_BASELINE_RECEIVED]
    await runtime.handle_io_states([False, True])
    runtime.enqueue_machine_signal.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_read", [None, [False]])
@pytest.mark.parametrize("confirm_interruption", [False, True])
async def test_failed_di_reads_never_confirm_candidates(
    debounce_runtime, io_clock, failed_read, confirm_interruption,
):
    """验证请求失败和不完整响应不进入去抖，正式中断后重建基线。

    Args:
        debounce_runtime: 双通道测试运行时。
        io_clock: 可控制的单调时钟。
        failed_read: 请求失败或缺少通道的读取结果。
        confirm_interruption: 是否连续失败至中断期限。

    Returns:
        返回示例：
            None  # 失败不产生启停，短暂失败后有效读数才确认，断线恢复不补发
    """
    # 建立 CLOSED 基线和 OPEN 候选。
    runtime = debounce_runtime
    await runtime.handle_io_states([False, False])
    await runtime.handle_io_states([True, False])
    failure_time = 1.0 if confirm_interruption else 0.2
    readings = iter([
        (failure_time, failed_read),
        (failure_time + 0.1, [True, False]),
    ])

    async def read_states(**arguments):
        """在每次读取前核对尚未产生启停事件并推进时钟。

        Args:
            arguments: Modbus 请求的地址和通道数量。

        Returns:
            返回示例：
                None  # 请求失败或回放完成
                [True, False]  # 成功读取的双通道电平
        """
        # 回放完成后停止监听。
        try:
            reading_time, reading_states = next(readings)
        except StopIteration:
            runtime.stopping = True
            return None

        # 失败期间保留原候选计时。
        runtime.enqueue_machine_signal.assert_not_awaited()
        assert runtime.io_candidate_states == {0: True}
        assert runtime.io_candidate_since == {0: 0.0}
        io_clock.monotonic.return_value = reading_time
        return reading_states

    # 执行真实监听循环，末尾读取仅结束回放。
    runtime.modbus_client = Mock(
        read_discrete_inputs=AsyncMock(side_effect=read_states)
    )
    await runtime.listen_io()
    await asyncio.gather(*runtime.io_interruption_tasks)

    # 短暂失败后的有效读取才确认；正式中断恢复只重建基线。
    if confirm_interruption:
        runtime.enqueue_machine_signal.assert_not_awaited()
        runtime.save_io_interruption.assert_awaited_once()
        assert [
            recorded_call.args[0].event_type
            for recorded_call in runtime.publish_event.await_args_list
        ] == [
            EventType.IO_INTERRUPTED,
            EventType.IO_INTERRUPTED,
            EventType.IO_BASELINE_RECEIVED,
            EventType.IO_BASELINE_RECEIVED,
        ]
    else:
        runtime.enqueue_machine_signal.assert_awaited_once_with(
            EventType.MACHINE_STARTED, "1"
        )
        runtime.publish_event.assert_not_awaited()
    assert runtime.io_previous_states == {0: True, 1: False}
    assert runtime.io_candidate_states == {}
    assert runtime.io_candidate_since == {}
