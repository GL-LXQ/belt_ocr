"""验证相机取流前设置固定帧率和校验读回。"""

import ctypes
import logging
from types import SimpleNamespace
from unittest.mock import call

import pytest

from src.camera import hikrobot_sdk as sdk_module
from src.exceptions import CameraParameterError


@pytest.fixture
def capture_camera(simulated_sdk):
    """建立使用真实参数封装和独立节点状态的模拟相机。"""
    sdk, handle = simulated_sdk
    camera = sdk.open_camera("CAM001", image_region=(0, 0, 1280, 1024))
    sdk.binding.parameters.MVCC_FLOATVALUE = SimpleNamespace
    parameter_values = {
        "AcquisitionFrameRate": 99.0,
        "ResultingFrameRate": 75.0,
        "ExposureTime": 5000.0,
    }

    # 模拟帧率控制开关及其读回。
    handle.rate_enabled = False

    def read_switch(name, enabled):
        assert name == "AcquisitionFrameRateEnable"
        enabled.value = handle.rate_enabled
        return 0

    def write_switch(name, enabled):
        assert name == "AcquisitionFrameRateEnable"
        handle.rate_enabled = enabled
        return 0

    handle.MV_CC_GetBoolValue.side_effect = read_switch
    handle.MV_CC_SetBoolValue.side_effect = write_switch

    # 按参数名称返回当前值和设备范围。
    def read_parameter(name, parameter):
        if name == "AcquisitionFrameRate" and not handle.rate_enabled:
            return 0x80000106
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

    # 启用开关后检查动态范围，越界时不写帧率。
    assert raised.value.target_value == target_fps
    assert parameter_values["AcquisitionFrameRate"] == 99.0
    assert not camera.faulted
    handle.MV_CC_SetBoolValue.assert_called_once_with("AcquisitionFrameRateEnable", True)
    handle.MV_CC_SetFloatValue.assert_not_called()
    handle.MV_CC_StartGrabbing.assert_not_called()


def test_release_frame_rate_limit_requires_disabled_readback(capture_camera):
    """自由跑模式先写开关，再拒绝仍回读开启的设备。"""
    camera, handle, _ = capture_camera
    camera.prepare_capture_fps(80)
    camera.set_frame_rate_control(False)
    assert not handle.rate_enabled

    handle.rate_enabled = True
    handle.MV_CC_SetBoolValue.side_effect = None
    with pytest.raises(CameraParameterError, match="设备读回开启"):
        camera.set_frame_rate_control(False)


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


@pytest.mark.parametrize(
    "readback, accepted",
    [(79.998, True), (80.0079, True), (79.9919, False), (70.0, False), (0.0, False), (float("nan"), False)],
)
def test_fixed_fps_readback(capture_camera, readback, accepted):
    """帧率读回允许浮点误差，数值不一致时拒绝。"""
    camera, handle, parameter_values = capture_camera

    def quantize_setting(name, value):
        parameter_values[name] = readback
        return 0

    # 分别验证读回浮点误差和读回不一致的情况。
    handle.MV_CC_SetFloatValue.side_effect = quantize_setting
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

    # 核对首次开启、读取范围、写入和读回的顺序。
    assert [(item[0], item.args[0]) for item in handle.mock_calls[:7]] == [
        ("MV_CC_GetBoolValue", "AcquisitionFrameRateEnable"),
        ("MV_CC_SetBoolValue", "AcquisitionFrameRateEnable"),
        ("MV_CC_GetBoolValue", "AcquisitionFrameRateEnable"),
        ("MV_CC_GetFloatValue", "AcquisitionFrameRate"),
        ("MV_CC_SetFloatValue", "AcquisitionFrameRate"),
        ("MV_CC_GetFloatValue", "AcquisitionFrameRate"),
        ("MV_CC_GetFloatValue", "ResultingFrameRate"),
    ]
    handle.MV_CC_SetBoolValue.assert_called_once_with("AcquisitionFrameRateEnable", True)
    assert handle.MV_CC_SetFloatValue.call_args_list == [
        call("AcquisitionFrameRate", 50.0),
        call("AcquisitionFrameRate", 80.0),
    ]
    assert camera.resulting_frame_rate == 75.0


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


def test_repeated_capture_verifies_live_settings_and_repairs_drift(capture_camera):
    """相同设定省去重复写入，设备参数或开关变化后重新生效。"""
    camera, handle, values = capture_camera
    camera.prepare_capture_fps(80)
    handle.reset_mock()

    # 第二轮确认开关和现值，保留量化读回。
    values["AcquisitionFrameRate"] = 79.998
    assert camera.prepare_capture_fps(80) == 79.998
    handle.MV_CC_GetBoolValue.assert_called_once()
    handle.MV_CC_SetBoolValue.assert_not_called()
    handle.MV_CC_SetFloatValue.assert_not_called()

    # 外部复位后恢复控制开关和目标值。
    values["AcquisitionFrameRate"] = 60.0
    handle.rate_enabled = False
    assert camera.prepare_capture_fps(80) == 80
    handle.MV_CC_SetBoolValue.assert_called_once_with("AcquisitionFrameRateEnable", True)
    handle.MV_CC_SetFloatValue.assert_called_once_with("AcquisitionFrameRate", 80)


def test_ineffective_enable_fails_cycle_before_reading_rate(capture_camera):
    """设备忽略开启命令时拒绝以自由帧率启动。"""
    camera, handle, _ = capture_camera
    handle.MV_CC_SetBoolValue.side_effect = None
    with pytest.raises(CameraParameterError, match="校验帧率开关"):
        camera.prepare_capture_fps(80)
    handle.MV_CC_GetFloatValue.assert_not_called()
    handle.MV_CC_StartGrabbing.assert_not_called()
    assert not camera.faulted


def test_float32_maximum_and_optional_resulting_rate(capture_camera):
    """单精度边界可写，缺少预计输出帧率时仍可使用固定帧率。"""
    camera, handle, values = capture_camera
    camera.resulting_frame_rate = 99.0
    maximum = ctypes.c_float(201.4).value

    def read_parameter(name, parameter):
        if name == "ResultingFrameRate":
            return 0x80000106
        parameter.fMin = 1.0
        parameter.fMax = maximum
        parameter.fCurValue = values[name]
        return 0

    # 最大允许值按 SDK 单精度比较，仍拒绝真正越界的目标。
    handle.MV_CC_GetFloatValue.side_effect = read_parameter
    assert camera.prepare_capture_fps(201.4) == maximum
    assert camera.resulting_frame_rate is None
    with pytest.raises(CameraParameterError, match="超出允许范围"):
        camera.prepare_capture_fps(201.401)


@pytest.mark.parametrize("error_code", [0x80000000, 0x80000107, 0x80000300])
def test_resulting_rate_transport_fault_prevents_start(capture_camera, error_code):
    """读取可选节点时仍保留明确的设备或通信故障。"""
    camera, handle, _ = capture_camera
    read_float = handle.MV_CC_GetFloatValue.side_effect

    def read_until_disconnect(name, parameter):
        if name == "ResultingFrameRate":
            return ctypes.c_int32(error_code).value
        return read_float(name, parameter)

    handle.MV_CC_GetFloatValue.side_effect = read_until_disconnect
    with pytest.raises(CameraParameterError, match=f"ResultingFrameRate.*0x{error_code:08X}"):
        camera.prepare_capture_fps(80)
    assert camera.faulted
    handle.MV_CC_StartGrabbing.assert_not_called()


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
