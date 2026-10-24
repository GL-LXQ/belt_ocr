"""验证调试周期分批、初筛分流、请求隔离和旧结果清理。"""

from unittest.mock import Mock

import pytest

from ocr_debug import debug_ocr_image as debug
from src.ocr_pipeline.image_filters import NoTextFilterResult
from test_ocr_debug_cycle_orientation import debug_cycle, read_result, write_inputs
from test_two_stage_detection import create_polygon


@pytest.mark.parametrize("count", [0, 1, 3, 24])
def test_cycle_order_and_results(debug_cycle, monkeypatch, count):
    write_inputs(debug_cycle.input_directory, count)
    load_engine = Mock(side_effect=AssertionError("不应加载模型"))
    monkeypatch.setattr(debug, "create_engine", load_engine)
    summary = debug.run_debug(
        debug_cycle.input_directory, debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    assert summary["total"] == summary["success"] == count
    assert len(summary["cycles"]) == int(count > 0)
    load_engine.assert_not_called()
    for identifier in range(1, count + 1):
        result = read_result(debug_cycle.output_directory, identifier)
        assert result["ocr"]["direction"] == 0
        assert result["ocr"]["recognition_executed"]


def test_formal_unknown_does_not_change_filtered_cycle_direction(
    debug_cycle, monkeypatch
):
    write_inputs(debug_cycle.input_directory, 3)
    monkeypatch.setattr(
        debug, "analyze_no_text_frame",
        lambda image: NoTextFilterResult(int(image[0, 0, 0]) == 3, 8, 5, [], None),
    )
    debug_cycle.models.polygons = {
        1: [create_polygon(40, 100)],
        2: [create_polygon(40, 100)],
    }
    summary = debug.run_debug(
        debug_cycle.input_directory, debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    assert [cycle["direction"] for cycle in summary["cycles"]] == [None, 0]
    assert summary["review_required"] == 2
    assert summary["failed"] == 0


def test_repeated_request_rechecks_direction_and_cleans_old_outputs(debug_cycle):
    write_inputs(debug_cycle.input_directory, 2)
    debug.run_debug(
        debug_cycle.input_directory, debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    directory = debug_cycle.output_directory / "image_001_001"
    assert (directory / "det/second_det_groups").exists()
    debug_cycle.models.polygons = {identifier: [] for identifier in (1, 2)}
    summary = debug.run_debug(
        debug_cycle.input_directory, debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    assert summary["review_required"] == 2
    assert not (directory / "det/second_det_groups").exists()
    assert not (directory / "det/second_det_crops").exists()


def test_preparation_failure_preserves_original_image_numbers(debug_cycle):
    write_inputs(debug_cycle.input_directory, 3)
    (debug_cycle.input_directory / "002.bmp").write_bytes(b"invalid image")
    summary = debug.run_debug(
        debug_cycle.input_directory, debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    assert summary["failed"] == 1
    assert summary["success"] == 2
    report = summary["cycles"][0]["orientation"]
    assert [candidate["source_image_index"] for candidate in report["candidates"]] == [
        1,
        3,
    ]
