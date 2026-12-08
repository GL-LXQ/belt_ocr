"""验证文字组判向、两阶段检测、正向识别和原图坐标。"""

import sys
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
import numpy as np
import pytest

from src.debug.cycle_debug_collectors import build_worker_cycle_diagnostics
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
    backend, detection, recognition, constructors = create_backend(image_batch_size=3)
    widths = [120, *small_group_widths]
    if direction == 180:
        widths.reverse()
    first_polygons = [
        create_polygon(left, left + width)
        for left, width in zip((60, 220, 380), widths)
    ]
    second_polygons = [create_polygon(10, 45, 210, 225), create_polygon(60, 90, 225, 240)]
    detection.predict.side_effect = [
        [{"dt_polys": first_polygons}] * 3,
        [{"dt_polys": first_polygons}],
        *[[{"dt_polys": second_polygons}] for image_index in range(4)],
    ]
    images = [
        np.arange(height * 600 * 3, dtype=np.uint8).reshape(height, 600, 3)
        for height in (80, 90, 100, 110)
    ]
    originals = [image.copy() for image in images]
    events = []
    output = backend.predict_cycle(images, diagnostic_callback=events.append)

    # 两批一检先完成，再逐张二检，包括首批三张同结构的裁剪。
    calls = detection.predict.call_args_list
    assert [len(call.kwargs["input"]) for call in calls] == [3, 1, 1, 1, 1, 1]
    assert [image.shape for image in calls[0].kwargs["input"]] == [(100, 600, 3)] * 3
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
    assert len(recognized_images) == 8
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
        *[[{"dt_polys": [create_polygon(10, 50)]}] for image_index in range(len(first_results))],
    ]

    # 周期判向结果来自选中的初步文字组，并保留所有来源图片的输出。
    events = []
    results = backend.predict_cycle(
        [np.full((80, 600, 3), image_index, dtype=np.uint8) for image_index in range(len(arrangements))],
        diagnostic_callback=events.append,
    )
    orientation = next(event for event in events if event["stage"] == "orientation")
    assert orientation["image_index"] == selected_index
    assert orientation["direction"] == direction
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


def test_rescan_reuses_first_boxes_for_second_detection_without_zero_box_fallback(create_backend):
    backend, detection, recognition, _ = create_backend()
    first_polygon = create_polygon(40, 100)
    detection.predict.side_effect = [
        [{"dt_polys": []}, {"dt_polys": [first_polygon]}],
        [{"dt_polys": [create_polygon(25, 65, 210, 230)]}],
    ]
    images = [np.zeros((80, 300, 3), dtype=np.uint8) for _ in range(2)]
    detected = backend.detect_rescan_batch(images)
    assert detected[0][0] == [] and detected[0][1]["crops"] == []

    # 一检只有一个文字组也可离线二检，未出框帧保持空结果。
    result = backend.recognize_rescan_batch(images, detected)
    assert result[0] == []
    assert [line.text for line in result[1]] == ["1234567A"]
    assert [len(call.kwargs["input"]) for call in detection.predict.call_args_list] == [2, 1]
    recognition.predict.assert_called_once()


@pytest.mark.parametrize(
    "width, first_boxes, group_bounds, crop_bounds",
    [
        pytest.param(
            1280, [(37, 80), (500, 560)], [(37, 80), (500, 560)], [], id="left-edge",
        ),
        pytest.param(
            1280, [(500, 560), (1195, 1243)], [(500, 560), (1195, 1243)], [], id="right-edge",
        ),
        pytest.param(
            1280, [(38, 90), (1194, 1242)], [(38, 90), (1194, 1242)], [(0, 130), (1154, 1280)],
            id="exact-boundaries",
        ),
        pytest.param(1280, [(70, 120, 0, 40)], [(70, 120)], [(30, 160)], id="crop-margin"),
        pytest.param(
            1280, [(1, 8), (500, 560), (1245, 1275, 5, 15)], [(500, 560)], [(460, 600)],
            id="edge-noise",
        ),
        pytest.param(100, [(3, 43)], [(3, 43)], [], id="minimum-edge-width"),
    ],
)
def test_rescan_screens_unexpanded_valid_group_bounds(create_backend, width, first_boxes, group_bounds, crop_bounds):
    backend, detection, recognition, _ = create_backend()
    second_result = [{"dt_polys": [create_polygon(25, 65, 210, 230)]}]
    detection.predict.side_effect = [
        [{"dt_polys": [create_polygon(*box) for box in first_boxes]}],
        *[second_result for _ in crop_bounds],
    ]
    images = [np.zeros((80, width, 3), dtype=np.uint8)]

    plans = backend.detect_rescan_batch(images)
    _, plan = plans[0]
    assert [(group["x_min"], group["x_max"]) for group in plan["initial_groups"]] == group_bounds
    assert [(crop["crop_x1"], crop["crop_x2"]) for crop in plan["crops"]] == crop_bounds

    # 贴边帧连同同帧的居中文字组一起跳过二检及 REC。
    result, = backend.recognize_rescan_batch(images, plans)
    assert [line.text for line in result] == ["1234567A"] * len(crop_bounds)
    assert detection.predict.call_count == 1 + len(crop_bounds)
    if crop_bounds:
        recognition.predict.assert_called_once()
    else:
        recognition.predict.assert_not_called()


def test_rescan_screens_using_frame_width_before_batch_padding(create_backend):
    backend, detection, recognition, _ = create_backend()
    detection.predict.side_effect = [
        [{"dt_polys": [create_polygon(350, 410)]}, {"dt_polys": [create_polygon(350, 410)]}],
        [{"dt_polys": [create_polygon(25, 65, 210, 230)]}],
    ]
    images = [np.zeros((80, width, 3), dtype=np.uint8) for width in (300, 1280)]

    # 相同坐标在窄图属于右侧补区，在宽图属于有效画面。
    plans = backend.detect_rescan_batch(images)
    first_inputs = detection.predict.call_args.kwargs["input"]
    assert [image.shape[1] for image in first_inputs] == [1280, 1280]
    assert [len(plan["crops"]) for _, plan in plans] == [0, 1]

    narrow_result, wide_result = backend.recognize_rescan_batch(images, plans)
    assert narrow_result == []
    assert [line.text for line in wide_result] == ["1234567A"]
    assert detection.predict.call_count == 2
    recognition.predict.assert_called_once()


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


def test_first_pass_rejects_non_finite_coordinates(create_backend):
    backend, detection, recognition, _ = create_backend()
    polygons = create_direction_polygons()
    polygons[0][0, 0] = np.nan
    detection.predict.return_value = [{"dt_polys": polygons}]

    with pytest.raises(RuntimeError, match="PaddleOCR 检测框格式错误"):
        backend.predict_cycle([np.zeros((80, 600, 3), dtype=np.uint8)])

    detection.predict.assert_called_once()
    recognition.predict.assert_not_called()


def test_cycle_direction_is_not_reused(create_backend):
    backend, detection, recognition, _ = create_backend()
    events = []
    for direction in (0, 180):
        detection.predict.side_effect = [
            [{"dt_polys": create_direction_polygons(direction)}],
            [{"dt_polys": [create_polygon(10, 50)]}],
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
            [{"dt_polys": [create_polygon(10, 50)]}],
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
    # 在线一检仍使用贴边组判向，并保留其二检裁剪。
    first_polygons = [create_polygon(3, 103), *create_direction_polygons()[1:]]
    detection.predict.side_effect = [
        [{"dt_polys": []}, {"dt_polys": first_polygons}],
        [{"dt_polys": [create_polygon(10, 50)]}],
        [{"dt_polys": [create_polygon(10, 50)]}],
    ]
    images = [np.zeros((80, 600, 3), dtype=np.uint8)] * 2
    results = backend.predict_cycle(images)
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
    results = backend.predict_cycle([image], diagnostic_callback=events.append)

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


@pytest.mark.parametrize(
    "parameters,max_height",
    [({}, 30), ({"second_det_max_height_width_ratio": 1.2}, 24)],
    ids=["legacy", "configured"],
)
def test_second_pass_filters_by_local_axis_aligned_ratio_before_cropping(
    create_backend, monkeypatch, parameters, max_height
):
    # 保留边界框和外接框合格的斜框，跳过超限框和无宽度框。
    backend, detection, recognition, _ = create_backend(second_det_box_merge={"enabled": False}, **parameters)
    tall = create_polygon(55, 75, 201, 201 + max_height + 1)
    boundary = create_polygon(10, 30, 205, 205 + max_height)
    below_threshold = create_polygon(155, 175, 233, 233 + max_height - 1)
    zero_width = create_polygon(82, 82, 201, 228)
    tilted = np.array([[130, 206], [142, 218], [102, 258], [90, 246]], dtype=np.float32)
    detection.predict.side_effect = [
        [{"dt_polys": create_direction_polygons()}],
        [{"dt_polys": [tall, boundary, zero_width, tilted, below_threshold]}],
    ]
    crop_polygon = Mock(wraps=backend._crop_polygon)
    monkeypatch.setattr(backend, "_crop_polygon", crop_polygon)
    events = []
    results = backend.predict_cycle([np.zeros((80, 600, 3), dtype=np.uint8)], diagnostic_callback=events.append)

    # 只有高宽比合格的框进入裁剪和 REC。
    assert crop_polygon.call_count == 3
    np.testing.assert_array_equal(crop_polygon.call_args_list[0].args[1], boundary)
    np.testing.assert_array_equal(crop_polygon.call_args_list[1].args[1], tilted)
    np.testing.assert_array_equal(crop_polygon.call_args_list[2].args[1], below_threshold)
    assert len(recognition.predict.call_args.kwargs["input"]) == len(results[0]) == 3

    # 比较合并后总框数、超限框记录和实际识别行号。
    final = next(event["summary"] for event in events if event["stage"] == "detection_final")
    assert final["second_det_merged_box_count"] == 5
    assert final["skipped_boxes"] == [{"crop_index": 0, "polygon": tall.tolist(), "ratio": (max_height + 1) / 20}]
    assert [box["line_index"] for box in final["final_boxes"]] == [0, 1, 2]


@pytest.mark.parametrize("merge_enabled", [True, False])
def test_second_pass_discards_degenerate_regions_before_cropping_and_diagnostics(
    create_backend, monkeypatch, merge_enabled,
):
    backend, detection, recognition, _ = create_backend(second_det_box_merge={"enabled": merge_enabled})
    valid = create_polygon(10, 30, 205, 235)
    finite_polygons = [
        valid,
        create_polygon(32, 32, 205, 235),
        create_polygon(34, 65, 300, 300),
        create_polygon(68, 68, 215, 215),
        create_polygon(70, 70, 215, 215),
        np.array([[73, 209], [75, 211], [80, 216], [83, 219]], dtype=np.float32),
        np.array([[89, 205], [112, 205], [112, 235], [112, 235]], dtype=np.float32),
    ]
    detection.predict.side_effect = [
        [{"dt_polys": create_direction_polygons()}],
        [{"dt_polys": [*finite_polygons, create_polygon(np.nan, 100), create_polygon(101, np.inf)]}],
    ]
    crop_polygon = Mock(wraps=backend._crop_polygon)
    monkeypatch.setattr(backend, "_crop_polygon", crop_polygon)
    image = np.zeros((80, 600, 3), dtype=np.uint8)
    events = []

    results = backend.predict_cycle([image], diagnostic_callback=events.append)

    # 高宽比恰好为 1.5 的正常框仍进入裁剪和识别。
    crop_polygon.assert_called_once()
    np.testing.assert_array_equal(crop_polygon.call_args.args[1], valid)
    assert len(recognition.predict.call_args.kwargs["input"]) == len(results[0]) == 1

    # 诊断保留有限的原始框，汇总时只还原有效文字框。
    merge = next(event for event in events if event["stage"] == "second_detection_box_merge")
    assert len(merge["raw_polygons"]) == len(finite_polygons)
    assert all(np.isfinite(polygon).all() for polygon in merge["raw_polygons"])
    diagnostics = build_worker_cycle_diagnostics(["frame-1"], [(image, {})], events)
    frame = diagnostics["per_frame_detection"]["frame-1"]
    second_pass = next(
        event for event in events if event["stage"] == "detection_pass" and event["pass_name"] == "second"
    )
    inverse = np.asarray(second_pass["preprocessing"]["inverse_transform"])
    np.testing.assert_array_equal(
        frame["second_raw_polygons"],
        [cv2.transform(polygon[None], inverse)[0] for polygon in finite_polygons],
    )
    assert len(frame["second_boxes"]) == 1
    assert frame["second_merge_sources"] == frame["second_skipped_boxes"] == []


@pytest.mark.parametrize("merge_enabled", [True, False])
def test_second_pass_ratio_filter_runs_after_fragment_merge(create_backend, merge_enabled):
    # 两个碎片单独超限，合并后宽度足够。
    backend, detection, recognition, _ = create_backend(second_det_box_merge={"enabled": merge_enabled})
    fragments = [create_polygon(10, 22, 210, 232), create_polygon(24, 36, 210, 232)]
    detection.predict.side_effect = [
        [{"dt_polys": create_direction_polygons()}],
        [{"dt_polys": fragments}],
    ]
    events = []
    results = backend.predict_cycle([np.zeros((80, 600, 3), dtype=np.uint8)], diagnostic_callback=events.append)

    # 合并开启时只识别整行，关闭时两框均不进入 REC。
    final = next(event["summary"] for event in events if event["stage"] == "detection_final")
    if merge_enabled:
        assert len(results[0]) == 1
        assert final["second_det_merged_box_count"] == 1
        assert final["final_boxes"][0]["source_box_indices"] == [0, 1]
        assert final["skipped_boxes"] == []
        recognition.predict.assert_called_once()
    else:
        assert results == [[]]
        assert final["second_det_merged_box_count"] == 2
        assert final["final_boxes"] == []
        assert len(final["skipped_boxes"]) == 2
        recognition.predict.assert_not_called()


def test_second_pass_ratio_filter_marks_merged_box_that_remains_tall(create_backend):
    # 两个窄框真实合并，但合并后的高宽比仍超限。
    backend, detection, recognition, _ = create_backend(second_det_box_merge={"enabled": True})
    fragments = [create_polygon(10, 16, 210, 240), create_polygon(18, 24, 210, 240)]
    detection.predict.side_effect = [
        [{"dt_polys": create_direction_polygons()}],
        [{"dt_polys": fragments}],
    ]
    events = []
    results = backend.predict_cycle([np.zeros((80, 600, 3), dtype=np.uint8)], diagnostic_callback=events.append)

    # 记录合并前的两个碎片及合并后跳过的外接框。
    merge = next(event for event in events if event["stage"] == "second_detection_box_merge")
    assert merge["source_box_indices"] == [[0, 1]]
    final = next(event["summary"] for event in events if event["stage"] == "detection_final")
    assert final["second_det_merged_box_count"] == 1
    assert final["skipped_boxes"] == [{
        "crop_index": 0,
        "polygon": create_polygon(10, 24, 210, 240).tolist(),
        "ratio": 30 / 14,
    }]
    assert final["final_boxes"] == []

    # 超限框没有正式 REC 行号，也未调用 REC 模型。
    assert results == [[]]
    recognition.predict.assert_not_called()


@pytest.mark.parametrize("direction", [0, 180])
@pytest.mark.parametrize("split_enabled", [False, True])
@pytest.mark.parametrize("merge_enabled", [False, True])
def test_second_pass_splits_rows_before_merge_and_ratio_filter(create_backend, direction, split_enabled, merge_enabled):
    backend, detection, recognition, _ = create_backend(
        second_det_box_split={"enabled": split_enabled},
        second_det_box_merge={"enabled": merge_enabled},
        second_det_max_height_width_ratio=1.2,
    )
    first_polygons = create_direction_polygons(direction)
    glued = create_polygon(30, 64, 201, 248)
    right_boxes = [create_polygon(68, 107, 203, 221), create_polygon(68, 107, 229, 247)]
    raw_polygons = [glued, *right_boxes]
    detection.predict.side_effect = [[{"dt_polys": first_polygons}], [{"dt_polys": raw_polygons}]]

    # 在原图上填入两行亮字，左右各一段，令二检图中内容始终正向。
    image = np.zeros((80, 600, 3), dtype=np.uint8)
    crop = backend._plan_detection_crops(first_polygons, image.shape[1])["crops"][0]
    _, inverse, _ = prepare_second_detection_image(image, first_polygons, crop["crop_x1"], crop["crop_x2"], direction)
    for x_start, x_end, y_start, y_end, intensity in (
        (32, 62, 205, 219, 160),
        (32, 62, 231, 245, 120),
        (70, 105, 205, 219, 210),
        (70, 105, 231, 245, 90),
    ):
        band = create_polygon(x_start, x_end, y_start, y_end)
        original_band = cv2.transform(band[None], inverse)[0].astype(np.int32)
        cv2.fillConvexPoly(image, original_band, (intensity,) * 3)

    events = []
    results = backend.predict_cycle([image], diagnostic_callback=events.append)
    split_event = next(event for event in events if event["stage"] == "second_detection_box_split")
    merge_event = next(event for event in events if event["stage"] == "second_detection_box_merge")
    final_event = next(event for event in events if event["stage"] == "detection_final")
    assert events.index(split_event) < events.index(merge_event) < events.index(final_event)

    # 拆分前左框同时命中两侧独立行，拆分后才有唯一同行搭档。
    left_boxes = [create_polygon(30, 64, 202, 222), create_polygon(30, 64, 228, 248)]
    split_polygons = [*left_boxes, *right_boxes] if split_enabled else raw_polygons
    np.testing.assert_array_equal(split_event["raw_polygons"], raw_polygons)
    np.testing.assert_array_equal(split_event["polygons"], split_polygons)
    assert split_event["source_box_indices"] == ([0, 0, 1, 2] if split_enabled else [0, 1, 2])
    assert split_event["split_box_count"] == int(split_enabled)
    assert split_event["trimmed_box_count"] == 0
    assert split_event["trimmed_source_box_indices"] == []
    np.testing.assert_array_equal(merge_event["raw_polygons"], split_polygons)
    if split_enabled and merge_enabled:
        merge_sources = [[0, 2], [1, 3]]
        merged_polygons = [create_polygon(30, 107, 202, 222), create_polygon(30, 107, 228, 248)]
        output_indices = [0, 1]
    else:
        merge_sources = [[index] for index in range(len(split_polygons))]
        merged_polygons = split_polygons
        output_indices = [0, 2, 1, 3] if split_enabled else [1, 2]
    assert merge_event["source_box_indices"] == merge_sources
    np.testing.assert_array_equal(merge_event["polygons"], merged_polygons)

    # 粘连框仅在拆分关闭时比例超限，送入 REC 的切图保持正向。
    summary = final_event["summary"]
    assert summary["second_det_raw_box_count"] == len(raw_polygons)
    assert summary["second_det_split_box_count"] == len(split_polygons)
    assert summary["second_det_merged_box_count"] == len(merged_polygons)
    assert summary["box_count"] == len(output_indices)
    skipped = {"crop_index": 0, "polygon": glued.tolist(), "ratio": 47 / 34}
    assert summary["skipped_boxes"] == ([] if split_enabled else [skipped])
    if direction == 180:
        output_indices.reverse()
    rec_inputs = recognition.predict.call_args.kwargs["input"]
    assert len(rec_inputs) == len(results[0]) == len(output_indices)
    assert [box["box_index"] for box in summary["final_boxes"]] == output_indices
    crop_input = detection.predict.call_args_list[1].kwargs["input"][0]
    for record, line, rec_input, index in zip(summary["final_boxes"], results[0], rec_inputs, output_indices):
        polygon = merged_polygons[index]
        np.testing.assert_array_equal(rec_input, backend._crop_polygon(crop_input, polygon))
        restored = cv2.transform(polygon[None], inverse)[0]
        if direction == 180:
            restored = restored[[2, 3, 0, 1]]
        np.testing.assert_array_equal(record["polygon"], restored)
        assert line.bbox == [*restored.min(axis=0), *restored.max(axis=0)]
        assert record["source_box_indices"] == merge_sources[index]

    # 周期诊断为拆分、合并和比例跳过还原二检逆变换与 ROI 元数据。
    metadata = {
        "scale_x": 2.0,
        "scale_y": 2.0,
        "off_x": 1.0,
        "off_y": 7.0,
        "output_scale_x": 1.5,
        "output_scale_y": 2.0,
    }

    def restore_for_report(polygon):
        restored = cv2.transform(polygon[None], inverse)[0]
        roi_points = np.round(restored / 2.0) + [1, 7]
        return np.round(roi_points * [1.5, 2.0]).astype(int).tolist()

    diagnostics = build_worker_cycle_diagnostics(["frame-1"], [(image, metadata)], events)
    frame = diagnostics["per_frame_detection"]["frame-1"]
    assert frame["second_raw_polygons"] == [restore_for_report(polygon) for polygon in raw_polygons]
    assert len(frame["second_boxes"]) == summary["box_count"]
    expected_merge_sources = [
        restore_for_report(split_polygons[index])
        for members in merge_sources
        if len(members) > 1
        for index in members
    ]
    np.testing.assert_array_equal(frame["second_merge_sources"], expected_merge_sources)
    if split_enabled:
        assert frame["second_split_changes"] == [{
            "kind": "split",
            "source_polygon": restore_for_report(glued),
            "output_polygons": [restore_for_report(polygon) for polygon in left_boxes],
        }]
        assert frame["second_skipped_boxes"] == []
    else:
        assert frame["second_split_changes"] == []
        assert frame["second_skipped_boxes"] == [{
            "polygon": restore_for_report(glued),
            "ratio": round(47 / 34, 2),
        }]


def test_second_pass_marks_trimmed_sources_in_diagnostics(create_backend):
    backend, detection, *_ = create_backend()
    glued = create_polygon(30, 64, 201, 248)
    single = create_polygon(120, 160, 215, 235)
    detection.predict.side_effect = [
        [{"dt_polys": create_direction_polygons()}],
        [{"dt_polys": [glued, single]}],
    ]

    # 二检输入在左侧补偿 20px、顶部补偿 198px 后，粘连框内是残行和完整行。
    image = np.zeros((80, 600, 3), dtype=np.uint8)
    image[8:16, 52:83] = 150
    image[29:45, 52:83] = 160
    image[20:34, 142:179] = 100
    events = []
    backend.predict_cycle([image], diagnostic_callback=events.append)

    # 同为一进一出，只有实际削边的框具备削边来源索引。
    split_event = next(event for event in events if event["stage"] == "second_detection_box_split")
    assert split_event["source_box_indices"] == [0, 1]
    assert split_event["split_box_count"] == 0
    assert split_event["trimmed_box_count"] == 1
    assert split_event["trimmed_source_box_indices"] == [0]
    np.testing.assert_array_equal(split_event["polygons"][0], create_polygon(30, 64, 224, 245))
    np.testing.assert_array_equal(split_event["polygons"][1], single)
