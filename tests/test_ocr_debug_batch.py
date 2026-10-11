"""验证 Debug 批次执行、错误状态和阶段日志。"""

import json
from pathlib import Path

import numpy as np
import pytest

from ocr_debug import debug_ocr_image as debug
from src.ocr_pipeline.image_filters import EdgeFilterResult, NoTextFilterResult
from src.ocr_pipeline.config import load_config, ROIConfig, PreprocessConfig, GrayscaleStep
from src.ocr_pipeline.ocr_engine import BeltOCREngine
from src.ocr_pipeline.types import OCRLine


class RecordingBackend:
    def __init__(self):
        self.calls = []
        self.fail_at = None
        self.log_path = None

    def predict_batch(self, images):
        identifiers = [int(image[0, 0, 0]) for image in images]
        self.calls.append(identifiers)
        # 模型调用时开始日志必须已经写入，后续批次不得提前出现。
        if self.log_path:
            log = self.log_path.read_text(encoding="utf-8")
            assert f"Batch {len(self.calls):02d}] 开始识别" in log
            assert f"Batch {len(self.calls) + 1:02d}] 开始识别" not in log
        if len(self.calls) == self.fail_at:
            raise RuntimeError("模拟模型失败")
        return [[OCRLine(f"T{identifier}", [1, 2, 8, 9], identifier / 100)] for identifier in identifiers]


@pytest.fixture
def setup_debug(tmp_path, monkeypatch):
    config = load_config(Path("src/ocr_pipeline/config.yaml"))
    config.roi = ROIConfig(enabled=True, x=3, y=4, w=24, h=20)
    config.preprocess = PreprocessConfig(enabled=True, steps=[GrayscaleStep()])
    backend = RecordingBackend()
    engine = BeltOCREngine(config, backend=backend)
    input_directory = tmp_path / "input"
    input_directory.mkdir()
    monkeypatch.setattr(debug, "analyze_no_text_frame", lambda image: NoTextFilterResult(False, 8, 5, [], None))
    monkeypatch.setattr(
        debug, "analyze_edge_text",
        lambda image, debug_path: EdgeFilterResult(False, (0, 20), 24, 20, .03, 4, 2., 10, 20, 10, 40, 0, 0, []),
    )
    return input_directory, tmp_path / "output", engine, backend


def write_inputs(directory, count):
    for identifier in range(1, count + 1):
        debug.write_image(directory / f"{identifier:03d}.bmp", np.full((32, 40, 3), identifier, dtype=np.uint8))


def read_result(output, identifier):
    return json.loads((output / f"image_{identifier:03d}_{identifier:03d}" / "result.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("count", [1, 8, 9, 16, 20])
def test_batch_order_and_results(setup_debug, count):
    inputs, output, engine, backend = setup_debug
    write_inputs(inputs, count)
    backend.log_path = output / "debug.log"
    summary = debug.run_debug(inputs if count > 1 else inputs / "001.bmp", output, engine=engine)
    batch_size = engine.config.ocr.image_batch_size
    assert backend.calls == [list(range(start, min(start + batch_size, count + 1)))
                             for start in range(1, count + 1, batch_size)]
    assert summary["success"] == count
    assert summary["formal_ocr_batch_count"] == len(backend.calls)
    assert (output / "summary.json").is_file()
    for identifier in range(1, count + 1):
        result = read_result(output, identifier)
        assert result["ocr"]["lines"] == [{"text": f"T{identifier}", "bbox": [4, 6, 11, 13],
                                           "confidence": identifier / 100}]
        assert result["ocr"]["batch_number"] == (identifier - 1) // batch_size + 1
        assert result["ocr"]["elapsed_ms"] is None
        directory = output / f"image_{identifier:03d}_{identifier:03d}"
        assert all((directory / name).is_file() for name in ["00_original.png", "01_roi.png", "02_no_text_filter.png",
                                                            "03_edge_filter.png", "model_input.png", "ocr_result.png"])


@pytest.mark.parametrize("fail_at", [2, 3])
def test_failed_batch_preserves_completed_results(setup_debug, fail_at):
    inputs, output, engine, backend = setup_debug
    write_inputs(inputs, 20)
    backend.fail_at = fail_at
    summary = debug.run_debug(inputs, output, engine=engine)
    succeeded = (fail_at - 1) * engine.config.ocr.image_batch_size
    failed = min(engine.config.ocr.image_batch_size, 20 - succeeded)
    assert summary["success"] == succeeded
    assert summary["failed"] == failed
    assert summary["not_executed"] == 20 - succeeded - failed
    assert summary["formal_ocr_batch_count"] == fail_at - 1
    assert len(backend.calls) == fail_at
    for identifier in range(1, succeeded + 1):
        assert read_result(output, identifier)["status"] == "success"
        assert (output / f"image_{identifier:03d}_{identifier:03d}" / "ocr_result.png").is_file()
    for record in summary["batches"]:
        expected = "success" if record["batch_number"] < fail_at else (
            "failed" if record["batch_number"] == fail_at else "not_executed")
        assert record["status"] == expected
        if expected == "not_executed":
            assert record["elapsed_ms"] is None
            assert read_result(output, record["image_indices"][0])["ocr"]["executed"] is False


def test_filters_are_disjoint_and_diagnostic_is_separate(setup_debug, monkeypatch):
    inputs, output, engine, backend = setup_debug
    write_inputs(inputs, 3)
    monkeypatch.setattr(debug, "analyze_no_text_frame", lambda image: NoTextFilterResult(True, 1, 1, [], None))
    monkeypatch.setattr(
        debug, "analyze_edge_text",
        lambda image, debug_path: EdgeFilterResult(True, (0, 20), 24, 20, .03, 4, 2., 10, 20, 10, 40, 1, 1, []),
    )
    summary = debug.run_debug(inputs, output, engine=engine)
    assert summary["no_text_excluded_count"] == 3
    assert summary["edge_excluded_count"] == 0
    assert summary["formal_qualified_count"] == summary["formal_ocr_batch_count"] == 0
    assert summary["diagnostic_image_count"] == 3
    assert backend.calls == [[1, 2, 3]]
    assert read_result(output, 1)["edge_filter"]["excluded"] is True


@pytest.mark.parametrize(
    "stage", ["read_image", "prepare_roi", "analyze_no_text_frame", "analyze_edge_text", "process"]
)
def test_preparation_failure_has_no_false_pass_log(setup_debug, monkeypatch, stage):
    inputs, output, engine, backend = setup_debug
    write_inputs(inputs, 2)
    target = engine.preprocessor if stage == "process" else debug
    original = getattr(target, stage)
    calls = []

    def fail_first(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise ValueError("阶段失败")
        return original(*args, **kwargs)

    monkeypatch.setattr(target, stage, fail_first)
    summary = debug.run_debug(inputs, output, engine=engine)
    assert summary["failed"] == 1
    assert summary["success"] == 1
    assert backend.calls == [[2]]
    log = (output / "debug.log").read_text(encoding="utf-8")
    frame_log = next(line for line in log.splitlines() if "[001/002]" in line)
    assert "图片处理失败" in frame_log and "未进入OCR" in frame_log
    assert "通过" not in frame_log and "等待OCR" not in frame_log and "0.0ms" not in frame_log
    assert read_result(output, 1)["failure_stage"]


def test_verbose_and_repeated_logging(setup_debug, capsys):
    inputs, output, engine, backend = setup_debug
    write_inputs(inputs, 1)
    debug.run_debug(inputs, output, engine=engine)
    assert "参数=" not in capsys.readouterr().err
    debug.run_debug(inputs, output, engine=engine, verbose=True)
    console = capsys.readouterr().err
    log = (output / "debug.log").read_text(encoding="utf-8")
    for key in ["actual", "component_count", "max_cluster_count", "min_cluster_component_count",
                "edge_width", "left_hits", "right_hits", "sigma", "grayscale", "步骤耗时", "OCR实际结果"]:
        assert key in log and key in console
    assert log.count("[正式 Batch 01] 开始识别") == 1
    assert not debug.logger.handlers
