"""验证第一次 DET 初步文字组的尺寸筛选。"""

import numpy as np
import pytest
from pydantic import ValidationError

from src.ocr_pipeline.config import OCRConfig
from src.ocr_pipeline.types import TextOrientationUnknownError
from test_two_stage_detection import create_backend, create_polygon


def test_group_size_configuration_defaults():
    configuration = OCRConfig()
    assert configuration.det_initial_group_min_width_px == 20
    assert configuration.det_initial_group_min_height_px == 30


@pytest.mark.parametrize(
    "setting",
    ["det_initial_group_min_width_px", "det_initial_group_min_height_px"],
)
def test_group_size_configuration_rejects_negative_thresholds(setting):
    with pytest.raises(ValidationError):
        OCRConfig(**{setting: -1})


@pytest.mark.parametrize(
    "width, height, retained",
    [(20, 30, True), (19.9, 30, False), (20, 29.9, False), (19, 29, False)],
)
def test_group_size_threshold_boundaries(create_backend, width, height, retained):
    backend, *_ = create_backend(
        det_initial_group_min_width_px=20,
        det_initial_group_min_height_px=30,
    )
    plan = backend._plan_detection_crops([create_polygon(0, width, 0, height)], 500)

    # 核对未加边距的尺寸门槛和诊断参数。
    assert len(plan["initial_groups"]) == int(retained)
    assert len(plan["crops"]) == int(retained)
    assert not plan["full_image_fallback"]
    assert plan["parameters"]["det_initial_group_min_width_px"] == 20
    assert plan["parameters"]["det_initial_group_min_height_px"] == 30


def test_group_size_uses_combined_bounds_before_crop_merging(create_backend):
    backend, *_ = create_backend(
        det_initial_group_min_width_px=20,
        det_initial_group_min_height_px=30,
    )
    # 两个小框合成达标组，中间矮组连接两侧远组。
    polygons = [
        create_polygon(100, 110, 0, 10),
        create_polygon(110, 120, 20, 30),
        create_polygon(300, 350, 0, 29),
        create_polygon(600, 620, 0, 30),
    ]
    plan = backend._plan_detection_crops(polygons, 1000)

    # 矮组被过滤后，两侧文字组分别生成裁剪。
    assert [group["first_box_indices"] for group in plan["initial_groups"]] == [
        [0, 1], [3],
    ]
    assert [(crop["crop_x1"], crop["crop_x2"]) for crop in plan["crops"]] == [
        (60, 160), (560, 660),
    ]


@pytest.mark.parametrize("deduplication_enabled", [False, True])
def test_all_groups_filtered_skip_second_detection_and_require_review(
    create_backend, deduplication_enabled
):
    backend, detection, recognition, _ = create_backend(
        det_initial_group_min_width_px=20,
        det_initial_group_min_height_px=30,
        det_crop_dedup_enabled=deduplication_enabled,
    )
    detection.predict.return_value = [{"dt_polys": [create_polygon(100, 150, 5, 20)]}]
    events = []

    # 首次有框但全部过滤时，不执行整图重检和方向识别。
    with pytest.raises(TextOrientationUnknownError, match="无法确定文字方向"):
        backend.predict_cycle(
            [np.zeros((100, 500, 3), dtype=np.uint8)],
            diagnostic_callback=events.append,
        )
    detection.predict.assert_called_once()
    recognition.predict.assert_not_called()
    plan = next(event["plan"] for event in events if "plan" in event)
    assert plan["crops"] == []
    assert not plan["full_image_fallback"]


def test_zero_first_boxes_preserve_full_image_fallback(create_backend):
    backend, *_ = create_backend(
        det_initial_group_min_width_px=20,
        det_initial_group_min_height_px=30,
    )
    plan = backend._plan_detection_crops([], 500)
    assert plan["full_image_fallback"]
    assert plan["crops"] == [{
        "crop_x1": 0,
        "crop_x2": 500,
        "first_box_indices": [],
    }]
