"""验证 Modbus 串口释放、外层重连及 DI 恢复基线。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pymodbus.exceptions import ConnectionException, ModbusIOException

from src.config_util import AppConfig
from src.database import initialize_database_schema
from src.enums import EventType, FrequencyMode
from src.modbus_client import ModbusClient
from src.runtime import system_runtime as system_runtime_module


@pytest.mark.asyncio
async def test_pymodbus_timeouts_keep_transport_until_explicit_disconnect(monkeypatch):
    # 使用真实 pymodbus 请求和超时处理，只模拟不返回数据的串口传输。
    client = ModbusClient("COM3", timeout=0.001)
    serial_client = client._create_client()
    transport = SimpleNamespace(close=Mock(), write=Mock())

    async def connect_transport():
        serial_client.ctx.connection_made(transport)

    monkeypatch.setattr(serial_client, "connect", connect_transport)
    monkeypatch.setattr(client, "_create_client", lambda: serial_client)

    try:
        # 超过库的默认无响应次数仍保留同一连接，每次只发一个请求。
        assert serial_client.comm_params.reconnect_delay == 0
        for _ in range(6):
            assert await client.read_discrete_inputs(address=0) is None
            assert serial_client.connected
        assert transport.write.call_count == 6
        transport.close.assert_not_called()
    finally:
        await client.disconnect()
    transport.close.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TimeoutError(), ModbusIOException()], ids=["timeout", "modbus_io"])
@pytest.mark.parametrize("transport_connected", [True, False])
async def test_io_error_releases_transport_only_when_it_has_disconnected(monkeypatch, error, transport_connected):
    # 同样的无响应异常可能来自仍在线的设备，也可能伴随底层串口断开。
    client = ModbusClient("COM3")

    async def fail_read(**kwargs):
        serial_client.connected = transport_connected
        raise error

    serial_client = SimpleNamespace(connected=True, connect=AsyncMock(), read_discrete_inputs=fail_read, close=Mock())
    monkeypatch.setattr(client, "_create_client", lambda: serial_client)

    assert await client.read_discrete_inputs(address=0) is None
    assert serial_client.close.call_count == (0 if transport_connected else 1)
    await client.disconnect()
    serial_client.close.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [OSError("串口失效"), ConnectionException("连接失效")], ids=["os", "modbus"])
@pytest.mark.parametrize("phase", ["connect", "read"])
async def test_serial_errors_close_the_client_before_next_read(monkeypatch, error, phase):
    # 分别模拟尝试打开串口或读取 DI 时的连接异常。
    client = ModbusClient("COM3")
    failing_client = SimpleNamespace(
        connected=True,
        connect=AsyncMock(side_effect=error if phase == "connect" else None),
        read_discrete_inputs=AsyncMock(side_effect=error if phase == "read" else None),
        close=Mock(),
    )
    recovered_client = SimpleNamespace(
        connected=True,
        connect=AsyncMock(),
        read_discrete_inputs=AsyncMock(return_value=SimpleNamespace(bits=[True], isError=lambda: False)),
        close=Mock(),
    )
    monkeypatch.setattr(client, "_create_client", Mock(side_effect=[failing_client, recovered_client]))

    assert await client.read_discrete_inputs(address=0) is None
    failing_client.close.assert_called_once()
    assert await client.read_discrete_inputs(address=0) == [True]
    recovered_client.connect.assert_awaited_once()
    await client.disconnect()


@pytest.mark.asyncio
async def test_failed_serial_connect_discards_client(monkeypatch):
    # 底层自行捕获打开失败时会返回未连接，客户端仍应立即释放。
    client = ModbusClient("COM3")
    serial_client = SimpleNamespace(connected=False, connect=AsyncMock(return_value=False), close=Mock())
    monkeypatch.setattr(client, "_create_client", lambda: serial_client)

    assert await client.read_discrete_inputs(address=0) is None
    serial_client.close.assert_called_once()
    await client.disconnect()
    serial_client.close.assert_called_once()


@pytest.fixture
def run_io_samples(tmp_path, monkeypatch):
    """按毫秒重放响应，保留真实 FIFO 和临时异常库，由测试决定回执何时完成。"""
    monkeypatch.setattr(system_runtime_module, "TextRecognizer", lambda directory: SimpleNamespace())

    async def run(initial_states, samples):
        channels = {str(index + 1): index for index in range(len(initial_states))}
        runtime = system_runtime_module.SystemRuntime(AppConfig(
            database_path=tmp_path / "runtime.db", evidence_directory=tmp_path / "evidence",
            mvs_development_directory=tmp_path, modbus_serial_port="COM3",
            frequency_mode=FrequencyMode.DISABLED, modbus_poll_interval_ms=1, modbus_reconnect_interval_ms=2,
        ))
        initialize_database_schema(runtime.config.database_path)
        for machine_id, channel in channels.items():
            queue = asyncio.Queue()
            runtime.machines[machine_id] = SimpleNamespace(
                machine_config=SimpleNamespace(di_channel=channel),
                apply_io_baseline=Mock(), queue=queue, enqueue_event=queue.put_nowait, event_queue_failed=False,
            )
        runtime.accepting_signals = True
        elapsed_ms = 0
        clock = SimpleNamespace(
            monotonic_ns=lambda: elapsed_ms * 1_000_000, monotonic=lambda: elapsed_ms / 1000,
            time=lambda: 1_800_000_000 + elapsed_ms / 1000,
        )
        monkeypatch.setattr(system_runtime_module, "time", clock)
        await runtime.handle_io_states(initial_states)

        # 上一份响应完成后即可发起下一份请求，首个失败请求从 0 ms 开始。
        responses = iter(samples)
        disconnect = AsyncMock()
        statuses = []
        runtime.notify_io_status = lambda status: statuses.append((elapsed_ms, status, disconnect.await_count))

        async def read_inputs(*, address, count):
            nonlocal elapsed_ms
            assert count == len(initial_states)
            sample = next(responses, None)
            if sample is None:
                runtime.accepting_signals = False
                return None
            elapsed_ms, states = sample
            return states

        runtime.modbus_client = SimpleNamespace(read_discrete_inputs=read_inputs, disconnect=disconnect)
        await asyncio.wait_for(runtime.listen_io(), 2)
        events = {}
        for machine_id, machine in runtime.machines.items():
            machine.apply_io_baseline.assert_called_once_with(initial_states[channels[machine_id]])
            events[machine_id] = [machine.queue.get_nowait() for _ in range(machine.queue.qsize())]
        return runtime, events, statuses

    return run


@pytest.mark.asyncio
async def test_success_at_950_ms_can_finish_recovery_at_1100_ms(run_io_samples):
    runtime, events, statuses = await run_io_samples([True], [
        (500, None), (950, [False]), (1099, [False]), (1100, [False]),
        (1550, None), (1600, [True]), (1750, [True]),
    ])

    # 第一段成功可以跨线，后一次丢包也有自己的故障窗口。
    assert [(event.event_type, event.received_monotonic) for event in events["1"]] == [
        (EventType.MACHINE_CLOSED, 1.100), (EventType.MACHINE_STARTED, 1.750),
    ]
    assert statuses == [] and not runtime.io_audit_tasks
    runtime.modbus_client.disconnect.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [None, []], ids=["no_response", "short_response"])
async def test_failure_at_1050_ms_confirms_only_one_interruption_during_flapping(run_io_samples, invalid):
    runtime, events, statuses = await run_io_samples([True], [
        (500, invalid), (950, [False]), (1050, invalid), (1100, invalid),
        (1200, [False]), (1349, [False]), (1350, invalid),
        (1400, [True]), (1549, [True]), (1550, [True]),
    ])

    assert statuses == [(1050, "disconnected", 1), (1550, "connected", 3)]
    interruption, baseline = events["1"]
    assert interruption.event_type == EventType.IO_INTERRUPTED and interruption.received_monotonic == 1.05
    assert (baseline.event_type, baseline.payload, baseline.received_monotonic) == (
        EventType.IO_BASELINE_RECEIVED, True, 1.55,
    )
    interruption.acknowledgement.set_result("cycle-1")
    await asyncio.wait_for(asyncio.gather(*runtime.io_audit_tasks), 2)
    record, = runtime.database.abnormal_event_repo.list_events()
    assert record["occurrence_count"] == 1 and "机台 1，周期 cycle-1" in record["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("first_success_ms", [1000, 1030])
async def test_late_valid_response_is_first_recovery_sample(run_io_samples, first_success_ms):
    runtime, events, statuses = await run_io_samples([True], [
        (500, None), (first_success_ms, [False]),
        (first_success_ms + 149, [False]), (first_success_ms + 150, [False]),
    ])

    # 恢复时仍可用的串口保持打开，旧周期先中止，低电平只作恢复基线。
    assert statuses == [(first_success_ms, "disconnected", 0), (first_success_ms + 150, "connected", 0)]
    runtime.modbus_client.disconnect.assert_not_awaited()
    interruption, baseline = events["1"]
    assert interruption.event_type == EventType.IO_INTERRUPTED
    assert (baseline.event_type, baseline.payload, baseline.received_monotonic) == (
        EventType.IO_BASELINE_RECEIVED, False, (first_success_ms + 150) / 1000,
    )
    interruption.acknowledgement.set_result("previous-cycle")
    await asyncio.wait_for(asyncio.gather(*runtime.io_audit_tasks), 2)
    record, = runtime.database.abnormal_event_repo.list_events()
    assert "previous-cycle" in record["detail"]


@pytest.mark.asyncio
async def test_channel_glitches_and_late_receipts_preserve_recovery_audit(run_io_samples):
    runtime, events, statuses = await run_io_samples([False, True, False, False], [
        (1000, None), (1100, [False, True, True, True]), (1200, [True, True, False, True]),
        (1250, [True, True, False, True]), (1349, [True, True, False, True]), (1350, [True, True, False, True]),
        (1400, [True, False, True, True]), (1550, [True, False, True, True]),
    ])
    assert statuses == [(1000, "disconnected", 1), (1250, "connected", 1)]

    # 第一路的短低和第三路的短高均不能确认基线，另外两路在串口恢复时即可确认。
    expected = {
        "1": [(EventType.IO_BASELINE_RECEIVED, True, 1.35)],
        "2": [(EventType.IO_BASELINE_RECEIVED, True, 1.25), (EventType.MACHINE_CLOSED, None, 1.55)],
        "3": [(EventType.IO_BASELINE_RECEIVED, False, 1.35), (EventType.MACHINE_STARTED, None, 1.55)],
        "4": [(EventType.IO_BASELINE_RECEIVED, True, 1.25)],
    }
    for machine_id, machine_events in events.items():
        interruption, *changes = machine_events
        assert interruption.event_type == EventType.IO_INTERRUPTED
        assert [(e.event_type, e.payload, e.received_monotonic) for e in changes] == expected[machine_id]

    # 到这里轮询已跑完，系统与单机异常都还在等待本机的实际回执。
    repo = runtime.database.abnormal_event_repo
    assert repo.list_events() == []
    for machine_id, machine_events in events.items():
        machine_events[0].acknowledgement.set_result("cycle-4" if machine_id == "4" else None)
    await asyncio.wait_for(asyncio.gather(*runtime.io_audit_tasks), 2)
    assert len(repo.list_events()) == 2
    system_record, = repo.list_events(system_only=True)
    assert "机台 4，周期 cycle-4" in system_record["detail"]
    warning, = repo.list_events(machine_id="1")
    assert warning["cycle_id"] is None and warning["reason"] == "IO 恢复时机台已运行，可能漏采，请核对"
    assert warning["event_id"] == events["1"][1].event_id and warning["create_time"] == 1_800_000_001.35


@pytest.mark.asyncio
async def test_second_outage_replaces_unconfirmed_channel_context(run_io_samples):
    runtime, events, statuses = await run_io_samples([False, False], [
        (1000, None), (1100, [False, False]), (1200, [True, False]), (1250, [True, False]),
        (2250, None), (2300, [True, True]), (2450, [True, True]),
    ])
    assert [status for _, status, _ in statuses] == ["disconnected", "connected", "disconnected", "connected"]
    for machine_id, machine_events in events.items():
        interruptions = [event for event in machine_events if event.event_type == EventType.IO_INTERRUPTED]
        assert len(interruptions) == 2
        # 故意先完成后一次回执，迟到的第一次回执不能认领第二次的恢复基线。
        interruptions[1].acknowledgement.set_result(None)
        interruptions[0].acknowledgement.set_result("first-cycle" if machine_id == "2" else None)

    await asyncio.wait_for(asyncio.gather(*runtime.io_audit_tasks), 2)
    records = runtime.database.abnormal_event_repo
    second, first = records.list_events(system_only=True)
    assert first["detail"].endswith("机台 2，周期 first-cycle") and second["detail"].endswith("中止周期：无")
    assert first["occurrence_count"] == second["occurrence_count"] == 1
    assert records.list_events(machine_id="1") == []
    warning, = records.list_events(machine_id="2")
    assert warning["event_type"] == EventType.IO_BASELINE_RECEIVED.value


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt_error", [None, RuntimeError("机台队列故障")], ids=["cancelled", "failed"])
async def test_unavailable_receipt_does_not_claim_a_missed_cycle(run_io_samples, receipt_error):
    runtime, events, _ = await run_io_samples([False], [(1000, None), (1100, [True]), (1250, [True])])
    receipt = events["1"][0].acknowledgement
    if receipt_error is None:
        receipt.cancel()
    else:
        receipt.set_exception(receipt_error)
    await asyncio.wait_for(asyncio.gather(*runtime.io_audit_tasks), 2)
    record, = runtime.database.abnormal_event_repo.list_events()
    assert record["event_type"] == EventType.IO_INTERRUPTED.value
    assert "中断回执未确认的机台：1" in record["detail"]


@pytest.mark.asyncio
async def test_failed_recovery_audit_reports_system_failure(run_io_samples, monkeypatch):
    runtime, events, _ = await run_io_samples([False], [(1000, None), (1100, [True]), (1250, [True])])
    save_event = runtime.database.save_abnormal_event
    error = OSError("恢复异常写入失败")

    def fail_warning(reason, **fields):
        if fields["event_type"] == EventType.IO_BASELINE_RECEIVED:
            raise error
        return save_event(reason, **fields)

    monkeypatch.setattr(runtime, "handle_system_failure", Mock())
    monkeypatch.setattr(runtime.database, "save_abnormal_event", fail_warning)
    events["1"][0].acknowledgement.set_result(None)
    await asyncio.wait_for(asyncio.gather(*runtime.io_audit_tasks), 2)
    runtime.handle_system_failure.assert_called_once_with(error)


@pytest.mark.asyncio
async def test_two_missed_runs_on_one_machine_keep_two_pending_records(run_io_samples):
    runtime, events, _ = await run_io_samples([False], [
        (1000, None), (1100, [True]), (1250, [True]), (1300, [False]), (1450, [False]),
        (2450, None), (2500, [True]), (2650, [True]),
    ])
    for event in events["1"]:
        if event.event_type == EventType.IO_INTERRUPTED:
            event.acknowledgement.set_result(None)
    await asyncio.wait_for(asyncio.gather(*runtime.io_audit_tasks), 2)

    repo = runtime.database.abnormal_event_repo
    assert len(repo.list_events(system_only=True)) == 2
    warnings = repo.list_events(machine_id="1")
    assert len(warnings) == 2 and all(warning["occurrence_count"] == 1 for warning in warnings)
    assert {warning["event_id"] for warning in warnings} == {
        event.event_id for event in events["1"] if event.event_type == EventType.IO_BASELINE_RECEIVED
    }
