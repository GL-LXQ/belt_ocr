"""验证第二次 DET 碎框合并的几何边界和保守配对。"""

import json
from pathlib import Path

import cv2
import numpy as np
import pytest
from pydantic import ValidationError

from src.ocr_pipeline.config import OCRConfig, SecondDetectionBoxMergeConfig, load_ocr_pipeline_config
from src.ocr_pipeline.second_detection_box_merge import merge_second_detection_boxes


def create_polygon(left, right, top=0, bottom=20, angle=0, dtype=np.float32):
    """生成沿指定角度倾斜的四边形。"""
    points = np.array([[left, top], [right, top], [right, bottom], [left, bottom]], dtype=np.float64)
    rotation = cv2.getRotationMatrix2D((0, 0), -angle, 1.0)
    return cv2.transform(points[None], rotation)[0].astype(dtype)


@pytest.mark.parametrize("angle", [-15, -5, 5, 15])
@pytest.mark.parametrize("gap_ratio", [1.1, 1.4])
@pytest.mark.parametrize("dtype", [np.float32, np.float64])
def test_tilted_pair_preserves_direction_and_encloses_all_points(angle, gap_ratio, dtype):
    polygons = [
        create_polygon(0, 100, angle=angle, dtype=dtype),
        create_polygon(100 + 20 * gap_ratio, 300, angle=angle, dtype=dtype),
    ]
    originals = [polygon.copy() for polygon in polygons]
    source_indices = []
    merged = merge_second_detection_boxes(polygons, SecondDetectionBoxMergeConfig(), source_indices)

    # 合并框与预期整行包络一致，四点顺序保持顺时针。
    assert len(merged) == 1
    assert source_indices == [[0, 1]]
    assert merged[0].dtype == dtype
    np.testing.assert_allclose(merged[0], create_polygon(0, 300, angle=angle, dtype=dtype), atol=5e-5)
    assert cv2.contourArea(merged[0].astype(np.float32), oriented=True) > 0
    for polygon, original in zip(polygons, originals):
        np.testing.assert_array_equal(polygon, original)


@pytest.mark.parametrize("narrow_side", ["left", "right"])
@pytest.mark.parametrize("angle", [-15, 0, 15])
def test_narrow_single_character_does_not_turn_reading_axis(narrow_side, angle):
    left_width = 8 if narrow_side == "left" else 150
    right_width = 150 if narrow_side == "left" else 8
    polygons = [
        create_polygon(0, left_width, bottom=30, angle=angle),
        create_polygon(left_width + 10, left_width + 10 + right_width, bottom=30, angle=angle),
    ]
    merged = merge_second_detection_boxes(polygons, SecondDetectionBoxMergeConfig())
    assert len(merged) == 1
    np.testing.assert_allclose(
        merged[0],
        create_polygon(0, left_width + 10 + right_width, bottom=30, angle=angle),
        atol=5e-5,
    )


@pytest.mark.parametrize(
    "degenerate",
    [
        pytest.param(create_polygon(105, 120, 200, 200), id="zero-height"),
        pytest.param(create_polygon(105, 105), id="zero-width"),
        pytest.param([[105, 8], [110, 8], [120, 8], [125, 8]], id="horizontal-collinear"),
        pytest.param([[104, 7], [112, 9], [120, 11], [128, 13]], id="tilted-collinear"),
        pytest.param([[105, 0], [120, 0], [120, 20], [120, 20]], id="repeated-vertex"),
        pytest.param([[105, 0], [120, 0], [np.nan, 20], [105, 20]], id="nan-coordinate"),
        pytest.param([[105, 0], [120, 0], [np.inf, 20], [105, 20]], id="infinite-coordinate"),
    ],
)
def test_degenerate_box_cannot_merge_with_a_valid_neighbor(degenerate):
    polygons = [create_polygon(0, 100), np.asarray(degenerate, dtype=np.float32)]
    sources = []
    with np.errstate(divide="raise", invalid="raise"):
        merged = merge_second_detection_boxes(polygons, SecondDetectionBoxMergeConfig(), sources)

    assert sources == [[0], [1]]
    assert all(actual is original for actual, original in zip(merged, polygons))


def test_two_point_boxes_do_not_create_nonfinite_coordinates():
    polygons = [create_polygon(0, 0, 0, 0), create_polygon(4, 4, 2, 2)]
    sources = []
    with np.errstate(divide="raise", invalid="raise"):
        merged = merge_second_detection_boxes(polygons, SecondDetectionBoxMergeConfig(), sources)

    assert sources == [[0], [1]]
    np.testing.assert_array_equal(merged, polygons)


@pytest.mark.parametrize(
    "right_left,right_top,expected_count",
    [(130, 0, 1), (130.01, 0, 2), (65, 0, 1), (64.99, 0, 2), (110, 11, 1), (110, 11.01, 2)],
)
def test_exact_thresholds_are_inclusive(right_left, right_top, expected_count):
    polygons = [create_polygon(0, 100), create_polygon(right_left, right_left + 100, right_top, right_top + 20)]
    merged = merge_second_detection_boxes(polygons, SecondDetectionBoxMergeConfig())
    assert len(merged) == expected_count
    if expected_count == 2:
        assert all(actual is original for actual, original in zip(merged, polygons))


@pytest.mark.parametrize("overlap_ratio", [0.15, 0.20])
def test_staggered_neighboring_rows_stay_separate(overlap_ratio):
    row_step = 20 * (1 - overlap_ratio)
    polygons = [
        create_polygon(index * 110, index * 110 + 100, index * row_step, index * row_step + 20)
        for index in range(3)
    ]
    merged = merge_second_detection_boxes(polygons, SecondDetectionBoxMergeConfig())
    assert all(actual is original for actual, original in zip(merged, polygons))


@pytest.mark.parametrize("arrangement", ["three_fragments", "staircase", "competing_neighbors"])
def test_multiple_candidates_never_form_a_pair_or_chain(arrangement):
    polygons = [create_polygon(0, 100, bottom=30), create_polygon(110, 210, bottom=30)]
    if arrangement == "three_fragments":
        polygons.append(create_polygon(220, 320, bottom=30))
    elif arrangement == "staircase":
        polygons[1] = create_polygon(110, 210, 15, 45)
        polygons.append(create_polygon(220, 320, 30, 60))
    else:
        polygons.append(create_polygon(120, 220, bottom=30))
    source_indices = []
    merged = merge_second_detection_boxes(polygons, SecondDetectionBoxMergeConfig(), source_indices)
    assert source_indices == [[0], [1], [2]]
    assert all(actual is original for actual, original in zip(merged, polygons))


@pytest.mark.parametrize("arrangement", ["complete_rows", "duplicate", "independent_groups"])
def test_complete_rows_duplicates_and_distant_groups_stay_unchanged(arrangement):
    if arrangement == "complete_rows":
        polygons = [create_polygon(0, 300, index * 25, index * 25 + 20, 10) for index in range(3)]
    elif arrangement == "duplicate":
        polygons = [create_polygon(0, 100), create_polygon(5, 105)]
    else:
        polygons = [create_polygon(0, 100), create_polygon(140, 240)]
    merged = merge_second_detection_boxes(polygons, SecondDetectionBoxMergeConfig())
    assert len(merged) == len(polygons)
    assert all(actual is original for actual, original in zip(merged, polygons))


@pytest.mark.parametrize("count,enabled", [(0, True), (1, True), (2, False)])
def test_bypass_returns_original_list_and_sources(count, enabled):
    polygons = [create_polygon(index * 110, index * 110 + 100) for index in range(count)]
    sources = []
    merged = merge_second_detection_boxes(polygons, SecondDetectionBoxMergeConfig(enabled=enabled), sources)
    assert merged is polygons
    assert sources == [[index] for index in range(count)]


def test_pairing_does_not_depend_on_detection_order():
    polygons = [create_polygon(0, 100), create_polygon(110, 300)]
    forward = merge_second_detection_boxes(polygons, SecondDetectionBoxMergeConfig())
    backward = merge_second_detection_boxes(list(reversed(polygons)), SecondDetectionBoxMergeConfig())
    np.testing.assert_array_equal(forward[0], backward[0])


def test_default_and_yaml_configuration_use_confirmed_parameters():
    configuration_path = Path(__file__).resolve().parents[1] / "config/config.yaml"
    expected = {
        "enabled": True,
        "min_vertical_overlap_ratio": 0.45,
        "max_horizontal_gap_ratio": 1.5,
        "max_horizontal_overlap_ratio": 0.35,
    }
    assert OCRConfig().second_det_box_merge.model_dump() == expected
    assert load_ocr_pipeline_config(configuration_path).ocr.second_det_box_merge.model_dump() == expected


@pytest.mark.parametrize(
    "field_name,value",
    [
        ("enabled", "true"),
        ("min_vertical_overlap_ratio", -0.1),
        ("min_vertical_overlap_ratio", 1.1),
        ("max_horizontal_gap_ratio", -1),
        ("max_horizontal_gap_ratio", float("nan")),
        ("max_horizontal_overlap_ratio", 1.1),
    ],
)
def test_external_configuration_rejects_invalid_parameters(field_name, value):
    parameters = {
        field_name: value,
    }
    with pytest.raises(ValidationError):
        SecondDetectionBoxMergeConfig(**parameters)


def test_frozen_sample_pairings_match_confirmed_rows():
    fixture_path = Path(__file__).parent / "fixtures/second_detection_box_merge.json"
    for sample in json.loads(fixture_path.read_text(encoding="utf-8")):
        polygons = [np.asarray(polygon, dtype=np.float32) for polygon in sample["raw_polygons"]]
        sources = []
        merged = merge_second_detection_boxes(polygons, SecondDetectionBoxMergeConfig(), sources)
        assert sources == sample["expected_sources"], sample["name"]
        assert len(merged) == 3, sample["name"]
