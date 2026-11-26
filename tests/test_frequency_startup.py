"""验证实际监测入口加载模板、打开频率摄像头和回收资源。"""

import asyncio
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.database import initialize_database_schema
from src.frequency_adapter import FrequencyAdapter, FrequencyCameraError
from src.repo.machine_repo import MachineRepo
from src.runtime import system_runtime as runtime_module
from src.runtime.system_runtime import SystemRuntime
from test_frequency_adapter import make_configuration, make_image
from test_camera_connection_audit import FakeCameraSdk, FakeModbusClient, FakeOwnershipLock, FakeTextRecognizer


@pytest.fixture
def startup_environment(tmp_path, monkeypatch):
    """准备三台真实运行时配置和可控的设备入口。"""
    # 初始化业务数据库和模板目录。
    template_directory = tmp_path / "templates"
    template_directory.mkdir()
    config = make_configuration(
        tmp_path,
        template_directory=template_directory,
        modbus_serial_port="TEST-IO",
        io_machine_channels={"1": 0, "2": 1, "3": 2},
    )
    initialize_database_schema(config.database_path)
    machine_repo = MachineRepo(config.database_path)
    for machine_number in range(1, 4):
        machine_repo.insert(
            f"机台{machine_number}",
            f"hik-{machine_number}",
            f"usb-{machine_number}",
            frequency_region=config.default_roi,
            capture_fps=25,
        )

    # 备齐临时模板文件，硬件入口使用测试实现。
    for digit in range(10):
        (template_directory / f"{digit}.png").touch()
    sdk_factory = Mock(return_value=FakeCameraSdk())
    monkeypatch.setattr(runtime_module, "TextRecognizer", FakeTextRecognizer)
    monkeypatch.setattr(runtime_module, "ModbusClient", FakeModbusClient)
    monkeypatch.setattr(runtime_module, "load_mvs_sdk", sdk_factory)

    # 每个摄像头保留读取和释放调用，由启动测试控制失败设备。
    capture_factory = Mock()
    monkeypatch.setattr(runtime_module, "FrequencyAdapter", partial(FrequencyAdapter, capture_factory=capture_factory))
    runtime = SystemRuntime(config, FakeOwnershipLock())
    runtime.listen_io = AsyncMock(side_effect=asyncio.Event().wait)
    return SimpleNamespace(runtime=runtime, capture_factory=capture_factory, sdk_factory=sdk_factory)


@pytest.mark.asyncio
async def test_missing_template_blocks_start_before_any_camera(startup_environment):
    """缺模板时禁止打开摄像头，并提示具体缺失数字。"""
    runtime = startup_environment.runtime
    (runtime.config.template_directory / "7.png").unlink()
    with pytest.raises(ValueError, match="模板.*7"):
        await runtime.start()
    startup_environment.capture_factory.assert_not_called()
    startup_environment.sdk_factory.assert_not_called()
    assert not runtime.accepting_signals
    assert runtime.shutdown_task.done()


@pytest.mark.asyncio
async def test_camera_startup_failure_releases_previously_opened_cameras(startup_environment):
    """任一机台频率摄像头失败，拦截整个启动并释放之前打开的设备。"""
    runtime = startup_environment.runtime
    first_camera = SimpleNamespace(read=lambda: (True, make_image(0)), release=Mock())
    startup_environment.capture_factory.side_effect = [first_camera, OSError("设备未接入")]

    with pytest.raises(FrequencyCameraError, match="机台2.*检查该机台 USB 摄像头.*usb-2"):
        await runtime.start()
    first_camera.release.assert_called_once()
    assert startup_environment.capture_factory.call_count == 2
    startup_environment.sdk_factory.assert_not_called()
    assert not runtime.accepting_signals
    assert all(machine.frequency_adapter.capture_executor is None for machine in runtime.machines.values())


@pytest.mark.asyncio
async def test_stop_monitoring_releases_all_frequency_workers(startup_environment):
    """正常启动后各机台空闲仍取帧，停机后全部回收。"""
    runtime = startup_environment.runtime
    cameras = [
        SimpleNamespace(read=Mock(return_value=(True, make_image(0))), release=Mock())
        for machine_number in range(3)
    ]
    startup_environment.capture_factory.side_effect = cameras
    await runtime.start()

    # 等待每个工作线程均完成首帧后的空闲读取。
    try:
        async with asyncio.timeout(1):
            while not all(camera.read.call_count >= 2 for camera in cameras):
                await asyncio.sleep(0.005)
    finally:
        await runtime.stop()
    assert runtime.failure is None
    assert runtime.frequency_tasks == []
    for camera in cameras:
        camera.release.assert_called_once()
    assert all(machine.frequency_adapter.capture_executor is None for machine in runtime.machines.values())


@pytest.mark.asyncio
async def test_default_camera_placeholder_blocks_monitoring(startup_environment, monkeypatch):
    """模板齐全时，真实取流占位也会拦截监测启动。"""
    runtime = startup_environment.runtime
    monkeypatch.setattr(runtime_module, "FrequencyAdapter", FrequencyAdapter)

    with pytest.raises(FrequencyCameraError, match="机台1.*频率摄像头取流待样机到货后接入"):
        await runtime.start()
    startup_environment.capture_factory.assert_not_called()
    startup_environment.sdk_factory.assert_not_called()
    assert not runtime.accepting_signals
    assert runtime.shutdown_task.done()
    assert all(machine.frequency_adapter.capture_executor is None for machine in runtime.machines.values())
