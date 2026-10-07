"""验证监测启动必须完成首份 DI 读取和基线建立。"""

import asyncio
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.camera.hikrobot_sdk import MvsError
from src.config_util import AppConfig
from src.runtime.hardware_lock import HardwareOwnershipLock
from src.runtime.runtime_host import RuntimeHost
from src.runtime.system_runtime import SystemRuntime


@pytest.fixture
def io_startup_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """建立使用真实宿主、机器运行对象和数据库的隔离启动环境。

    Args:
        tmp_path: pytest 提供的临时目录。
        monkeypatch: pytest 提供的属性替换工具。

    Returns:
        返回示例：
            SimpleNamespace(
                host=RuntimeHost(...),  # 使用真实启动和清理流程的宿主
                runtimes=[],  # 按启动顺序保存的运行对象
                modbus_clients=[...],  # 每次启动使用的 Modbus 替身
                recognizers=[...],  # 每次启动使用的 OCR 替身
                camera_drivers=[...],  # 每次启动使用的相机驱动替身
            )
    """
    # 为两台机器绑定不连续的 DI 通道。
    configuration = AppConfig(
        database_path=tmp_path / "measurements.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        modbus_serial_port="COM1",
        modbus_input_address=10,
        io_machine_channels={
            "1": 0,
            "2": 2,
        },
    )

    # 准备两台启用机器的业务记录。
    machine_records = [
        {
            "id": machine_number,
            "machine_name": f"{machine_number}号皮带机",
            "camera_serial": f"camera-{machine_number}",
            "frequency_meter_serial": f"meter-{machine_number}",
            "enabled": True,
        }
        for machine_number in (1, 2)
    ]
    monkeypatch.setattr(
        "src.runtime.system_runtime.MachineRepo.list_enabled",
        Mock(return_value=machine_records),
    )

    # 为两次启动分别准备 Modbus 读取和断开连接的替身。
    modbus_clients = [
        SimpleNamespace(
            read_discrete_inputs=AsyncMock(return_value=[False, False, True]),
            disconnect=AsyncMock(),
        )
        for attempt_number in range(2)
    ]
    monkeypatch.setattr(
        "src.runtime.system_runtime.ModbusClient",
        Mock(side_effect=modbus_clients),
    )

    # 为两次启动分别准备 OCR 初始化和回收的替身。
    recognizers = [
        SimpleNamespace(
            initialize_async=AsyncMock(),
            close_async=AsyncMock(),
            set_failure_handler=Mock(),
            request_abort=Mock(),
        )
        for attempt_number in range(2)
    ]
    monkeypatch.setattr(
        "src.runtime.system_runtime.TextRecognizer",
        Mock(side_effect=recognizers),
    )

    # 为两次启动分别准备相机打开和关闭的替身。
    camera_drivers = [
        SimpleNamespace(
            open_camera=Mock(return_value=SimpleNamespace(closed=False, faulted=False)),
            close=Mock(),
        )
        for attempt_number in range(2)
    ]
    monkeypatch.setattr(
        "src.runtime.system_runtime.load_mvs_sdk",
        Mock(side_effect=camera_drivers),
    )

    # 使用同一临时文件验证失败后设备锁可以重新获取。
    ownerships = [HardwareOwnershipLock(), HardwareOwnershipLock()]
    for ownership in ownerships:
        ownership.path = tmp_path / "hardware.lock"
    monkeypatch.setattr(
        "src.runtime.runtime_host.HardwareOwnershipLock",
        Mock(side_effect=ownerships),
    )

    # 保留每次创建的真实运行对象和机器信号入口。
    runtimes = []

    def create_runtime(configuration: AppConfig, **options) -> SystemRuntime:
        """创建真实运行对象并记录机器信号入口调用。

        Args:
            configuration: 本次启动使用的隔离配置。
            options: 宿主传入的设备锁和 OCR 配置路径。

        Returns:
            返回示例：
                SystemRuntime(...)  # 已保存到启动记录中的真实运行对象
        """
        runtime = SystemRuntime(configuration, **options)
        runtime.enqueue_machine_signal = AsyncMock(wraps=runtime.enqueue_machine_signal)
        runtimes.append(runtime)
        return runtime

    # 创建真实宿主并记录进入运行状态的调用。
    host = RuntimeHost(
        tmp_path,
        Mock(return_value={"machines": machine_records}),
        runtime_factory=create_runtime,
        configuration_loader=Mock(return_value=configuration),
    )
    host.mark_running = Mock(wraps=host.mark_running)
    return SimpleNamespace(
        host=host,
        runtimes=runtimes,
        modbus_clients=modbus_clients,
        recognizers=recognizers,
        camera_drivers=camera_drivers,
    )


async def wait_until(predicate) -> None:
    """在有限测试期限内等待运行线程状态生效。

    Args:
        predicate: 返回目标状态是否已满足的函数。

    Returns:
        返回示例：
            None  # 目标状态已生效，否则抛出超时异常
    """
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_first_di_read_establishes_baseline_before_running(
    io_startup_environment,
):
    """验证首读完成前不开放监测，首份完整 DI 只建立基线。

    Args:
        io_startup_environment: 隔离外部设备的真实监测启动环境。

    Returns:
        返回示例：
            None  # 首读成功后进入 running，OPEN 和 CLOSED 均未生成假边沿
    """
    environment = io_startup_environment
    read_entered = Event()
    read_release = Event()

    async def read_initial_states(address: int, count: int) -> list[bool]:
        """等待测试放行后返回覆盖全部监测通道的 DI 状态。

        Args:
            address: 本次读取的 DI 起始地址。
            count: 本次读取的 DI 状态数量。

        Returns:
            返回示例：
                [False, False, True]  # 两台机器分别处于 CLOSED 和 OPEN
        """
        read_entered.set()
        while not read_release.is_set():
            await asyncio.sleep(0.005)
        return [False, False, True]

    environment.modbus_clients[0].read_discrete_inputs.side_effect = read_initial_states
    try:
        # 等待相机和 OCR 就绪，保持首份 DI 读取未完成。
        assert (await environment.host.start()).success
        await wait_until(read_entered.is_set)
        runtime = environment.runtimes[0]
        assert environment.camera_drivers[0].open_camera.call_count == 2
        environment.recognizers[0].initialize_async.assert_awaited_once()

        # 首读尚未完成时，保持启动状态和关闭的信号入口。
        assert environment.host.status == "starting"
        assert environment.host.snapshot()["io_status"] is None
        assert not runtime.has_started
        assert not runtime.accepting_signals
        assert not runtime.worker_tasks

        # 放行首读并等待宿主进入运行状态。
        read_release.set()
        await wait_until(lambda: environment.host.status == "running")
        assert environment.host.snapshot()["io_status"] == "connected"
        assert runtime.has_started
        assert runtime.accepting_signals

        # 核对监测通道的初始基线和机器复位状态。
        assert runtime.io_previous_states == {
            0: False,
            2: True,
        }
        assert not runtime.machines["1"].waiting_cycle_reset
        assert runtime.machines["2"].waiting_cycle_reset

        # 核对首次读取覆盖最大监测通道。
        read_calls = environment.modbus_clients[0].read_discrete_inputs.await_args_list
        for read_call in read_calls:
            assert read_call.kwargs == {
                "address": 10,
                "count": 3,
            }

        # 首份基线和相同电平不产生机器启停事件。
        runtime.enqueue_machine_signal.assert_not_awaited()
        for machine in runtime.machines.values():
            assert machine.active_cycle is None
            assert machine.queue.empty()
    finally:
        read_release.set()
        await environment.host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_read", [None, [False, False], OSError("COM 口不存在")])
async def test_di_startup_failure_cleans_resources_and_allows_retry(
    io_startup_environment,
    first_read,
):
    """验证首读失败不进入运行状态，清理完成后可重新启动。

    Args:
        io_startup_environment: 隔离外部设备的真实监测启动环境。
        first_read: 首次读取失败、返回不完整数据或抛出的底层异常。

    Returns:
        返回示例：
            None  # 启动失败未开放信号，资源已释放，DI 恢复后再次启动成功
    """
    environment = io_startup_environment
    failed_client = environment.modbus_clients[0]
    if isinstance(first_read, Exception):
        failed_client.read_discrete_inputs.side_effect = first_read
    else:
        failed_client.read_discrete_inputs.return_value = first_read

    try:
        # 启动并等待首读失败及全部资源清理完成。
        assert (await environment.host.start()).success
        await wait_until(lambda: environment.host.task is None)
        failed_runtime = environment.runtimes[0]

        # 核对宿主报告明确的启动失败原因，没有进入运行状态。
        assert environment.host.status == "failed"
        assert "IO/DI" in environment.host.failure_summary
        assert "Modbus" in environment.host.failure_summary
        environment.host.mark_running.assert_not_called()

        # 系统启动首因已保存为没有机器和周期归属的独立异常。
        events = failed_runtime.database.abnormal_event_repo.list_events()
        assert len(events) == 1
        assert events[0]["reason"] == str(failed_runtime.failure)
        assert events[0]["machine_id"] == ""
        assert events[0]["cycle_id"] is None
        assert events[0]["detail"] == "系统故障；error_type=RuntimeError"

        # 失败时不开放信号入口，也不保存 DI 基线。
        assert not failed_runtime.has_started
        assert not failed_runtime.accepting_signals
        assert not failed_runtime.io_previous_states

        # 失败的运行对象继续拒绝机器信号。
        with pytest.raises(RuntimeError, match="当前未接收信号"):
            await failed_runtime.handle_start("1")

        # 核对已经完成初始化的外部设备均执行了清理。
        environment.recognizers[0].initialize_async.assert_awaited_once()
        environment.recognizers[0].close_async.assert_awaited_once()
        environment.camera_drivers[0].close.assert_called_once()
        failed_client.disconnect.assert_awaited_once()

        # 核对 worker 和采集线程池已经释放。
        assert not failed_runtime.worker_tasks
        assert failed_runtime.capture_executor is None

        # 核对数据库连接、数据库锁和设备锁已经释放。
        assert failed_runtime.database.anchor_connection is None
        assert not failed_runtime.database.lock_acquired
        assert failed_runtime.hardware_lock.file is None

        # 核对清理正常完成，机器不保留初始化完成状态。
        assert not failed_runtime.cleanup_failed
        for machine in failed_runtime.machines.values():
            assert not machine.initialized

        # DI 恢复后通过同一宿主创建新运行对象并再次启动。
        assert (await environment.host.start()).success
        await wait_until(lambda: environment.host.status == "running")
        restarted_runtime = environment.runtimes[1]
        assert restarted_runtime is not failed_runtime
        assert restarted_runtime.has_started
        assert restarted_runtime.accepting_signals
        assert restarted_runtime.failure is None

        # 新运行只保留当前 DI 基线，不沿用上次故障或触发假边沿。
        assert restarted_runtime.io_previous_states == {
            0: False,
            2: True,
        }
        assert environment.host.failure == ""
        restarted_runtime.enqueue_machine_signal.assert_not_awaited()
    finally:
        await environment.host.shutdown()


@pytest.mark.asyncio
async def test_all_camera_startup_failures_save_system_audit(io_startup_environment):
    """验证所有相机连接失败时，界面系统故障对应一条系统首因异常。

    Args:
        io_startup_environment: 隔离外部设备的真实监测启动环境。

    Returns:
        返回示例：
            None  # 启动停止完成，系统异常未虚构机器或周期归属
    """
    # 让本次启动的所有相机打开操作返回设备错误。
    environment = io_startup_environment
    environment.camera_drivers[0].open_camera.side_effect = MvsError("相机连接失败")
    try:
        # 等待宿主显示系统故障并完成停止。
        assert (await environment.host.start()).success
        await wait_until(lambda: environment.host.task is None)
        runtime = environment.runtimes[0]
        assert environment.host.status == "failed"
        assert str(runtime.failure) == "所有启用机器的相机均连接失败"

        # 只记录整个系统启动失败的首因。
        events = runtime.database.abnormal_event_repo.list_events()
        assert len(events) == 1
        assert events[0]["reason"] == str(runtime.failure)
        assert events[0]["machine_id"] == ""
        assert events[0]["cycle_id"] is None
        assert events[0]["detail"] == "系统故障；error_type=MvsError"
    finally:
        await environment.host.shutdown()
