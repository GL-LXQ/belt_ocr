"""验证海康设备连接、SDK 缓存配置和平台加载。"""

import ctypes
import os
import sys
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from src.camera import hikrobot_sdk as sdk_module
from src.camera.hikrobot_sdk import IMAGE_BUFFER_NODE_COUNT
from src.exceptions import MvsError


def test_image_nodes_requested_once_per_connection_before_grabbing(simulated_sdk):
    """同一连接多轮取流只申请一次缓存，重连时重新申请。"""
    sdk, handle = simulated_sdk
    for connection_count in (1, 2):
        camera = sdk.open_camera("CAM001", image_region=(0, 448, 1280, 228))
        assert handle.mock_calls[-1] == call.MV_CC_SetImageNodeNum(IMAGE_BUFFER_NODE_COUNT)
        assert handle.mock_calls[-2][0] == "MV_CC_GetIntValueEx"
        for _ in range(2):
            camera.start_grabbing()
            camera.stop_grabbing()
        assert handle.MV_CC_SetImageNodeNum.call_count == connection_count
        camera.close()


@pytest.mark.parametrize("unsupported", [None, 0x80000001, 0x80000200])
def test_unsupported_image_nodes_warn_and_keep_default(simulated_sdk, caplog, unsupported):
    """旧绑定或设备不支持申请缓存时，警告一次并继续采集。"""
    sdk, handle = simulated_sdk
    if unsupported is None:
        del handle.MV_CC_SetImageNodeNum
    else:
        handle.MV_CC_SetImageNodeNum.return_value = unsupported
    camera = sdk.open_camera("CAM001", image_region=(0, 0, 1280, 1024))
    camera.start_grabbing()
    assert camera.grabbing
    assert "默认图像缓存" in caplog.text


@pytest.mark.parametrize("error_code", [0x80000006, 0x80000003, 0x80000000])
def test_image_node_resource_or_handle_error_closes_device(simulated_sdk, error_code):
    """缓存分配、时序及句柄错误中止连接并回收资源。"""
    sdk, handle = simulated_sdk
    handle.MV_CC_SetImageNodeNum.return_value = ctypes.c_int32(error_code).value
    with pytest.raises(MvsError, match=f"SetImageNodeNum.*0x{error_code:08X}"):
        sdk.open_camera("CAM001", image_region=(0, 0, 1280, 1024))
    handle.MV_CC_StartGrabbing.assert_not_called()
    handle.MV_CC_CloseDevice.assert_called_once()
    handle.MV_CC_DestroyHandle.assert_called_once()
    assert not sdk.cameras


def test_open_failure_only_destroys_created_handle(simulated_sdk):
    """打开设备失败时销毁句柄，保留 OpenDevice 原始错误。"""
    sdk, handle = simulated_sdk
    handle.MV_CC_OpenDevice.return_value = 0x80000203
    with pytest.raises(MvsError, match="OpenDevice.*80000203"):
        sdk.open_camera("CAM001", image_region=(0, 0, 1280, 1024))
    handle.MV_CC_CloseDevice.assert_not_called()
    handle.MV_CC_DestroyHandle.assert_called_once()


def test_open_rejects_incompatible_device_pixel_format(simulated_sdk):
    """设备沿用的格式无法进入初筛时，连接阶段报告实际格式。"""
    sdk, handle = simulated_sdk
    handle.pixel_type = 0x01100003
    with pytest.raises(MvsError, match="Mono8.*PixelFormat.*01100003"):
        sdk.open_camera("CAM001", image_region=(0, 0, 1280, 1024))
    handle.MV_CC_StartGrabbing.assert_not_called()
    handle.MV_CC_CloseDevice.assert_called_once()


@pytest.mark.parametrize("mode_result", [0, 0x80000200, 0x80000301])
def test_manual_exposure_switches_to_timed_when_supported(simulated_sdk, mode_result):
    """从脉宽曝光切回定时曝光，兼容固定定时模式并保留 USB 故障。"""
    sdk, handle = simulated_sdk
    timed = mode_result == 0x80000200

    def write_mode(name, value):
        nonlocal timed
        if name == "ExposureMode":
            assert value == "Timed"
            timed = timed or mode_result == 0
            return mode_result
        if name == "ExposureAuto" and not timed:
            return 0x80000106
        return 0

    # 不可用的设备中止连接，定时模式下继续设置固定曝光。
    handle.MV_CC_SetEnumValueByString.side_effect = write_mode
    if mode_result == 0x80000301:
        with pytest.raises(MvsError, match="ExposureMode.*80000301"):
            sdk.open_camera("CAM001", exposure_time_us=80, image_region=(0, 0, 1280, 1024))
        handle.MV_CC_SetFloatValue.assert_not_called()
    else:
        sdk.open_camera("CAM001", exposure_time_us=80, image_region=(0, 0, 1280, 1024))
        handle.MV_CC_SetEnumValueByString.assert_any_call("ExposureAuto", "Off")
        handle.MV_CC_SetFloatValue.assert_called_once_with("ExposureTime", 80)


@pytest.mark.parametrize("packet_size", [9000, 0x80000206, -2147483130])
def test_gige_uses_only_positive_packet_sizes(simulated_sdk, packet_size, caplog):
    """GigE 包长错误码按有符号值处理，避免写入无效大包长。"""
    sdk, handle = simulated_sdk
    _, devices = sdk.enumerate_devices()
    devices[0]["transport_type"] = sdk.binding.parameters.MV_GIGE_DEVICE
    handle.MV_CC_GetOptimalPacketSize.return_value = packet_size
    handle.MV_CC_SetIntValue.return_value = 0
    sdk.open_camera("CAM001", image_region=(0, 0, 1280, 1024))
    if packet_size == 9000:
        handle.MV_CC_SetIntValue.assert_called_once_with("GevSCPSPacketSize", 9000)
    else:
        handle.MV_CC_SetIntValue.assert_not_called()
        assert "保留设备包长" in caplog.text


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_loader_registers_dll_directories_only_on_windows(tmp_path, monkeypatch, platform):
    """使用官方绑定入口初始化，只有 Windows 注册 DLL 搜索路径。"""
    binding_path = tmp_path / sdk_module.MVS_BINDING_RELATIVE_PATH
    binding_path.parent.mkdir(parents=True)
    binding_path.touch()
    camera_class = Mock()
    camera_class.MV_CC_Initialize.return_value = 0
    camera_class.MV_CC_Finalize.return_value = 0

    # 提供官方模块接口，记录驱动加载和搜索路径。
    modules = {
        "MvCameraControl_class": SimpleNamespace(MvCamera=camera_class),
        "CameraParams_header": SimpleNamespace(),
        "MvErrorDefine_const": SimpleNamespace(MV_OK=0),
    }
    platform_os = SimpleNamespace(environ={}, pathsep=os.pathsep, add_dll_directory=Mock())
    monkeypatch.setattr(sdk_module, "os", platform_os)
    monkeypatch.setattr(sdk_module, "sys", SimpleNamespace(platform=platform, path=sys.path.copy()))
    monkeypatch.setattr(sdk_module, "importlib", SimpleNamespace(import_module=modules.__getitem__))
    monkeypatch.setattr(sdk_module, "_binding_directories", None)
    monkeypatch.setattr(sdk_module, "_dll_directory_handles", {})
    monkeypatch.setattr(sdk_module, "_dll_path_directories", set())

    # 初始化并释放 SDK，核对平台专用路径操作。
    sdk_module.load_mvs_sdk(tmp_path).close()
    camera_class.MV_CC_Initialize.assert_called_once()
    camera_class.MV_CC_Finalize.assert_called_once()
    if platform == "win32":
        platform_os.add_dll_directory.assert_called_once()
        assert "MVS" in platform_os.environ["PATH"]
    else:
        platform_os.add_dll_directory.assert_not_called()
        assert "PATH" not in platform_os.environ
