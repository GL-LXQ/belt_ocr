"""验证启动取消在设备操作之间生效，并保留真实清理故障。"""

import asyncio
import threading
from unittest.mock import AsyncMock, Mock

import pytest

from src.config_util import AppConfig
from src.database import initialize_database_schema
from src.exceptions import HardwareOwnershipError, MvsError
from src.repo.machine_repo import MachineRepo
from src.runtime import runtime_host as host_module
from src.runtime import system_runtime as runtime_module
from src.runtime.hardware_lock import HardwareOwnershipLock
from test_camera_connection_audit import FakeCameraSdk, FakeModbusClient, FakeTextRecognizer


class OperationGate:
    """暂停一次外部操作，等测试发出停止请求后再返回。"""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def pause(self):
        self.entered.set()
        assert self.release.wait(5)


@pytest.fixture
def ownership(tmp_path, monkeypatch):
    """使用独立路径的真实设备锁，隔离测试和现场进程。"""
    lock = HardwareOwnershipLock()
    lock.path = tmp_path / "hardware.lock"
    monkeypatch.setattr(host_module, "HardwareOwnershipLock", lambda: lock)
    monkeypatch.setattr(host_module, "GpuMemoryPeakMonitor", Mock)
    try:
        yield lock
    finally:
        lock.release()


@pytest.mark.asyncio
async def test_exit_while_closing_debug_preview_rejects_monitoring_start(tmp_path, monkeypatch):
    """相机预览关闭较慢时，收到的退出请求优先于启动监测。"""
    host = host_module.RuntimeHost(tmp_path, lambda: {"machines": []})
    gate = OperationGate()
    monitor = AsyncMock()
    host.camera_debug.preview = object()

    def close_preview():
        gate.pause()
        host.camera_debug.preview = None

    monkeypatch.setattr(host.camera_debug, "close_preview", close_preview)
    monkeypatch.setattr(host, "run_monitoring", monitor)
    start_task = asyncio.create_task(host.start())
    shutdown_task = None
    try:
        assert await asyncio.to_thread(gate.entered.wait, 5)
        shutdown_task = asyncio.create_task(host.shutdown())
        await asyncio.sleep(0)
        assert host.closing and not shutdown_task.done()
    finally:
        gate.release.set()
        start_result = await asyncio.wait_for(start_task, 5)
        if shutdown_task is not None:
            await asyncio.wait_for(shutdown_task, 5)

    assert not start_result.success
    assert start_result.data["status"] == host.status == "stopped"
    assert host.task is None and host.started_at is None
    monitor.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("paused_phase", "fault"),
    [(None, None), ("machines", None), ("configuration", None), ("configuration", "late"), ("configuration", "lock")],
)
async def test_stop_during_host_preparation_skips_remaining_startup(
    tmp_path, monkeypatch, ownership, paused_phase, fault,
):
    """停止请求阻止未进入的准备步骤，设备锁释放失败仍保留保护。"""
    gate = OperationGate()
    phases = []

    def read_machines():
        phases.append("machines")
        if paused_phase == "machines":
            gate.pause()
        return {"machines": []}

    def read_configuration(directory):
        phases.append("configuration")
        if paused_phase == "configuration":
            gate.pause()
        if fault == "late":
            raise ValueError("配置读取迟到失败")
        return AppConfig()

    create_runtime = Mock()
    host = host_module.RuntimeHost(
        tmp_path, read_machines, runtime_factory=create_runtime, configuration_loader=read_configuration,
    )
    release_error = OSError("模拟释放设备锁失败")
    fail_release = Mock(side_effect=release_error)
    with monkeypatch.context() as scoped_patch:
        if fault == "lock":
            scoped_patch.setattr(ownership, "release", fail_release)
        assert (await host.start()).success
        monitor_task = host.task
        try:
            if paused_phase is not None:
                assert await asyncio.to_thread(gate.entered.wait, 5)
            assert (await host.stop()).data["status"] == "stopping"
        finally:
            gate.release.set()
            await asyncio.wait_for(monitor_task, 5)

    assert phases == {
        None: [],
        "machines": ["machines"],
        "configuration": ["machines", "configuration"],
    }[paused_phase]
    create_runtime.assert_not_called()
    if fault == "lock":
        fail_release.assert_called_once_with()
        assert host.status == "failed" and host.failure == str(release_error)
        assert host.cleanup_failed and host.retained_lock is ownership
        assert ownership.file is not None
        assert not (await host.start()).success
    else:
        assert host.status == "stopped" and not host.failure and not host.cleanup_failed
        assert ownership.file is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("paused_phase", "fault"),
    [
        ("database", None), ("machines", None), ("templates", None), ("frequency-1", None),
        ("sdk", None), ("CAM1", None), ("CAM1-fps", None), ("ocr", None), ("io", None),
        ("database", "late"), ("frequency-1", "late"), ("CAM1", "late"), ("io", "late"),
        ("audit", "before_stop"), ("CAM1", "cleanup"), ("frequency-1", "application_exit"),
    ],
)
async def test_runtime_startup_stops_between_operations(tmp_path, monkeypatch, ownership, paused_phase, fault):
    """停机等待在途步骤并回收已有资源，按故障来源保留实际异常。"""
    configuration = AppConfig(
        database_path=tmp_path / "runtime.db",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        modbus_serial_port="TEST",
    )
    initialize_database_schema(configuration.database_path)
    repository = MachineRepo(configuration.database_path)
    for machine_id in (1, 2):
        repository.insert(
            f"测试机台{machine_id}", f"CAM{machine_id}", f"USB{machine_id}", di_channel=machine_id - 1, capture_fps=100,
        )

    # 在真实启动顺序中暂停指定步骤，记录是否错误进入后续设备操作。
    gate = OperationGate()
    phases = []
    startup_error = MvsError("模拟启动操作失败")
    cleanup_error = MvsError("模拟关闭已打开相机失败")

    def observe(phase):
        phases.append(phase)
        if phase == paused_phase:
            gate.pause()
            if fault == "late":
                raise startup_error
        if phase == "templates" and fault == "before_stop":
            raise startup_error

    camera_sdk = FakeCameraSdk()
    open_camera = camera_sdk.open_camera

    def open_hikvision(serial, **kwargs):
        camera = open_camera(serial, **kwargs)

        def preflight_fps(fps):
            observe(f"{serial}-fps")
            return fps

        camera.prepare_capture_fps.side_effect = preflight_fps
        observe(serial)
        return camera

    def close_camera_sdk():
        if fault == "cleanup":
            raise cleanup_error
        for camera in camera_sdk.opened_cameras.values():
            camera.close()

    camera_sdk.open_camera = open_hikvision
    camera_sdk.close = Mock(side_effect=close_camera_sdk)

    def load_camera_sdk(*args):
        observe("sdk")
        return camera_sdk

    frequency_opened = set()
    frequency_closed = set()

    async def open_frequency(adapter, vision):
        machine_id = adapter.machine.machine_id
        frequency_opened.add(machine_id)
        observe(f"frequency-{machine_id}")

    async def close_frequency(adapter):
        if adapter.machine.machine_id in frequency_opened:
            frequency_closed.add(adapter.machine.machine_id)

    async def initialize_ocr(recognizer):
        observe("ocr")

    async def read_inputs(client, **kwargs):
        observe("io")
        return [False] * kwargs["count"]

    monkeypatch.setattr(runtime_module, "load_mvs_sdk", load_camera_sdk)
    monkeypatch.setattr(runtime_module, "FrequencyVision", lambda *args: observe("templates"))
    monkeypatch.setattr(runtime_module.FrequencyAdapter, "open", open_frequency)
    monkeypatch.setattr(runtime_module.FrequencyAdapter, "close", close_frequency)
    monkeypatch.setattr(runtime_module, "TextRecognizer", FakeTextRecognizer)
    monkeypatch.setattr(FakeTextRecognizer, "initialize_async", initialize_ocr)
    monkeypatch.setattr(runtime_module, "ModbusClient", FakeModbusClient)
    monkeypatch.setattr(FakeModbusClient, "read_discrete_inputs", read_inputs)
    disconnect = AsyncMock()
    monkeypatch.setattr(FakeModbusClient, "disconnect", disconnect)
    runtimes = []

    def create_runtime(*args, **kwargs):
        runtime = runtime_module.SystemRuntime(*args, **kwargs)
        runtimes.append(runtime)
        initialize_database = runtime.database.initialize
        initialize_machines = runtime.initialize_machines
        save_abnormal_event = runtime.database.save_abnormal_event

        def initialize_database_observed(*, check_current_month):
            initialize_database(check_current_month=check_current_month)
            observe("database")

        def initialize_machines_observed(**callbacks):
            initialize_machines(**callbacks)
            observe("machines")

        def save_abnormal_event_observed(reason, **fields):
            observe("audit")
            return save_abnormal_event(reason, **fields)

        runtime.database.initialize = initialize_database_observed
        runtime.initialize_machines = initialize_machines_observed
        runtime.database.save_abnormal_event = save_abnormal_event_observed
        return runtime

    host = host_module.RuntimeHost(
        tmp_path,
        lambda: {"machines": repository.list_all()},
        runtime_factory=create_runtime,
        configuration_loader=lambda directory: configuration,
    )
    assert (await host.start()).success
    monitor_task = host.task
    shutdown_task = None
    try:
        assert await asyncio.to_thread(gate.entered.wait, 5)
        if paused_phase == "database":
            assert host.get_runtime_database() is None
        if fault == "application_exit":
            shutdown_task = asyncio.create_task(host.shutdown())
            await asyncio.sleep(0)
            assert host.application_exit_requested.is_set() and not shutdown_task.done()
        else:
            assert (await host.stop()).success
        assert host.status == "stopping"
        assert ownership.file is not None and not monitor_task.done()
    finally:
        gate.release.set()
        await asyncio.wait_for(monitor_task, 5)
        if shutdown_task is not None:
            await asyncio.wait_for(shutdown_task, 5)

    # 已发出的设备操作完成后不再进入下一步，全部独立资源有明确的关闭结果。
    runtime, = runtimes
    startup_phases = [
        "database", "machines", "templates", "frequency-1", "frequency-2", "sdk",
        "CAM1", "CAM1-fps", "CAM2", "CAM2-fps", "ocr", "io",
    ]
    last_startup_phase = "templates" if fault == "before_stop" else paused_phase
    expected = startup_phases[:startup_phases.index(last_startup_phase) + 1]
    if fault in {"before_stop", "cleanup"}:
        expected.append("audit")
    assert phases == expected
    assert not runtime.has_started and not runtime.accepting_signals
    assert runtime.capture_executor is None and runtime.database.anchor_connection is None
    assert runtime.database.lock_file is None and not runtime.database.lock_acquired
    assert frequency_closed == frequency_opened
    assert camera_sdk.close.call_count == int("sdk" in expected)
    assert all(camera.closed is (fault != "cleanup") for camera in camera_sdk.opened_cameras.values())
    assert disconnect.await_count == int("io" in expected)

    # 取消后的普通异常不审计，已登记首因仍入库，真实清理失败继续锁定设备。
    expected_failure = {"before_stop": startup_error, "cleanup": cleanup_error}.get(fault)
    saved_events = runtime.database.abnormal_event_repo.list_events()
    assert [event["reason"] for event in saved_events] == ([str(expected_failure)] if expected_failure else [])
    assert runtime.failure is expected_failure
    assert host.status == ("failed" if expected_failure else "stopped")
    assert runtime.cleanup_failed is host.cleanup_failed is (fault == "cleanup")
    contender = HardwareOwnershipLock()
    contender.path = ownership.path
    if fault == "cleanup":
        assert host.retained_lock is ownership
        with pytest.raises(HardwareOwnershipError):
            contender.acquire()
        mutation = Mock()
        assert not (await host.start()).success
        assert not (await host.run_mutation(mutation)).success
        mutation.assert_not_called()
    else:
        assert ownership.file is None
        with contender:
            assert contender.file is not None
