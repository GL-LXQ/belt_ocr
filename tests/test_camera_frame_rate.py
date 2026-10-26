"""验证相机初始化期间的帧率设置和失败资源清理。"""

import ctypes
import logging
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call

import pytest

from src.camera.hikrobot_sdk import MvsSdk
from src.camera import hikrobot_sdk as sdk_module
from src.exceptions import MvsError


@pytest.fixture
def simulated_sdk(monkeypatch):
    """创建记录参数写入和资源释放调用的模拟相机 SDK。"""
    # 为相机句柄的初始化、取流和关闭操作设置成功返回码。
    handle = Mock()
    for operation_name in (
        "MV_CC_CreateHandle",
        "MV_CC_OpenDevice",
        "MV_CC_SetEnumValueByString",
        "MV_CC_SetBoolValue",
        "MV_CC_SetFloatValue",
        "MV_CC_StartGrabbing",
        "MV_CC_ClearImageBuffer",
        "MV_CC_StopGrabbing",
        "MV_CC_CloseDevice",
        "MV_CC_DestroyHandle",
    ):
        getattr(handle, operation_name).return_value = 0

    # 提供 SDK 初始化入口和设备信息结构类型。
    camera_class = Mock(return_value=handle)
    camera_class.MV_CC_Initialize.return_value = 0
    camera_class.MV_CC_Finalize.return_value = 0
    binding = SimpleNamespace(
        camera_class=camera_class,
        parameters=SimpleNamespace(MV_CC_DEVICE_INFO=ctypes.c_int, MV_GIGE_DEVICE=1),
        errors=SimpleNamespace(MV_OK=0),
    )
    sdk = MvsSdk(binding)

    # 模拟设备保留上一轮的区域，并随尺寸更新偏移范围。
    handle.image_parameters = {
        "Width": 640,
        "Height": 100,
        "OffsetX": 320,
        "OffsetY": 200,
    }
    binding.parameters.MVCC_INTVALUE_EX = SimpleNamespace

    def read_integer(name, parameter):
        limits = {
            "Width": (32, 1280 - handle.image_parameters["OffsetX"], 4),
            "Height": (32, 1024 - handle.image_parameters["OffsetY"], 4),
            "OffsetX": (0, 1280 - handle.image_parameters["Width"], 4),
            "OffsetY": (0, 1024 - handle.image_parameters["Height"], 4),
        }
        parameter.nMin, parameter.nMax, parameter.nInc = limits[name]
        parameter.nCurValue = handle.image_parameters[name]
        return 0

    def write_integer(name, value):
        handle.image_parameters[name] = value
        return 0

    handle.MV_CC_GetIntValueEx.side_effect = read_integer
    handle.MV_CC_SetIntValueEx.side_effect = write_integer

    # 返回一台 USB 设备，跳过与帧率无关的网络包配置。
    information = ctypes.c_int(1)
    device_list = SimpleNamespace(pDeviceInfo=[ctypes.pointer(information)])
    devices = [{
        "index": 0,
        "serial": "CAM001",
        "transport_type": 4,
    }]
    monkeypatch.setattr(sdk, "enumerate_devices", lambda: (device_list, devices))
    try:
        yield sdk, handle
    finally:
        sdk.close()


@pytest.mark.parametrize("frame_rate_fps", [0.5, 100, 2500.5])
def test_enabled_frame_rate_sets_target_before_grabbing(simulated_sdk, frame_rate_fps):
    """打开设备后先启用限制再写入目标，正式采集时才启动取流。"""
    sdk, handle = simulated_sdk
    camera = sdk.open_camera(
        "CAM001",
        image_region=(0, 0, 1280, 1024),
        frame_rate_enabled=True,
        frame_rate_fps=frame_rate_fps,
    )

    # 核对设备打开、参数写入顺序，以及初始化期间尚未取流。
    parameter_calls = [
        item for item in handle.mock_calls if item[0] not in ("MV_CC_GetIntValueEx", "MV_CC_SetIntValueEx")
    ]
    assert parameter_calls == [
        call.MV_CC_CreateHandle(ANY),
        call.MV_CC_OpenDevice(3, 0),
        call.MV_CC_SetEnumValueByString("AcquisitionMode", "Continuous"),
        call.MV_CC_SetEnumValueByString("TriggerMode", "Off"),
        call.MV_CC_SetBoolValue("AcquisitionFrameRateEnable", True),
        call.MV_CC_SetFloatValue("AcquisitionFrameRate", frame_rate_fps),
    ]
    assert camera.grabbing is False

    # 显式开始采集后才启动取流和清理图像缓存。
    camera.start_grabbing()
    assert handle.mock_calls[-2:] == [
        call.MV_CC_StartGrabbing(),
        call.MV_CC_ClearImageBuffer(),
    ]
    assert camera.grabbing is True


def test_disabled_frame_rate_does_not_write_target(simulated_sdk):
    """关闭限制时只关闭帧率开关，不向设备写入已填写的目标。"""
    sdk, handle = simulated_sdk
    camera = sdk.open_camera("CAM001", image_region=(0, 0, 1280, 1024), frame_rate_enabled=False, frame_rate_fps=63.5)

    # 核对关闭开关且没有修改设备帧率或启动取流。
    handle.MV_CC_SetBoolValue.assert_called_once_with(
        "AcquisitionFrameRateEnable",
        False,
    )
    handle.MV_CC_SetFloatValue.assert_not_called()
    handle.MV_CC_StartGrabbing.assert_not_called()
    assert sdk.cameras["CAM001"] is camera


@pytest.mark.parametrize("log_level", [logging.INFO, logging.DEBUG])
def test_sdk_startup_logs_real_step_timings(
    simulated_sdk, monkeypatch, caplog, log_level
):
    """验证 SDK 启动日志使用真实步骤耗时，并只在 DEBUG 输出。"""
    # 打开模拟设备，并固定启动取流和清空缓存的计时。
    sdk, handle = simulated_sdk
    camera = sdk.open_camera("CAM001", image_region=(0, 0, 1280, 1024))
    clock_values = iter([0, 0.0041, 0.0041, 0.0053])
    monkeypatch.setattr(
        sdk_module, "time", SimpleNamespace(monotonic=lambda: next(clock_values))
    )
    caplog.set_level(log_level, logger=sdk_module.__name__)

    # 执行真实 SDK 适配方法，保持设备操作顺序。
    camera.start_grabbing()
    assert handle.mock_calls[-2:] == [
        call.MV_CC_StartGrabbing(),
        call.MV_CC_ClearImageBuffer(),
    ]
    assert camera.grabbing

    # DEBUG 使用中文键值和紧贴数值的单位，INFO 不输出启动细节。
    records = [
        record for record in caplog.records if record.name == sdk_module.__name__
    ]
    expected_messages = []
    if log_level == logging.DEBUG:
        expected_messages = [
            "相机SDK启动完成，序列号：CAM001，启动取流：4.1ms，清空缓存：1.2ms"
        ]
    assert [record.getMessage() for record in records] == expected_messages
    assert all(record.levelno == logging.DEBUG for record in records)


def test_existing_caller_defaults_to_disabled_frame_rate(simulated_sdk):
    """未传入新参数的调用保持关闭限制，且不修改设备帧率。"""
    sdk, handle = simulated_sdk
    sdk.open_camera("CAM001", image_region=(0, 0, 1280, 1024))

    handle.MV_CC_SetBoolValue.assert_called_once_with(
        "AcquisitionFrameRateEnable",
        False,
    )
    handle.MV_CC_SetFloatValue.assert_not_called()


@pytest.mark.parametrize(
    ("frame_rate_enabled", "operation_name", "parameter_name"),
    [
        (True, "MV_CC_SetBoolValue", "AcquisitionFrameRateEnable"),
        (False, "MV_CC_SetBoolValue", "AcquisitionFrameRateEnable"),
        (True, "MV_CC_SetFloatValue", "AcquisitionFrameRate"),
    ],
)
def test_frame_rate_failure_releases_camera(
    simulated_sdk, frame_rate_enabled, operation_name, parameter_name
):
    """开关或目标帧率设置失败时报告节点和错误码，并释放相机。"""
    sdk, handle = simulated_sdk
    getattr(handle, operation_name).return_value = 0x80000106

    # SDK 节点返回失败时保留明确的参数名和错误码。
    with pytest.raises(MvsError, match=f"{parameter_name} 失败，错误码：0x80000106"):
        sdk.open_camera(
            "CAM001",
            image_region=(0, 0, 1280, 1024),
            frame_rate_enabled=frame_rate_enabled,
            frame_rate_fps=300.5,
        )

    # 失败设备不登记为可用相机，并依次关闭设备和销毁句柄。
    assert sdk.cameras == {}
    assert handle.mock_calls[-2:] == [
        call.MV_CC_CloseDevice(),
        call.MV_CC_DestroyHandle(),
    ]
    handle.MV_CC_StartGrabbing.assert_not_called()
    handle.MV_CC_StopGrabbing.assert_not_called()
    if parameter_name == "AcquisitionFrameRateEnable":
        handle.MV_CC_SetFloatValue.assert_not_called()


def test_target_failure_keeps_original_error_when_close_fails(simulated_sdk):
    """关闭设备失败时仍销毁句柄，并保留最先发生的目标帧率错误。"""
    sdk, handle = simulated_sdk
    handle.MV_CC_SetFloatValue.return_value = 0x80000106
    handle.MV_CC_CloseDevice.return_value = 0x80000001

    # 目标写入失败后清理继续执行，抛出的异常仍指向目标节点。
    with pytest.raises(MvsError, match="AcquisitionFrameRate 失败，错误码：0x80000106"):
        sdk.open_camera("CAM001", image_region=(0, 0, 1280, 1024), frame_rate_enabled=True, frame_rate_fps=80)

    handle.MV_CC_CloseDevice.assert_called_once()
    handle.MV_CC_DestroyHandle.assert_called_once()
    assert sdk.cameras == {}
