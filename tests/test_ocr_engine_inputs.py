"""验证 OCR Engine 的路径和内存图片入口。"""

import json
from inspect import signature
from pathlib import Path
from unittest.mock import Mock

import cv2
import numpy as np
import pytest

from src.ocr.config import AppConfig, DebugConfig, OutputConfig, PreprocessConfig, ROIConfig, ResizeStep, load_config
from src.ocr.engine import BeltOCREngine
from src.ocr.preprocess import ImagePreprocessor
from src.ocr.types import OCRLine


@pytest.mark.parametrize("image_shape", [(30, 50), (30, 50, 3), (30, 50, 4)])
def test_path_and_memory_image_share_ocr_results(tmp_path, image_shape) -> None:
    """确认两种入口处理同一张图片时返回相同文字块。

    Args:
        tmp_path: pytest 提供的临时目录。
        image_shape: 测试图片的高、宽和可选通道数。

    Returns:
        返回示例：
            None  # 两种入口的结果与输出文件已核对
    """
    # 准备图片、输出目录和固定的 OCR 后端结果。
    image = np.full(image_shape, 128, dtype=np.uint8)
    image_path = tmp_path / "sample.png"
    output_directory = tmp_path / "output"
    debug_directory = tmp_path / "debug"
    assert cv2.imwrite(str(image_path), image)
    backend = Mock()
    backend.predict.return_value = [OCRLine("示例", [5, 5, 30, 15], 0.9)]
    config = AppConfig(
        preprocess=PreprocessConfig(
            debug=DebugConfig(save_images=True, output_dir=str(debug_directory))
        ),
        output=OutputConfig(output_dir=str(output_directory)),
    )
    engine = BeltOCREngine(config, backend=backend)
    assert list(signature(BeltOCREngine.process_image).parameters) == ["self", "image"]

    # 先处理内存图片，确认不写 JSON。
    memory_result = engine.process_image(image)
    assert memory_result["image_path"] is None
    assert not output_directory.exists()
    assert (debug_directory / "memory_image_00_roi_original.png").is_file()

    # 再处理相同图片的路径，核对返回结果和原有 JSON 输出。
    path_result = engine.process(str(image_path))
    assert path_result["image_path"] == str(image_path.resolve())
    assert path_result["blocks"] == memory_result["blocks"]
    assert path_result["blocks"] == [
        {
            "bbox": [5, 5, 30, 15],
            "lines": [{"text": "示例", "bbox": [5, 5, 30, 15], "confidence": 0.9}],
        }
    ]
    output_path = output_directory / "sample.json"
    saved_result = json.loads(output_path.read_text(encoding="utf-8"))
    assert saved_result == path_result
    assert (debug_directory / "sample_00_roi_original.png").is_file()

    # 核对两种入口交给 OCR 后端的图片一致。
    memory_image = backend.predict.call_args_list[0].args[0]
    path_image = backend.predict.call_args_list[1].args[0]
    np.testing.assert_array_equal(memory_image, path_image)


@pytest.mark.parametrize("reference_size", [None, (1280, 1024)])
@pytest.mark.parametrize("preprocess_scale", [1.0, 2.0])
def test_original_pixel_roi_and_result_coordinates(reference_size, preprocess_scale) -> None:
    """验证原图裁剪、预处理缩放和识别框坐标还原。

    Args:
        reference_size: 可选的输入尺寸约束。
        preprocess_scale: 裁剪后预处理使用的缩放比例。

    Returns:
        返回示例：
            None  # ROI 像素、后端输入尺寸及原图识别框已核对
    """
    # 准备非参考尺寸图片和原图坐标的 ROI。
    image = np.random.default_rng(42).integers(0, 256, (1024, 1280, 3), dtype=np.uint8)
    config = AppConfig(
        roi=ROIConfig(
            enabled=True,
            x=100,
            y=440,
            w=1100,
            h=140,
            reference_width=reference_size[0] if reference_size else None,
            reference_height=reference_size[1] if reference_size else None,
        ),
        preprocess=PreprocessConfig(steps=[ResizeStep(scale=preprocess_scale, interpolation="linear")]),
    )

    # 模拟后端返回预处理图片中的文字框。
    backend = Mock()
    backend.predict.return_value = [
        OCRLine("003", [int(coordinate * preprocess_scale) for coordinate in [10, 20, 90, 60]], 0.95)
    ]
    engine = BeltOCREngine(config, backend=backend)
    result = engine.process_image(image)

    # 对比直接裁剪后的像素和后端收到的图片。
    expected_roi = image[440:580, 100:1200]
    expected_input = cv2.resize(expected_roi, None, fx=preprocess_scale, fy=preprocess_scale)
    np.testing.assert_array_equal(backend.predict.call_args.args[0], expected_input)
    assert result["blocks"][0]["bbox"] == [110, 460, 190, 500]
    assert result["blocks"][0]["lines"][0]["bbox"] == [110, 460, 190, 500]


def test_original_pixel_roi_rejects_unexpected_image_size() -> None:
    """验证设置尺寸约束后拒绝不匹配的相机图片。

    Args:
        无。

    Returns:
        返回示例：
            None  # 尺寸不匹配时未执行 OCR
    """
    # 使用原图坐标并约束相机输出尺寸。
    config = AppConfig(
        roi=ROIConfig(enabled=True, x=10, y=20, w=100, h=50, reference_width=1280, reference_height=1024)
    )
    backend = Mock()
    engine = BeltOCREngine(config, backend=backend)

    # 输入不同尺寸图片，确认报错且未调用后端。
    with pytest.raises(ValueError, match="图像尺寸 640x480 与 ROI 参考尺寸 1280x1024 不一致"):
        engine.process_image(np.zeros((480, 640, 3), dtype=np.uint8))
    backend.predict.assert_not_called()


def test_project_roi_pipeline_preserves_original_pixel_size() -> None:
    """验证项目配置直接裁剪原图且现有增强步骤不改变尺寸。

    Args:
        无。

    Returns:
        返回示例：
            None  # 项目 ROI、预处理尺寸及最终识别框已核对
    """
    # 加载项目配置并准备覆盖 ROI 的原始图片。
    config = load_config(Path(__file__).resolve().parents[1] / "src" / "ocr" / "config.yaml")
    assert config.roi.enabled
    assert not config.roi.resize_to_reference
    assert not config.roi.scale_if_size_changes
    image = np.random.default_rng(42).integers(0, 256, (1024, 1280, 3), dtype=np.uint8)

    # 独立裁剪原图并执行项目当前启用的全部预处理。
    roi = config.roi
    expected_roi = image[roi.y:roi.y + roi.h, roi.x:roi.x + roi.w]
    processed = ImagePreprocessor(config.preprocess).process(expected_roi)
    assert processed.image.shape[:2] == (roi.h, roi.w)
    assert processed.scale_x == processed.scale_y == 1.0
    assert all(stage.shape[:2] == (roi.h, roi.w) for _, stage in processed.stages)

    # 执行完整图片入口并核对后端输入及原图坐标。
    backend = Mock()
    backend.predict.return_value = [OCRLine("003", [10, 20, 90, 60], 0.95)]
    result = BeltOCREngine(config, backend=backend).process_image(image)
    np.testing.assert_array_equal(backend.predict.call_args.args[0], processed.image)
    assert result["blocks"][0]["lines"][0]["bbox"] == [roi.x + 10, roi.y + 20, roi.x + 90, roi.y + 60]
