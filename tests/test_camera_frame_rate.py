"""验证相机取流前设置固定帧率和校验读回。"""

import ctypes
import logging
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from src.camera.hikrobot_sdk import MvsSdk
from src.camera import hikrobot_sdk as sdk_module
from src.exceptions import CameraParameterError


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


@pytest.fixture
def capture_camera(simulated_sdk):
    """建立使用真实参数封装和独立节点状态的模拟相机。"""
    sdk, handle = simulated_sdk
    camera = sdk.open_camera("CAM001", image_region=(0, 0, 1280, 1024))
    sdk.binding.parameters.MVCC_FLOATVALUE = SimpleNamespace
    parameter_values = {
        "AcquisitionFrameRate": 99.0,
        "ExposureTime": 5000.0,
    }

    # 按参数名称返回当前值和设备范围。
    def read_parameter(name, parameter):
        parameter.fCurValue = parameter_values[name]
        parameter.fMin = 1.0 if name == "AcquisitionFrameRate" else 10.0
        parameter.fMax = 100.0 if name == "AcquisitionFrameRate" else 100_000.0
        return 0

    def write_parameter(name, value):
        parameter_values[name] = value
        return 0

    handle.MV_CC_GetFloatValue.side_effect = read_parameter
    handle.MV_CC_SetFloatValue.side_effect = write_parameter
    handle.reset_mock()
    return (
        camera,
        handle,
        parameter_values,
    )


@pytest.mark.parametrize("target_fps", [0.5, 100.1, 2500.5])
def test_prepare_capture_fps_checks_device_bounds(capture_camera, target_fps):
    """越界帧率在写入前报告设备允许范围。"""
    camera, handle, parameter_values = capture_camera

    with pytest.raises(CameraParameterError, match="超出允许范围") as raised:
        camera.prepare_capture_fps(target_fps)

    # 核对越界目标，验证相机参数没有被写入。
    assert raised.value.target_value == target_fps
    assert parameter_values["AcquisitionFrameRate"] == 99.0
    assert not camera.faulted
    handle.MV_CC_SetBoolValue.assert_not_called()
    handle.MV_CC_SetFloatValue.assert_not_called()
    handle.MV_CC_StartGrabbing.assert_not_called()


@pytest.mark.parametrize(
    "error_code, camera_fault",
    [
        (0x80000106, False),
        (0x80000044, False),
        (0x80000042, False),
        (0x80000000, True),
        (0x80000048, True),
        (0x80000107, True),
    ],
)
def test_fixed_fps_parameter_failure_distinguishes_device_errors(capture_camera, error_code, camera_fault):
    """参数拒绝保留相机可用状态，设备或通信错误标记相机故障。"""
    camera, handle, _ = capture_camera
    handle.MV_CC_SetFloatValue.side_effect = None
    handle.MV_CC_SetFloatValue.return_value = error_code

    with pytest.raises(CameraParameterError) as raised:
        camera.prepare_capture_fps(80)

    # 验证错误包含操作、目标和 SDK 返回码。
    assert raised.value.phase == "写入帧率"
    assert raised.value.target_value == 80
    assert raised.value.parameter_name == "AcquisitionFrameRate"
    assert raised.value.error_code == error_code
    assert f"0x{error_code:08X}" in str(raised.value)
    assert camera.faulted is camera_fault


@pytest.mark.parametrize("readback, accepted", [(80.0000001, True), (70.0, False)])
def test_fixed_fps_readback(capture_camera, readback, accepted):
    """帧率读回允许浮点误差，数值不一致时拒绝。"""
    camera, handle, _ = capture_camera

    def read_parameter(name, parameter):
        parameter.fCurValue = readback
        parameter.fMin = 1.0
        parameter.fMax = 100.0
        return 0

    # 分别验证读回浮点误差和读回不一致的情况。
    handle.MV_CC_GetFloatValue.side_effect = read_parameter
    if accepted:
        assert camera.prepare_capture_fps(80.0) == readback
    else:
        with pytest.raises(CameraParameterError, match="读回值不一致"):
            camera.prepare_capture_fps(80.0)
    assert not camera.faulted


def test_prepare_capture_fps_writes_only_frame_rate(capture_camera):
    """设置固定帧率时保留相机连接时的曝光值。"""
    camera, handle, parameter_values = capture_camera
    for capture_fps in (50.0, 80.0):
        assert camera.prepare_capture_fps(capture_fps) == capture_fps
        assert parameter_values["AcquisitionFrameRate"] == capture_fps
        assert parameter_values["ExposureTime"] == 5000

    # 核对帧率范围、开关、写入和读回的顺序。
    assert [item[0] for item in handle.mock_calls] == [
        "MV_CC_GetFloatValue",
        "MV_CC_SetBoolValue",
        "MV_CC_SetFloatValue",
        "MV_CC_GetFloatValue",
    ] * 2
    assert handle.MV_CC_SetBoolValue.call_args_list == [
        call("AcquisitionFrameRateEnable", True),
        call("AcquisitionFrameRateEnable", True),
    ]
    assert handle.MV_CC_SetFloatValue.call_args_list == [
        call("AcquisitionFrameRate", 50.0),
        call("AcquisitionFrameRate", 80.0),
    ]
    assert all(item.args[0] == "AcquisitionFrameRate" for item in handle.MV_CC_GetFloatValue.call_args_list)


def test_connect_leaves_frame_rate_control_to_capture(simulated_sdk):
    """连接时初始化图像参数。"""
    sdk, handle = simulated_sdk
    camera = sdk.open_camera(
        "CAM001",
        image_region=(0, 0, 1280, 1024),
        exposure_time_us=80,
        gain=1.5,
    )
    assert handle.MV_CC_SetFloatValue.call_args_list == [
        call("ExposureTime", 80),
        call("Gain", 1.5),
    ]
    handle.MV_CC_SetBoolValue.assert_not_called()
    handle.MV_CC_StartGrabbing.assert_not_called()
    assert not camera.grabbing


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
