"""验证最宽文字组判向、三组优先和两组兜底的选图规则。"""

from copy import deepcopy

import pytest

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


@pytest.mark.parametrize(
    "widths, direction",
    [
        ([120, 50, 45], 0),
        ([45, 50, 120], 180),
        ([120, 45, 45], 0),
        ([45, 45, 120], 180),
        ([120, 45, 50], 0),
        ([50, 45, 120], 180),
    ],
)
def test_three_groups_use_widest_position_without_comparing_other_widths(widths, direction):
    plan = create_plan(widths)
    original = deepcopy(plan)
    report = determine_group_orientation([plan])
    assert report["direction"] == direction
    assert report["status"] == "reliable"
    assert report["image_index"] == 0
    assert report["selected"]["group_count"] == 3
    assert report["selected"]["groups"][0]["height"] == 80
    assert plan == original


@pytest.mark.parametrize(
    "widths, reason",
    [
        ([], "不足两个"),
        ([100], "不足两个"),
        ([120, 100, 60, 30], "数量不是两个或三个"),
        ([120, 100, 90, 60, 30], "数量不是两个或三个"),
        ([45, 120, 50], "位于中间"),
        ([120, 120, 45], "唯一最宽"),
        ([45, 120, 120], "唯一最宽"),
        ([120, 45, 120], "唯一最宽"),
        ([120, 120, 120], "唯一最宽"),
        ([100, 100], "唯一最宽"),
    ],
)
def test_unusable_groups_leave_direction_unknown(widths, reason):
    report = determine_group_orientation([create_plan(widths)])
    assert report["direction"] is None
    assert report["status"] == "unknown"
    assert report["image_index"] is None
    assert report["selected"] is None
    assert reason in report["candidates"][0]["reason"]


def test_no_images_leave_direction_unknown():
    report = determine_group_orientation([])
    assert report["direction"] is None
    assert report["status"] == "unknown"
    assert report["candidates"] == []


def test_three_group_tie_uses_overall_height_difference():
    plans = [
        create_plan([120, 50, 45], [80, 85, 84]),
        create_plan([45, 50, 120], [80, 81, 80]),
        create_plan([120, 50, 45], [80, 82, 80]),
        create_plan([45, 50, 120], [80, 83, 80]),
    ]
    report = determine_group_orientation(plans)
    assert report["image_index"] == 1
    assert report["direction"] == 180
    assert report["selected"]["height_difference"] == 1


def test_three_group_height_tie_uses_original_order_without_width_tiebreaker():
    plans = [
        create_plan([120, 119, 45], [80, 82, 81]),
        create_plan([45, 60, 200], [82, 80, 81]),
    ]
    report = determine_group_orientation(plans)
    assert report["image_index"] == 0
    assert report["direction"] == 0


@pytest.mark.parametrize("unusable_widths", [[45, 120, 50], [120, 45, 120], [120, 120, 45]])
def test_unusable_three_group_candidate_skips_to_next_three_group_image(unusable_widths):
    plans = [
        create_plan([120, 45]),
        create_plan(unusable_widths),
        create_plan([50, 45, 120], [80, 82, 81]),
    ]
    report = determine_group_orientation(plans)
    assert report["image_index"] == 2
    assert report["direction"] == 180
    assert report["selected"]["group_count"] == 3


def test_usable_three_group_image_precedes_better_two_group_image():
    plans = [
        create_plan([120, 45]),
        create_plan([50, 45, 120], [80, 90, 85]),
    ]
    report = determine_group_orientation(plans)
    assert report["image_index"] == 1
    assert report["direction"] == 180


@pytest.mark.parametrize(
    "widths, direction",
    [([45, 30], 0), ([30, 45], 180), ([46, 30], 0), ([30, 46], 180)],
)
def test_two_groups_use_wider_position_at_or_above_width_ratio(widths, direction):
    report = determine_group_orientation([create_plan(widths)])
    assert report["direction"] == direction
    assert report["selected"]["group_count"] == 2
    assert report["selected"]["width_difference"] == abs(widths[0] - widths[1])


@pytest.mark.parametrize("widths", [[44.9, 30], [30, 44.9], [50, 45]])
def test_two_groups_below_width_ratio_cannot_vote(widths):
    report = determine_group_orientation([create_plan(widths)])
    assert report["direction"] is None
    assert report["candidates"][0]["reason"] == "较宽组不足较窄组的 1.5 倍"


@pytest.mark.parametrize("group_widths", [[120, 45, 50], [120, 50]])
@pytest.mark.parametrize("winning_direction", [0, 180])
def test_majority_overrules_earliest_ranked_image(group_widths, winning_direction):
    # 第一张图的组高差最小，后两张投相反方向。
    winning_widths = group_widths if winning_direction == 0 else group_widths[::-1]
    opposite_widths = winning_widths[::-1]
    plans = [
        create_plan(opposite_widths),
        create_plan(winning_widths, [85] + [80] * (len(group_widths) - 1)),
        create_plan(winning_widths, [83] + [80] * (len(group_widths) - 1)),
    ]

    report = determine_group_orientation(plans)
    assert report["direction"] == winning_direction
    assert report["selected"]["image_index"] == 2


def test_two_group_tie_prefers_height_difference_before_width_difference():
    plans = [
        create_plan([200, 30], [80, 85]),
        create_plan([30, 45], [80, 81]),
    ]
    report = determine_group_orientation(plans)
    assert report["image_index"] == 1
    assert report["direction"] == 180


def test_two_group_tie_at_equal_heights_prefers_larger_width_difference():
    plans = [
        create_plan([120, 75], [80, 82]),
        create_plan([45, 120], [82, 80]),
    ]
    report = determine_group_orientation(plans)
    assert report["image_index"] == 1
    assert report["direction"] == 180


def test_two_group_height_and_width_tie_use_original_order():
    plans = [
        create_plan([120, 45], [80, 82]),
        create_plan([45, 120], [82, 80]),
    ]
    report = determine_group_orientation(plans)
    assert report["image_index"] == 0
    assert report["direction"] == 0


def test_equal_two_group_widths_skip_to_next_candidate():
    plans = [
        create_plan([120, 120]),
        create_plan([45, 68], [80, 81]),
    ]
    report = determine_group_orientation(plans)
    assert report["image_index"] == 1
    assert report["direction"] == 180


def test_two_group_fallback_starts_only_after_all_three_group_images_are_unusable():
    plans = [
        create_plan([120, 50]),
        create_plan([45, 120, 50]),
        create_plan([120, 120, 45]),
    ]
    report = determine_group_orientation(plans)
    assert report["image_index"] == 0
    assert report["direction"] == 0
    assert [candidate["group_count"] for candidate in report["candidates"]] == [3, 3, 2]
    assert all(candidate["reason"] for candidate in report["candidates"][:2])


def test_group_positions_are_sorted_without_changing_initial_or_crop_groups():
    plan = create_plan([120, 45, 50])
    plan["initial_groups"].reverse()
    plan["crop_groups"] = create_plan([45, 50, 120])["initial_groups"]
    original = deepcopy(plan)
    report = determine_group_orientation([plan])
    assert report["direction"] == 0
    assert [group["width"] for group in report["selected"]["groups"]] == [120, 45, 50]
    assert plan == original
