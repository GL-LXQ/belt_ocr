"""验证时间表只控制帧率，连接时设置的曝光在拍摄期间保持不变。"""

import ctypes
import logging
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from src.camera.hikrobot_sdk import MvsSdk
from src.camera import hikrobot_sdk as sdk_module
from src.exceptions import CameraParameterError
from src.capture_schedule import CaptureScheduleStep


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
def test_schedule_checks_all_device_bounds_before_enabling_capture(simulated_sdk, frame_rate_fps):
    """首档合法但后档越界时，取流前报告对应档位，不自动限幅。"""
    sdk, handle = simulated_sdk
    camera = sdk.open_camera("CAM001", image_region=(0, 0, 1280, 1024))
    sdk.binding.parameters.MVCC_FLOATVALUE = SimpleNamespace

    def read_frame_rate(name, parameter):
        parameter.fCurValue = 5.0
        parameter.fMin = 1.0
        parameter.fMax = 20.0
        return 0

    handle.MV_CC_GetFloatValue.side_effect = read_frame_rate
    handle.reset_mock()
    target_fps = max(21.0, frame_rate_fps)
    with pytest.raises(CameraParameterError, match="第 2 档.*允许范围") as raised:
        camera.prepare_capture_schedule((CaptureScheduleStep(0, 5), CaptureScheduleStep(6000, target_fps)))
    assert raised.value.target_value == target_fps
    handle.MV_CC_SetFloatValue.assert_not_called()
    handle.MV_CC_StartGrabbing.assert_not_called()
    assert not camera.faulted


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
def test_live_parameter_failure_distinguishes_device_errors(
    simulated_sdk,
    error_code,
    camera_fault,
):
    """参数拒绝不禁用相机，句柄或通信故障继续触发硬件保护。"""
    sdk, handle = simulated_sdk
    camera = sdk.open_camera("CAM001", image_region=(0, 0, 1280, 1024))
    camera.grabbing = True
    handle.MV_CC_SetFloatValue.return_value = error_code

    with pytest.raises(CameraParameterError) as raised:
        step = CaptureScheduleStep(2000, 10)
        camera.apply_capture_step(step, CaptureScheduleStep(0, 5), step_number=2)
    assert raised.value.phase == "切换档位"
    assert raised.value.target_value == 10
    assert raised.value.parameter_name == "AcquisitionFrameRate"
    assert raised.value.step_number == 2
    assert raised.value.error_code == error_code
    assert f"0x{error_code:08X}" in str(raised.value)
    assert camera.faulted is camera_fault
    handle.MV_CC_StopGrabbing.assert_not_called()


@pytest.mark.parametrize("readback, accepted", [(10.0000001, True), (12.0, False)])
def test_live_frame_rate_readback_and_streaming_state(simulated_sdk, readback, accepted):
    """读回校验允许浮点误差，设置过程中保持取流状态。"""
    sdk, handle = simulated_sdk
    camera = sdk.open_camera("CAM001", image_region=(0, 0, 1280, 1024))
    sdk.binding.parameters.MVCC_FLOATVALUE = SimpleNamespace

    def read_frame_rate(name, parameter):
        parameter.fCurValue = readback
        return 0

    camera.grabbing = True
    handle.MV_CC_GetFloatValue.side_effect = read_frame_rate
    if accepted:
        accepted_settings = camera.apply_capture_step(
            CaptureScheduleStep(2000, 10),
            CaptureScheduleStep(0, 5),
            step_number=2,
        )
        assert accepted_settings == {
            "fps": readback,
        }
    else:
        with pytest.raises(CameraParameterError, match="读回值不一致"):
            camera.apply_capture_step(CaptureScheduleStep(2000, 10), CaptureScheduleStep(0, 5), step_number=2)
    assert camera.grabbing
    assert not camera.faulted
    handle.MV_CC_StartGrabbing.assert_not_called()
    handle.MV_CC_StopGrabbing.assert_not_called()


def test_prepare_schedule_restores_initial_rate_each_cycle(simulated_sdk):
    """每轮先读取范围、开启控制并恢复首档，上一轮的末档不会沿用。"""
    sdk, handle = simulated_sdk
    camera = sdk.open_camera("CAM001", image_region=(0, 0, 1280, 1024))
    sdk.binding.parameters.MVCC_FLOATVALUE = SimpleNamespace
    parameter_values = {
        "AcquisitionFrameRate": 99.0,
        "ExposureTime": 5000.0,
    }

    def read_frame_rate(name, parameter):
        parameter.fCurValue = parameter_values[name]
        parameter.fMin = 1.0
        parameter.fMax = 100.0 if name == "AcquisitionFrameRate" else 100_000.0
        return 0

    def write_frame_rate(name, value):
        parameter_values[name] = value
        return 0

    handle.MV_CC_GetFloatValue.side_effect = read_frame_rate
    handle.MV_CC_SetFloatValue.side_effect = write_frame_rate
    handle.reset_mock()
    schedule = (CaptureScheduleStep(0, 5), CaptureScheduleStep(2000, 20))
    expected_initial_settings = {
        "fps": 5,
    }
    assert camera.prepare_capture_schedule(schedule) == expected_initial_settings
    assert camera.apply_capture_step(schedule[1], schedule[0], step_number=2) == {
        "fps": 20,
    }
    assert camera.prepare_capture_schedule(schedule) == expected_initial_settings
    assert handle.MV_CC_SetFloatValue.call_args_list == [
        call("AcquisitionFrameRate", 5),
        call("AcquisitionFrameRate", 20),
        call("AcquisitionFrameRate", 5),
    ]
    assert handle.MV_CC_SetBoolValue.call_args_list == [
        call("AcquisitionFrameRateEnable", True),
        call("AcquisitionFrameRateEnable", True),
    ]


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


@pytest.mark.parametrize("fps, expected_writes", [(5, []), (10, [call("AcquisitionFrameRate", 10)])])
def test_capture_step_only_writes_changed_frame_rate(capture_camera, fps, expected_writes):
    """切档只更新变化的帧率，不读写曝光或暂停取流。"""
    camera, handle, parameter_values = capture_camera
    camera.grabbing = True
    accepted = camera.apply_capture_step(CaptureScheduleStep(2000, fps), CaptureScheduleStep(0, 5), step_number=2)
    assert handle.MV_CC_SetFloatValue.call_args_list == expected_writes
    expected_settings = {
        "fps": fps,
    } if expected_writes else {}
    assert accepted == expected_settings
    assert all(item.args[0] == "AcquisitionFrameRate" for item in handle.MV_CC_GetFloatValue.call_args_list)
    assert parameter_values["ExposureTime"] == 5000
    handle.MV_CC_SetEnumValueByString.assert_not_called()
    handle.MV_CC_StartGrabbing.assert_not_called()
    handle.MV_CC_StopGrabbing.assert_not_called()


def test_each_cycle_preserves_connected_exposure(capture_camera):
    """多轮拍摄只恢复首档帧率，曝光值和曝光模式保持连接后的状态。"""
    camera, handle, parameter_values = capture_camera
    schedule = (CaptureScheduleStep(0, 5), CaptureScheduleStep(2000, 20))
    for cycle_number in range(2):
        camera.prepare_capture_schedule(schedule)
        assert parameter_values["AcquisitionFrameRate"] == 5
        camera.apply_capture_step(schedule[1], schedule[0], step_number=2)
        assert parameter_values["ExposureTime"] == 5000

    # 各轮只开启帧率控制并写入帧率，不再操作曝光节点。
    assert handle.MV_CC_SetBoolValue.call_args_list == [
        call("AcquisitionFrameRateEnable", True),
        call("AcquisitionFrameRateEnable", True),
    ]
    assert handle.MV_CC_SetFloatValue.call_args_list == [
        call("AcquisitionFrameRate", 5),
        call("AcquisitionFrameRate", 20),
        call("AcquisitionFrameRate", 5),
        call("AcquisitionFrameRate", 20),
    ]
    assert all(item.args[0] == "AcquisitionFrameRate" for item in handle.MV_CC_GetFloatValue.call_args_list)
    handle.MV_CC_SetEnumValueByString.assert_not_called()


def test_connect_leaves_frame_rate_control_to_capture_schedule(simulated_sdk):
    """连接只初始化图像参数，帧率开关和目标值留给每轮时间表。"""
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
