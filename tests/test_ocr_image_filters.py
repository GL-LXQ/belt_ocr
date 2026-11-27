import cv2
import numpy as np
import pytest

import src.ocr_pipeline.image_filters as image_filters
from ocr.belt_edge_filter import should_exclude


def test_no_text_filter_uses_two_components_in_a_100_by_100_window(monkeypatch):
    boxes = [
        [10, 10, 10, 10],
        [30, 20, 10, 10],
        [50, 30, 10, 10],
        [70, 40, 10, 10],
    ]
    monkeypatch.setattr(image_filters, "find_qualified_components", lambda binary_image: boxes)

    assert image_filters.MIN_CLUSTER_COMPONENT_COUNT == 2
    assert image_filters.CLUSTER_WINDOW_WIDTH == 100
    assert image_filters.CLUSTER_WINDOW_HEIGHT == 100

    result = image_filters.analyze_no_text_frame(np.zeros((120, 120), dtype=np.uint8))

    assert result.component_count == 4
    assert result.max_cluster_count == 4
    assert result.excluded is False
    assert result.cluster_window[2:] == (100, 100)


@pytest.mark.parametrize("component_count, expected_excluded", [(1, True), (2, False), (3, False), (4, False)])
def test_no_text_filter_accepts_two_cluster_components(monkeypatch, component_count, expected_excluded):
    boxes = [
        [10, 10, 10, 10],
        [30, 20, 10, 10],
        [50, 30, 10, 10],
        [70, 40, 10, 10],
    ][:component_count]
    monkeypatch.setattr(image_filters, "find_qualified_components", lambda binary_image: boxes)

    result = image_filters.analyze_no_text_frame(np.zeros((120, 120), dtype=np.uint8))

    assert result.component_count == component_count
    assert result.max_cluster_count == component_count
    assert result.excluded is expected_excluded


@pytest.mark.parametrize("component_count", [1, 2, 3, 4])
def test_real_connected_components_use_new_threshold(component_count):
    # 在黑色图片中央放置相互分离的亮色竖条。
    image = np.zeros((160, 160), dtype=np.uint8)
    for component_index in range(component_count):
        left = 40 + component_index * 15
        image[50:70, left:left + 3] = 255

    result = image_filters.analyze_no_text_frame(image)
    assert result.component_count == component_count
    assert result.max_cluster_count == component_count
    assert result.excluded == (component_count < 2)


@pytest.mark.parametrize(
    ("second_box", "expected_count"),
    [([130, 20, 10, 10], 1), ([20, 110, 10, 10], 2)],
)
def test_cluster_window_uses_new_width_and_height(second_box, expected_count):
    # 两个中心横向相隔 110 时分离，纵向相隔 90 时聚集。
    boxes = [[20, 20, 10, 10], second_box]
    component_count, window = image_filters.find_largest_component_cluster(boxes, 200, 200)

    assert component_count == expected_count
    assert window[2:] == (100, 100)


@pytest.mark.parametrize(
    "left,right,left_hits,right_hits",
    [(5, 9, 1, 0), (191, 195, 0, 1), (6, 10, 0, 0), (190, 194, 0, 0)],
)
def test_edge_uses_pixel_overlap_at_each_boundary(left, right, left_hits, right_hits):
    """字块进入边缘一个像素时命中，贴着边界但没有进入时放行。"""
    image = np.zeros((60, 200), dtype=np.uint8)
    image[15:27, left:right] = 255

    # 核对边缘宽度和原图中的完整字块框。
    result = image_filters.analyze_edge_text(image)
    assert (result.edge_width, result.left_hits, result.right_hits) == (6, left_hits, right_hits)
    assert result.boxes == ([[left, 15, right - left, 12]] if left_hits or right_hits else [])
    assert result.excluded == should_exclude(image) == bool(left_hits or right_hits)


@pytest.mark.parametrize("collect_all_boxes", [False, True])
def test_single_box_hits_both_edges_once(collect_all_boxes):
    """极窄 ROI 的同一字块同时计入两侧，结果只保存一个完整框。"""
    image = np.zeros((60, 6), dtype=np.uint8)
    image[14:28, 2:5] = 255
    result = image_filters.analyze_edge_text(image, collect_all_boxes=collect_all_boxes)

    assert result.excluded
    assert (result.edge_width, result.left_hits, result.right_hits) == (4, 1, 1)
    assert result.boxes == [[2, 14, 3, 14]]


def test_full_width_rejects_horizontal_bar_before_edge_check():
    """进入边缘区的宽横条按完整宽高比过滤。"""
    image = np.zeros((60, 200), dtype=np.uint8)
    image[15:27, :35] = 255
    result = image_filters.analyze_edge_text(image, belt_y=(10, 40), collect_all_boxes=True)

    assert not result.excluded
    assert (result.left_hits, result.right_hits) == (0, 0)
    assert result.boxes == []


@pytest.mark.parametrize(
    "settings,parameter",
    [
        ({"edge_ratio": 0}, "edge_ratio"),
        ({"edge_ratio": 0.5}, "edge_ratio"),
        ({"belt_y": (-1, 60)}, "belt_y"),
        ({"belt_y": (30, 30)}, "belt_y"),
        ({"belt_y": (10, 61)}, "belt_y"),
    ],
)
def test_standalone_edge_validates_range(settings, parameter):
    image = np.zeros((60, 200), dtype=np.uint8)
    with pytest.raises(ValueError, match=parameter):
        image_filters.analyze_edge_text(image, **settings)


def test_edge_band_reports_original_boxes_and_marks_debug_image(tmp_path):
    """自定义行带只统计带内字块，输出的完整框使用原图坐标。"""
    image = np.zeros((90, 200, 3), dtype=np.uint8)
    image[1:13, 1:5] = 255
    image[30:42, 18:22] = 255
    image[48:60, 178:182] = 255
    expected = [[18, 30, 4, 12], [178, 48, 4, 12]]

    # 两种收集模式返回相同的左右计数。
    first = image_filters.analyze_edge_text(image, edge_ratio=0.1, belt_y=(20, 70))
    all_hits = image_filters.analyze_edge_text(image, edge_ratio=0.1, belt_y=(20, 70), collect_all_boxes=True)
    assert (first.left_hits, first.right_hits) == (all_hits.left_hits, all_hits.right_hits) == (1, 1)
    assert first.boxes == expected[:1]
    assert all_hits.boxes == expected
    assert all_hits.to_dict()["halo"] == 0

    # 输出调试图时保留双侧完整框，并在原图上绘制红色边框。
    debug_path = tmp_path / "edge.png"
    result = image_filters.analyze_edge_text(image, edge_ratio=0.1, belt_y=(20, 70), debug_path=debug_path)
    assert result.boxes == expected
    marked = cv2.imread(str(debug_path))
    assert marked.shape == image.shape
    for box_x, box_y, box_width, box_height in expected:
        assert marked[box_y + box_height - 1, box_x + box_width - 1].tolist() == [0, 0, 255]
