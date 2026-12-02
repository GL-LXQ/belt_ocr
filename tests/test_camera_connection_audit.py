import asyncio
import logging
import sqlite3
import threading
import time
from collections import OrderedDict
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from src.api.abnormal_event_routes import create_abnormal_event_router
from src.config_util import AppConfig
from src.database import initialize_database_schema
from src.enums import AbnormalHandlingStatus, EventType
from src.exceptions import CameraParameterError, MachineServiceError, MvsError, OcrProcessError
from src.modbus_client import ModbusClient
from src.models import RuntimeEvent
from src.repo.machine_repo import MachineRepo
from src.runtime import system_runtime as system_runtime_module
from src.runtime import runtime_host as runtime_host_module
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
        self.opened_cameras = {}
        self.preflight_errors = {}
        self.close_errors = {}

    def open_camera(self, serial_number, **kwargs):
        self.opened_serials.append(serial_number)
        self.opened_parameters[serial_number] = kwargs
        if serial_number in self.failed_serials:
            raise MvsError(f"未找到相机：{serial_number}")
        camera = SimpleNamespace(
            closed=False,
            faulted=False,
            prepare_capture_fps=Mock(side_effect=self.preflight_errors.get(serial_number, float)),
        )

        def close_camera():
            camera.closed = True
            if serial_number in self.close_errors:
                raise self.close_errors[serial_number]

        camera.close = Mock(side_effect=close_camera)
        self.opened_cameras[serial_number] = camera
        return camera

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
    failure_notification = asyncio.Event()
    save_event = runtime.database.save_abnormal_event

    # 在指定启动阶段放行失败，系统首因仍通过真实数据库保存。
    def fail_camera_audit(reason, **fields):
        if reason == "相机连接失败":
            assert allow_audit_failure.wait(5)
            raise audit_error
        return save_event(reason, **fields)

    monkeypatch.setattr(runtime.database, "save_abnormal_event", fail_camera_audit)

    # 收到系统故障通知并完成清理后，返回已完成操作的成功结果。
    async def finish_operation_after_shutdown():
        allow_audit_failure.set()
        await failure_notification.wait()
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
            await asyncio.wait_for(
                runtime.start(
                    notify_io_status=notify_io_status,
                    notify_system_failure=failure_notification.set,
                ),
                5,
            )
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
def camera_environment(tmp_path, monkeypatch, idle_frequency_camera):
    """准备四台机器的真实数据库和不访问现场设备的运行依赖。"""
    # 创建独立配置和统一数据库。
    configuration = AppConfig(
        database_path=tmp_path / "runtime.db",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        modbus_serial_port="COM3",
    )
    initialize_database_schema(configuration.database_path)

    # 在机器表登记四台已启用机器。
    repository = MachineRepo(configuration.database_path)
    for number in range(1, 5):
        repository.insert(f"测试机器{number}", f"CAM{number}", f"FREQ{number}", di_channel=number - 1, capture_fps=100)

    # 替换外部设备依赖，保留真实机器和数据库流程。
    camera_sdk = FakeCameraSdk()
    monkeypatch.setattr(system_runtime_module, "TextRecognizer", FakeTextRecognizer)
    monkeypatch.setattr(system_runtime_module, "ModbusClient", FakeModbusClient)
    monkeypatch.setattr(
        system_runtime_module, "load_mvs_sdk", lambda *arguments: camera_sdk
    )
    return configuration, camera_sdk


@pytest.mark.asyncio
async def test_missing_machine_fps_rejects_monitoring_before_opening_devices(camera_environment):
    """任一启用机器缺少固定帧率时，指出机器并拒绝整个监测启动。"""
    configuration, camera_sdk = camera_environment
    with sqlite3.connect(configuration.database_path) as connection:
        connection.execute("UPDATE machine SET capture_fps = NULL WHERE id = 2")
    runtime = system_runtime_module.SystemRuntime(configuration, FakeOwnershipLock())
    try:
        with pytest.raises(MachineServiceError, match="测试机器2.*固定帧率"):
            await runtime.start()
        assert not runtime.accepting_signals
        assert camera_sdk.opened_serials == []
    finally:
        await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("channel, address, reason", [
    (None, 0, "未配置 DI 通道"),
    (1.5, 0, "0～1999"),
    (2000, 0, "0～1999"),
    (0, 0, "与机器 测试机器1（1） 的 DI 通道 0 重复"),
    (1, 65535, "超出 65535"),
])
async def test_di_preflight_identifies_machine_before_opening_devices(
    camera_environment, monkeypatch, channel, address, reason,
):
    configuration, camera_sdk = camera_environment
    # 从实际机台记录构造异常快照，包括正常数据库约束会拦住的值。
    rows = MachineRepo(configuration.database_path).list_enabled()
    rows[1]["di_channel"] = channel
    monkeypatch.setattr(MachineRepo, "list_enabled", lambda self: rows)
    frequency_open = AsyncMock()
    monkeypatch.setattr(system_runtime_module.FrequencyAdapter, "open", frequency_open)
    modbus = Mock()
    monkeypatch.setattr(system_runtime_module, "ModbusClient", modbus)
    configuration = replace(configuration, modbus_input_address=address)
    runtime = system_runtime_module.SystemRuntime(configuration, FakeOwnershipLock())
    try:
        with pytest.raises(MachineServiceError) as failure:
            await runtime.start()
        assert "测试机器2（2）" in str(failure.value) and reason in str(failure.value)
        assert not runtime.accepting_signals and not camera_sdk.opened_serials
        frequency_open.assert_not_awaited()
        modbus.assert_not_called()
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_sparse_machine_channels_drive_initial_read_and_polling(camera_environment, monkeypatch):
    configuration, _ = camera_environment
    with sqlite3.connect(configuration.database_path) as connection:
        connection.execute("UPDATE machine SET di_channel = 1999 WHERE id = 1")
        connection.execute("UPDATE machine SET di_channel = 0 WHERE id = 2")
        connection.execute("UPDATE machine SET di_channel = 11 WHERE id = 3")
        connection.execute("UPDATE machine SET enabled = 0, di_channel = NULL WHERE id = 4")
    configuration = replace(configuration, modbus_input_address=63536)
    runtime = system_runtime_module.SystemRuntime(configuration, FakeOwnershipLock())
    polls = []
    second_read = asyncio.Event()

    async def read_inputs(client, *, address, count):
        polls.append((address, count))
        if len(polls) == 2:
            second_read.set()
        return [False] * 1999 + [True]

    monkeypatch.setattr(FakeModbusClient, "read_discrete_inputs", read_inputs)
    try:
        await runtime.start()
        await asyncio.wait_for(second_read.wait(), 2)
        assert set(polls) == {(63536, 2000)}
        assert runtime.io_previous_states == {1999: True, 0: False, 11: False}
        assert runtime.machines["1"].waiting_cycle_reset and not runtime.machines["2"].waiting_cycle_reset
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_three_machines_use_individual_fixed_frame_rates(camera_environment, caplog):
    """监测启动独立载入各机的固定帧率和识别区域。"""
    # 保留三台启用机器和其他公共相机参数。
    caplog.set_level(logging.DEBUG)
    configuration, camera_sdk = camera_environment
    configuration = replace(
        configuration,
        camera_pixel_format="Mono8",
        camera_exposure_time_us=86.5,
        camera_gain=2.5,
        capture_qualified_frame_count=32,
        capture_timeout_ms=5300,
        camera_timeout_ms=75,
    )
    repository = MachineRepo(configuration.database_path)
    repository.soft_delete(4)
    regions = ((0, 436, 1280, 192), (160, 200, 640, 400), (0, 0, 1280, 1024))
    for machine_id, region in enumerate(regions, start=1):
        repository.update(
            machine_id,
            f"测试机器{machine_id}",
            f"CAM{machine_id}",
            f"FREQ{machine_id}",
            True,
            None,
            camera_region=region,
            capture_fps=machine_id * 10,
        )
    runtime = system_runtime_module.SystemRuntime(configuration, FakeOwnershipLock())
    try:
        # 启动真实运行流程，检查每台相机的 SDK 入参。
        await runtime.start()
        assert camera_sdk.opened_serials == ["CAM1", "CAM2", "CAM3"]
        assert [camera_sdk.opened_parameters[f"CAM{number}"]["image_region"] for number in (1, 2, 3)] == list(regions)
        for parameters in camera_sdk.opened_parameters.values():
            assert "frame_rate_enabled" not in parameters
            assert "frame_rate_fps" not in parameters

        # 核对各台机器的固定帧率和采集目标。
        assert runtime.has_started and runtime.accepting_signals
        for machine_number, machine in enumerate(runtime.machines.values(), start=1):
            machine_configuration = machine.machine_config
            assert machine_configuration.capture_fps == machine_number * 10
            assert machine.camera.qualified_frame_count == 32
            sdk_camera = camera_sdk.opened_cameras[machine_configuration.camera_serial]
            sdk_camera.prepare_capture_fps.assert_called_once_with(machine_number * 10)
            assert machine.camera.sdk_camera is sdk_camera

        # 公共相机配置只输出一条，并保留实际生效的公共值。
        configuration_messages = [
            record.getMessage() for record in caplog.records
            if record.getMessage().startswith("相机配置：")
        ]
        assert len(configuration_messages) == 1
        configuration_message = configuration_messages[0]
        for expected_value in (
            "Mono8", "曝光86.5μs", "增益2.5", "采集超时5300ms",
            "取帧超时75ms",
        ):
            assert expected_value in configuration_message

        # 停止模式只显示参与本次停止判断的控制参数。
        assert "满32张合格帧停止" in configuration_message
        assert "时间模式" not in configuration_message
        assert "帧数模式" not in configuration_message

        # 核对固定帧率的日志。
        assert "帧率按机器固定配置" in configuration_message
        assert "帧率限制关闭" not in configuration_message
    finally:
        await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_serials", [set(), {"CAM2"}, {"CAM2", "CAM3"}])
async def test_camera_connections_save_one_pending_event_per_failed_machine(
    camera_environment, failed_serials, caplog
):
    """验证成功相机继续监测，每台失败相机只保存一条待处理异常。"""
    caplog.set_level(logging.DEBUG)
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
            assert f"机台号：{event['machine_id']}；相机序列号：{camera_serial}" in event["detail"]
            assert f"未找到相机：{camera_serial}" in event["detail"]

        # 部分相机失败仍进入后续阶段，每台相机保留独立连接结果。
        messages = [record.getMessage() for record in caplog.records]
        assert [message for message in messages if message.startswith("────────")] == [
            "──────── 相机连接 ────────",
            "──────── OCR 模型初始化 ────────",
            "──────── IO 初始化与监测就绪 ────────",
        ]
        for serial_number in camera_sdk.opened_serials:
            connection_result = "失败" if serial_number in failed_serials else "成功"
            matching_messages = [
                message for message in messages
                if message.startswith(f"相机连接{connection_result}")
                and f"相机序列号：{serial_number}" in message
            ]
            assert len(matching_messages) == 1
    finally:
        await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("close_fails", [False, True])
async def test_frame_rate_preflight_isolates_only_failed_camera(camera_environment, close_fails, caplog):
    """启动读回超差时释放相机，沿用原有的单机故障和异常记录。"""
    configuration, camera_sdk = camera_environment
    preflight_error = CameraParameterError(
        "读回值不一致，设备读回 99.9", "校验读回帧率", "AcquisitionFrameRate", 100.0,
    )
    camera_sdk.preflight_errors["CAM2"] = preflight_error
    if close_fails:
        camera_sdk.close_errors["CAM2"] = MvsError("测试相机关闭失败")
    notify_camera_state = Mock()
    notify_machine_status = Mock()
    runtime = system_runtime_module.SystemRuntime(configuration, FakeOwnershipLock())
    try:
        await runtime.start(notify_camera_state=notify_camera_state, notify_machine_status=notify_machine_status)
        failed_machine = runtime.machines["2"]
        await asyncio.gather(*tuple(failed_machine.background_audit_tasks))

        assert runtime.accepting_signals and runtime.failure is None
        assert failed_machine.camera.sdk_camera is None
        assert runtime.machines["1"].camera.available and runtime.machines["3"].camera.available
        rejected_camera = camera_sdk.opened_cameras["CAM2"]
        rejected_camera.prepare_capture_fps.assert_called_once_with(100.0)
        rejected_camera.close.assert_called_once_with()
        assert rejected_camera.closed
        notify_camera_state.assert_any_call("2", "连接失败", str(preflight_error))
        notify_camera_state.assert_any_call("3", "相机已连接", "")
        notify_machine_status.assert_any_call("2", "offline")
        notify_machine_status.assert_any_call("3", "online")

        event, = runtime.database.abnormal_event_repo.list_events()
        assert event["machine_id"] == "2" and event["reason"] == "相机连接失败"
        assert event["cycle_id"] is None
        assert event["detail"] == f"机台号：2；相机序列号：CAM2；失败原因：{preflight_error}"
        assert ("帧率预检失败后关闭相机失败，相机序列号：CAM2" in caplog.text) is close_fails
    finally:
        await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("reject_frame_rate", [False, True])
async def test_all_camera_failures_only_save_system_startup_event(
    camera_environment, caplog, reject_frame_rate,
):
    """验证所有相机失败时只保存系统级启动失败。"""
    caplog.set_level(logging.DEBUG)
    configuration, camera_sdk = camera_environment
    serials = [f"CAM{number}" for number in range(1, 5)]
    if reject_frame_rate:
        camera_sdk.preflight_errors = {
            serial: CameraParameterError("超出允许范围 [1, 60]", "校验帧率", "AcquisitionFrameRate", 100.0)
            for serial in serials
        }
        expected_errors = camera_sdk.preflight_errors
    else:
        camera_sdk.failed_serials = set(serials)
        expected_errors = {serial: f"未找到相机：{serial}" for serial in serials}
    runtime = system_runtime_module.SystemRuntime(configuration, FakeOwnershipLock())

    # 启动失败流程会完成异常保存并关闭运行数据库。
    with pytest.raises(MvsError, match="所有启用机器的相机均连接失败"):
        await runtime.start()

    # 使用现有读取入口确认没有额外的机器级连接失败记录。
    events = runtime.database.abnormal_event_repo.list_events()
    assert len(events) == 1
    assert events[0]["reason"] == "所有启用机器的相机均连接失败"
    for number, serial in enumerate(serials, start=1):
        assert f"机台号：{number}；相机序列号：{serial}；失败原因：{expected_errors[serial]}" in events[0]["detail"]
    if reject_frame_rate:
        for sdk_camera in camera_sdk.opened_cameras.values():
            sdk_camera.close.assert_called_once_with()
    assert not runtime.accepting_signals and runtime.modbus_client is None
    assert events[0]["machine_id"] == "" and events[0]["cycle_id"] is None
    assert runtime.database.anchor_connection is None

    # 相机阶段失败时保留原始原因，不输出未进入阶段的分隔符。
    messages = [record.getMessage() for record in caplog.records]
    assert [message for message in messages if message.startswith("────────")] == [
        "──────── 相机连接 ────────",
    ]
    assert sum(message.startswith("相机连接失败") for message in messages) == 4
    assert "监测系统初始化失败，原因：所有启用机器的相机均连接失败" in messages
    assert not any(message.startswith("频率来源：") for message in messages)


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
async def test_faulted_starts_merge_once_per_reset(camera_environment):
    """从机器队列到异常页，一轮拒收只计一次，保留首次、最近时间和最近的 START 身份。"""
    configuration, _ = camera_environment
    runtime = system_runtime_module.SystemRuntime(configuration, FakeOwnershipLock())
    service = AbnormalEventService(runtime.database.abnormal_event_repo)
    warning = Mock()
    fault = "频率 USB 摄像头断线\n请检查 FREQ2"
    try:
        await runtime.start(notify_machine_warning=warning)
        await runtime.send_signal(EventType.FREQUENCY_CAMERA_FAILED, "2", fault)
        machine = runtime.machines["2"]

        # IO 中断后的重复 START 仍在等待现场复位。
        await runtime.send_signal(EventType.IO_INTERRUPTED, "2")
        await runtime.handle_start("2")
        assert machine.waiting_cycle_reset and not machine.background_audit_tasks
        await runtime.send_signal(EventType.MACHINE_CLOSED, "2")

        # 每轮只用第一个 START 建档，重复 START 不能替换事件编号或延后最近时间。
        rejection_times = []
        for round_number in range(1, 4):
            start = RuntimeEvent(EventType.MACHINE_STARTED, "2", event_id=f"start-{round_number}")
            before = time.time()
            await runtime.publish_event(start)
            await machine.queue.join()
            rejection_times.append((before, time.time()))
            assert machine.get_cycle_start_rejection_reason() == "machine_failure"
            assert machine.waiting_cycle_reset and machine.pending_reset_cycle_id is None
            await runtime.handle_start("2")
            await runtime.send_signal(EventType.MACHINE_CLOSED, "2")
            assert not machine.waiting_cycle_reset and machine.active_cycle is None
        warning.assert_not_called()
    finally:
        await runtime.stop()

    page = service.list_events(machine_id="2", handling_status=AbnormalHandlingStatus.PENDING, page=1)
    assert page["total"] == 2
    missed, original = page["events"]
    assert original["reason"] == fault and original["event_type"] == EventType.FREQUENCY_CAMERA_FAILED.value
    assert original["occurrence_count"] == 1
    assert missed["reason"] == "机器处于故障状态，本次启动未采集"
    assert missed["detail"] == "频率 USB 摄像头断线；请检查 FREQ2"
    assert missed["cycle_id"] is None and missed["event_type"] == EventType.MACHINE_STARTED.value
    assert missed["occurrence_count"] == 3 and missed["event_id"] == "start-3"
    assert rejection_times[0][0] <= missed["create_time"] <= rejection_times[0][1]
    last_time = datetime.fromisoformat(missed["last_occurred_time"]).timestamp()
    assert rejection_times[-1][0] <= last_time <= rejection_times[-1][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("queued_start", [False, True])
async def test_fault_followed_by_stop_has_no_missed_start(camera_environment, monkeypatch, queued_start):
    """故障后直接停机或停机排空时才处理 START，均只保留原始异常。"""
    configuration, _ = camera_environment
    runtime = system_runtime_module.SystemRuntime(configuration, FakeOwnershipLock())
    try:
        await runtime.start()
        await runtime.send_signal(EventType.FREQUENCY_CAMERA_FAILED, "2", "表屏断线")
        if queued_start:
            drain = runtime._drain_pending_work

            async def drain_with_start():
                assert not runtime.machines["2"].accepting_starts
                await runtime.publish_event(RuntimeEvent(EventType.MACHINE_STARTED, "2"))
                await drain()

            monkeypatch.setattr(runtime, "_drain_pending_work", drain_with_start)
    finally:
        await runtime.stop()
    original, = runtime.database.abnormal_event_repo.list_events()
    assert original["reason"] == "表屏断线" and original["occurrence_count"] == 1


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
                params={
                    "machine_id": "2",
                    "handling_status": "pending",
                },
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
        pending_events = service.list_events(handling_status=AbnormalHandlingStatus.PENDING, keyword="CAM2", page=1)
        assert pending_events["total"] == 1
        rejected = pending_events["events"][0]
        assert rejected["reason"] == "相机不可用，本次启动未采集"
        assert rejected["detail"] == "相机序列号：CAM2" and rejected["cycle_id"] is None
        await runtime.stop()

        # 下一次启动恢复相机连接，已处理的历史异常继续保留。
        camera_sdk.failed_serials.clear()
        runtime = system_runtime_module.SystemRuntime(configuration, FakeOwnershipLock())
        await runtime.start(**host.create_runtime_callbacks(machines, cycles, runtime))
        assert machines["2"]["camera_state"] == "相机已连接"
        assert machines["2"]["camera_error"] == ""
        assert runtime.machines["2"].camera.available
        assert service.get_event(event_id)["event"]["handling_status"] == "handled"
        assert service.list_events(page=1)["total"] == 2
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_monitoring_restart_logs_four_phases_and_one_frequency_source(
    camera_environment, tmp_path, monkeypatch, caplog
):
    """验证宿主重复启动均按业务阶段记录日志，公共信息每次只输出一次。"""
    # 提供运行对象读取的相机区域配置。
    (tmp_path / "config.yaml").write_text("roi:\n  x: 0\n  y: 0\n  w: 1280\n  h: 1024\n", encoding="utf-8")

    # 使用真实宿主和运行对象，替换现场设备锁。
    caplog.set_level(logging.DEBUG)
    configuration, camera_sdk = camera_environment
    repository = MachineRepo(configuration.database_path)
    created_runtimes = []
    monkeypatch.setattr(runtime_host_module, "HardwareOwnershipLock", FakeOwnershipLock)

    # 通过模拟传输运行真实 Modbus 连接和首读流程。
    response = SimpleNamespace(bits=[False] * 4, isError=lambda: False)
    transport = SimpleNamespace(
        connect=AsyncMock(),
        read_discrete_inputs=AsyncMock(return_value=response),
        close=Mock(),
        connected=True,
    )
    monkeypatch.setattr(system_runtime_module, "ModbusClient", ModbusClient)
    monkeypatch.setattr(ModbusClient, "_create_client", lambda client: transport)

    # 每次创建新的运行对象。
    def create_runtime(configuration, **arguments):
        runtime = system_runtime_module.SystemRuntime(configuration, **arguments)
        runtime.run_worker = Mock(wraps=runtime.run_worker)
        created_runtimes.append(runtime)
        return runtime

    host = RuntimeHost(
        tmp_path,
        lambda: {"machines": repository.list_all()},
        runtime_factory=create_runtime,
        configuration_loader=lambda directory: configuration,
    )
    host.loop = asyncio.get_running_loop()

    # 宿主确认启动成功后请求停止，结束持续监测循环。
    monkeypatch.setattr(host, "mark_running", host.stop_requested.set)
    expected_phases = [
        "──────── 系统初始化 ────────",
        "──────── 相机连接 ────────",
        "──────── OCR 模型初始化 ────────",
        "──────── IO 初始化与监测就绪 ────────",
    ]

    for startup_number in range(2):
        # 重复启动前清除宿主停止标志，记录本次启动的日志范围。
        host.stop_requested.clear()
        first_record = len(caplog.records)
        await host.run_runtime()
        records = caplog.records[first_record:]
        messages = [record.getMessage() for record in records]

        # 四个阶段按实际进入顺序各输出一次，均使用 DEBUG。
        phase_records = [
            record for record in records
            if record.getMessage().startswith("────────")
        ]
        assert [record.getMessage() for record in phase_records] == expected_phases
        assert all(record.levelno == logging.DEBUG for record in phase_records)
        assert messages.index(expected_phases[0]) < messages.index("监测系统开始启动")
        assert messages.index(expected_phases[1]) < next(
            index for index, message in enumerate(messages)
            if message.startswith("相机连接成功")
        )
        assert messages.index(expected_phases[2]) < messages.index(
            "开始初始化OCR Worker进程池"
        )
        assert messages.index(expected_phases[3]) < messages.index(
            "Modbus连接成功，COM3，设备地址1"
        )

        # 机器名单、公共配置和频率来源按本次监测统一记录。
        assert "启用机器4台：测试机器1、测试机器2、测试机器3、测试机器4" in messages
        assert sum(message.startswith("相机配置：") for message in messages) == 1
        frequency_source = "频率来源：Gates 508C 表屏和 USB 摄像头"
        assert messages.count(frequency_source) == 1
        completion_index = next(
            index for index, message in enumerate(messages)
            if message.startswith("监测系统启动完成")
        )
        assert messages.index(frequency_source) < completion_index

        # 本次监测已经完成正常资源释放，没有现场周期被触发。
        runtime = created_runtimes[startup_number]
        assert runtime.has_started and runtime.failure is None
        assert runtime.database.anchor_connection is None
        assert not runtime.worker_tasks
        assert all(not machine.cycle_contexts for machine in runtime.machines.values())

        # 监听任务继续按原有顺序创建。
        expected_workers = ["Modbus IO监听"]
        for machine in runtime.machines.values():
            machine_name = machine.machine_config.machine_name
            expected_workers.extend([
                f"{machine_name} 事件处理", f"{machine_name} 频率监听",
            ])
        assert [
            arguments.args[0] for arguments in runtime.run_worker.call_args_list
        ] == expected_workers

    # 两次启动分别连接并关闭设备，不复用上一轮运行对象。
    assert len(created_runtimes) == 2
    assert created_runtimes[0] is not created_runtimes[1]
    assert camera_sdk.opened_serials == ["CAM1", "CAM2", "CAM3", "CAM4"] * 2
    assert transport.connect.await_count == 2
    assert transport.close.call_count == 2


@pytest.mark.asyncio
async def test_configuration_load_failure_logs_only_system_initialization_phase(
    camera_environment, tmp_path, monkeypatch, caplog
):
    """验证配置读取失败时已经记录系统阶段，不创建运行对象或进入设备阶段。"""
    # 准备配置读取故障和设备锁观察点。
    caplog.set_level(logging.DEBUG)
    configuration, camera_sdk = camera_environment
    repository = MachineRepo(configuration.database_path)
    ownership_lock = Mock(spec=FakeOwnershipLock)
    monkeypatch.setattr(
        runtime_host_module, "HardwareOwnershipLock", lambda: ownership_lock
    )
    configuration_error = ValueError("模拟配置加载失败")
    runtime_factory = Mock()

    # 配置读取入口确认系统阶段已经开始。
    def load_failing_configuration(directory):
        messages = [record.getMessage() for record in caplog.records]
        assert messages == ["──────── 系统初始化 ────────"]
        raise configuration_error

    host = RuntimeHost(
        tmp_path,
        lambda: {"machines": repository.list_all()},
        runtime_factory=runtime_factory,
        configuration_loader=load_failing_configuration,
    )
    host.loop = asyncio.get_running_loop()

    # 失败沿用已有异常契约，设备锁正常释放。
    with pytest.raises(ValueError) as raised_error:
        await host.run_runtime()
    assert raised_error.value is configuration_error
    runtime_factory.assert_not_called()
    ownership_lock.acquire.assert_called_once()
    ownership_lock.release.assert_called_once()

    # 未进入相机、OCR 和 IO 阶段，不输出其分隔符。
    messages = [record.getMessage() for record in caplog.records]
    assert messages == ["──────── 系统初始化 ────────"]
    assert not camera_sdk.opened_serials


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_stage", ["ocr", "io"])
async def test_startup_failure_logs_only_entered_phases_and_preserves_error(
    camera_environment, monkeypatch, caplog, failed_stage
):
    """验证 OCR 和 IO 初始化失败时保留原故障、阶段边界和资源清理行为。"""
    # 准备实际运行对象和相机资源关闭观察点。
    caplog.set_level(logging.DEBUG)
    configuration, camera_sdk = camera_environment
    runtime = system_runtime_module.SystemRuntime(configuration, FakeOwnershipLock())
    close_camera_sdk = Mock(wraps=camera_sdk.close)
    monkeypatch.setattr(camera_sdk, "close", close_camera_sdk)

    # 在指定阶段抛出外部依赖故障。
    if failed_stage == "ocr":
        startup_error = OcrProcessError("模型初始化失败", phase="initialization")
        monkeypatch.setattr(
            runtime.text_recognizer,
            "initialize_async",
            AsyncMock(side_effect=startup_error),
        )
    else:
        startup_error = ConnectionError("模拟串口连接中断")
        monkeypatch.setattr(
            FakeModbusClient,
            "read_discrete_inputs",
            AsyncMock(side_effect=startup_error),
        )

    # 执行真实启动失败处理，并检查已有异常契约。
    with pytest.raises(RuntimeError) as raised_error:
        await runtime.start()
    if failed_stage == "ocr":
        assert raised_error.value is startup_error
        assert runtime.modbus_client is None
    else:
        assert raised_error.value.__cause__ is startup_error
        assert str(raised_error.value) == (
            "监测启动失败：无法读取 IO/DI 状态，请检查 Modbus 连接。"
        )

    # 只记录已经进入的阶段，失败之后不记录频率来源和启动完成。
    messages = [record.getMessage() for record in caplog.records]
    expected_phases = [
        "──────── 相机连接 ────────",
        "──────── OCR 模型初始化 ────────",
    ]
    if failed_stage == "io":
        expected_phases.append("──────── IO 初始化与监测就绪 ────────")
    assert [message for message in messages if message.startswith("────────")] == (
        expected_phases
    )
    assert any(message.startswith("监测系统初始化失败，原因：") for message in messages)
    assert not any(message.startswith("频率来源：") for message in messages)
    assert not any(message.startswith("监测系统启动完成") for message in messages)

    # IO 原始异常仍有完整堆栈，后续阶段没有监听任务遗留。
    if failed_stage == "io":
        error_records = [
            record for record in caplog.records
            if record.getMessage() == "启动时读取 IO/DI 状态失败"
        ]
        assert len(error_records) == 1
        assert error_records[0].exc_info[1] is startup_error
    assert runtime.failure is raised_error.value
    assert not runtime.has_started and not runtime.accepting_signals
    assert not runtime.worker_tasks and not runtime.cleanup_failed
    assert runtime.database.anchor_connection is None
    close_camera_sdk.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_state", [False, True])
async def test_initial_io_logs_match_closed_or_waiting_for_reset_state(
    camera_environment, monkeypatch, caplog, initial_state
):
    """验证首份 DI 日志与现场开关状态一致，不把开启状态记录为已关闭。"""
    # 为全部机器提供相同的现场 DI 初始状态。
    caplog.set_level(logging.DEBUG)
    configuration, camera_sdk = camera_environment
    monkeypatch.setattr(
        FakeModbusClient,
        "read_discrete_inputs",
        AsyncMock(return_value=[initial_state] * 4),
    )
    runtime = system_runtime_module.SystemRuntime(configuration, FakeOwnershipLock())
    try:
        # 启动后按机器身份检查初始状态日志。
        await runtime.start()
        initial_records = [
            record for record in caplog.records
            if record.getMessage().startswith("IO初始状态正常")
            or record.getMessage() == "等待现场停止复位"
        ]
        assert len(initial_records) == 4
        assert {record.machine_id for record in initial_records} == {"1", "2", "3", "4"}

        # 开启时保留复位提示，关闭时按通道记录 DEBUG 基线。
        for record in initial_records:
            if initial_state:
                assert record.getMessage() == "等待现场停止复位"
                assert record.levelno == logging.INFO
            else:
                channel = runtime.machines[record.machine_id].machine_config.di_channel
                assert record.getMessage() == f"IO初始状态正常，通道{channel}，已关闭"
                assert record.levelno == logging.DEBUG
    finally:
        await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(("responses", "starts", "waits", "ready"), [
    ([(500, None), (900, [True]), (1200, [True, False, True, False])], [0, 550, 950], [50, 50], True),
    ([(950, None)], [0], [50], False),
    ([(980, [False])], [0], [20], False),
    ([(949, None), (1100, [True])], [0, 999], [50], False),
], ids=["late_complete_response", "retry_at_deadline", "short_remaining_window", "late_short_response"])
async def test_initial_io_retries_only_inside_startup_window(
    camera_environment, monkeypatch, responses, starts, waits, ready,
):
    """通过正式启动入口验证重试间隔、截止边界和完整基线。"""
    configuration, _ = camera_environment
    runtime = system_runtime_module.SystemRuntime(configuration, FakeOwnershipLock())
    monkeypatch.setattr(runtime, "listen_io", AsyncMock())
    elapsed_ms = 0
    read_times = []
    wait_times = []
    samples = iter(responses)

    async def read_inputs(client, *, address, count):
        nonlocal elapsed_ms
        assert not runtime.has_started and not runtime.accepting_signals and not runtime.io_previous_states
        assert count == 4
        read_times.append(elapsed_ms)
        elapsed_ms, states = next(samples)
        return states

    async def wait_interval(seconds):
        nonlocal elapsed_ms
        wait_ms = round(seconds * 1000)
        wait_times.append(wait_ms)
        elapsed_ms += wait_ms
        await asyncio.sleep(0)

    monkeypatch.setattr(FakeModbusClient, "read_discrete_inputs", read_inputs)
    clock = SimpleNamespace(monotonic_ns=lambda: elapsed_ms * 1_000_000, monotonic=time.monotonic, time=time.time)
    monkeypatch.setattr(system_runtime_module, "time", clock)
    monkeypatch.setattr(system_runtime_module, "asyncio", SimpleNamespace(**(vars(asyncio) | {"sleep": wait_interval})))
    status = Mock()
    try:
        if ready:
            await runtime.start(notify_io_status=status)
            assert runtime.has_started and runtime.accepting_signals
            assert [machine.waiting_cycle_reset for machine in runtime.machines.values()] == [True, False, True, False]
            status.assert_called_once_with("connected")
        else:
            with pytest.raises(RuntimeError, match="无法读取完整 IO/DI 状态"):
                await runtime.start(notify_io_status=status)
            assert runtime.stopping and not runtime.accepting_signals
            status.assert_not_called()
        assert read_times == starts and wait_times == waits
    finally:
        await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_during", ["interval", "read"])
async def test_stop_during_initial_io_retry_cleans_up_without_baseline(camera_environment, monkeypatch, cancel_during):
    configuration, _ = camera_environment
    runtime = system_runtime_module.SystemRuntime(configuration, FakeOwnershipLock())
    entered_read = asyncio.Event()
    finish_read = asyncio.Event()
    calls = 0

    async def read_inputs(client, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            if cancel_during == "interval":
                asyncio.get_running_loop().call_soon(runtime.request_stop)
            return None
        entered_read.set()
        await finish_read.wait()
        return [True] * kwargs["count"]

    monkeypatch.setattr(FakeModbusClient, "read_discrete_inputs", read_inputs)
    status = Mock()
    startup = asyncio.create_task(runtime.start(notify_io_status=status))
    try:
        if cancel_during == "read":
            await asyncio.wait_for(entered_read.wait(), 2)
            runtime.request_stop()
            finish_read.set()
        await asyncio.wait_for(startup, 2)
        assert calls == (1 if cancel_during == "interval" else 2)
        assert runtime.shutdown_task.done() and not runtime.io_previous_states
        assert not runtime.has_started and not runtime.accepting_signals and runtime.failure is None
        assert runtime.database.anchor_connection is None and runtime.worker_tasks == []
        status.assert_not_called()
    finally:
        finish_read.set()
        await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("fatal_error", [ValueError("响应解码失败"), PermissionError("权限不足")])
async def test_initial_io_fatal_error_exits_on_that_read(camera_environment, monkeypatch, fatal_error):
    configuration, _ = camera_environment
    runtime = system_runtime_module.SystemRuntime(configuration, FakeOwnershipLock())
    read = AsyncMock(side_effect=[None, fatal_error])
    monkeypatch.setattr(FakeModbusClient, "read_discrete_inputs", read)
    with pytest.raises(type(fatal_error)) as raised:
        await runtime.start()
    assert raised.value is fatal_error and runtime.failure is fatal_error
    assert read.await_count == 2 and runtime.shutdown_task.done()


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_type", [EventType.IO_INTERRUPTED, EventType.IO_BASELINE_RECEIVED])
async def test_io_polling_continues_during_audit_and_stop_drains_it(camera_environment, monkeypatch, blocked_type):
    """后台写库暂停时仍能轮询和确认恢复，停止监测会等待写库完成。"""
    configuration, _ = camera_environment
    runtime = system_runtime_module.SystemRuntime(replace(
        configuration, io_failure_confirm_ms=5, di_debounce_ms=5,
        modbus_poll_interval_ms=1, modbus_reconnect_interval_ms=1,
    ), FakeOwnershipLock())
    write_started = threading.Event()
    finish_write = threading.Event()
    polled_while_writing = asyncio.Event()
    interrupted = False
    save_event = runtime.database.save_abnormal_event

    def delay_audit(reason, **fields):
        if fields.get("event_type") == blocked_type:
            write_started.set()
            assert finish_write.wait(5)
        return save_event(reason, **fields)

    async def read_inputs(client, **kwargs):
        nonlocal interrupted
        if not runtime.has_started:
            return [False] * 4
        if not interrupted:
            interrupted = True
            await asyncio.sleep(0.015)
            return None
        if write_started.is_set() and runtime.io_status == "connected":
            polled_while_writing.set()
        return [True, False, False, False]

    monkeypatch.setattr(FakeModbusClient, "read_discrete_inputs", read_inputs)
    monkeypatch.setattr(runtime.database, "save_abnormal_event", delay_audit)
    try:
        await runtime.start()
        await asyncio.wait_for(polled_while_writing.wait(), 2)
        stop = asyncio.create_task(runtime.stop())
        await asyncio.wait_for(asyncio.gather(*runtime.worker_tasks, return_exceptions=True), 2)
        assert not stop.done() and runtime.database.anchor_connection is not None
        finish_write.set()
        await asyncio.wait_for(stop, 2)
        assert runtime.database.anchor_connection is None
        assert {row["event_type"] for row in runtime.database.abnormal_event_repo.list_events()} == {
            EventType.IO_INTERRUPTED.value, EventType.IO_BASELINE_RECEIVED.value,
        }
    finally:
        finish_write.set()
        await runtime.stop()
