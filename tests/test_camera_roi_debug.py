"""验证全幅旧图和相机 ROI 证据的离线处理与坐标。"""

import numpy as np
import pytest

from ocr_debug import debug_ocr_image as debug
from src.ocr_pipeline.config import ROIConfig
from test_ocr_debug_cycle_orientation import debug_cycle, read_result


@pytest.mark.parametrize("input_is_roi", [False, True])
def test_debug_preserves_evidence_and_uses_correct_origin(debug_cycle, input_is_roi):
    # 两种输入使用同一识别区域，相机小图不包含区域外的像素。
    debug_cycle.engine.config.roi = ROIConfig(x=0, y=450, w=1280, h=224)
    image_height = 224 if input_is_roi else 1024
    original_image = np.full((image_height, 1280, 3), 1, dtype=np.uint8)
    debug.write_image(debug_cycle.input_directory / "001.bmp", original_image)

    # 运行真实调试流程，模型由共享测试环境提供受控输出。
    summary = debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
        input_is_roi=input_is_roi,
    )
    assert summary["success"] == 1
    result = read_result(debug_cycle.output_directory, 1)
    roi_step = next(step for step in result["steps"] if step["name"] == "roi")

    # 核对处理区域和文字还原使用的偏移。
    assert roi_step["parameters"]["actual"] == {
        "x": 0,
        "y": 0 if input_is_roi else 450,
        "width": 1280,
        "height": 224,
    }
    assert roi_step["parameters"]["input_is_roi"] is input_is_roi
    original_path = debug_cycle.output_directory / "image_001_001" / "00_original.png"
    np.testing.assert_array_equal(debug.read_image(original_path), original_image)
    assert debug_cycle.engine.config.roi.get_camera_region() == (0, 450, 1280, 224)
