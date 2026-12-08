"""验证分开执行两次 DET 后的计时边界，避免重复累计批次间等待。"""

import numpy as np
import pytest

from src.ocr_pipeline.backends import paddle_ocr_backend as backend_module
from test_two_stage_detection import (
    create_backend,
    create_direction_polygons,
    create_polygon,
)
from test_ocr_debug_cycle_orientation import debug_cycle, write_inputs
from ocr_debug import debug_ocr_image as debug


def test_timing_counts_active_batch_work_without_interleaved_first_passes(
    create_backend, monkeypatch
):
    backend, detection, recognition, _ = create_backend(image_batch_size=2)
    current_time = [0.0]
    monkeypatch.setattr(backend_module, "perf_counter", lambda: current_time[0])
    detection_count = [0]

    # 两个首次批次各耗时十秒，四次裁剪检测各耗时五秒。
    def detect(**arguments):
        detection_count[0] += 1
        first_pass = detection_count[0] <= 2
        current_time[0] += 10 if first_pass else 5
        polygons = (
            create_direction_polygons() if first_pass else [create_polygon(10, 50)]
        )
        return [{"dt_polys": polygons} for image in arguments["input"]]

    detection.predict.side_effect = detect
    original_planner = backend._plan_detection_crops

    def plan_crops(polygons, width, **options):
        current_time[0] += 2
        return original_planner(polygons, width, **options)

    monkeypatch.setattr(backend, "_plan_detection_crops", plan_crops)
    events = []
    backend.predict_cycle(
        [np.zeros((80, 600, 3), dtype=np.uint8)] * 4,
        diagnostic_callback=events.append,
    )
    batches = [event for event in events if event["stage"] == "detection"]
    timing = next(event for event in events if event["stage"] == "cycle_timing")
    assert [batch["timing"]["intermediate_elapsed_ms"] for batch in batches] == [
        14000
    ] * 2
    assert [batch["elapsed_ms"] for batch in batches] == [24000] * 2
    assert timing["intermediate_elapsed_ms"] == 28000
    assert timing["first_detection_to_recognition_elapsed_ms"] == 38000
    assert timing["detection_to_recognition_elapsed_ms"] == 0


@pytest.mark.parametrize("image_count", [1, 3])
def test_debug_records_real_detection_and_recognition_batches(debug_cycle, image_count):
    write_inputs(debug_cycle.input_directory, image_count)
    debug_cycle.engine.backend._image_batch_size = 2
    debug_cycle.engine.config.ocr.image_batch_size = 2
    summary = debug.run_debug(
        debug_cycle.input_directory, debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    cycle = summary["cycles"][0]
    calls = cycle["detection_calls"]
    first_count = (image_count + 1) // 2
    assert [call["pass_name"] for call in calls] == ["first"] * first_count + [
        "second"
    ] * image_count
    assert cycle["recognition_started"]
    assert (
        cycle["first_detection_to_recognition_elapsed_ms"]
        >= cycle["detection_to_recognition_elapsed_ms"]
    )
    assert all(record["elapsed_ms"] >= 0 for record in summary["batches"])
