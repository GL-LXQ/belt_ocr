"""验证 Modbus 串口释放、外层重连及 DI 恢复基线。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from pymodbus.exceptions import ConnectionException, ModbusIOException

from src.config_util import AppConfig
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


@pytest.mark.asyncio
async def test_confirmed_io_failure_disconnects_until_valid_recovery_baseline(tmp_path, monkeypatch):
    # 运行真实 DI 监听和事件入队，用单调时钟控制中断确认及恢复时刻。
    monkeypatch.setattr(system_runtime_module, "TextRecognizer", lambda directory: SimpleNamespace())
    runtime = system_runtime_module.SystemRuntime(AppConfig(
        database_path=tmp_path / "runtime.db",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        frequency_mode=FrequencyMode.DISABLED,
        modbus_serial_port="COM3",
        io_machine_channels={"1": 0},
        io_failure_confirm_ms=1000,
        modbus_poll_interval_ms=1,
        modbus_reconnect_interval_ms=2,
    ))
    machine = SimpleNamespace(apply_io_baseline=Mock(), queue=asyncio.Queue(), event_queue_failed=False)
    runtime.machines["1"] = machine
    runtime.accepting_signals = True
    runtime.save_io_interruption = AsyncMock()
    disconnect = AsyncMock()

    def notify_io_status(status):
        if status == "disconnected":
            disconnect.assert_awaited_once()

    runtime.notify_io_status = Mock(side_effect=notify_io_status)
    observed_at = 0.0
    monkeypatch.setattr(system_runtime_module, "time", SimpleNamespace(monotonic=lambda: observed_at, time=lambda: 0.0))
    samples = iter([
        (0.00, [False], 0),
        (0.50, None, 0),
        (1.51, None, 0),
        (2.60, None, 1),
        (3.70, [True], 2),
    ])

    async def read_inputs(**kwargs):
        nonlocal observed_at
        sample = next(samples, None)
        if sample is None:
            runtime.accepting_signals = False
            return None
        observed_at, states, disconnect_count = sample
        assert disconnect.await_count == disconnect_count
        return states

    runtime.modbus_client = SimpleNamespace(read_discrete_inputs=read_inputs, disconnect=disconnect)
    await asyncio.wait_for(runtime.listen_io(), timeout=2)

    # 恢复首读即使变高也只建立基线，不能触发 START。
    assert runtime.notify_io_status.call_args_list == [call("disconnected"), call("connected")]
    assert disconnect.await_count == 2
    runtime.save_io_interruption.assert_awaited_once()
    machine.apply_io_baseline.assert_called_once_with(False)
    assert machine.queue.get_nowait().event_type == EventType.IO_INTERRUPTED
    baseline = machine.queue.get_nowait()
    assert baseline.event_type == EventType.IO_BASELINE_RECEIVED and baseline.payload is True
    assert machine.queue.empty()
