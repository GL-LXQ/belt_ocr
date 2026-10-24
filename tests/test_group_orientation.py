"""验证文字组判向的配置、拒绝条件和稳定选图顺序。"""

from copy import deepcopy

import pytest
from pydantic import ValidationError

from src.ocr_pipeline.config import OCRConfig
from src.ocr_pipeline.group_orientation import determine_group_orientation


def create_plan(widths, heights=None):
    """生成按位置排列的有效文字组计划。"""
    heights = heights if heights is not None else [80] * len(widths)
    return {
        "initial_groups": [
            {
                "x_min": group_index * 200,
                "x_max": group_index * 200 + width,
                "y_min": 5,
                "y_max": 5 + height,
                "first_box_indices": [group_index],
            }
            for group_index, (width, height) in enumerate(zip(widths, heights))
        ],
    }


@pytest.mark.parametrize("widths", [[100, 60, 30], [100, 60], [120, 100, 60, 30]])
@pytest.mark.parametrize("width_order", ["descending", "ascending"])
@pytest.mark.parametrize("reverse", [False, True])
def test_monotonic_groups_follow_configured_angle(widths, width_order, reverse):
    widths = list(reversed(widths)) if reverse else widths
    plan = create_plan(widths)
    original = deepcopy(plan)
    report = determine_group_orientation([plan], width_order, 10)
    actual_order = "ascending" if reverse else "descending"
    assert report["direction"] == (0 if width_order == actual_order else 180)
    assert report["selected"]["groups"][0]["height"] == 80
    assert plan == original


@pytest.mark.parametrize(
    "widths, reason",
    [
        ([], "不足两个"),
        ([100], "不足两个"),
        ([100, 90, 80, 70, 60], "超过四个"),
        ([100, 99, 30], "宽度差不足"),
        ([100, 100], "宽度差不足"),
        ([100, 30, 60], "不是连续"),
        ([30, 100, 60], "不是连续"),
    ],
)
def test_invalid_arrangements_are_rejected(widths, reason):
    report = determine_group_orientation([create_plan(widths)], "descending", 10)
    assert report["direction"] is None
    assert reason in report["candidates"][0]["reason"]


def test_width_difference_boundary():
    assert determine_group_orientation([create_plan([40, 30])], "descending", 10)[
        "direction"
    ] == 0
    assert determine_group_orientation([create_plan([39.9, 30])], "descending", 10)[
        "direction"
    ] is None


@pytest.mark.parametrize(
    "plans, selected_index",
    [
        ([create_plan([100, 60]), create_plan([100, 60, 30])], 1),
        ([create_plan([100, 60], [80, 85]), create_plan([100, 60], [80, 81])], 1),
        ([create_plan([100, 90, 30]), create_plan([100, 60, 30])], 1),
        ([create_plan([100, 60]), create_plan([100, 60])], 0),
        ([create_plan([100, 60], [80, 81]), create_plan([100, 30], [80, 82])], 0),
        ([create_plan([100, 99, 30]), create_plan([60, 30])], 1),
        ([create_plan([100, 60, 80]), create_plan([60, 30])], 1),
        ([create_plan([100, 90, 80, 70, 60]), create_plan([60, 30])], 1),
    ],
)
def test_selection_uses_count_height_minimum_gap_and_original_order(
    plans, selected_index
):
    report = determine_group_orientation(plans, "descending", 10)
    assert report["image_index"] == selected_index
    assert report["direction"] == 0


@pytest.mark.parametrize(
    "parameters",
    [
        {"orientation_zero_degree_width_order": "invalid"},
        {"orientation_min_width_difference_px": 0},
        {"orientation_min_width_difference_px": -1},
        {"orientation_min_width_difference_px": float("nan")},
        {"orientation_min_width_difference_px": float("inf")},
    ],
)
def test_invalid_orientation_configuration_is_rejected(parameters):
    with pytest.raises(ValidationError):
        OCRConfig(**parameters)
