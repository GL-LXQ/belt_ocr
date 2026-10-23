"""验证两阶段检测的横向聚合、裁剪和周期接口。"""

import sys
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
import numpy as np
import pytest

from src.ocr_pipeline.backends.paddle_ocr_backend import PaddleOCRBackend
from src.ocr_pipeline.config import OCRConfig
from src.ocr_pipeline.types import TextOrientationUnknownError


def create_polygon(left, right, top=5, bottom=20):
    """生成指定边界的四边形文字框。"""
    return np.array(
        [[left, top], [right, top], [right, bottom], [left, bottom]],
        dtype=np.float32,
    )


@pytest.fixture
def create_backend(monkeypatch):
    """构造使用模拟模型的正式后端并保留每次模型调用。"""
    detection = Mock()
    orientation = Mock()
    recognition = Mock()
    orientation.predict.side_effect = lambda **arguments: [
        {
            "label_names": ["0_degree"],
            "scores": [0.99],
        }
        for image in arguments["input"]
    ]
    recognition.predict.side_effect = lambda **arguments: [
        {
            "rec_text": "12345678",
            "rec_score": 0.99,
        }
        for image in arguments["input"]
    ]

    # 模拟模型构造，仍执行真实后端初始化和完整周期入口。
    constructors = SimpleNamespace(
        TextDetection=Mock(return_value=detection),
        TextLineOrientationClassification=Mock(return_value=orientation),
        TextRecognition=Mock(return_value=recognition),
    )
    monkeypatch.setitem(sys.modules, "paddleocr", constructors)

    def build_backend(**parameters):
        configuration = OCRConfig(two_stage_det_enabled=True, **parameters)
        backend = PaddleOCRBackend(configuration)
        return backend, detection, orientation, recognition, constructors

    return build_backend


@pytest.mark.parametrize(
    "intervals, initial_count, crop_count",
    [
        ([(10, 40), (30, 60)], 1, 1),
        ([(10, 20), (45, 60)], 1, 1),
        ([(10, 20), (46, 60)], 2, 1),
        ([(10, 20), (320, 340)], 2, 1),
        ([(10, 20), (321, 340)], 2, 2),
        ([(10, 20), (220, 230), (480, 500)], 3, 1),
        ([(10, 20), (321, 340), (641, 660), (961, 980)], 4, 4),
    ],
)
def test_group_boundaries_and_continuous_merging(
    create_backend, intervals, initial_count, crop_count
):
    backend, *_ = create_backend()
    polygons = [create_polygon(left, right) for left, right in reversed(intervals)]
    plan = backend._plan_detection_crops(polygons, 1100)

    assert len(plan["initial_groups"]) == initial_count
    assert len(plan["crop_groups"]) == crop_count
    assert len(plan["crops"]) == crop_count
    assert sorted(
        index for group in plan["crop_groups"] for index in group["first_box_indices"]
    ) == list(range(len(intervals)))


@pytest.mark.parametrize(
    "polygons, expected_ranges, fallback",
    [
        ([], [(0, 1000)], True),
        ([create_polygon(0.5, 10.5)], [(0, 51)], False),
        ([create_polygon(990.5, 999.5)], [(950, 1000)], False),
        ([create_polygon(100.5, 200.5)], [(60, 241)], False),
        ([create_polygon(100, 110), create_polygon(115, 125)], [(60, 165)], False),
        ([create_polygon(100, 200, 5, 80)], [(60, 240)], False),
    ],
)
def test_crop_margin_bounds_and_first_detection_shapes(
    create_backend, polygons, expected_ranges, fallback
):
    backend, *_ = create_backend()
    plan = backend._plan_detection_crops(polygons, 1000)

    actual_ranges = [(crop["crop_x1"], crop["crop_x2"]) for crop in plan["crops"]]
    assert actual_ranges == expected_ranges
    assert plan["full_image_fallback"] is fallback
    assert bool(plan["fallback_reason"]) is fallback


def test_outside_detection_box_raises_instead_of_empty_crop(create_backend):
    backend, *_ = create_backend()
    with pytest.raises(RuntimeError, match="有效横向裁剪区域"):
        backend._plan_detection_crops([create_polygon(1100, 1200)], 1000)


def test_final_boxes_reuse_initial_groups_and_keep_unmatched_boxes(create_backend):
    # 两个初步组会合并到一个 300px 裁剪组，最终框包含跨组和无重叠情况。
    backend, detection, orientation, recognition, _ = create_backend()
    initial_polygons = [create_polygon(100, 180), create_polygon(240, 310)]
    final_polygons = [
        create_polygon(110, 170, 5, 15),
        create_polygon(150, 270, 30, 40),
        create_polygon(110, 170, 60, 70),
        create_polygon(170, 300, 10, 30),
        create_polygon(250, 300, 50, 60),
        create_polygon(195, 225, 80, 88),
        create_polygon(200, 230, 100, 115),
    ]
    crop_polygons = [polygon - np.array([60, 0]) for polygon in final_polygons]
    detection.predict.side_effect = [
        [{"dt_polys": initial_polygons}],
        [{"dt_polys": crop_polygons}],
    ]
    image = np.zeros((140, 500, 3), dtype=np.uint8)
    regions = backend._detect_two_stage_regions([image], 0, None)

    # 最终框按最大重叠归组，等长重叠归左组，未匹配框仍保留。
    expected_groups = [0, 0, 0, 1, 1, None, None]
    for polygon, expected_group in zip(final_polygons, expected_groups):
        region = next(region for region in regions if np.array_equal(region.polygon, polygon))
        assert region.initial_group_index == expected_group
    assert detection.predict.call_count == 2
    assert detection.predict.call_args.kwargs["input"][0].shape == (140, 290, 3)

    # 首选两个多行长组，再使用兜底组，不能把七行当作同一文字组。
    candidates = backend._select_orientation_regions(regions)
    for candidate, polygon in zip(candidates[:3], [final_polygons[3], final_polygons[1], final_polygons[6]]):
        np.testing.assert_array_equal(candidate.polygon, polygon)
    assert len({id(region) for region in candidates}) == 7
    orientation.predict.assert_not_called()
    recognition.predict.assert_not_called()


def test_empty_first_detection_groups_final_boxes_with_existing_gap(create_backend, monkeypatch):
    # 第一次检测零框时保留整图，最终框按同一横向间距规则兜底。
    backend, detection, orientation, recognition, _ = create_backend()
    detect_polygons = Mock(wraps=backend._detect_polygons)
    monkeypatch.setattr(backend, "_detect_polygons", detect_polygons)
    final_polygons = [
        create_polygon(10, 60, 10, 20),
        create_polygon(10, 60, 30, 50),
        create_polygon(150, 190, 10, 20),
    ]
    detection.predict.side_effect = [
        [{"dt_polys": []}],
        [{"dt_polys": final_polygons}],
    ]
    events = []
    backend.predict_cycle(
        [np.zeros((80, 240, 3), dtype=np.uint8)], classification_callback=events.append
    )
    selected = next(event["regions"] for event in events if event["stage"] == "classification_input")
    np.testing.assert_array_equal(selected[0].polygon, final_polygons[1])
    np.testing.assert_array_equal(selected[1].polygon, final_polygons[2])
    assert {event["stage"] for event in events} == {
        "classification_input", "classification", "orientation",
    }
    assert orientation.predict.call_count == recognition.predict.call_count == 1
    assert all(
        call.kwargs["diagnostic_callback"] is None and call.kwargs["timing"] is None
        for call in detect_polygons.call_args_list
    )


def test_disabled_two_stage_detection_preserves_calls_and_results(create_backend):
    backend, detection, orientation, recognition, _ = create_backend()
    backend._two_stage_det_enabled = False
    polygons = [create_polygon(5, 30), create_polygon(40, 70)]
    detection.predict.return_value = [{"dt_polys": polygons}] * 2
    images = [np.zeros((40, width, 3), dtype=np.uint8) for width in (100, 200)]

    results = backend.predict_cycle(images)

    detection.predict.assert_called_once()
    assert [image.shape for image in detection.predict.call_args.kwargs["input"]] == [
        (40, 200, 3), (40, 200, 3),
    ]
    assert orientation.predict.call_count == recognition.predict.call_count == 1
    assert [[line.bbox for line in lines] for lines in results] == [
        [[5, 5, 30, 20], [40, 5, 70, 20]],
        [[5, 5, 30, 20], [40, 5, 70, 20]],
    ]


@pytest.mark.parametrize("direction", [0, 180])
def test_two_stage_cycle_preserves_pixels_mapping_batches_and_final_regions(
    create_backend,
    direction,
):
    backend, detection, orientation, recognition, constructors = create_backend(
        image_batch_size=2
    )
    orientation.predict.side_effect = lambda **arguments: [
        {
            "label_names": [f"{direction}_degree"],
            "scores": [0.99],
        }
        for image in arguments["input"]
    ]
    first_polygons = [create_polygon(left, left + 20) for left in (100, 500, 900, 1300)]
    second_polygons = [create_polygon(10, 30), create_polygon(40, 60, 30, 45)]
    detection.predict.side_effect = [
        [{"dt_polys": first_polygons}, {"dt_polys": []}],
        *[[{"dt_polys": second_polygons}] for index in range(5)],
        [{"dt_polys": [create_polygon(700, 720)]}],
        [{"dt_polys": second_polygons}],
    ]
    images = [
        np.arange(height * width * 3, dtype=np.uint8).reshape(height, width, 3)
        for height, width in ((60, 1800), (70, 2100), (80, 1500))
    ]
    originals = [image.copy() for image in images]
    events = []

    results = backend.predict_cycle(images, diagnostic_callback=events.append)

    # 首次仍按原批大小补边，第二次各裁剪图独立检测。
    calls = detection.predict.call_args_list
    assert len(calls) == 8
    assert [image.shape for image in calls[0].kwargs["input"]] == [(70, 2100, 3)] * 2
    assert len(calls[6].kwargs["input"]) == 1
    for call, left in zip(calls[1:5], (60, 460, 860, 1260)):
        assert len(call.kwargs["input"]) == 1
        np.testing.assert_array_equal(
            call.kwargs["input"][0], images[0][:, left:left + 100]
        )
    np.testing.assert_array_equal(calls[5].kwargs["input"][0], images[1])
    np.testing.assert_array_equal(calls[7].kwargs["input"][0], images[2][:, 660:760])
    constructors.TextDetection.assert_called_once()
    assert all(call.kwargs["thresh"] == 0.25 for call in calls)

    # 最终坐标回到各自原图，多个裁剪区域按原有框顺序汇总。
    expected_polygons = [
        backend._sort_polygons([
            polygon + np.array([left, 0], dtype=np.float32)
            for left in (60, 460, 860, 1260)
            for polygon in second_polygons
        ]),
        second_polygons,
        [polygon + [660, 0] for polygon in second_polygons],
    ]
    for result, polygons in zip(results, expected_polygons):
        assert [line.bbox for line in result] == [
            [*polygon.min(axis=0).tolist(), *polygon.max(axis=0).tolist()]
            for polygon in polygons
        ]

    # CLS 与 REC 只收到第二次检测生成的真实文字裁剪图。
    selected = next(
        event["regions"] for event in events if event["stage"] == "classification_input"
    )
    for actual, region in zip(orientation.predict.call_args.kwargs["input"], selected):
        expected = backend._crop_polygon(images[region.image_index], region.polygon)
        np.testing.assert_array_equal(actual, expected)
    recognized_images = [
        image
        for call in recognition.predict.call_args_list
        for image in call.kwargs["input"]
    ]
    expected_images = [
        backend._crop_polygon(image, polygon)
        for image, polygons in zip(images, expected_polygons)
        for polygon in polygons
    ]
    for actual, expected in zip(recognized_images, expected_images):
        if direction == 180:
            expected = cv2.rotate(expected, cv2.ROTATE_180)
        np.testing.assert_array_equal(actual, expected)
    assert len(recognized_images) == 12
    assert recognition.predict.call_count == 2

    # 诊断保留完整图兜底、多区域来源和跨批次的全周期图片编号。
    plans = [event for event in events if event["stage"] == "detection_crop_plan"]
    assert [event["image_index"] for event in plans] == [0, 1, 2]
    assert [len(event["plan"]["crops"]) for event in plans] == [4, 1, 1]
    assert plans[1]["plan"]["full_image_fallback"]
    first_crops = plans[0]["plan"]["crops"]
    assert all(
        following["crop_x1"] - current["crop_x2"] > 220
        for current, following in zip(first_crops, first_crops[1:])
    )
    for actual, original in zip(images, originals):
        np.testing.assert_array_equal(actual, original)


@pytest.mark.parametrize(
    "failure", [RuntimeError("模型失败"), "invalid_box", "wrong_count"]
)
def test_second_detection_errors_propagate_and_skip_classification(
    create_backend,
    failure,
):
    backend, detection, orientation, recognition, _ = create_backend()
    second_result = failure
    if failure == "invalid_box":
        second_result = [{"dt_polys": [[[1, float("nan")]]]}]
    elif failure == "wrong_count":
        second_result = []
    detection.predict.side_effect = [
        [{"dt_polys": [create_polygon(100, 120)]}], second_result,
    ]
    events = []

    with pytest.raises(RuntimeError):
        backend.predict_cycle(
            [np.zeros((60, 200, 3), dtype=np.uint8)], diagnostic_callback=events.append
        )

    assert not orientation.predict.called
    assert not recognition.predict.called
    failed = [
        event for event in events
        if event["stage"] == "detection_pass" and event["status"] == "failed"
    ]
    assert len(failed) == 1
    assert failed[0]["pass_name"] == "second"


def test_second_zero_boxes_preserves_orientation_review(create_backend):
    backend, detection, orientation, recognition, _ = create_backend()
    detection.predict.side_effect = [
        [{"dt_polys": [create_polygon(100, 120)]}], [{"dt_polys": []}],
    ]
    with pytest.raises(TextOrientationUnknownError, match="无法确定文字方向"):
        backend.predict_cycle([np.zeros((60, 200, 3), dtype=np.uint8)])
    assert detection.predict.call_count == 2
    assert not orientation.predict.called
    assert not recognition.predict.called
