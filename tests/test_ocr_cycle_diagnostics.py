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
        ["detection"] * 3 + ["recognition"] * 3 + ["orientation"]
    )

    # 核对检测诊断使用全周期图片索引和真实阶段耗时。
    for batch_number, event in enumerate(events[:3], start=1):
        assert event["batch_number"] == batch_number
        assert event["start_index"] == (batch_number - 1) * 8
        assert event["image_count"] == 8
        assert [region.image_index for region in event["regions"]] == list(
            range((batch_number - 1) * 8, batch_number * 8)
        )
        assert event["elapsed_ms"] == pytest.approx(1.0)

    # 核对原始文字、原始检测框和正式结果的坐标还原。
    for event in events[3:6]:
        assert len(event["raw_lines"]) == 8
        assert event["region_count"] == 8
        assert event["recognition_batch_size"] == 8
        assert event["elapsed_ms"] == pytest.approx(1.0)
        assert event["raw_lines"][0][0].text == " A123 "
        assert event["raw_lines"][0][0].bbox == [5, 5, 25, 15]
    assert len(results) == 24
    assert results[0]["blocks"][0]["lines"][0]["text"] == "A123"
    assert results[0]["blocks"][0]["lines"][0]["bbox"] == [12, 22, 22, 28]

    # 核对整个周期的方向统计和送入 REC 的裁剪方向。
    assert events[-1] == {
        "stage": "orientation",
        "direction": direction,
        "cls_calls": 1,
        "elapsed_ms": pytest.approx(1.0),
    }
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
    assert [event["stage"] for event in events] == ["detection", "orientation"]
    assert len(events[0]["regions"]) == 1
    assert events[-1]["direction"] is None
    assert events[-1]["cls_calls"] == 0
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

    assert events[-1]["stage"] == "orientation"
    assert not any(event["stage"] == "recognition" for event in events)
    if failed_stage == "detection":
        assert len(events) == 1
        assert events[-1]["cls_calls"] == 0
    else:
        assert len(events[0]["regions"]) == 2
        assert events[-1]["cls_calls"] == 1
    assert events[-1]["direction"] == (0 if failed_stage == "recognition" else None)
