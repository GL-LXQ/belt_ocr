import asyncio
import sqlite3
import threading
from collections import OrderedDict
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from src.api.abnormal_event_routes import create_abnormal_event_router
from src.config_util import AppConfig
from src.database import initialize_database_schema
from src.enums import AbnormalHandlingStatus
from src.exceptions import MvsError
from src.modbus_client import ModbusClient
from src.repo.machine_repo import MachineRepo
from src.runtime import system_runtime as system_runtime_module
from src.runtime.hardware_lock import HardwareOwnershipLock
from src.runtime.runtime_host import RuntimeHost
from src.service.abnormal_event_service import AbnormalEventService


class FakeTextRecognizer:
    def __init__(self, configuration_directory):
        return None

    def set_failure_handler(self, callback):
        return None

    async def initialize_async(self):
        await asyncio.sleep(0)

    async def close_async(self):
        return None

    def request_abort(self):
        return None


class FakeModbusClient:
    def __init__(self, **kwargs):
        return None

    async def read_discrete_inputs(self, **kwargs):
        return [False] * kwargs["count"]

    async def disconnect(self):
        return None


class FakeCameraSdk:
    def __init__(self):
        self.failed_serials = set()
        self.opened_serials = []
        self.opened_parameters = {}

    def open_camera(self, serial_number, **kwargs):
        self.opened_serials.append(serial_number)
        self.opened_parameters[serial_number] = kwargs
        if serial_number in self.failed_serials:
            raise MvsError(f"未找到相机：{serial_number}")
        return SimpleNamespace(closed=False, faulted=False)

    def close(self):
        return None


class FakeOwnershipLock:
    def acquire(self):
        return None

    def release(self):
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize("startup_stage", ["ocr", "io"])
async def test_audit_failure_stops_startup_after_pending_operation(
    camera_environment, monkeypatch, startup_stage
):
    """验证 OCR 或 IO 等待期间入库失败后，启动保留原始故障并结束。"""
    # 准备单台连接失败和同一个数据库写入异常。
    configuration, camera_sdk = camera_environment
    camera_sdk.failed_serials = {"CAM2"}
    runtime = system_runtime_module.SystemRuntime(configuration, FakeOwnershipLock())
    audit_error = sqlite3.OperationalError("相机连接异常写入失败")
    allow_audit_failure = threading.Event()
    save_event = runtime.database.save_abnormal_event

    # 在指定启动阶段放行失败，系统首因仍通过真实数据库保存。
    def fail_camera_audit(reason, **fields):
        if reason == "相机连接失败":
            assert allow_audit_failure.wait(5)
            raise audit_error
        return save_event(reason, **fields)

    monkeypatch.setattr(runtime.database, "save_abnormal_event", fail_camera_audit)

    # 在故障清理完成后返回已完成操作的成功结果。
    async def finish_operation_after_shutdown():
        allow_audit_failure.set()
        await runtime.failure_event.wait()
        await runtime.shutdown_task

    async def read_inputs_after_shutdown(client, **arguments):
        await finish_operation_after_shutdown()
        return [False] * arguments["count"]

    # 分别控制 OCR 初始化和 IO 首读的返回时机。
    if startup_stage == "ocr":
        monkeypatch.setattr(
            runtime.text_recognizer,
            "initialize_async",
            finish_operation_after_shutdown,
        )
    else:
        monkeypatch.setattr(
            FakeModbusClient, "read_discrete_inputs", read_inputs_after_shutdown
        )

    # 观察客户端创建、断开和运行就绪通知。
    client_factory = Mock(side_effect=FakeModbusClient)
    disconnect_client = AsyncMock()
    notify_io_status = Mock()
    monkeypatch.setattr(system_runtime_module, "ModbusClient", client_factory)
    monkeypatch.setattr(FakeModbusClient, "disconnect", disconnect_client)
    try:
        # 启动必须抛出同一个入库异常，不重新开放信号入口。
        with pytest.raises(sqlite3.OperationalError) as raised_error:
            await asyncio.wait_for(runtime.start(notify_io_status=notify_io_status), 5)
        assert raised_error.value is audit_error
        assert runtime.failure is audit_error
        assert not runtime.stop_requested.is_set()
        assert not runtime.has_started and not runtime.accepting_signals

        # 清理已完成，启动没有新建监听任务或发布 IO 就绪状态。
        assert runtime.shutdown_task.done() and runtime.stopping
        assert not runtime.cleanup_failed
        assert runtime.database.anchor_connection is None
        assert runtime.worker_tasks == []
        notify_io_status.assert_not_called()
        assert client_factory.call_count == (0 if startup_stage == "ocr" else 1)
        assert disconnect_client.await_count == (0 if startup_stage == "ocr" else 1)

        # 系统首因仅保存一次，仍保留原始数据库错误说明。
        events = runtime.database.abnormal_event_repo.list_events()
        assert len(events) == 1
        assert events[0]["reason"] == str(audit_error)
    finally:
        # 放行写入并清理测试失败时可能遗留的启动任务。
        allow_audit_failure.set()
        await runtime.stop()
        for task in runtime.worker_tasks:
            task.cancel()
        await asyncio.gather(*runtime.worker_tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_io_error_during_audit_failure_cleanup_preserves_original_failure(
    camera_environment, monkeypatch, tmp_path, caplog
):
    """验证入库失败后 IO 连接抛错仍保留首因，正常释放资源和设备锁。"""
    # 使用独立设备锁和真实运行数据库。
    configuration, camera_sdk = camera_environment
    camera_sdk.failed_serials = {"CAM2"}
    hardware_lock = HardwareOwnershipLock()
    hardware_lock.path = tmp_path / "hardware-owner.lock"
    runtime = system_runtime_module.SystemRuntime(configuration, hardware_lock)

    # 在 IO 连接开始后触发相机异常写入失败。
    audit_error = sqlite3.OperationalError("相机连接异常写入失败")
    allow_audit_failure = threading.Event()
    transport_closed = asyncio.Event()
    save_event = runtime.database.save_abnormal_event

    def fail_camera_audit(reason, **fields):
        if reason == "相机连接失败":
            assert allow_audit_failure.wait(5)
            raise audit_error
        return save_event(reason, **fields)

    monkeypatch.setattr(runtime.database, "save_abnormal_event", fail_camera_audit)

    # 等待清理关闭连接后，让真实 ModbusClient 继续访问已清空的客户端。
    async def connect_until_transport_closed():
        allow_audit_failure.set()
        await transport_closed.wait()

    transport = SimpleNamespace(
        connect=connect_until_transport_closed,
        close=Mock(side_effect=transport_closed.set),
        connected=False,
    )
    monkeypatch.setattr(system_runtime_module, "ModbusClient", ModbusClient)
    monkeypatch.setattr(ModbusClient, "_create_client", lambda client: transport)

    # 观察 OCR 和相机资源的关闭调用。
    close_recognizer = AsyncMock(wraps=runtime.text_recognizer.close_async)
    close_camera_sdk = Mock(wraps=camera_sdk.close)
    monkeypatch.setattr(runtime.text_recognizer, "close_async", close_recognizer)
    monkeypatch.setattr(camera_sdk, "close", close_camera_sdk)
    try:
        # 启动抛出原始入库异常，不把 IO 后续错误登记为清理失败。
        with pytest.raises(sqlite3.OperationalError) as raised_error:
            await asyncio.wait_for(runtime.start(), 5)
        assert raised_error.value is audit_error
        assert runtime.failure is audit_error
        assert not runtime.cleanup_failed
        assert runtime.cleanup_diagnostics == []
        assert not runtime.has_started and not runtime.accepting_signals

        # 底层 IO 异常及其堆栈仍保留在日志中。
        io_errors = [
            record for record in caplog.records
            if record.getMessage() == "启动时读取 IO/DI 状态失败"
        ]
        assert len(io_errors) == 1
        assert isinstance(io_errors[0].exc_info[1], AttributeError)

        # 检查设备、线程池和数据库已完成清理。
        close_recognizer.assert_awaited_once()
        close_camera_sdk.assert_called_once()
        transport.close.assert_called_once()
        assert runtime.shutdown_task.done()
        assert runtime.capture_executor is None and runtime.worker_tasks == []
        assert runtime.database.anchor_connection is None
        assert not runtime.database.lock_acquired

        # 设备锁已释放，可以再次获取。
        assert hardware_lock.file is None
        hardware_lock.acquire()
        hardware_lock.release()
    finally:
        # 放行后台写入并释放测试失败时保留的设备锁。
        allow_audit_failure.set()
        await runtime.stop()
        hardware_lock.release()


@pytest.fixture
def camera_environment(tmp_path, monkeypatch):
    """准备四台机器的真实数据库和不访问现场设备的运行依赖。"""
    # 创建独立配置和统一数据库。
    configuration = AppConfig(
        database_path=tmp_path / "runtime.db",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        modbus_serial_port="COM3",
        io_machine_channels={str(number): number - 1 for number in range(1, 5)},
    )
    initialize_database_schema(configuration.database_path)

    # 在机器表登记四台已启用机器。
    repository = MachineRepo(configuration.database_path)
    for number in range(1, 5):
        repository.insert(f"测试机器{number}", f"CAM{number}", f"FREQ{number}")

    # 替换外部设备依赖，保留真实机器和数据库流程。
    camera_sdk = FakeCameraSdk()
    monkeypatch.setattr(system_runtime_module, "TextRecognizer", FakeTextRecognizer)
    monkeypatch.setattr(system_runtime_module, "ModbusClient", FakeModbusClient)
    monkeypatch.setattr(
        system_runtime_module, "load_mvs_sdk", lambda *arguments: camera_sdk
    )
    return configuration, camera_sdk


@pytest.mark.asyncio
@pytest.mark.parametrize("frame_rate_enabled", [False, True])
async def test_three_machines_apply_common_frame_rate_configuration(
    camera_environment, frame_rate_enabled
):
    """验证三台机器打开相机时收到相同的公共帧率开关和目标值。"""
    # 配置公共帧率，并保留三台启用机器。
    configuration, camera_sdk = camera_environment
    configuration = replace(
        configuration,
        camera_frame_rate_enabled=frame_rate_enabled,
        camera_frame_rate_fps=125.5,
    )
    MachineRepo(configuration.database_path).soft_delete(4)
    runtime = system_runtime_module.SystemRuntime(configuration, FakeOwnershipLock())
    try:
        # 启动真实运行流程，检查每台相机的 SDK 入参。
        await runtime.start()
        assert camera_sdk.opened_serials == ["CAM1", "CAM2", "CAM3"]
        for parameters in camera_sdk.opened_parameters.values():
            assert parameters["frame_rate_enabled"] is frame_rate_enabled
            assert parameters["frame_rate_fps"] == 125.5

        # 检查机器配置保留公共帧率，监测启动后等待现有业务信号。
        assert runtime.has_started and runtime.accepting_signals
        for machine in runtime.machines.values():
            machine_configuration = machine.machine_config
            assert machine_configuration.camera_frame_rate_enabled is frame_rate_enabled
            assert machine_configuration.camera_frame_rate_fps == 125.5
    finally:
        await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_serials", [set(), {"CAM2"}, {"CAM2", "CAM3"}])
async def test_camera_connections_save_one_pending_event_per_failed_machine(
    camera_environment, failed_serials
):
    """验证成功相机继续监测，每台失败相机只保存一条待处理异常。"""
    configuration, camera_sdk = camera_environment
    camera_sdk.failed_serials = failed_serials
    runtime = system_runtime_module.SystemRuntime(configuration, FakeOwnershipLock())
    service = AbnormalEventService(runtime.database.abnormal_event_repo)
    try:
        # 完成启动并等待本次登记的后台异常保存。
        await runtime.start()
        audit_tasks = [
            task
            for machine in runtime.machines.values()
            for task in tuple(machine.background_audit_tasks)
        ]
        await asyncio.gather(*audit_tasks)

        # 检查全部相机均已尝试连接，成功相机保持可用。
        assert runtime.has_started and runtime.accepting_signals
        assert runtime.failure is None
        assert camera_sdk.opened_serials == ["CAM1", "CAM2", "CAM3", "CAM4"]
        connected_count = sum(
            machine.camera.available for machine in runtime.machines.values()
        )
        assert connected_count == 4 - len(failed_serials)

        # 从现有查询服务读取待处理数量和机器级异常字段。
        event_page = service.list_events(
            handling_status=AbnormalHandlingStatus.PENDING, page=1
        )
        assert event_page["total"] == len(failed_serials)
        assert {event["machine_id"] for event in event_page["events"]} == {
            serial.removeprefix("CAM") for serial in failed_serials
        }
        for event in event_page["events"]:
            camera_serial = f"CAM{event['machine_id']}"
            assert event["reason"] == "相机连接失败"
            assert event["cycle_id"] is None and event["event_type"] is None
            assert event["handling_status"] == "pending"
            assert f"相机序列号：{camera_serial}" in event["detail"]
            assert f"未找到相机：{camera_serial}" in event["detail"]
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_all_camera_failures_only_save_system_startup_event(camera_environment):
    """验证所有相机失败时只保存系统级启动失败。"""
    configuration, camera_sdk = camera_environment
    camera_sdk.failed_serials = {f"CAM{number}" for number in range(1, 5)}
    runtime = system_runtime_module.SystemRuntime(configuration, FakeOwnershipLock())

    # 启动失败流程会完成异常保存并关闭运行数据库。
    with pytest.raises(MvsError, match="所有启用机器的相机均连接失败"):
        await runtime.start()

    # 使用现有读取入口确认没有额外的机器级连接失败记录。
    events = runtime.database.abnormal_event_repo.list_events()
    assert len(events) == 1
    assert events[0]["reason"] == "所有启用机器的相机均连接失败"
    assert events[0]["machine_id"] == "" and events[0]["cycle_id"] is None
    assert runtime.database.anchor_connection is None


@pytest.mark.asyncio
async def test_camera_audit_does_not_delay_start_and_finishes_before_close(
    camera_environment, monkeypatch
):
    """验证慢异常保存不等待启动，退出时等待保存完成后再关闭数据库。"""
    configuration, camera_sdk = camera_environment
    camera_sdk.failed_serials = {"CAM2"}
    runtime = system_runtime_module.SystemRuntime(configuration, FakeOwnershipLock())
    save_started = threading.Event()
    allow_save = threading.Event()
    database_closed = threading.Event()
    save_event = runtime.database.save_abnormal_event
    close_database = runtime.database.close

    # 暂停异常写入，并观察真实数据库的关闭时机。
    def save_delayed_event(reason, **fields):
        save_started.set()
        assert allow_save.wait(5)
        return save_event(reason, **fields)

    def close_observed_database():
        close_database()
        database_closed.set()

    monkeypatch.setattr(runtime.database, "save_abnormal_event", save_delayed_event)
    monkeypatch.setattr(runtime.database, "close", close_observed_database)
    try:
        # 写入仍暂停时，启动已完成且成功机器可用。
        await asyncio.wait_for(runtime.start(), 1)
        assert await asyncio.to_thread(save_started.wait, 1)
        assert runtime.accepting_signals and runtime.machines["1"].camera.available
        assert not allow_save.is_set()

        # 直接进入应用退出收尾，数据库必须继续等待后台审计。
        runtime.request_stop(application_exit=True)
        stop_task = asyncio.create_task(runtime.stop())
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(stop_task), 0.05)
        assert not database_closed.is_set()

        # 放行写入后，异常保留且数据库完成关闭。
        allow_save.set()
        await asyncio.wait_for(stop_task, 1)
        assert database_closed.is_set()
        assert len(runtime.database.abnormal_event_repo.list_events()) == 1
    finally:
        allow_save.set()
        await runtime.stop()


@pytest.mark.asyncio
async def test_camera_history_and_state_survive_handling_snapshots_and_restart(
    camera_environment, tmp_path
):
    """验证快照不重复记录，人工处理不解除故障，重新启动可恢复连接。"""
    configuration, camera_sdk = camera_environment
    camera_sdk.failed_serials = {"CAM2"}
    runtime = system_runtime_module.SystemRuntime(configuration, FakeOwnershipLock())
    service = AbnormalEventService(
        runtime.database.abnormal_event_repo, database_provider=lambda: runtime.database
    )

    # 接入真实宿主快照回调和现有异常事件接口。
    repository = runtime.database.machine_repo
    host = RuntimeHost(tmp_path, lambda: {"machines": repository.list_all()})
    host.loop = asyncio.get_running_loop()
    machines = {
        machine["id"]: machine
        for machine in host.prepare_machine_states(repository.list_all())
    }
    cycles = OrderedDict()
    application = FastAPI()
    application.state.abnormal_event_service = service
    application.include_router(create_abnormal_event_router())
    try:
        # 连接失败后反复生成快照，异常记录仍只有一条。
        await runtime.start(**host.create_runtime_callbacks(machines, cycles, runtime))
        await asyncio.gather(*tuple(runtime.machines["2"].background_audit_tasks))
        for snapshot_number in range(3):
            host.collect_runtime_snapshot(runtime, machines, cycles)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application), base_url="http://test"
        ) as client:
            response = await client.get(
                "/abnormal-events",
                params={"machine_id": "2", "handling_status": "pending"},
            )
            event_page = response.json()["data"]
            assert response.status_code == 200 and event_page["total"] == 1
            event_id = event_page["events"][0]["abnormal_event_id"]

            # 人工处理仅更新记录状态，相机失败状态和失败原因保持原样。
            response = await client.put(
                f"/abnormal-events/{event_id}/handling",
                json={"handling_status": "handled"},
            )
            assert response.json()["data"]["event"]["handling_status"] == "handled"
            assert machines["2"]["camera_state"] == "连接失败"
            assert machines["2"]["camera_error"] == "未找到相机：CAM2"
            assert runtime.machines["2"].machine_failure_reason is None
            assert not runtime.machines["2"].camera.available

        # 连接失败期间的 START 仍独立保存原有漏采记录。
        await runtime.handle_start("2")
        await asyncio.gather(*tuple(runtime.machines["2"].background_audit_tasks))
        pending_events = service.list_events(
            handling_status=AbnormalHandlingStatus.PENDING, page=1
        )
        assert pending_events["events"][0]["reason"] == "相机不可用，本次启动未采集"
        await runtime.stop()

        # 下一次启动恢复相机连接，已处理的历史异常继续保留。
        camera_sdk.failed_serials.clear()
        runtime = system_runtime_module.SystemRuntime(configuration, FakeOwnershipLock())
        await runtime.start(**host.create_runtime_callbacks(machines, cycles, runtime))
        assert machines["2"]["camera_state"] == "相机已连接"
        assert runtime.machines["2"].camera.available
        assert service.get_event(event_id)["event"]["handling_status"] == "handled"
        assert service.list_events(page=1)["total"] == 2
    finally:
        await runtime.stop()
