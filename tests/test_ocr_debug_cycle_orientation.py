"""使用真实周期核心验证调试判向、裁剪保存和失败边界。"""

import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
import numpy as np
import pytest

from ocr_debug import debug_ocr_image as debug
from src.ocr_pipeline.backends.paddle_ocr_backend import PaddleOCRBackend
from src.ocr_pipeline.config import ROIConfig, AppConfig, GrayscaleStep, PreprocessConfig
from src.ocr_pipeline.image_filters import EdgeFilterResult, NoTextFilterResult
from src.ocr_pipeline.ocr_engine import BeltOCREngine
from test_two_stage_detection import create_polygon


class RecordingModels:
    """记录两阶段模型输入，按图片编号返回模拟文字框。"""

    def __init__(self):
        self.detection_calls = []
        self.recognition_calls = []
        self.polygons = {}
        self.fail_at = None

    def detect(self, *, input, batch_size, **kwargs):
        self.detection_calls.append((input, batch_size))
        if len(self.detection_calls) == self.fail_at:
            raise RuntimeError("模拟 DET 失败")
        return [
            {
                "dt_polys": self.polygons.get(
                    int(image[0, 0, 0]),
                    [create_polygon(40, 100), create_polygon(140, 180)],
                ),
            }
            for image in input
        ]

    def recognize(self, *, input, batch_size):
        self.recognition_calls.append((input, batch_size))
        return [{"rec_text": "1234567A", "rec_score": 0.99} for image in input]


@pytest.fixture
def debug_cycle(tmp_path, monkeypatch):
    """使用真实引擎和两种模拟模型创建独立调试环境。"""
    models = RecordingModels()
    constructors = SimpleNamespace(
        TextDetection=Mock(return_value=SimpleNamespace(predict=models.detect)),
        TextRecognition=Mock(return_value=SimpleNamespace(predict=models.recognize)),
    )
    monkeypatch.setitem(sys.modules, "paddleocr", constructors)
    configuration = AppConfig(
        roi=ROIConfig(x=0, y=0, w=240, h=100),
        preprocess=PreprocessConfig(steps=[GrayscaleStep()]),
    )
    configuration.ocr.image_batch_size = 8
    configuration.ocr.recognition_batch_size = 5
    backend = PaddleOCRBackend(configuration.ocr)
    engine = BeltOCREngine(configuration, backend=backend)

    # 流程专项让图片通过初筛，筛选专项单独替换对应结果。
    monkeypatch.setattr(
        debug, "analyze_no_text_frame",
        lambda image: NoTextFilterResult(False, 8, 5, [], None),
    )
    monkeypatch.setattr(
        debug, "analyze_edge_text",
        lambda image, debug_path: EdgeFilterResult(
            False, (0, 100), 240, 100, .03, 7, 2., 10, 20, 10, 30, 0, 0, []
        ),
    )
    input_directory = tmp_path / "input"
    input_directory.mkdir()
    return SimpleNamespace(
        models=models,
        engine=engine,
        input_directory=input_directory,
        output_directory=tmp_path / "output",
    )


def write_inputs(directory, count):
    """保存带编号和不对称像素的图片，供旋转前后比对。"""
    images = []
    for identifier in range(1, count + 1):
        image = np.full((100, 240, 3), identifier, dtype=np.uint8)
        image[15:25, 42:72] = 100 + identifier
        debug.write_image(directory / f"{identifier:03d}.bmp", image)
        images.append(image)
    return images


def read_result(output_directory, identifier):
    directory = output_directory / f"image_{identifier:03d}_{identifier:03d}"
    return json.loads((directory / "result.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("direction", [0, 180])
def test_debug_saves_corrected_crops_and_original_coordinate_results(
    debug_cycle, direction
):
    write_inputs(debug_cycle.input_directory, 3)
    if direction == 180:
        debug_cycle.engine.backend._orientation_zero_degree_width_order = "ascending"
    summary = debug.run_debug(
        debug_cycle.input_directory, debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    assert summary["success"] == 3
    assert summary["cycles"][0]["direction"] == direction
    report = summary["cycles"][0]["orientation"]
    assert report["source_image_index"] == 1
    assert report["selected"]["group_count"] == 2
    assert [group["height"] for group in report["selected"]["groups"]] == [40, 40]

    # 第二次 DET 输入文件与模型输入逐像素一致，REC 文件保持正向。
    for identifier in range(1, 4):
        directory = debug_cycle.output_directory / f"image_{identifier:03d}_{identifier:03d}"
        result = read_result(debug_cycle.output_directory, identifier)
        information = result["ocr"]["two_stage_det"]
        saved_input = debug.read_image(
            directory / information["crops"][0]["input_image"]
        )
        actual_input = debug_cycle.models.detection_calls[identifier][0][0]
        np.testing.assert_array_equal(saved_input, actual_input)
        original = debug.read_image(directory / "model_input.png")[:, :220]
        expected = cv2.rotate(original, cv2.ROTATE_180) if direction else original
        np.testing.assert_array_equal(saved_input, expected)
        assert information["second"]["final_boxes"]
        assert not (directory / "cls").exists()
        assert "cls_inputs" not in result["ocr"]
    saved_recognition = [
        debug.read_image(
            debug_cycle.output_directory
            / f"image_{identifier:03d}_{identifier:03d}"
            / path
        )
        for identifier in range(1, 4)
        for path in read_result(debug_cycle.output_directory, identifier)["ocr"][
            "det_crops"
        ]
    ]
    actual_recognition = [
        image
        for images, batch_size in debug_cycle.models.recognition_calls
        for image in images
    ]
    for saved, actual in zip(saved_recognition, actual_recognition):
        np.testing.assert_array_equal(saved, actual)


def test_unknown_direction_saves_first_pass_only(debug_cycle):
    write_inputs(debug_cycle.input_directory, 2)
    debug_cycle.models.polygons = {
        identifier: [create_polygon(40, 100)] for identifier in (1, 2)
    }
    summary = debug.run_debug(
        debug_cycle.input_directory, debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    assert summary["review_required"] == 2
    assert summary["failed"] == 0
    assert len(debug_cycle.models.detection_calls) == 1
    assert not debug_cycle.models.recognition_calls
    result = read_result(debug_cycle.output_directory, 1)
    assert result["ocr"]["review_reason"] == "无法确定文字方向。"
    assert result["ocr"]["two_stage_det"]["second"]["status"] == "not_started"
    assert result["ocr"]["orientation"]["candidates"][0]["reason"] == "有效文字组不足两个"
    directory = debug_cycle.output_directory / "image_001_001"
    assert (directory / "det/first_det_boxes.json").exists()
    assert not (directory / "det/second_det_groups").exists()


@pytest.mark.parametrize("failed_call", [1, 2])
def test_model_failure_is_not_orientation_review(debug_cycle, failed_call):
    write_inputs(debug_cycle.input_directory, 2)
    debug_cycle.models.fail_at = failed_call
    summary = debug.run_debug(
        debug_cycle.input_directory, debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    assert summary["failed"] == 2
    assert summary["review_required"] == 0
    assert not debug_cycle.models.recognition_calls


def test_debug_and_production_return_same_blocks(debug_cycle):
    images = write_inputs(debug_cycle.input_directory, 2)
    summary = debug.run_debug(
        debug_cycle.input_directory, debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    metadata = {
        "roi_width": 240,
        "roi_height": 100,
        "off_x": 0,
        "off_y": 0,
        "scale_x": 1.0,
        "scale_y": 1.0,
        "output_scale_x": 1.0,
        "output_scale_y": 1.0,
    }
    results = debug_cycle.engine.process_preprocessed_cycle(
        [(image, metadata) for image in images]
    )
    assert summary["success"] == 2
    for identifier, result in enumerate(results, 1):
        assert (
            result["blocks"]
            == read_result(debug_cycle.output_directory, identifier)["ocr"]["blocks"]
        )
