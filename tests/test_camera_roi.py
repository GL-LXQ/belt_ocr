"""验证相机区域设置、恢复全幅和初始化失败清理。"""

from unittest.mock import call

import pytest

from src.exceptions import MvsError
from src.ocr_pipeline.config import ROIConfig, load_ocr_pipeline_config
from test_camera_frame_rate import simulated_sdk


def test_roi_is_written_at_connection_before_grabbing(simulated_sdk):
    sdk, handle = simulated_sdk
    camera = sdk.open_camera("CAM001", image_region=(0, 448, 1280, 228))

    # 旧偏移先归零，尺寸设置完成后再写入新偏移。
    assert handle.MV_CC_SetIntValueEx.call_args_list == [
        call("OffsetX", 0),
        call("OffsetY", 0),
        call("Width", 1280),
        call("Height", 228),
        call("OffsetX", 0),
        call("OffsetY", 448),
    ]
    assert handle.image_parameters == {
        "Width": 1280,
        "Height": 228,
        "OffsetX": 0,
        "OffsetY": 448,
    }
    handle.MV_CC_SetBoolValue.assert_not_called()
    handle.MV_CC_StartGrabbing.assert_not_called()

    # 启动取流前已经完成区域设置。
    camera.start_grabbing()
    assert handle.mock_calls.index(call.MV_CC_SetIntValueEx("OffsetY", 448)) < handle.mock_calls.index(
        call.MV_CC_StartGrabbing()
    )


def test_reopen_applies_each_explicit_region_including_full_frame(simulated_sdk):
    sdk, handle = simulated_sdk
    for region in ((0, 448, 1280, 228), (160, 200, 640, 400), (0, 0, 1280, 1024)):
        camera = sdk.open_camera("CAM001", image_region=region)
        offset_x, offset_y, width, height = region
        assert handle.image_parameters == {
            "Width": width,
            "Height": height,
            "OffsetX": offset_x,
            "OffsetY": offset_y,
        }
        camera.close()


@pytest.mark.parametrize(
    ("region", "failed_node"),
    [
        ((0, 450, 1280, 228), "OffsetY"),
        ((2, 450, 1280, 224), "OffsetX"),
        ((0, 900, 1280, 224), "OffsetY"),
        ((0, 0, 1279, 224), "Width"),
        ((0, 0, 1280, 0), "Height"),
    ],
)
def test_invalid_region_fails_without_grabbing_or_fallback(simulated_sdk, region, failed_node):
    sdk, handle = simulated_sdk
    with pytest.raises(MvsError, match=f"{failed_node}.*不符合设备要求"):
        sdk.open_camera("CAM001", image_region=region)

    assert sdk.cameras == {}
    handle.MV_CC_StartGrabbing.assert_not_called()
    handle.MV_CC_CloseDevice.assert_called_once()
    handle.MV_CC_DestroyHandle.assert_called_once()


@pytest.mark.parametrize("operation", ["read", "write", "readback"])
def test_roi_device_failure_closes_handle(simulated_sdk, operation):
    sdk, handle = simulated_sdk
    original_read = handle.MV_CC_GetIntValueEx.side_effect
    original_write = handle.MV_CC_SetIntValueEx.side_effect

    # 模拟节点不支持读取、写入失败，以及设备接受但未应用高度。
    def read_integer(name, parameter):
        if operation == "read" and name == "Height":
            return 0x80000106
        return original_read(name, parameter)

    def write_integer(name, value):
        if name == "Height":
            if operation == "write":
                return 0x80000106
            if operation == "readback":
                return 0
        return original_write(name, value)

    handle.MV_CC_GetIntValueEx.side_effect = read_integer
    handle.MV_CC_SetIntValueEx.side_effect = write_integer
    with pytest.raises(MvsError, match="Height"):
        sdk.open_camera("CAM001", image_region=(0, 448, 1280, 228))

    assert sdk.cameras == {}
    handle.MV_CC_StartGrabbing.assert_not_called()
    handle.MV_CC_CloseDevice.assert_called_once()
    handle.MV_CC_DestroyHandle.assert_called_once()


@pytest.mark.parametrize(
    "settings",
    [
        {
            "resize_to_reference": True,
            "reference_width": 1280,
            "reference_height": 1024,
        },
        {"scale_if_size_changes": True},
    ],
)
def test_camera_roi_rejects_software_scaling(settings):
    config = ROIConfig(x=0, y=450, w=1280, h=224, **settings)
    with pytest.raises(ValueError, match="相机 ROI"):
        config.get_camera_region()


def test_roi_maps_to_explicit_region():
    config = ROIConfig(x=0, y=448, w=1280, h=228)
    assert config.get_camera_region() == (0, 448, 1280, 228)


@pytest.mark.parametrize("field_name", ["x", "y", "w", "h"])
def test_roi_requires_each_coordinate_and_size(field_name):
    settings = {
        "x": 0,
        "y": 450,
        "w": 1280,
        "h": 224,
    }
    del settings[field_name]
    with pytest.raises(ValueError, match=field_name):
        ROIConfig.model_validate(settings)


@pytest.mark.parametrize(
    ("field_name", "value"),
    [("x", -1), ("y", -1), ("w", 0), ("h", 0), ("x", None), ("y", True), ("w", 1.5), ("h", "224")],
)
def test_roi_rejects_invalid_coordinate_and_size(field_name, value):
    settings = {
        "x": 0,
        "y": 450,
        "w": 1280,
        "h": 224,
    }
    settings[field_name] = value
    with pytest.raises(ValueError, match=field_name):
        ROIConfig.model_validate(settings)


def test_configuration_requires_roi_section(tmp_path):
    configuration_path = tmp_path / "config.yaml"
    configuration_path.write_text("ocr: {}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="roi"):
        load_ocr_pipeline_config(configuration_path)
