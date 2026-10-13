import numpy as np
import pytest

import src.ocr_pipeline.image_filters as image_filters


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
