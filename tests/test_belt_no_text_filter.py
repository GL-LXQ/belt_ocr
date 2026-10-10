"""验证无字帧过滤的连通域聚集判断。"""

import numpy as np

from src.ocr.belt_no_text_filter import (
    analyze_no_text_frame,
    find_largest_component_cluster,
    is_no_text_frame,
)


def create_component_image(
    width: int,
    height: int,
    positions: list[tuple[int, int]],
) -> np.ndarray:
    """创建包含指定亮色连通域的灰度图。

    Args:
        width: 图像宽度。
        height: 图像高度。
        positions: 连通域左上角坐标列表。

    Returns:
        np.ndarray  # 黑色背景和白色连通域组成的灰度图
    """
    image = np.zeros((height, width), dtype=np.uint8)
    for position_x, position_y in positions:
        image[position_y:position_y + 20, position_x:position_x + 4] = 255
    return image


def test_no_qualified_components_are_excluded() -> None:
    """确认没有合格连通域时淘汰图片。"""
    result = analyze_no_text_frame(np.zeros((100, 300), dtype=np.uint8))

    assert result.excluded is True
    assert result.component_count == 0
    assert result.max_cluster_count == 0
    assert result.cluster_window is None


def test_three_qualified_components_are_excluded() -> None:
    """确认只有三个合格连通域时淘汰图片。"""
    image = create_component_image(300, 100, [(10, 10), (30, 10), (50, 10)])
    result = analyze_no_text_frame(image)

    assert result.excluded is True
    assert result.component_count == 3
    assert result.max_cluster_count == 3


def test_four_components_in_one_window_are_kept() -> None:
    """确认四个连通域集中在窗口内时保留图片。"""
    image = create_component_image(300, 100, [(10, 10), (30, 10), (50, 10), (70, 10)])
    result = analyze_no_text_frame(image)

    assert result.excluded is False
    assert result.component_count == 4
    assert result.max_cluster_count == 4
    assert result.cluster_window is not None


def test_four_components_split_across_windows_are_excluded() -> None:
    """确认四个连通域分散在不同窗口时淘汰图片。"""
    image = create_component_image(500, 300, [(0, 0), (300, 0), (0, 200), (300, 200)])
    result = analyze_no_text_frame(image)

    assert result.excluded is True
    assert result.component_count == 4
    assert result.max_cluster_count == 1


def test_more_than_four_components_without_local_cluster_are_excluded() -> None:
    """确认超过四个但没有局部聚集的连通域时淘汰图片。"""
    boxes = [
        [0, 0, 4, 20],
        [250, 0, 4, 20],
        [0, 100, 4, 20],
        [250, 100, 4, 20],
        [125, 200, 4, 20],
    ]
    max_count, _ = find_largest_component_cluster(
        boxes,
        image_width=300,
        image_height=300,
    )

    assert max_count == 1


def test_cluster_crossing_image_center_is_kept() -> None:
    """确认跨越 ROI 中线但仍处于窗口内的连通域可以保留。"""
    boxes = [
        [140, 20, 4, 20],
        [160, 20, 4, 20],
        [180, 20, 4, 20],
        [200, 20, 4, 20],
    ]

    max_count, window = find_largest_component_cluster(
        boxes,
        image_width=300,
        image_height=100,
    )

    assert max_count == 4
    assert window is not None


def test_cluster_near_roi_edge_is_supported() -> None:
    """确认靠近 ROI 边缘的聚集区域可以正常判断。"""
    boxes = [[0, 0, 4, 20], [10, 0, 4, 20], [20, 0, 4, 20], [30, 0, 4, 20]]

    max_count, window = find_largest_component_cluster(
        boxes,
        image_width=80,
        image_height=40,
    )

    assert max_count == 4
    assert window == (0, 0, 80, 40)


def test_roi_smaller_than_cluster_window_uses_actual_roi_size() -> None:
    """确认 ROI 小于聚集窗口时使用实际 ROI 尺寸。"""
    boxes = [[0, 0, 4, 20], [10, 0, 4, 20], [20, 0, 4, 20], [30, 0, 4, 20]]

    max_count, window = find_largest_component_cluster(
        boxes,
        image_width=40,
        image_height=30,
    )

    assert max_count == 4
    assert window == (0, 0, 40, 30)


def test_is_no_text_frame_does_not_modify_input() -> None:
    """确认无字帧判断不会修改输入图片。"""
    image = create_component_image(300, 100, [(10, 10), (30, 10), (50, 10), (70, 10)])
    original_image = image.copy()

    assert is_no_text_frame(image) is False
    np.testing.assert_array_equal(image, original_image)
