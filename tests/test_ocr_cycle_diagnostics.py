"""使用模拟模型验证统一周期入口的可选诊断和异常处理。"""

import sys
from itertools import count
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
import numpy as np
import pytest

import src.ocr_pipeline.backends.paddle_ocr_backend as backend_module
from src.ocr_pipeline.backends.paddle_ocr_backend import PaddleOCRBackend
from src.ocr_pipeline.config import AppConfig, OCRConfig
from src.ocr_pipeline.ocr_engine import BeltOCREngine


@pytest.fixture
def diagnostic_models(monkeypatch):
    """创建保留真实后端流程的模拟检测、分类和识别模型。"""
    # 为每张输入图返回一个固定位置的文字框。
    polygon = np.array([[5, 5], [25, 5], [25, 15], [5, 15]], dtype=np.float32)
    detection = Mock(side_effect=lambda **arguments: [
        {"dt_polys": [polygon]} for image in arguments["input"]
    ])

    # 为方向分类提供默认正向结果，并保留每次推理的调用参数。
    orientation = Mock(side_effect=lambda **arguments: [
        {
            "label_names": ["0_degree"],
            "scores": [0.99],
        }
        for image in arguments["input"]
    ])
    recognition = Mock(side_effect=lambda **arguments: [
        {
            "rec_text": " A123 ",
            "rec_score": 0.98,
        }
        for image in arguments["input"]
    ])

    # 替换模型构造函数，不加载或下载真实模型。
    monkeypatch.setitem(sys.modules, "paddleocr", SimpleNamespace(
        TextDetection=Mock(return_value=SimpleNamespace(predict=detection)),
        TextLineOrientationClassification=Mock(
            return_value=SimpleNamespace(predict=orientation)
        ),
        TextRecognition=Mock(return_value=SimpleNamespace(predict=recognition)),
    ))
    return SimpleNamespace(
        detection=detection,
        orientation=orientation,
        recognition=recognition,
        polygon=polygon,
    )


def prepare_cycle(image_count):
    """构造带缩放和 ROI 偏移信息的周期输入。"""
    metadata = {
        "roi_width": 40,
        "roi_height": 30,
        "off_x": 10,
        "off_y": 20,
        "scale_x": 2.0,
        "scale_y": 2.0,
        "output_scale_x": 1.0,
        "output_scale_y": 1.0,
    }
    return [
        (np.arange(30 * 40 * 3, dtype=np.uint8).reshape(30, 40, 3), metadata)
        for image_index in range(image_count)
    ]


@pytest.mark.parametrize("direction", [0, 180])
def test_cycle_diagnostics_keep_batches_without_extra_inference(
    diagnostic_models, monkeypatch, direction,
):
    """验证二十四张图片只执行一次 CLS，并保留真实批次诊断。"""
    # 为本周期指定方向并使用确定的阶段时钟。
    diagnostic_models.orientation.side_effect = lambda **arguments: [
        {
            "label_names": [f"{direction}_degree"],
            "scores": [0.99],
        }
        for image in arguments["input"]
    ]
    timestamps = count(1)
    monkeypatch.setattr(
        backend_module, "perf_counter", lambda: next(timestamps) / 1000
    )

    # 通过统一引擎入口处理完整周期，同时收集阶段诊断。
    configuration = AppConfig(ocr=OCRConfig(image_batch_size=8))
    configuration.filters.discard_edge_lines = False
    engine = BeltOCREngine(configuration)
    prepared = prepare_cycle(24)
    events = []
    results = engine.process_preprocessed_cycle(
        prepared, diagnostic_callback=events.append
    )

    # 核对三批 DET、一次 CLS 和三批 REC，没有重复推理。
    assert diagnostic_models.detection.call_count == 3
    assert diagnostic_models.orientation.call_count == 1
    assert diagnostic_models.recognition.call_count == 3
    assert len(diagnostic_models.orientation.call_args.kwargs["input"]) == 2
    assert [event["stage"] for event in events] == (
        ["detection"] * 3
        + ["classification_input", "classification", "orientation"]
        + ["recognition"] * 3 + ["cycle_timing"]
    )

    # 核对检测诊断使用全周期图片索引和真实阶段耗时。
    for batch_number, event in enumerate(events[:3], start=1):
        assert event["batch_number"] == batch_number
        assert event["start_index"] == (batch_number - 1) * 8
        assert event["image_count"] == 8
        assert [region.image_index for region in event["regions"]] == list(
            range((batch_number - 1) * 8, batch_number * 8)
        )
        assert event["elapsed_ms"] == pytest.approx(5.0)

    # 核对原始文字、原始检测框和正式结果的坐标还原。
    for event in events[6:9]:
        assert len(event["raw_lines"]) == 8
        assert event["region_count"] == 8
        assert event["recognition_batch_size"] == 8
        assert event["elapsed_ms"] == pytest.approx(3.0)
        assert event["raw_lines"][0][0].text == " A123 "
        assert event["raw_lines"][0][0].bbox == [5, 5, 25, 15]
    assert len(results) == 24
    assert results[0]["blocks"][0]["lines"][0]["text"] == "A123"
    assert results[0]["blocks"][0]["lines"][0]["bbox"] == [12, 22, 22, 28]

    # 核对整个周期的方向统计和送入 REC 的裁剪方向。
    assert events[5] == {
        "stage": "orientation",
        "status": "reliable",
        "direction": direction,
        "cls_calls": 1,
        "elapsed_ms": pytest.approx(1.0),
        "candidate_count": 24,
        "reason": None,
    }
    assert events[4] == {
        "stage": "classification",
        "call_number": 1,
        "supplemental": False,
        "reason": None,
        "candidate_count": 2,
        "confidence_threshold": 0.90,
        "elapsed_ms": pytest.approx(1.0),
        "candidates": [{
            "image_index": image_index,
            "line_index": 0,
            "direction": direction,
            "confidence": 0.99,
            "reliable": True,
        } for image_index in range(2)],
    }

    # 核对 CLS 输入事件直接复用 DET 区域和实际提交的裁剪图。
    assert events[3]["call_number"] == 1
    classification_images = diagnostic_models.orientation.call_args.kwargs["input"]
    for region_index, region in enumerate(events[3]["regions"]):
        assert region is events[0]["regions"][region_index]
        assert region.image is classification_images[region_index]

    # 核对 REC 裁剪图按最终方向完成旋转。
    expected = PaddleOCRBackend._crop_polygon(
        prepared[0][0], diagnostic_models.polygon
    )
    if direction == 180:
        expected = cv2.rotate(expected, cv2.ROTATE_180)
    actual = diagnostic_models.recognition.call_args_list[0].kwargs["input"][0]
    np.testing.assert_array_equal(actual, expected)


def test_default_cycle_does_not_request_backend_diagnostics():
    """验证正式入口默认仅调用后端周期推理，不传入诊断配置。"""
    backend = SimpleNamespace(predict_cycle=Mock(return_value=[[], []]))
    engine = BeltOCREngine(AppConfig(), backend=backend)
    prepared = prepare_cycle(2)

    assert len(engine.process_preprocessed_cycle(prepared)) == 2
    backend.predict_cycle.assert_called_once()
    assert backend.predict_cycle.call_args.kwargs == {}
    assert backend.predict_cycle.call_args.args[0] == [
        image for image, metadata in prepared
    ]


def test_unknown_direction_preserves_detection_without_recognition(diagnostic_models):
    """验证单个文字框返回人工复核结果，并交付已完成检测信息。"""
    engine = BeltOCREngine(AppConfig())
    events = []
    results = engine.process_preprocessed_cycle(
        prepare_cycle(1), diagnostic_callback=events.append
    )

    assert results == [{
        "image_path": None,
        "blocks": [],
        "review_reason": "无法确定文字方向。",
    }]
    assert [event["stage"] for event in events] == [
        "detection", "orientation", "cycle_timing",
    ]
    assert len(events[0]["regions"]) == 1
    assert events[-2]["direction"] is None
    assert events[-2]["status"] == "unknown"
    assert events[-2]["cls_calls"] == 0
    assert events[-2]["candidate_count"] == 1
    assert events[-2]["reason"] == "有效文字框不足两个，未执行 CLS。"
    diagnostic_models.orientation.assert_not_called()
    diagnostic_models.recognition.assert_not_called()


def test_empty_detection_batch_is_not_counted_as_recognition_call(diagnostic_models):
    """验证没有文字区域的图批不产生 REC 调用诊断。"""
    diagnostic_models.detection.side_effect = [
        [{"dt_polys": [diagnostic_models.polygon]}] * 2,
        [{"dt_polys": []}] * 2,
    ]
    engine = BeltOCREngine(AppConfig(ocr=OCRConfig(image_batch_size=2)))
    events = []

    results = engine.process_preprocessed_cycle(
        prepare_cycle(4), diagnostic_callback=events.append
    )

    assert diagnostic_models.recognition.call_count == 1
    recognition_events = [
        event for event in events if event["stage"] == "recognition"
    ]
    assert len(recognition_events) == 1
    assert recognition_events[0]["region_count"] == 2
    assert recognition_events[0]["start_index"] == 0
    assert results[2]["blocks"] == results[3]["blocks"] == []


@pytest.mark.parametrize("failed_stage", ["detection", "orientation", "recognition"])
def test_real_model_failure_keeps_diagnostics_and_propagates(
    diagnostic_models, failed_stage,
):
    """验证模型异常原样抛出，诊断仍包含此前已完成阶段和方向统计。"""
    getattr(diagnostic_models, failed_stage).side_effect = RuntimeError("模型推理失败")
    engine = BeltOCREngine(AppConfig())
    events = []

    with pytest.raises(RuntimeError, match="模型推理失败"):
        engine.process_preprocessed_cycle(
            prepare_cycle(2), diagnostic_callback=events.append
        )

    orientation_events = [
        event for event in events if event["stage"] == "orientation"
    ]
    assert len(orientation_events) == 1
    orientation_event = orientation_events[0]
    assert not any(event["stage"] == "recognition" for event in events)
    if failed_stage == "detection":
        assert len(events) == 2
        assert orientation_event["cls_calls"] == 0
    else:
        assert len(events[0]["regions"]) == 2
        assert orientation_event["cls_calls"] == 1
        assert events[1]["stage"] == "classification_input"
        assert len(events[1]["regions"]) == 2
    assert orientation_event["direction"] == (
        0 if failed_stage == "recognition" else None
    )
    assert orientation_event["status"] == (
        "reliable" if failed_stage == "recognition" else "failed"
    )
    assert orientation_event["reason"] == (
        None if failed_stage == "recognition" else "模型推理失败"
    )


@pytest.mark.parametrize(
    "initial_results, supplemental_results, expected_direction, expected_reason",
    [
        ([(0, 0.90), (180, 0.5)], [(0, 0.95)], 0, None),
        ([(0, 0.5), (180, 0.5)], [(180, 0.98), (180, 0.99)], 180, None),
        ([(0, 0.99), (180, 0.99)], [], None, "可靠方向发生冲突。"),
        (
            [(0, 0.99), (0, 0.5)],
            [(180, 0.99)],
            None,
            "补判后可靠方向发生冲突。",
        ),
        (
            [(0, 0.5), (0, 0.5)],
            [(180, 0.99), (180, 0.5)],
            None,
            "补判后仍不足两个可靠一致判断。",
        ),
    ],
)
def test_classification_diagnostics_explain_actual_supplemental_results(
    diagnostic_models,
    monkeypatch,
    initial_results,
    supplemental_results,
    expected_direction,
    expected_reason,
):
    """验证候选诊断复用真实分类结果，准确说明补判与可靠冲突。"""
    # 为两轮分类提供不同方向与置信度，并固定实际调用耗时。
    classification_batches = [initial_results]
    if supplemental_results:
        classification_batches.append(supplemental_results)
    diagnostic_models.orientation.side_effect = [
        [{
            "label_names": [f"{direction}_degree"],
            "scores": [np.float32(confidence)],
        } for direction, confidence in batch]
        for batch in classification_batches
    ]
    timestamps = count(1)
    monkeypatch.setattr(
        backend_module, "perf_counter", lambda: next(timestamps) / 1000
    )

    # 调用统一周期入口并收集实际发生顺序中的诊断。
    engine = BeltOCREngine(AppConfig())
    events = []
    results = engine.process_preprocessed_cycle(
        prepare_cycle(4), diagnostic_callback=events.append
    )
    classification_events = [
        event for event in events if event["stage"] == "classification"
    ]
    orientation_event = next(
        event for event in events if event["stage"] == "orientation"
    )

    # 核对每轮样本、可靠性、来源及耗时，不增加任何推理。
    assert len(classification_events) == len(classification_batches)
    assert diagnostic_models.orientation.call_count == len(classification_batches)
    classified_image_indices = []
    for call_number, (event, batch) in enumerate(
        zip(classification_events, classification_batches), start=1
    ):
        assert event["call_number"] == call_number
        assert event["supplemental"] == (call_number == 2)
        assert event["candidate_count"] == len(batch)
        assert event["confidence_threshold"] == 0.90
        assert event["elapsed_ms"] == pytest.approx(1.0)
        assert [candidate["direction"] for candidate in event["candidates"]] == [
            direction for direction, confidence in batch
        ]
        assert [candidate["confidence"] for candidate in event["candidates"]] == [
            confidence for direction, confidence in batch
        ]
        assert [candidate["reliable"] for candidate in event["candidates"]] == [
            confidence >= 0.90 for direction, confidence in batch
        ]
        classified_image_indices.extend(
            candidate["image_index"] for candidate in event["candidates"]
        )
    assert classified_image_indices == list(range(len(classified_image_indices)))
    assert classification_events[0]["reason"] is None
    if supplemental_results:
        assert classification_events[1]["reason"] == (
            "仅有一个可靠判断，补充一个文字框。"
            if len(supplemental_results) == 1
            else "首次两个判断均不可靠，补充两个文字框。"
        )

    # 核对最终方向在 REC 之前报告，未知方向不产生识别结果。
    assert orientation_event["direction"] == expected_direction
    assert orientation_event["reason"] == expected_reason
    assert orientation_event["cls_calls"] == len(classification_batches)
    assert orientation_event["elapsed_ms"] == pytest.approx(
        float(len(classification_batches))
    )
    expected_stages = (
        ["detection"]
        + ["classification_input", "classification"] * len(classification_batches)
        + ["orientation"]
    )
    if expected_direction is None:
        assert orientation_event["status"] == "unknown"
        assert all(result["review_reason"] == "无法确定文字方向。" for result in results)
        diagnostic_models.recognition.assert_not_called()
    else:
        assert orientation_event["status"] == "reliable"
        expected_stages.append("recognition")
        assert diagnostic_models.recognition.call_count == 1
    assert [event["stage"] for event in events] == expected_stages + ["cycle_timing"]


def test_reliable_orientation_is_reported_before_recognition_starts(diagnostic_models):
    """验证真实 REC 调用开始前已交付候选分类和最终方向。"""
    events = []

    def recognize_after_direction(**arguments):
        """检查当前诊断顺序并返回实际识别批次的模拟结果。"""
        assert [event["stage"] for event in events] == [
            "detection", "classification_input", "classification", "orientation"
        ]
        return [{
            "rec_text": "A123",
            "rec_score": 0.98,
        } for image in arguments["input"]]

    diagnostic_models.recognition.side_effect = recognize_after_direction
    engine = BeltOCREngine(AppConfig())

    engine.process_preprocessed_cycle(
        prepare_cycle(2), diagnostic_callback=events.append
    )

    assert diagnostic_models.orientation.call_count == 1
    assert diagnostic_models.recognition.call_count == 1


def test_default_backend_does_not_collect_candidate_diagnostics(
    diagnostic_models, monkeypatch,
):
    """验证未启用诊断的周期不收集额外候选明细。"""
    backend = PaddleOCRBackend(OCRConfig())
    classify_orientation = Mock(wraps=backend._classify_orientation)
    monkeypatch.setattr(backend, "_classify_orientation", classify_orientation)

    backend.predict_cycle([image for image, metadata in prepare_cycle(2)])

    assert classify_orientation.call_args.args[1] is None
    assert diagnostic_models.detection.call_count == 1
    assert diagnostic_models.orientation.call_count == 1
    assert diagnostic_models.recognition.call_count == 1


@pytest.mark.parametrize("failed_call_number", [None, 1, 2])
def test_classification_inputs_arrive_before_inference_and_outside_model_timing(
    diagnostic_models, monkeypatch, failed_call_number,
):
    """验证两轮 CLS 提前交付原始裁剪图，异常时保留输入且不计回调耗时。"""
    # 使用可推进的时钟记录回调和模型各自消耗的时间。
    elapsed_seconds = [0.0]
    events = []
    monkeypatch.setattr(backend_module, "perf_counter", lambda: elapsed_seconds[0])

    def collect_diagnostics(event):
        """记录诊断，并模拟输入图片保存所需的时间。"""
        events.append(event)
        if event["stage"] == "classification_input":
            elapsed_seconds[0] += 5.0

    def classify_after_input(**arguments):
        """检查推理前已交付相同区域，并返回补判所需的分类结果。"""
        call_number = diagnostic_models.orientation.call_count
        input_event = events[-1]
        assert input_event["stage"] == "classification_input"
        assert input_event["call_number"] == call_number
        assert len(input_event["regions"]) == len(arguments["input"])

        # 核对每张模型输入直接使用本轮原始 DET 裁剪图。
        detection_regions = events[0]["regions"]
        region_start = (call_number - 1) * 2
        for region_index, region in enumerate(input_event["regions"]):
            assert region is detection_regions[region_start + region_index]
            assert region.image is arguments["input"][region_index]
            expected_image = PaddleOCRBackend._crop_polygon(
                prepared[region.image_index][0], region.polygon
            )
            np.testing.assert_array_equal(region.image, expected_image)

        # 模拟实际分类耗时，并按指定轮次抛出模型异常。
        elapsed_seconds[0] += 0.25
        if call_number == failed_call_number:
            raise RuntimeError("CLS 推理失败")
        return [{
            "label_names": ["180_degree"],
            "scores": [0.5 if call_number == 1 else 0.99],
        } for image in arguments["input"]]

    # 执行首次分类和补判，异常仍原样交给调用方。
    diagnostic_models.orientation.side_effect = classify_after_input
    engine = BeltOCREngine(AppConfig())
    prepared = prepare_cycle(4)
    if failed_call_number is None:
        engine.process_preprocessed_cycle(
            prepared, diagnostic_callback=collect_diagnostics
        )
    else:
        with pytest.raises(RuntimeError, match="CLS 推理失败"):
            engine.process_preprocessed_cycle(
                prepared, diagnostic_callback=collect_diagnostics
            )

    # 核对实际调用轮次和耗时只包含模型执行，不包含输入保存。
    expected_call_count = failed_call_number or 2
    input_events = [
        event for event in events if event["stage"] == "classification_input"
    ]
    orientation_event = next(
        event for event in events if event["stage"] == "orientation"
    )
    assert len(input_events) == expected_call_count
    assert orientation_event["elapsed_ms"] == pytest.approx(250 * expected_call_count)
    assert all(
        event["elapsed_ms"] == pytest.approx(250.0)
        for event in events if event["stage"] == "classification"
    )
    assert diagnostic_models.detection.call_count == 1
    assert diagnostic_models.orientation.call_count == expected_call_count
    assert diagnostic_models.recognition.call_count == (
        1 if failed_call_number is None else 0
    )


def test_no_text_reports_unknown_without_fake_classification(diagnostic_models):
    """验证无文字时准确报告候选不足，不产生伪造 CLS 或 REC 事件。"""
    diagnostic_models.detection.side_effect = lambda **arguments: [
        {"dt_polys": []} for image in arguments["input"]
    ]
    engine = BeltOCREngine(AppConfig())
    events = []

    results = engine.process_preprocessed_cycle(
        prepare_cycle(2), diagnostic_callback=events.append
    )

    assert [event["stage"] for event in events] == [
        "detection", "orientation", "cycle_timing",
    ]
    assert events[-2]["candidate_count"] == 0
    assert events[-2]["status"] == "unknown"
    assert all(result["review_reason"] == "无法确定文字方向。" for result in results)
    diagnostic_models.orientation.assert_not_called()
    diagnostic_models.recognition.assert_not_called()
