"""验证调试周期分批、初筛分流、请求隔离和旧结果清理。"""

from unittest.mock import Mock

import numpy as np
import pytest

from ocr_debug import debug_displacement_filter as displacement_debug
from ocr_debug import debug_ocr_image as debug
from src.ocr_pipeline import image_filters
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
        lambda image, **options: NoTextFilterResult(int(image[0, 0, 0]) == 3, 8, 5, [], None),
    )
    edge_check = Mock(wraps=debug.analyze_edge_text)
    monkeypatch.setattr(debug, "analyze_edge_text", edge_check)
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

    # 第三帧保留诊断 OCR，跳过边缘检测及标注。
    assert edge_check.call_count == 2
    rejected = read_result(debug_cycle.output_directory, 3)
    assert rejected["edge_filter"]["executed"] is False
    assert "edge_filter" not in [step["name"] for step in rejected["steps"]]
    assert not (debug_cycle.output_directory / "image_003_003" / "03_edge_filter.png").exists()


def test_offline_tools_share_extraction_and_report_full_edge_boxes(tmp_path, debug_cycle, monkeypatch):
    """两种离线调试都只提取一次，并输出相同的完整左右命中框。"""
    image = np.zeros((60, 200), dtype=np.uint8)
    image[14:28, 80:84] = image[14:28, 94:98] = 255
    image[18:32, 5:9] = image[18:32, 192:196] = 255
    image_path = tmp_path / "edge.bmp"
    debug.write_image(image_path, image)

    # 使用真实初筛，记录亮像素与连通域的提取次数。
    monkeypatch.setattr(debug, "analyze_no_text_frame", image_filters.analyze_no_text_frame)
    monkeypatch.setattr(debug, "analyze_edge_text", image_filters.analyze_edge_text)
    mask = Mock(wraps=image_filters.get_bright_pixel_mask)
    components = Mock(wraps=image_filters.find_qualified_components)
    monkeypatch.setattr(image_filters, "get_bright_pixel_mask", mask)
    monkeypatch.setattr(image_filters, "find_qualified_components", components)

    # 单图调试输出实际的踩线字块和标注图。
    result = debug.prepare_debug_image(image_path, debug_cycle.engine, tmp_path / "ocr", 1, input_is_roi=True)
    edge = next(step["result"] for step in result["_result_data"]["steps"] if step["name"] == "edge_filter")
    assert result["success"] and result["edge_excluded"]
    assert result["_result_data"]["edge_filter"]["executed"] is True
    assert edge["boxes"] == [[5, 18, 4, 14], [192, 18, 4, 14]]
    assert (tmp_path / "ocr" / "03_edge_filter.png").is_file()
    assert mask.call_count == components.call_count == 1

    # 位移回放给出相同边缘明细，并在位移判定前结束该帧。
    configuration_path = tmp_path / "replay.yaml"
    configuration_path.write_text("roi: {x: 0, y: 0, w: 200, h: 60}\n", encoding="utf-8")
    replay = displacement_debug.run_displacement_debug(
        [image_path],
        tmp_path / "replay",
        configuration_path=configuration_path,
        input_is_roi=True,
    )
    frame = replay["frames"][0]
    assert frame["edge"] == edge
    assert frame["decision"] == "discard_edge" and frame["displacement"] is None
    assert mask.call_count == components.call_count == 2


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
