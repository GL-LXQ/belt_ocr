"""验证正式周期诊断、阶段顺序及模型故障边界。"""

from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from src.ocr_pipeline import OcrPipelineConfig
from src.ocr_pipeline.config import ROIConfig
from src.ocr_pipeline.ocr_engine import BeltOCREngine
from test_two_stage_detection import (
    create_backend,
    create_direction_polygons,
    create_polygon,
)


def prepare_cycle(count):
    metadata = {
        "roi_width": 600,
        "roi_height": 100,
        "off_x": 10,
        "off_y": 20,
        "scale_x": 1.0,
        "scale_y": 1.0,
        "output_scale_x": 1.0,
        "output_scale_y": 1.0,
    }
    return [
        (np.zeros((100, 600, 3), dtype=np.uint8), metadata)
        for image_index in range(count)
    ]


def test_default_cycle_does_not_request_backend_diagnostics():
    backend = SimpleNamespace(predict_cycle=Mock(return_value=[[], []]))
    engine = BeltOCREngine(OcrPipelineConfig(roi=ROIConfig(x=0, y=0, w=600, h=100)), backend=backend)
    prepared = prepare_cycle(2)
    assert len(engine.process_preprocessed_cycle(prepared)) == 2
    backend.predict_cycle.assert_called_once()
    assert backend.predict_cycle.call_args.kwargs == {}


@pytest.mark.parametrize("failed_stage", ["first", "second", "recognition"])
def test_model_failures_keep_prior_diagnostics_and_raise(create_backend, failed_stage):
    backend, detection, recognition, _ = create_backend()
    detection.predict.side_effect = [
        [{"dt_polys": create_direction_polygons()}],
        [{"dt_polys": [create_polygon(10, 50)]}],
    ]
    if failed_stage == "first":
        detection.predict.side_effect = RuntimeError("模型失败")
    elif failed_stage == "second":
        detection.predict.side_effect = [
            [{"dt_polys": create_direction_polygons()}], RuntimeError("模型失败"),
        ]
    else:
        recognition.predict.side_effect = RuntimeError("模型失败")
    engine = BeltOCREngine(OcrPipelineConfig(roi=ROIConfig(x=0, y=0, w=600, h=100)), backend=backend)
    events = []
    with pytest.raises(RuntimeError, match="模型失败"):
        engine.process_preprocessed_cycle(
            prepare_cycle(1), diagnostic_callback=events.append
        )
    orientations = [event for event in events if event["stage"] == "orientation"]
    assert len(orientations) == 1
    assert orientations[0]["status"] == (
        "failed" if failed_stage == "first" else "reliable"
    )
    assert events[-1]["stage"] == "cycle_timing"
    assert events[-1]["recognition_started"] == (failed_stage == "recognition")


def test_orientation_is_reported_before_second_detection_and_recognition(
    create_backend,
):
    backend, detection, recognition, _ = create_backend()
    events = []
    call_count = [0]

    def detect(**arguments):
        call_count[0] += 1
        if call_count[0] == 2:
            assert any(event["stage"] == "orientation" for event in events)

        # 第二次检测框使用上下补边后的图片坐标。
        polygons = (
            create_direction_polygons()
            if call_count[0] == 1
            else [create_polygon(10, 50, 203, 243)]
        )
        return [{"dt_polys": polygons}]

    detection.predict.side_effect = detect
    engine = BeltOCREngine(OcrPipelineConfig(roi=ROIConfig(x=0, y=0, w=600, h=100)), backend=backend)
    results = engine.process_preprocessed_cycle(
        prepare_cycle(1), diagnostic_callback=events.append
    )
    assert results[0]["blocks"][0]["lines"][0]["bbox"] == [40, 25, 80, 65]
    assert sum(event["stage"] == "orientation" for event in events) == 1
    assert [event["stage"] for event in events][-2:] == ["recognition", "cycle_timing"]
    assert recognition.predict.call_count == 1
