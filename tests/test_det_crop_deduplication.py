"""验证正式两阶段 DET 的批内裁剪去重和诊断归属。"""

from itertools import chain, repeat

import numpy as np
import pytest
from pydantic import ValidationError

from src.ocr_pipeline.config import OCRConfig
from test_two_stage_detection import create_backend, create_polygon


def create_detection_result(intervals, scores=None):
    """构造保留原始框顺序和检测分数的模拟结果。"""
    return {
        "dt_polys": [create_polygon(left, right) for left, right in intervals],
        "dt_scores": scores,
    }


def run_two_stage_detection(backend, detection, first_results, *, callback=True):
    """执行真实两阶段入口，返回最终文字区域和诊断事件。"""
    # 首次提供指定框，后续各裁剪检测返回两个未排序的文字框。
    second_result = create_detection_result([(50, 70), (10, 30)])
    detection.predict.side_effect = chain([first_results], repeat([second_result]))
    images = [np.zeros((60, 1200, 3), dtype=np.uint8) for result in first_results]
    events = []

    regions = backend._detect_two_stage_regions(
        images, 0, events.append if callback else None
    )
    return regions, events


@pytest.mark.parametrize("image_count", [2, 3])
@pytest.mark.parametrize("keep_count", [1, 2])
def test_similar_crops_reduce_calls_and_keep_original_order(
    create_backend, image_count, keep_count
):
    backend, detection, *_ = create_backend(
        det_crop_dedup_enabled=True, det_crop_dedup_keep_count=keep_count
    )
    results = [
        create_detection_result([(100, 200 + index), (260, 310 + index)])
        for index in range(image_count)
    ]
    regions, events = run_two_stage_detection(backend, detection, results)

    # 每个保留裁剪仅调用一次第二次 DET，图片索引仍使用原始顺序。
    assert detection.predict.call_count == 1 + keep_count
    assert [region.image_index for region in regions] == [
        index for index in range(keep_count) for line in range(2)
    ]
    report = next(
        event for event in events if event["stage"] == "detection_crop_deduplication"
    )
    assert report["candidate_count"] == image_count
    assert report["retained_count"] == keep_count
    assert report["discarded_count"] == image_count - keep_count
    assert len(report["classes"]) == 1
    assert report["classes"][0]["candidates"][0]["raw_width"] == 210
    assert report["classes"][0]["candidates"][0]["initial_group_widths"] == [100, 50]


@pytest.mark.parametrize(
    "other_intervals",
    [
        [(100, 200), (280, 330)],  # 总宽度不同。
        [(100, 130), (160, 200), (260, 310)],  # 内部组数不同。
        [(100, 210), (260, 310)],  # 只有第二个内部组相似。
        [(100, 200), (270, 310)],  # 只有第一个内部组相似。
        [(100, 150), (210, 310)],  # 宽度组合相同但顺序相反。
    ],
)
def test_different_structures_are_not_deduplicated(create_backend, other_intervals):
    backend, detection, *_ = create_backend(det_crop_dedup_enabled=True)
    regions, _ = run_two_stage_detection(backend, detection, [
        create_detection_result([(100, 200), (260, 310)]),
        create_detection_result(other_intervals),
    ])
    assert detection.predict.call_count == 3
    assert [region.image_index for region in regions] == [0, 0, 1, 1]


def test_ratio_boundary_and_complete_class_comparison(create_backend):
    backend, detection, *_ = create_backend(det_crop_dedup_enabled=True)
    # A/B 恰好相差 5%，B/C 相似而 A/C 不相似。
    results = [
        create_detection_result([(100, 195), (252, 299.5)], [0.7, 0.7]),
        create_detection_result([(100, 200), (260, 310)], [0.9, 0.9]),
        create_detection_result([(100, 205), (268, 320.5)], [0.8, 0.8]),
    ]
    regions, events = run_two_stage_detection(backend, detection, results)
    assert detection.predict.call_count == 3
    assert [region.image_index for region in regions] == [1, 1, 2, 2]
    report = next(
        event for event in events if event["stage"] == "detection_crop_deduplication"
    )
    assert [len(group["candidates"]) for group in report["classes"]] == [2, 1]


def test_same_image_crops_and_single_internal_groups_are_preserved(create_backend):
    backend, detection, *_ = create_backend(det_crop_dedup_enabled=True)
    first_results = [
        create_detection_result([(100, 200), (260, 310), (700, 800), (860, 910)]),
        create_detection_result([(100, 150)]),
        create_detection_result([(300, 350)]),
    ]
    regions, events = run_two_stage_detection(backend, detection, first_results)
    assert detection.predict.call_count == 5
    assert len(regions) == 8
    report = next(
        event for event in events if event["stage"] == "detection_crop_deduplication"
    )
    assert report["discarded_count"] == 0
    assert len(report["classes"]) == 4


@pytest.mark.parametrize(
    "first_intervals, second_intervals, scores, expected_image, reason",
    [
        ([(10, 110), (170, 220)], [(100, 200), (260, 310)],
         ([0.99, 0.99], [0.6, 0.6]), 1, "裁剪左右边距完整"),
        ([(980, 1080), (1140, 1190)], [(100, 200), (260, 310)],
         ([0.99, 0.99], [0.6, 0.6]), 1, "裁剪左右边距完整"),
        ([(100, 200), (260, 310)], [(450, 550), (610, 660)],
         ([0.9, 0.9], [0.7, 0.7]), 0, "最低第一层组 DET 分数中位数较高"),
        ([(100, 200), (260, 310)], [(450, 550), (610, 660)],
         ([0.9, 0.9], [0.9, 0.9]), 0, "原始图片顺序优先"),
    ],
)
def test_completeness_then_confidence_then_source_order(
    create_backend, first_intervals, second_intervals, scores, expected_image, reason
):
    backend, detection, *_ = create_backend(det_crop_dedup_enabled=True)
    regions, events = run_two_stage_detection(backend, detection, [
        create_detection_result(first_intervals, scores[0]),
        create_detection_result(second_intervals, scores[1]),
    ])
    assert {region.image_index for region in regions} == {expected_image}
    report = next(
        event for event in events if event["stage"] == "detection_crop_deduplication"
    )
    selected = report["classes"][0]["candidates"][expected_image]
    assert selected["retained"]
    assert selected["reason"] == reason


def test_confidence_uses_original_indices_and_lowest_group_median(create_backend):
    backend, detection, *_ = create_backend(det_crop_dedup_enabled=True)
    regions, events = run_two_stage_detection(backend, detection, [
        create_detection_result(
            [(260, 310), (100, 200), (100, 200)],
            [0.5, 0.99, 0.99],
        ),
        create_detection_result(
            [(260, 310), (100, 200), (100, 200), (100, 200)],
            [0.8, 0.1, 0.9, 0.9],
        ),
    ])
    assert {region.image_index for region in regions} == {1}
    report = next(
        event for event in events if event["stage"] == "detection_crop_deduplication"
    )
    members = report["classes"][0]["candidates"]
    assert members[0]["initial_group_scores"] == [0.99, 0.5]
    assert members[1]["initial_group_scores"] == [0.9, 0.8]
    assert [member["detection_score"] for member in members] == [0.5, 0.8]


@pytest.mark.parametrize(
    "invalid_scores",
    [None, [], [0.8], [0.8, 0.8, 0.8], [[0.8], [0.8]], [True, False],
     [float("nan"), 0.8], [float("inf"), 0.8], [-0.1, 0.8], [1.1, 0.8],
     ["0.8", "0.8"], [None, 0.8], {"score": 0.8}, [[0.8], 0.8]],
)
def test_invalid_scores_disable_comparison_for_entire_class(
    create_backend, invalid_scores
):
    backend, detection, *_ = create_backend(det_crop_dedup_enabled=True)
    intervals = [(100, 200), (260, 310)]
    regions, events = run_two_stage_detection(backend, detection, [
        create_detection_result(intervals, [0.5, 0.5]),
        create_detection_result(intervals, [0.99, 0.99]),
        create_detection_result(intervals, invalid_scores),
    ])
    assert {region.image_index for region in regions} == {0}
    report = next(
        event for event in events if event["stage"] == "detection_crop_deduplication"
    )
    assert not report["classes"][0]["confidence_comparison_used"]


@pytest.mark.parametrize("enabled", [False, True])
def test_full_image_fallback_and_disabled_deduplication(create_backend, enabled):
    backend, detection, *_ = create_backend(det_crop_dedup_enabled=enabled)
    first_results = [
        create_detection_result([(100, 200), (260, 310)]),
        create_detection_result([(100, 200), (260, 310)]),
        create_detection_result([]),
        create_detection_result([]),
    ]
    regions, events = run_two_stage_detection(backend, detection, first_results)
    assert detection.predict.call_count == (4 if enabled else 5)
    calls = detection.predict.call_args_list
    assert all(call.kwargs["input"][0].shape == (60, 1200, 3) for call in calls[-2:])
    assert {region.image_index for region in regions} >= {2, 3}
    if not enabled:
        assert all(event["stage"] != "detection_crop_deduplication" for event in events)


def test_no_diagnostics_still_reduces_second_detection_calls(create_backend):
    backend, detection, *_ = create_backend(det_crop_dedup_enabled=True)
    regions, events = run_two_stage_detection(backend, detection, [
        create_detection_result([(100, 200), (260, 310)]),
        create_detection_result([(100, 200), (260, 310)]),
    ], callback=False)
    assert detection.predict.call_count == 2
    assert len(regions) == 2
    assert events == []


def test_keep_two_selects_best_scores_but_executes_in_source_order(create_backend):
    backend, detection, *_ = create_backend(
        det_crop_dedup_enabled=True, det_crop_dedup_keep_count=2
    )
    regions, _ = run_two_stage_detection(backend, detection, [
        create_detection_result([(100, 200), (260, 310)], [score, score])
        for score in (0.5, 0.8, 0.9)
    ])
    assert detection.predict.call_count == 3
    assert [region.image_index for region in regions] == [1, 1, 2, 2]


def test_enabled_deduplication_does_not_change_single_detection(create_backend):
    backend, detection, orientation, recognition, _ = create_backend(
        det_crop_dedup_enabled=True
    )
    backend._two_stage_det_enabled = False
    detection.predict.return_value = [
        create_detection_result([(100, 200), (260, 310)], [0.9, 0.9])
    ] * 2
    images = [np.zeros((60, 1200, 3), dtype=np.uint8) for index in range(2)]
    output = backend.predict_cycle(images)

    assert detection.predict.call_count == 1
    assert [len(lines) for lines in output] == [2, 2]
    assert orientation.predict.call_count == recognition.predict.call_count == 1


def test_cycle_preserves_batches_empty_outputs_coordinates_and_classification(
    create_backend,
):
    backend, detection, orientation, recognition, _ = create_backend(
        det_crop_dedup_enabled=True
    )
    first_result = create_detection_result([(100, 200), (260, 310)])
    second_result = create_detection_result([(50, 70), (10, 30)])
    images = [np.zeros((60, 1200, 3), dtype=np.uint8) for index in range(10)]

    # 连续执行两个周期，每周期包含一个 8 张批次和一个 2 张尾批。
    for cycle_index in range(2):
        detection.reset_mock()
        detection.predict.side_effect = [
            [first_result] * 8, [second_result], [first_result] * 2, [second_result],
        ]
        events = []
        output = backend.predict_cycle(images, diagnostic_callback=events.append)

        batch_sizes = [
            len(call.kwargs["input"]) for call in detection.predict.call_args_list
        ]
        assert batch_sizes == [8, 1, 2, 1]
        assert len(output) == 10
        assert [index for index, lines in enumerate(output) if lines] == [0, 8]
        for image_index in (0, 8):
            assert [line.bbox for line in output[image_index]] == [
                [70, 5, 90, 20], [110, 5, 130, 20],
            ]

        # 诊断保留尾批原始图片索引，以及被淘汰图片的空最终结果。
        reports = [
            event for event in events
            if event["stage"] == "detection_crop_deduplication"
        ]
        assert [report["candidate_count"] for report in reports] == [8, 2]
        assert reports[1]["classes"][0]["candidates"][0]["image_index"] == 8
        final_events = [
            event for event in events if event["stage"] == "detection_final"
        ]
        assert [event["image_index"] for event in final_events] == list(range(10))
        assert final_events[1]["summary"]["box_count"] == 0

    assert orientation.predict.call_count == 2
    assert recognition.predict.call_count == 4
    assert all(
        call.kwargs["batch_size"] == 8 for call in recognition.predict.call_args_list
    )


def test_retained_crop_keeps_nonzero_original_crop_index(create_backend):
    backend, detection, *_ = create_backend(det_crop_dedup_enabled=True)
    regions, events = run_two_stage_detection(backend, detection, [
        create_detection_result([(100, 200), (260, 310)], [0.9, 0.9]),
        create_detection_result(
            [(100, 200), (260, 310), (700, 800), (860, 910)],
            [0.5, 0.5, 0.5, 0.5],
        ),
    ])
    assert detection.predict.call_count == 3
    second_inputs = [
        event for event in events
        if event["stage"] == "detection_pass_input" and event["pass_name"] == "second"
    ]
    crop_sources = [
        (event["image_indices"], event["crop_index"]) for event in second_inputs
    ]
    assert crop_sources == [
        ([0], 0), ([1], 1),
    ]
    assert regions[2].image_index == 1
    assert regions[2].polygon[:, 0].min() == 670
    assert events[-1]["summary"]["final_boxes"][0]["crop_index"] == 1


@pytest.mark.parametrize(
    "parameters",
    [
        {"det_crop_dedup_enabled": "true"},
        {"det_crop_dedup_enabled": 1},
        {"det_crop_dedup_width_ratio": -0.01},
        {"det_crop_dedup_width_ratio": 1.01},
        {"det_crop_dedup_width_ratio": float("nan")},
        {"det_crop_dedup_width_ratio": float("inf")},
        {"det_crop_dedup_width_ratio": "0.05"},
        {"det_crop_dedup_width_ratio": True},
        {"det_crop_dedup_keep_count": 0},
        {"det_crop_dedup_keep_count": -1},
        {"det_crop_dedup_keep_count": 1.5},
        {"det_crop_dedup_keep_count": True},
        {"det_crop_dedup_keep_count": "2"},
    ],
)
def test_deduplication_configuration_rejects_invalid_values(parameters):
    with pytest.raises(ValidationError):
        OCRConfig(**parameters)


def test_deduplication_configuration_defaults_and_supported_keep_count():
    configuration = OCRConfig()
    assert not configuration.two_stage_det_enabled
    assert not configuration.det_crop_dedup_enabled
    assert configuration.det_crop_dedup_width_ratio == 0.05
    assert configuration.det_crop_dedup_keep_count == 1
    assert OCRConfig(det_crop_dedup_keep_count=2).det_crop_dedup_keep_count == 2
