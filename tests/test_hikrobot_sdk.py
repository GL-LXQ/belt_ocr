"""验证 MVS 相机启动参数写入和失败清理。"""

import ctypes
import logging
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from src.camera.camera import CaptureTask
from src.camera.hikrobot_sdk import MvsCamera, MvsError, MvsSdk


@pytest.mark.parametrize("failed_stage", [None, "start", "clear"])
def test_start_grabbing_timings_preserve_sdk_order_and_cleanup(monkeypatch, caplog, failed_stage):
    """验证两个 SDK 启动阶段的耗时日志及原有失败清理顺序。

    Args:
        monkeypatch: 替换 SDK 和采集模块时钟的工具。
        caplog: SDK 启动日志。
        failed_stage: 启动取流或清空缓存失败，None 表示成功。

    Returns:
        None  # 耗时准确，失败首因、故障标志和停流调用保持原样
    """
    clock = Mock(return_value=10.0)
    monkeypatch.setattr("src.camera.hikrobot_sdk.time", SimpleNamespace(monotonic=clock))
    monkeypatch.setattr("src.camera.camera.time", SimpleNamespace(monotonic=clock))
    handle = Mock()
    camera = MvsCamera(SimpleNamespace(errors=SimpleNamespace(MV_OK=0)), handle, "timing-camera")

    def start_grabbing():
        """模拟 SDK 启动取流耗时及返回码。

        Args:
            无外部参数。

        Returns:
            0  # 启动成功
            1  # 启动失败
        """
        clock.return_value = 10.12
        return 1 if failed_stage == "start" else 0

    def clear_image_buffer():
        """模拟 SDK 清空图像缓存耗时及返回码。

        Args:
            无外部参数。

        Returns:
            0  # 清空成功
            2  # 清空失败
        """
        clock.return_value = 10.15
        return 2 if failed_stage == "clear" else 0

    def read_empty_frame(stop_requested, timeout_ms):
        """停止本轮读取并返回无帧。

        Args:
            stop_requested: 本轮停止标志。
            timeout_ms: 单次取帧超时。

        Returns:
            None  # 本轮无有效帧
        """
        stop_requested.set()
        return None

    # 保留真实启动与停流封装，模拟 SDK 返回码和读帧。
    handle.MV_CC_StartGrabbing.side_effect = start_grabbing
    handle.MV_CC_ClearImageBuffer.side_effect = clear_image_buffer
    handle.MV_CC_StopGrabbing.return_value = 0
    camera.read_frame = Mock(side_effect=read_empty_frame)
    task = CaptureTask(camera, 10.0, 1.0, 50)
    with caplog.at_level(logging.DEBUG, logger="src.camera.hikrobot_sdk"):
        if failed_stage is None:
            result = task.run_capture()
            assert result.statistics["sdk_prepare_ms"] == pytest.approx(150)
        else:
            operation_name = "StartGrabbing" if failed_stage == "start" else "ClearImageBuffer"
            with pytest.raises(MvsError, match=operation_name):
                task.run_capture()
            camera.read_frame.assert_not_called()

    # 仅在两个阶段都成功时输出一条阶段耗时日志。
    messages = [record.getMessage() for record in caplog.records if record.name == "src.camera.hikrobot_sdk"]
    if failed_stage is None:
        assert messages == [
            "相机启动取流完成，相机序列号：timing-camera，StartGrabbing 120.0 ms，ClearImageBuffer 30.0 ms"
        ]
    else:
        assert messages == []
    expected_calls = [call.MV_CC_StartGrabbing()]
    if failed_stage != "start":
        expected_calls.extend([call.MV_CC_ClearImageBuffer(), call.MV_CC_StopGrabbing()])
    assert handle.mock_calls == expected_calls
    assert camera.faulted is (failed_stage is not None)
    assert not camera.grabbing


class DeviceInformation(ctypes.Structure):
    """提供测试用相机设备结构体。"""

    _fields_ = [("device_number", ctypes.c_int)]


def create_camera_sdk() -> tuple[MvsSdk, Mock]:
    """建立可记录参数写入与资源释放的测试相机 SDK。

    Args:
        无外部参数。

    Returns:
        返回示例：
            (
                sdk,  # 测试用 SDK 对象
                handle,  # 记录相机节点调用的测试句柄
            )
    """
    # 创建全部相机生命周期节点的成功响应。
    handle = Mock()
    for method_name in (
        "MV_CC_CreateHandle", "MV_CC_OpenDevice", "MV_CC_CloseDevice",
        "MV_CC_DestroyHandle", "MV_CC_SetEnumValueByString",
        "MV_CC_SetFloatValue", "MV_CC_SetBoolValue", "MV_CC_SetIntValue",
    ):
        method = getattr(handle, method_name)
        method.return_value = 0
        method.__name__ = method_name
    handle.MV_CC_GetOptimalPacketSize.return_value = 1500

    # 建立包含一台 GigE 相机的 SDK 绑定和枚举结果。
    camera_class = Mock(return_value=handle)
    camera_class.MV_CC_Initialize.return_value = 0
    binding = SimpleNamespace(
        camera_class=camera_class,
        parameters=SimpleNamespace(
            MV_CC_DEVICE_INFO=DeviceInformation, MV_GIGE_DEVICE=1
        ),
        errors=SimpleNamespace(MV_OK=0),
    )
    sdk = MvsSdk(binding)
    device_information = DeviceInformation(1)
    device_list = SimpleNamespace(pDeviceInfo=[ctypes.pointer(device_information)])
    sdk.enumerate_devices = Mock(return_value=(device_list, [
        {"index": 0, "serial": "camera-1", "transport_type": 1},
    ]))
    return sdk, handle


@pytest.mark.parametrize("frame_rate_enabled", [False, True])
@pytest.mark.parametrize("line_mode", [None, "Strobe"])
def test_open_camera_writes_parameters_in_order(
    frame_rate_enabled: bool,
    line_mode: str | None,
) -> None:
    """确认相机在取流前依次写入公共图像和频闪参数。

    Args:
        frame_rate_enabled: 本次相机帧率控制开关。
        line_mode: 可选线路模式，None 时不写入 LineMode。

    Returns:
        返回示例：
            None  # 所有节点按要求写入，且增益零值没有跳过
    """
    # 打开测试相机并应用完整运行参数。
    sdk, handle = create_camera_sdk()
    line_selector = "Line1" if line_mode is None else "Line2"
    camera = sdk.open_camera(
        "camera-1",
        pixel_format="Mono8",
        exposure_time_us=80.0,
        gain=0.0,
        line_selector=line_selector,
        line_mode=line_mode,
        line_source="ExposureStartActive",
        strobe_enabled=True,
        frame_rate_enabled=frame_rate_enabled,
    )

    # 收集本次参数节点写入记录。
    parameter_calls = [
        handle_call for handle_call in handle.mock_calls
        if handle_call[0].startswith("MV_CC_Set")
    ]

    # 生成可选线路模式的预期调用。
    line_mode_calls = []
    if line_mode is not None:
        line_mode_calls.append(call.MV_CC_SetEnumValueByString("LineMode", line_mode))

    # 核对全部参数的写入内容和顺序。
    assert parameter_calls == [
        call.MV_CC_SetEnumValueByString("AcquisitionMode", "Continuous"),
        call.MV_CC_SetEnumValueByString("TriggerMode", "Off"),
        call.MV_CC_SetEnumValueByString("PixelFormat", "Mono8"),
        call.MV_CC_SetEnumValueByString("ExposureAuto", "Off"),
        call.MV_CC_SetEnumValueByString("GainAuto", "Off"),
        call.MV_CC_SetFloatValue("ExposureTime", 80.0),
        call.MV_CC_SetFloatValue("Gain", 0.0),
        call.MV_CC_SetBoolValue("AcquisitionFrameRateEnable", frame_rate_enabled),
        call.MV_CC_SetEnumValueByString("LineSelector", line_selector),
        *line_mode_calls,
        call.MV_CC_SetEnumValueByString("LineSource", "ExposureStartActive"),
        call.MV_CC_SetBoolValue("StrobeEnable", True),
        call.MV_CC_SetIntValue("GevSCPSPacketSize", 1500),
    ]
    assert sdk.cameras["camera-1"] is camera
    handle.MV_CC_StartGrabbing.assert_not_called()


@pytest.mark.parametrize("opening_method", ["MV_CC_OpenDevice", "MV_CC_SetEnumValueByString"])
@pytest.mark.parametrize("cleanup_method", ["MV_CC_CloseDevice", "MV_CC_DestroyHandle"])
@pytest.mark.parametrize("cleanup_raises", [False, True])
def test_open_camera_preserves_unknown_error_after_cleanup_failure(
    opening_method: str,
    cleanup_method: str,
    cleanup_raises: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """确认打开相机的未知异常不会被清理故障转换为设备异常。

    Args:
        opening_method: 抛出未知异常的 SDK 打开或配置方法。
        cleanup_method: 清理过程中失败的 SDK 方法。
        cleanup_raises: 为 True 时清理抛错，否则返回失败码。
        caplog: pytest 提供的日志收集工具。

    Returns:
        返回示例：
            None  # 原始异常保持不变，清理故障已记录且句柄销毁已尝试
    """
    # 同时注入打开异常和资源清理故障。
    sdk, handle = create_camera_sdk()
    opening_error = RuntimeError("SDK 绑定发生未知异常")
    getattr(handle, opening_method).side_effect = opening_error
    cleanup_operation = getattr(handle, cleanup_method)
    if cleanup_raises:
        cleanup_operation.side_effect = RuntimeError("清理连接失败")
    else:
        cleanup_operation.return_value = 1

    # 清理故障不能覆盖最先发生的异常或改变故障分类。
    with pytest.raises(RuntimeError) as raised:
        sdk.open_camera("camera-1")
    assert raised.value is opening_error
    assert "相机打开失败后的资源清理失败" in caplog.text
    assert "相机序列号：camera-1" in caplog.text

    # 打开失败时仍依次尝试关闭设备和销毁句柄。
    handle.MV_CC_CloseDevice.assert_called_once_with()
    handle.MV_CC_DestroyHandle.assert_called_once_with()
    assert "camera-1" not in sdk.cameras


@pytest.mark.parametrize(
    ("opening_method", "expected_message"),
    [
        ("MV_CC_OpenDevice", "OpenDevice(camera-1)"),
        ("MV_CC_SetEnumValueByString", "AcquisitionMode"),
    ],
)
def test_open_camera_preserves_sdk_error_after_cleanup_failure(
    opening_method: str,
    expected_message: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """确认相机清理失败后仍报告最先发生的 SDK 错误码和操作。

    Args:
        opening_method: 返回失败码的相机打开或配置方法。
        expected_message: 原始错误应包含的 SDK 操作或参数名称。
        caplog: pytest 提供的日志收集工具。

    Returns:
        返回示例：
            None  # 原始设备故障可见，清理故障独立记录
    """
    # 使用不同错误码区分最初故障和后续清理故障。
    sdk, handle = create_camera_sdk()
    getattr(handle, opening_method).return_value = 2
    handle.MV_CC_CloseDevice.return_value = 3

    # 原始设备故障保持原有分类和诊断信息。
    with pytest.raises(MvsError) as raised:
        sdk.open_camera("camera-1")
    assert expected_message in str(raised.value)
    assert "0x00000002" in str(raised.value)
    assert "0x00000003" in caplog.text

    # 关闭失败不阻止继续销毁句柄。
    handle.MV_CC_CloseDevice.assert_called_once_with()
    handle.MV_CC_DestroyHandle.assert_called_once_with()
    assert "camera-1" not in sdk.cameras


@pytest.mark.parametrize(
    ("method_name", "parameter_name"),
    [
        ("MV_CC_SetEnumValueByString", "LineMode"),
        ("MV_CC_SetEnumValueByString", "LineSource"),
        ("MV_CC_SetFloatValue", "Gain"),
        ("MV_CC_SetBoolValue", "AcquisitionFrameRateEnable"),
        ("MV_CC_SetBoolValue", "StrobeEnable"),
    ],
)
def test_open_camera_cleans_handle_after_parameter_failure(
    method_name: str,
    parameter_name: str,
) -> None:
    """确认关键节点写入失败时关闭设备并销毁句柄。

    Args:
        method_name: 返回错误码的 SDK 设置方法。
        parameter_name: 返回错误码的相机参数名。

    Returns:
        返回示例：
            None  # 失败相机未登记，设备和句柄均已关闭
    """
    # 指定一个参数节点写入失败。
    sdk, handle = create_camera_sdk()

    def fail_parameter(current_name: str, parameter_value: object) -> int:
        """使指定相机参数写入返回错误码。

        Args:
            current_name: 本次写入的相机参数名。
            parameter_value: 本次写入的相机参数值。

        Returns:
            返回示例：
                0x80000106  # 指定参数写入失败
        """
        return 0x80000106 if current_name == parameter_name else 0

    getattr(handle, method_name).side_effect = fail_parameter

    # 打开相机并核对失败后的资源清理。
    with pytest.raises(
        MvsError,
        match=f"设置相机参数 {parameter_name} 失败，错误码：0x80000106",
    ):
        sdk.open_camera(
            "camera-1",
            pixel_format="Mono8",
            exposure_time_us=80.0,
            gain=0.0,
            line_selector="Line2",
            line_mode="Strobe",
            line_source="ExposureStartActive",
            strobe_enabled=True,
        )
    handle.MV_CC_CloseDevice.assert_called_once_with()
    handle.MV_CC_DestroyHandle.assert_called_once_with()
    assert "camera-1" not in sdk.cameras
    handle.MV_CC_StartGrabbing.assert_not_called()
