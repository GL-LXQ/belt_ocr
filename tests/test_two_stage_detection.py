"""验证文字组判向、两阶段检测、正向识别和原图坐标。"""

import sys
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
import numpy as np
import pytest

from src.ocr_pipeline.backends.paddle_ocr_backend import PaddleOCRBackend
from src.ocr_pipeline.config import OCRConfig
from src.ocr_pipeline.second_detection_image import prepare_second_detection_image
from src.ocr_pipeline.types import TextOrientationUnknownError


def create_polygon(left, right, top=5, bottom=45):
    """生成指定边界的四边形文字框。"""
    return np.array(
        [[left, top], [right, top], [right, bottom], [left, bottom]],
        dtype=np.float32,
    )


@pytest.fixture
def create_backend(monkeypatch):
    """只模拟 DET 和 REC，保留真实初始化和周期流程。"""
    def build_backend(**parameters):
        # 每个后端使用独立模型实例，分别记录输入和调用次数。
        detection = Mock()
        recognition = Mock()
        recognition.predict.side_effect = lambda **arguments: [
            {
                "rec_text": "1234567A",
                "rec_score": 0.99,
            }
            for image in arguments["input"]
        ]
        constructors = SimpleNamespace(
            TextDetection=Mock(return_value=detection),
            TextRecognition=Mock(return_value=recognition),
        )
        monkeypatch.setitem(sys.modules, "paddleocr", constructors)
        configuration = OCRConfig(**parameters)
        return PaddleOCRBackend(configuration), detection, recognition, constructors

    return build_backend


def create_direction_polygons(direction=0):
    """生成有明显宽度差的三个独立文字组。"""
    widths = [100, 60, 30] if direction == 0 else [30, 60, 100]
    return [
        create_polygon(left, left + width)
        for left, width in zip((60, 220, 380), widths)
    ]


@pytest.mark.parametrize(
    "intervals, initial_count, crop_count",
    [
        ([(10, 40), (30, 60)], 1, 1),
        ([(10, 20), (45, 60)], 1, 1),
        ([(10, 20), (46, 60)], 2, 1),
        ([(10, 20), (320, 340)], 2, 1),
        ([(10, 20), (321, 340)], 2, 2),
        ([(10, 20), (220, 230), (480, 500)], 3, 1),
    ],
)
def test_group_boundaries_and_continuous_merging(
    create_backend, intervals, initial_count, crop_count
):
    backend, *_ = create_backend(det_initial_group_min_width_px=0)
    polygons = [create_polygon(left, right) for left, right in reversed(intervals)]
    plan = backend._plan_detection_crops(polygons, 1100)
    assert len(plan["initial_groups"]) == initial_count
    assert len(plan["crops"]) == crop_count
    assert sorted(
        index for group in plan["crop_groups"] for index in group["first_box_indices"]
    ) == list(range(len(intervals)))


@pytest.mark.parametrize("direction", [0, 180])
@pytest.mark.parametrize("small_group_widths", [(50, 45), (45, 45), (45, 50)])
def test_all_first_passes_precede_rotated_second_pass_and_recognition(create_backend, direction, small_group_widths):
    backend, detection, recognition, constructors = create_backend(image_batch_size=2)
    widths = [120, *small_group_widths]
    if direction == 180:
        widths.reverse()
    first_polygons = [
        create_polygon(left, left + width)
        for left, width in zip((60, 220, 380), widths)
    ]
    second_polygons = [create_polygon(10, 45, 210, 225), create_polygon(60, 90, 225, 240)]
    detection.predict.side_effect = [
        [{"dt_polys": first_polygons}] * 2,
        [{"dt_polys": first_polygons}],
        *[[{"dt_polys": second_polygons}] for image_index in range(3)],
    ]
    images = [
        np.arange(height * 600 * 3, dtype=np.uint8).reshape(height, 600, 3)
        for height in (80, 90, 100)
    ]
    originals = [image.copy() for image in images]
    events = []
    output, cycle_direction = backend.predict_cycle(images, diagnostic_callback=events.append)
    assert cycle_direction == direction

    # 所有首次批次先完成，第二次 DET 逐张接收已矫正方向的实际裁剪。
    calls = detection.predict.call_args_list
    assert [len(call.kwargs["input"]) for call in calls] == [2, 1, 1, 1, 1]
    assert [image.shape for image in calls[0].kwargs["input"]] == [(90, 600, 3)] * 2
    crops = []
    for image, call in zip(images, calls[2:]):
        plan = backend._plan_detection_crops(first_polygons, image.shape[1])
        crop = plan["crops"][0]
        cropped, inverse, preprocessing = prepare_second_detection_image(
            image, first_polygons, crop["crop_x1"], crop["crop_x2"], direction
        )
        np.testing.assert_array_equal(call.kwargs["input"][0], cropped)
        assert cropped.shape[0] % 32 == 0
        assert cropped.shape[1] == crop["crop_x2"] - crop["crop_x1"]
        assert preprocessing["vertical_margin_px"] == 200
        assert not cropped[:preprocessing["top_padding_px"]].any()
        assert not cropped[-preprocessing["bottom_padding_px"]:].any()
        crops.append((cropped, inverse))
    assert [event["stage"] for event in events].index("orientation") < next(
        index for index, event in enumerate(events)
        if event["stage"] == "detection_pass_input" and event["pass_name"] == "second"
    )

    # 原图坐标反向还原，REC 输入直接来自旋转后的局部框且不再旋转。
    recognized_images = [
        image for call in recognition.predict.call_args_list
        for image in call.kwargs["input"]
    ]
    expected_recognition = []
    for image_index, (cropped, inverse) in enumerate(crops):
        expected_regions = []
        for polygon in second_polygons:
            restored = cv2.transform(polygon[None], inverse)[0]
            if direction == 180:
                restored = restored[[2, 3, 0, 1]]
            expected_regions.append((restored, backend._crop_polygon(cropped, polygon)))
        expected_regions.sort(key=lambda region: region[0][0, 1])
        assert [line.bbox for line in output[image_index]] == [
            [*polygon.min(axis=0), *polygon.max(axis=0)]
            for polygon, text_image in expected_regions
        ]
        expected_recognition.extend(
            text_image for polygon, text_image in expected_regions
        )
    for actual, expected in zip(recognized_images, expected_recognition):
        np.testing.assert_array_equal(actual, expected)
    assert len(recognized_images) == 6
    assert recognition.predict.call_count == 2
    constructors.TextDetection.assert_called_once()
    constructors.TextRecognition.assert_called_once()
    for image, original in zip(images, originals):
        np.testing.assert_array_equal(image, original)


@pytest.mark.parametrize(
    "arrangements, selected_index, direction",
    [
        ([([30, 120], [40, 40]), ([120, 30], [40, 40]), ([120, 45, 50], [40, 45, 40])], 2, 0),
        ([([50, 120, 45], [40] * 3), ([120, 120, 45], [40] * 3), ([75, 50], [40] * 2)], 2, 0),
        ([([50, 120, 45], [40] * 3), ([45, 50, 120], [40] * 3)], 1, 180),
        ([([120, 45, 50], [40, 45, 40]), ([45, 45, 120], [40] * 3)], 1, 180),
        (
            [([120, 45, 50], [40] * 3), ([45, 50, 120], [40, 45, 40]), ([45, 50, 120], [40, 42, 40])],
            2,
            180,
        ),
    ],
)
def test_cycle_prefers_three_groups_before_two_group_fallback(create_backend, arrangements, selected_index, direction):
    backend, detection, recognition, _ = create_backend(image_batch_size=2)

    # 为每张图片生成不同组数、宽度和高度的第一次 DET 结果。
    first_results = [
        {
            "dt_polys": [
                create_polygon(60 + group_index * 160, 60 + group_index * 160 + width, 5, 5 + height)
                for group_index, (width, height) in enumerate(zip(widths, heights))
            ],
        }
        for widths, heights in arrangements
    ]
    detection.predict.side_effect = [
        *[first_results[start:start + 2] for start in range(0, len(first_results), 2)],
        *[[{"dt_polys": [create_polygon(10, 40)]}] for image_index in range(len(first_results))],
    ]

    # 周期判向结果来自选中的初步文字组，并保留所有来源图片的输出。
    events = []
    results, cycle_direction = backend.predict_cycle(
        [np.full((80, 600, 3), image_index, dtype=np.uint8) for image_index in range(len(arrangements))],
        diagnostic_callback=events.append,
    )
    orientation = next(event for event in events if event["stage"] == "orientation")
    assert orientation["image_index"] == selected_index
    assert orientation["direction"] == direction
    assert cycle_direction == direction
    assert len(results) == len(arrangements)
    assert all(len(lines) == 1 for lines in results)
    assert recognition.predict.called


@pytest.mark.parametrize("widths", [[], [50], [50, 50], [50, 45], [45, 120, 50], [120, 120, 45], [120, 80, 50, 30]])
def test_unknown_direction_completes_first_passes_but_skips_remaining_models(create_backend, widths):
    backend, detection, recognition, _ = create_backend(image_batch_size=2)
    polygons = [
        create_polygon(20 + group_index * 160, 20 + group_index * 160 + width)
        for group_index, width in enumerate(widths)
    ]
    detection.predict.side_effect = [
        [{"dt_polys": polygons}] * 2, [{"dt_polys": polygons}],
    ]
    with pytest.raises(TextOrientationUnknownError, match="无法确定文字方向"):
        backend.predict_cycle([np.zeros((80, 600, 3), dtype=np.uint8)] * 3)
    assert detection.predict.call_count == 2
    recognition.predict.assert_not_called()


@pytest.mark.parametrize("failed_pass", ["first", "second"])
def test_detection_failure_remains_model_failure(create_backend, failed_pass):
    backend, detection, recognition, _ = create_backend()
    detection.predict.side_effect = (
        [RuntimeError("模型失败")] if failed_pass == "first" else [
            [{"dt_polys": create_direction_polygons()}], RuntimeError("模型失败"),
        ]
    )
    events = []
    with pytest.raises(RuntimeError, match="模型失败"):
        backend.predict_cycle(
            [np.zeros((80, 600, 3), dtype=np.uint8)], diagnostic_callback=events.append
        )
    recognition.predict.assert_not_called()
    timing = next(event for event in events if event["stage"] == "cycle_timing")
    assert timing["failure_stage"] == (
        "第一次 DET" if failed_pass == "first" else "第二次 DET"
    )


def test_cycle_direction_is_not_reused(create_backend):
    backend, detection, recognition, _ = create_backend()
    events = []
    for direction in (0, 180):
        detection.predict.side_effect = [
            [{"dt_polys": create_direction_polygons(direction)}],
            [{"dt_polys": [create_polygon(10, 40)]}],
        ]
        backend.predict_cycle(
            [np.zeros((80, 600, 3), dtype=np.uint8)], diagnostic_callback=events.append
        )
    assert [
        event["direction"] for event in events if event["stage"] == "orientation"
    ] == [
        0,
        180,
    ]
    detection.predict.side_effect = None
    detection.predict.return_value = [{"dt_polys": []}]
    with pytest.raises(TextOrientationUnknownError):
        backend.predict_cycle([np.zeros((80, 600, 3), dtype=np.uint8)])
    assert recognition.predict.call_count == 2


def test_worker_backends_keep_independent_cycle_directions(create_backend):
    first_backend, first_detection, _, _ = create_backend()
    second_backend, second_detection, second_recognition, _ = create_backend()

    # 两个 Worker 后端交替处理不同方向的文字组。
    images = [np.zeros((80, 600, 3), dtype=np.uint8)]
    for backend, detection, expected in [
        (first_backend, first_detection, 0),
        (second_backend, second_detection, 180),
        (first_backend, first_detection, 0),
    ]:
        detection.predict.side_effect = [
            [{"dt_polys": create_direction_polygons(expected)}],
            [{"dt_polys": [create_polygon(10, 40)]}],
        ]
        events = []
        backend.predict_cycle(images, diagnostic_callback=events.append)
        orientation = next(event for event in events if event["stage"] == "orientation")
        assert orientation["direction"] == expected

    # 本轮没有判向依据时，不采用任一后端之前得到的方向。
    second_detection.predict.side_effect = [[{"dt_polys": []}]]
    with pytest.raises(TextOrientationUnknownError):
        second_backend.predict_cycle(images)
    assert second_recognition.predict.call_count == 1


def test_zero_frame_fallback_uses_direction_from_other_frame(create_backend):
    backend, detection, recognition, _ = create_backend()
    detection.predict.side_effect = [
        [{"dt_polys": []}, {"dt_polys": create_direction_polygons()}],
        [{"dt_polys": [create_polygon(10, 40)]}],
        [{"dt_polys": [create_polygon(10, 40)]}],
    ]
    images = [np.zeros((80, 600, 3), dtype=np.uint8)] * 2
    results, direction = backend.predict_cycle(images)
    assert direction == 0
    assert (
        detection.predict.call_args_list[1].kwargs["input"][0].shape == images[0].shape
    )
    assert len(results) == 2
    assert all(len(lines) == 1 for lines in results)


@pytest.mark.parametrize("direction", [0, 180])
@pytest.mark.parametrize("enabled", [True, False])
def test_second_pass_merging_preserves_rec_inputs_coordinates_and_sources(create_backend, direction, enabled):
    merge_configuration = {
        "enabled": enabled,
    }
    backend, detection, recognition, _ = create_backend(second_det_box_merge=merge_configuration)
    polygons = [create_polygon(10, 110, 210, 230), create_polygon(135, 300, 210, 230)]
    detection.predict.side_effect = [
        [{"dt_polys": create_direction_polygons(direction)}],
        [{"dt_polys": polygons}],
    ]
    image = np.arange(80 * 600 * 3, dtype=np.uint8).reshape(80, 600, 3)
    events = []
    results, cycle_direction = backend.predict_cycle([image], diagnostic_callback=events.append)
    assert cycle_direction == direction

    # 实际 REC 输入只包含最终框裁出的图片。
    expected_polygons = [create_polygon(10, 300, 210, 230)] if enabled else polygons
    if not enabled and direction == 180:
        expected_polygons = list(reversed(expected_polygons))
    crop_input = detection.predict.call_args_list[1].kwargs["input"][0]
    rec_inputs = recognition.predict.call_args.kwargs["input"]
    assert len(rec_inputs) == len(expected_polygons)
    assert len(results[0]) == len(expected_polygons)
    for actual, polygon in zip(rec_inputs, expected_polygons):
        np.testing.assert_array_equal(actual, backend._crop_polygon(crop_input, polygon))

    # 原图坐标使用原有逆变换，诊断保留两个碎框的来源。
    merge_event = next(event for event in events if event["stage"] == "second_detection_box_merge")
    assert merge_event["source_box_indices"] == ([[0, 1]] if enabled else [[0], [1]])
    final_event = next(event for event in events if event["stage"] == "detection_final")
    assert final_event["summary"]["second_det_raw_box_count"] == 2
    assert final_event["summary"]["second_det_merged_box_count"] == len(expected_polygons)
    input_event = next(event for event in events if event["stage"] == "detection_pass_input"
                       and event["pass_name"] == "second")
    inverse = np.asarray(input_event["preprocessing"]["inverse_transform"])
    for actual, polygon in zip(final_event["summary"]["final_boxes"], expected_polygons):
        restored = cv2.transform(polygon[None], inverse)[0]
        if direction == 180:
            restored = restored[[2, 3, 0, 1]]
        np.testing.assert_array_equal(actual["polygon"], restored)
        assert actual["source_box_indices"] == ([0, 1] if enabled else [actual["box_index"]])
