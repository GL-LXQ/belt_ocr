"""验证 Debug 周期执行、阶段诊断、错误状态和日志。"""

import json

import numpy as np
import pytest

from ocr_debug import debug_ocr_image as debug
from src.ocr_pipeline.backends.paddle_ocr_backend import TextRegion
from src.ocr_pipeline.image_filters import EdgeFilterResult, NoTextFilterResult
from src.ocr_pipeline.config import (
    AppConfig,
    GrayscaleStep,
    PreprocessConfig,
    ROIConfig,
)
from src.ocr_pipeline.ocr_engine import BeltOCREngine
from src.ocr_pipeline.types import OCRLine, TextOrientationUnknownError


class RecordingBackend:
    """记录周期请求，并模拟统一核心已完成的阶段诊断。"""

    def __init__(self, image_batch_size, recognition_batch_size):
        self.image_batch_size = image_batch_size
        self.recognition_batch_size = recognition_batch_size
        self.calls = []
        self.fail_at = None
        self.unknown_requests = set()
        self.log_path = None

    def predict_cycle(self, images, *, diagnostic_callback=None):
        """按周期返回逐图结果，并交付已完成的 DET、REC 和方向统计。"""
        identifiers = [int(image[0, 0, 0]) for image in images]
        self.calls.append(identifiers)

        # 模型调用前应已写入当前组的周期开始日志。
        if self.log_path:
            log = self.log_path.read_text(encoding="utf-8")
            assert "【正式组·周期】" in log
            assert "Batch 01] 开始识别" not in log

        # 为整个请求准备原始识别行和固定检测框。
        direction = None
        classification_call_count = 0
        orientation_reported = False
        orientation_status = "failed"
        raw_lines = [
            [OCRLine(f"T{identifier}", [1, 2, 8, 9], identifier / 100)]
            for identifier in identifiers
        ]
        polygon = np.array([[1, 2], [8, 2], [8, 9], [1, 9]], dtype=np.float32)
        try:
            # 分批报告已完成检测，指定批次可模拟真实执行失败。
            for batch_start in range(0, len(images), self.image_batch_size):
                batch_end = min(batch_start + self.image_batch_size, len(images))
                batch_number = batch_start // self.image_batch_size + 1
                if len(self.calls) == 1 and batch_number == self.fail_at:
                    raise RuntimeError("模拟模型失败")
                if diagnostic_callback is not None:
                    diagnostic_callback({
                        "stage": "detection",
                        "batch_number": batch_number,
                        "start_index": batch_start,
                        "image_count": batch_end - batch_start,
                        "elapsed_ms": float(batch_number),
                        "regions": [
                            TextRegion(image_index, 0, polygon, images[image_index])
                            for image_index in range(batch_start, batch_end)
                        ],
                    })

            # 每次周期独立判断方向，方向未知时跳过全部 REC。
            classification_call_count = 1
            unknown_direction = len(self.calls) in self.unknown_requests

            # 在分类结果前交付本轮实际提交的文字区域。
            if diagnostic_callback is not None:
                diagnostic_callback({
                    "stage": "classification_input",
                    "call_number": 1,
                    "regions": [
                        TextRegion(
                            min(candidate_index, len(images) - 1),
                            0,
                            polygon,
                            images[min(candidate_index, len(images) - 1)],
                        )
                        for candidate_index in range(2)
                    ],
                })

                # 报告模拟模型已完成的方向分类结果。
                diagnostic_callback({
                    "stage": "classification",
                    "call_number": 1,
                    "supplemental": False,
                    "reason": None,
                    "candidate_count": 2,
                    "confidence_threshold": 0.90,
                    "elapsed_ms": 1.0,
                    "candidates": [
                        {
                            "image_index": min(candidate_index, len(images) - 1),
                            "line_index": 0,
                            "direction": (
                                180 if unknown_direction and candidate_index else 0
                            ),
                            "confidence": 0.98,
                            "reliable": True,
                        }
                        for candidate_index in range(2)
                    ],
                })
            if unknown_direction:
                orientation_status = "unknown"
                raise TextOrientationUnknownError("无法确定文字方向。")
            direction = 0
            orientation_status = "reliable"
            if diagnostic_callback is not None:
                diagnostic_callback({
                    "stage": "orientation",
                    "direction": direction,
                    "cls_calls": classification_call_count,
                    "elapsed_ms": 1.0,
                    "status": orientation_status,
                    "candidate_count": 2,
                    "reason": None,
                })
                orientation_reported = True

            # 按图片批次报告原始识别行和共享批次耗时。
            for batch_start in range(0, len(images), self.image_batch_size):
                batch_end = min(batch_start + self.image_batch_size, len(images))
                batch_number = batch_start // self.image_batch_size + 1
                if diagnostic_callback is not None:
                    diagnostic_callback({
                        "stage": "recognition",
                        "batch_number": batch_number,
                        "start_index": batch_start,
                        "image_count": batch_end - batch_start,
                        "elapsed_ms": float(batch_number + 10),
                        "region_count": batch_end - batch_start,
                        "recognition_batch_size": self.recognition_batch_size,
                        "raw_lines": raw_lines[batch_start:batch_end],
                    })
            return raw_lines
        finally:
            # 正常、方向未知和执行故障均提供已完成的分类统计。
            if diagnostic_callback is not None and not orientation_reported:
                diagnostic_callback({
                    "stage": "orientation",
                    "direction": direction,
                    "cls_calls": classification_call_count,
                    "elapsed_ms": float(classification_call_count),
                    "status": orientation_status,
                    "candidate_count": 2 if classification_call_count else 0,
                    "reason": (
                        "可靠方向存在冲突" if orientation_status == "unknown" else None
                    ),
                })


@pytest.fixture
def setup_debug(tmp_path, monkeypatch):
    """创建保留真实预处理、坐标还原和诊断输出的调试引擎。"""
    config = AppConfig()
    config.roi = ROIConfig(enabled=True, x=3, y=4, w=24, h=20)
    config.preprocess = PreprocessConfig(enabled=True, steps=[GrayscaleStep()])
    config.filters.discard_edge_lines = False
    backend = RecordingBackend(
        config.ocr.image_batch_size, config.ocr.recognition_batch_size
    )
    engine = BeltOCREngine(config, backend=backend)
    input_directory = tmp_path / "input"
    input_directory.mkdir()
    # 默认保留所有图片，单独测试按需替换初筛结果。
    monkeypatch.setattr(
        debug,
        "analyze_no_text_frame",
        lambda image: NoTextFilterResult(False, 8, 5, [], None),
    )
    monkeypatch.setattr(
        debug, "analyze_edge_text",
        lambda image, debug_path: EdgeFilterResult(
            False,
            (0, 20),
            24,
            20,
            .03,
            4,
            2.,
            10,
            20,
            10,
            40,
            0,
            0,
            [],
        ),
    )
    return input_directory, tmp_path / "output", engine, backend


def write_inputs(directory, count):
    """写入带编号像素的测试图片。"""
    for identifier in range(1, count + 1):
        debug.write_image(
            directory / f"{identifier:03d}.bmp",
            np.full((32, 40, 3), identifier, dtype=np.uint8),
        )


def read_result(output, identifier):
    """读取指定图片已保存的诊断结果。"""
    result_path = output / f"image_{identifier:03d}_{identifier:03d}" / "result.json"
    return json.loads(result_path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("count", [1, 8, 9, 16, 20, 24])
def test_cycle_order_and_results(setup_debug, count):
    """验证单图和文件夹均只提交一个周期，并保留逐图诊断。"""
    inputs, output, engine, backend = setup_debug
    write_inputs(inputs, count)
    backend.log_path = output / "debug.log"
    input_path = inputs if count > 1 else inputs / "001.bmp"
    summary = debug.run_debug(input_path, output, engine=engine)

    # 请求顺序覆盖全部图片，阶段批次按真实事件分别计数。
    batch_size = engine.config.ocr.image_batch_size
    batch_count = (count + batch_size - 1) // batch_size
    assert backend.calls == [list(range(1, count + 1))]
    assert summary["success"] == count
    assert summary["formal_ocr_cycle_count"] == 1
    assert summary["formal_detection_batch_count"] == batch_count
    assert summary["formal_recognition_call_count"] == batch_count
    assert summary["formal_ocr_elapsed_ms"] == summary["cycles"][0]["elapsed_ms"]
    assert summary["cycles"][0]["cls_calls"] == 1
    assert "formal_ocr_batch_count" not in summary
    assert (output / "summary.json").is_file()
    # 逐图保留原始行、还原坐标和批次耗时，不生成虚假的单图耗时。
    for identifier in range(1, count + 1):
        result = read_result(output, identifier)
        assert result["ocr"]["lines"] == [{
            "text": f"T{identifier}",
            "bbox": [4, 6, 11, 13],
            "confidence": identifier / 100,
        }]
        batch_number = (identifier - 1) // batch_size + 1
        assert result["ocr"]["detection_batch_number"] == batch_number
        assert result["ocr"]["detection_batch_elapsed_ms"] == float(batch_number)
        assert result["ocr"]["recognition_batch_elapsed_ms"] == batch_number + 10
        assert "elapsed_ms" not in result["ocr"]
        assert "batch_elapsed_ms" not in result["ocr"]
        assert result["ocr"]["raw_lines"][0]["bbox"] == [1, 2, 8, 9]

        # 各阶段图片、DET 标注和最终标注继续写入独立目录。
        directory = output / f"image_{identifier:03d}_{identifier:03d}"
        assert all((directory / name).is_file() for name in [
            "00_original.png",
            "01_roi.png",
            "02_no_text_filter.png",
            "03_edge_filter.png",
            "model_input.png",
            "det/det_result.png",
            "ocr_result.png",
        ])

        # 裁剪图和分类图分别引用当前图片目录中的实际文件。
        assert result["ocr"]["detection_image"] == "det/det_result.png"
        assert result["ocr"]["det_crops"] == ["det/first_det_crops/crop_01.png"]
        input_count = 2 if count == 1 else int(identifier <= 2)
        assert result["ocr"]["cls_inputs"] == [
            f"cls/input_{input_number:02d}.png"
            for input_number in range(1, input_count + 1)
        ]
        assert not (directory / "det_result.png").exists()

        # 模拟后端直接使用模型输入作为裁剪图，保存时不得改动像素。
        model_input = debug.read_image(directory / "model_input.png")
        np.testing.assert_array_equal(
            debug.read_image(directory / "det/first_det_crops/crop_01.png"), model_input
        )
        for input_name in result["ocr"]["cls_inputs"]:
            np.testing.assert_array_equal(
                debug.read_image(directory / input_name), model_input
            )
        if not input_count:
            assert not (directory / "cls").exists()


@pytest.mark.parametrize("fail_at", [2, 3])
def test_failed_cycle_preserves_completed_diagnostics(setup_debug, fail_at):
    """验证周期失败时整组标记故障，已完成 DET 诊断仍保留。"""
    inputs, output, engine, backend = setup_debug
    write_inputs(inputs, 20)
    backend.fail_at = fail_at
    summary = debug.run_debug(inputs, output, engine=engine)
    assert summary["success"] == summary["review_required"] == 0
    assert summary["failed"] == 20
    assert summary["formal_ocr_cycle_count"] == 1
    assert summary["formal_detection_batch_count"] == fail_at - 1
    assert summary["formal_recognition_call_count"] == 0
    assert backend.calls == [list(range(1, 21))]
    assert summary["cycles"][0]["status"] == "failed"
    assert all(record["stage"] == "detection" for record in summary["batches"])
    assert all(record["status"] == "success" for record in summary["batches"])

    # 已完成检测的图片保留框，其余图片没有虚构的检测或识别结果。
    completed_images = (fail_at - 1) * engine.config.ocr.image_batch_size
    for identifier in range(1, 21):
        result = read_result(output, identifier)
        assert result["status"] == "failed"
        assert result["ocr"]["recognition_executed"] is False
        assert result["ocr"]["raw_lines"] == result["ocr"]["lines"] == []
        assert bool(result["ocr"]["detection_regions"]) == (
            identifier <= completed_images
        )

        # 只为完成检测的图片保存裁剪图，故障前没有执行分类。
        assert result["ocr"]["det_crops"] == (
            ["det/first_det_crops/crop_01.png"] if identifier <= completed_images else []
        )
        assert result["ocr"]["cls_inputs"] == []


def test_filters_are_disjoint_and_diagnostic_is_separate(setup_debug, monkeypatch):
    """验证无字与边缘统计互斥，被过滤图片仅进入诊断周期。"""
    inputs, output, engine, backend = setup_debug
    write_inputs(inputs, 3)
    monkeypatch.setattr(
        debug,
        "analyze_no_text_frame",
        lambda image: NoTextFilterResult(True, 1, 1, [], None),
    )
    monkeypatch.setattr(
        debug, "analyze_edge_text",
        lambda image, debug_path: EdgeFilterResult(
            True,
            (0, 20),
            24,
            20,
            .03,
            4,
            2.,
            10,
            20,
            10,
            40,
            1,
            1,
            [],
        ),
    )
    summary = debug.run_debug(inputs, output, engine=engine)
    assert summary["no_text_excluded_count"] == 3
    assert summary["edge_excluded_count"] == 0
    assert summary["formal_qualified_count"] == summary["formal_ocr_cycle_count"] == 0
    assert summary["formal_detection_batch_count"] == 0
    assert summary["diagnostic_image_count"] == 3
    assert summary["diagnostic_ocr_cycle_count"] == 1
    assert backend.calls == [[1, 2, 3]]
    assert read_result(output, 1)["edge_filter"]["excluded"] is True


def test_formal_failure_does_not_block_diagnostic_cycle(setup_debug, monkeypatch):
    """验证正式组故障后，仅调试组仍独立执行。"""
    inputs, output, engine, backend = setup_debug
    write_inputs(inputs, 4)
    backend.fail_at = 1
    monkeypatch.setattr(
        debug,
        "analyze_no_text_frame",
        lambda image: NoTextFilterResult(bool(image[0, 0, 0] % 2), 8, 5, [], None),
    )
    summary = debug.run_debug(inputs, output, engine=engine)

    assert backend.calls == [[2, 4], [1, 3]]
    assert summary["failed"] == summary["success"] == 2
    assert [cycle["status"] for cycle in summary["cycles"]] == ["failed", "success"]
    assert summary["formal_ocr_cycle_count"] == 1
    assert summary["diagnostic_ocr_cycle_count"] == 1
    assert read_result(output, 2)["status"] == "failed"
    assert read_result(output, 1)["status"] == "success"


def test_unknown_direction_is_review_and_next_request_is_independent(setup_debug):
    """验证方向未知保留 DET，并且不影响同一引擎的下一次请求。"""
    inputs, output, engine, backend = setup_debug
    write_inputs(inputs, 1)
    backend.unknown_requests.add(1)
    summary = debug.run_debug(inputs / "001.bmp", output, engine=engine)

    assert summary["failed"] == summary["success"] == 0
    assert summary["review_required"] == 1
    assert summary["formal_recognition_call_count"] == 0
    result = read_result(output, 1)
    assert result["status"] == "review_required"
    assert result["review_reason"] == "无法确定文字方向。"
    assert result["error"] is None
    assert result["ocr"]["raw_lines"] == result["ocr"]["lines"] == []
    assert len(result["ocr"]["detection_regions"]) == 1
    assert result["ocr"]["recognition_executed"] is False
    assert "无法确定文字方向。" in (output / "debug.log").read_text(encoding="utf-8")

    # 方向未知时仍保留检测图和本次已经提交的分类输入图。
    directory = output / "image_001_001"
    assert result["ocr"]["det_crops"] == ["det/first_det_crops/crop_01.png"]
    assert result["ocr"]["cls_inputs"] == [
        "cls/input_01.png", "cls/input_02.png"
    ]
    assert all(
        (directory / relative_path).is_file()
        for relative_path in [
            result["ocr"]["detection_image"],
            *result["ocr"]["det_crops"],
            *result["ocr"]["cls_inputs"],
        ]
    )

    # 重用同一引擎发起新请求，方向和正式文字结果独立产生。
    next_summary = debug.run_debug(inputs, output, engine=engine)
    assert backend.calls == [[1], [1]]
    assert next_summary["success"] == 1
    assert next_summary["review_required"] == 0
    assert read_result(output, 1)["ocr"]["lines"][0]["text"] == "T1"


@pytest.mark.parametrize(
    "stage",
    [
        "read_image",
        "prepare_roi",
        "analyze_no_text_frame",
        "analyze_edge_text",
        "process",
    ],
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
    frame_log = log.split("【图片001】", 1)[1].split("【图片002】", 1)[0]
    failure_log = next(line for line in frame_log.splitlines() if "失败" in line)
    assert "阶段失败" in failure_log
    assert "通过" not in failure_log and "等待OCR" not in failure_log
    assert "0.0ms" not in failure_log
    assert "06 模型输入：准备完成" not in frame_log
    assert read_result(output, 1)["failure_stage"]


def test_verbose_and_repeated_logging(setup_debug, capsys):
    inputs, output, engine, backend = setup_debug
    write_inputs(inputs, 1)
    debug.run_debug(inputs, output, engine=engine)
    default_console = capsys.readouterr().err
    assert "min_cluster_component_count" not in default_console
    assert "'raw_lines':" not in default_console
    debug.run_debug(inputs, output, engine=engine, verbose=True)
    console = capsys.readouterr().err
    log = (output / "debug.log").read_text(encoding="utf-8")
    for key in [
        "actual", "min_cluster_component_count", "edge_width", "sigma",
        "grayscale", "原图文字框",
    ]:
        assert key in log and key in console
    assert log.count("【正式组·周期】开始识别") == 1
    assert "'raw_lines':" not in console
    assert not debug.logger.handlers
