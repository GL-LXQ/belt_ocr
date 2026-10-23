"""使用模拟模型验证调试工具复用真实周期方向识别流程。"""

import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
import numpy as np
import pytest

from ocr_debug import debug_ocr_image as debug
from src.ocr_pipeline.backends.paddle_ocr_backend import PaddleOCRBackend
from src.ocr_pipeline.config import AppConfig, GrayscaleStep, PreprocessConfig
from src.ocr_pipeline.image_filters import EdgeFilterResult, NoTextFilterResult
from src.ocr_pipeline.ocr_engine import BeltOCREngine


def create_polygon():
    """生成位于图片内部的横向文字框。"""
    return np.array([
        [12, 15],
        [132, 15],
        [132, 35],
        [12, 35],
    ], dtype=np.float32)


def create_classification(direction, confidence=0.99):
    """生成官方方向类别和置信度。"""
    return {
        "label_names": [f"{direction}_degree"],
        "scores": [confidence],
    }


class RecordingModels:
    """记录真实后端交给模拟检测、分类和识别模型的图片。"""

    def __init__(self):
        self.detection_calls = []
        self.classification_calls = []
        self.recognition_calls = []
        self.classification_batches = []
        self.polygons = {}

    def detect(self, *, input, batch_size, **kwargs):
        """为各图片返回文字框并记录检测批次。"""
        self.detection_calls.append((input, batch_size))
        return [
            {
                "dt_polys": self.polygons.get(
                    int(image[0, 0, 0]), [create_polygon()]
                ),
            }
            for image in input
        ]

    def classify(self, *, input, batch_size):
        """按预设批次返回分类结果或模型异常。"""
        self.classification_calls.append((input, batch_size))
        classification = self.classification_batches.pop(0)
        if isinstance(classification, Exception):
            raise classification
        return classification

    def recognize(self, *, input, batch_size):
        """按裁剪图中的图片编号返回文字。"""
        self.recognition_calls.append((input, batch_size))
        return [
            {
                "rec_text": f"BELT{int(np.min(image)):03d}",
                "rec_score": 0.98,
            }
            for image in input
        ]


@pytest.fixture
def debug_cycle(tmp_path, monkeypatch):
    """构造使用真实周期引擎和模拟模型的调试环境。"""
    models = RecordingModels()
    constructors = SimpleNamespace(
        TextDetection=Mock(return_value=SimpleNamespace(predict=models.detect)),
        TextLineOrientationClassification=Mock(
            return_value=SimpleNamespace(predict=models.classify)
        ),
        TextRecognition=Mock(
            return_value=SimpleNamespace(predict=models.recognize)
        ),
    )
    monkeypatch.setitem(sys.modules, "paddleocr", constructors)

    # 使用图片原尺寸和灰度增强，保留用于核对方向的不对称像素。
    configuration = AppConfig(preprocess=PreprocessConfig(steps=[GrayscaleStep()]))
    configuration.ocr.image_batch_size = 8
    configuration.ocr.recognition_batch_size = 5
    backend = PaddleOCRBackend(configuration.ocr)
    engine = BeltOCREngine(configuration, backend=backend)

    # 默认让图片通过初筛，单独在分组测试中设置被过滤图片。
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
    """保存带图片编号和不对称文字区域的原图。"""
    images = []
    for identifier in range(1, count + 1):
        image = np.full((100, 240, 3), identifier, dtype=np.uint8)
        image[15:25, 12:72] = 100 + identifier
        debug.write_image(directory / f"{identifier:03d}.bmp", image)
        images.append(image)
    return images


def read_result(output_directory, identifier):
    """读取指定图片的落盘调试结果。"""
    result_directory = f"image_{identifier:03d}_{identifier:03d}"
    return json.loads(
        (output_directory / result_directory / "result.json").read_text(
            encoding="utf-8"
        )
    )


@pytest.mark.parametrize("direction", [0, 180])
def test_twenty_four_images_share_one_orientation(debug_cycle, direction):
    models = debug_cycle.models
    images = write_inputs(debug_cycle.input_directory, 24)
    models.classification_batches = [[create_classification(direction)] * 2]

    summary = debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )

    # 整组只执行一次方向分类，检测和识别继续使用原批大小。
    assert summary["success"] == 24
    assert summary["failed"] == summary["review_required"] == 0
    assert [len(call[0]) for call in models.detection_calls] == [8, 8, 8]
    assert [call[1] for call in models.detection_calls] == [8, 8, 8]
    assert [len(call[0]) for call in models.classification_calls] == [2]
    assert [len(call[0]) for call in models.recognition_calls] == [8, 8, 8]
    assert [call[1] for call in models.recognition_calls] == [5, 5, 5]

    # 逐图核对旋转后的裁剪像素、原始文字框和保存的调试信息。
    recognized_images = [
        image for call in models.recognition_calls for image in call[0]
    ]
    for identifier, original, crop in zip(range(1, 25), images, recognized_images):
        expected = PaddleOCRBackend._crop_polygon(original, create_polygon())
        if direction == 180:
            expected = cv2.rotate(expected, cv2.ROTATE_180)
        np.testing.assert_array_equal(crop, expected)
        result = read_result(debug_cycle.output_directory, identifier)
        assert result["ocr"]["raw_lines"][0]["text"] == f"BELT{identifier:03d}"
        assert result["ocr"]["lines"][0]["bbox"] == [12, 15, 132, 35]
        assert result["ocr"]["detection_regions"]
        directory = (
            debug_cycle.output_directory
            / f"image_{identifier:03d}_{identifier:03d}"
        )
        assert (directory / result["ocr"]["detection_image"]).is_file()
        assert (directory / "ocr_result.png").is_file()
        assert (directory / "model_input.png").is_file()

    # 独立记录检测和识别批次实测耗时，不拆摊整个周期耗时。
    assert len(summary["cycles"]) == 1
    assert [record["stage"] for record in summary["batches"]].count(
        "detection"
    ) == 3
    assert [record["stage"] for record in summary["batches"]].count(
        "recognition"
    ) == 3
    assert summary["formal_recognition_call_count"] == 3
    for record in summary["batches"]:
        if record["stage"] == "recognition":
            assert record["region_count"] == 8
            assert record["recognition_batch_size"] == 5
    assert all(record["elapsed_ms"] >= 0 for record in summary["batches"])


@pytest.mark.parametrize(
    "first_scores, supplemental_scores, expected_sizes",
    [
        ([0.99, 0.5], [0.99], [2, 1]),
        ([0.5, 0.5], [0.99, 0.99], [2, 2]),
    ],
)
def test_debug_supplements_orientation_once(
    debug_cycle, first_scores, supplemental_scores, expected_sizes
):
    write_inputs(debug_cycle.input_directory, 4)
    models = debug_cycle.models
    models.classification_batches = [
        [create_classification(180, score) for score in first_scores],
        [create_classification(180, score) for score in supplemental_scores],
    ]

    summary = debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )

    assert summary["success"] == 4
    assert summary["review_required"] == summary["failed"] == 0
    assert [len(call[0]) for call in models.classification_calls] == expected_sizes
    assert len(models.detection_calls) == len(models.recognition_calls) == 1


@pytest.mark.parametrize("last_score", [0.987654321, 0.5])
def test_debug_preserves_third_round_inputs_and_raw_scores(debug_cycle, last_score):
    # 前两轮只得到一个可靠方向，第三轮补一个新的文字框。
    write_inputs(debug_cycle.input_directory, 4)
    models = debug_cycle.models
    models.classification_batches = [
        [create_classification(180, 0.99), create_classification(0, 0.5)],
        [create_classification(0, 0.5)],
        [create_classification(180, last_score)],
    ]
    summary = debug.run_debug(
        debug_cycle.input_directory, debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )

    # 调试摘要保留三轮记录，成功与复核都保存实际执行的输入。
    confirmed = last_score >= 0.90
    assert summary["success"] == (4 if confirmed else 0)
    assert summary["review_required"] == (0 if confirmed else 4)
    assert summary["failed"] == 0
    cycle = summary["cycles"][0]
    assert cycle["cls_calls"] == 3
    assert cycle["classification_rounds"][2]["candidates"][0]["confidence"] == last_score
    assert [call[1] for call in models.classification_calls] == [2, 1, 1]
    actual_inputs = [image for call in models.classification_calls for image in call[0]]
    for identifier, input_image in enumerate(actual_inputs, start=1):
        result = read_result(debug_cycle.output_directory, identifier)
        directory = debug_cycle.output_directory / f"image_{identifier:03d}_{identifier:03d}"
        assert len(result["ocr"]["cls_inputs"]) == 1
        saved_image = cv2.imread(str(directory / result["ocr"]["cls_inputs"][0]))
        np.testing.assert_array_equal(saved_image, input_image)


@pytest.mark.parametrize("single_image", [False, True])
def test_unknown_direction_keeps_detection_without_recognition(
    debug_cycle, single_image
):
    count = 1 if single_image else 2
    write_inputs(debug_cycle.input_directory, count)
    models = debug_cycle.models
    models.classification_batches = [[
        create_classification(0), create_classification(180)
    ]]
    input_path = (
        debug_cycle.input_directory / "001.bmp"
        if single_image else debug_cycle.input_directory
    )

    summary = debug.run_debug(
        input_path, debug_cycle.output_directory, engine=debug_cycle.engine
    )

    # 单框不足或可靠方向冲突均进入复核，不执行任何文字识别。
    assert summary["review_required"] == count
    assert summary["failed"] == 0
    assert models.recognition_calls == []
    assert len(models.classification_calls) == (0 if single_image else 1)
    assert "无法确定文字方向。" in (
        debug_cycle.output_directory / "debug.log"
    ).read_text(encoding="utf-8")

    # 已生成的预处理和检测标注保留，识别结果保持为空。
    for identifier in range(1, count + 1):
        result = read_result(debug_cycle.output_directory, identifier)
        assert result["status"] == "review_required"
        assert result["review_reason"] == "无法确定文字方向。"
        assert not result.get("failure_stage")
        assert result["ocr"]["raw_lines"] == []
        assert result["ocr"]["lines"] == result["ocr"]["blocks"] == []
        assert result["ocr"]["detection_regions"]
        directory = (
            debug_cycle.output_directory
            / f"image_{identifier:03d}_{identifier:03d}"
        )
        assert (directory / result["ocr"]["detection_image"]).is_file()
        assert (directory / "model_input.png").is_file()
        assert result["ocr"]["recognition_executed"] is False


def test_formal_unknown_does_not_change_diagnostic_orientation(
    debug_cycle, monkeypatch
):
    write_inputs(debug_cycle.input_directory, 4)
    models = debug_cycle.models
    models.classification_batches = [
        [create_classification(0), create_classification(180)],
        [create_classification(180)] * 2,
    ]
    monkeypatch.setattr(
        debug, "analyze_no_text_frame",
        lambda image: NoTextFilterResult(
            int(image[0, 0, 0]) >= 3, 8, 5, [], None
        ),
    )

    summary = debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )

    # 正式组冲突后，仅调试组仍独立判断方向并完成识别。
    assert summary["review_required"] == summary["success"] == 2
    assert summary["failed"] == 0
    assert summary["formal_qualified_count"] == 2
    assert summary["diagnostic_image_count"] == 2
    assert len(summary["cycles"]) == 2
    assert [len(call[0]) for call in models.classification_calls] == [2, 2]
    assert [
        int(image[0, 0, 0])
        for call in models.detection_calls for image in call[0]
    ] == [1, 2, 3, 4]
    assert len(models.recognition_calls) == 1
    for identifier in (1, 2):
        result = read_result(debug_cycle.output_directory, identifier)
        assert result["status"] == "review_required"
    for identifier in (3, 4):
        result = read_result(debug_cycle.output_directory, identifier)
        assert result["status"] == "success"
        assert result["ocr"]["raw_lines"][0]["text"] == f"BELT{identifier:03d}"


@pytest.mark.parametrize("error_type", [RuntimeError, TimeoutError])
def test_model_failure_is_not_direction_review(debug_cycle, error_type):
    write_inputs(debug_cycle.input_directory, 2)
    debug_cycle.models.classification_batches = [error_type("分类推理失败")]

    summary = debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )

    assert summary["failed"] == 2
    assert summary["review_required"] == 0
    assert debug_cycle.models.recognition_calls == []
    result = read_result(debug_cycle.output_directory, 1)
    assert result["status"] == "failed"
    assert "分类推理失败" in result["error"]


def test_empty_detection_batch_has_no_fake_recognition_statistics(debug_cycle):
    write_inputs(debug_cycle.input_directory, 10)
    models = debug_cycle.models
    models.polygons = {9: [], 10: []}
    models.classification_batches = [[create_classification(0)] * 2]

    summary = debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )

    assert summary["formal_detection_batch_count"] == 2
    assert summary["formal_recognition_call_count"] == 1
    assert len(models.recognition_calls) == 1
    result = read_result(debug_cycle.output_directory, 9)
    assert result["ocr"]["detection_regions"] == []
    assert result["ocr"]["recognition_executed"] is False
    assert result["ocr"]["recognition_batch_elapsed_ms"] is None
    assert result["ocr"]["raw_lines"] == []


def test_reused_engine_rechecks_each_debug_request(debug_cycle):
    images = write_inputs(debug_cycle.input_directory, 2)
    models = debug_cycle.models
    for request_number, direction in enumerate((180, 0, 180)):
        models.classification_batches = [[create_classification(direction)] * 2]
        output_directory = debug_cycle.output_directory / str(request_number)
        summary = debug.run_debug(
            debug_cycle.input_directory,
            output_directory,
            engine=debug_cycle.engine,
        )

        # 相同引擎复用模型，但每次重新判断并矫正本次裁剪图。
        assert summary["success"] == 2
        assert len(models.classification_calls) == request_number + 1
        expected = PaddleOCRBackend._crop_polygon(images[0], create_polygon())
        if direction == 180:
            expected = cv2.rotate(expected, cv2.ROTATE_180)
        np.testing.assert_array_equal(models.recognition_calls[-1][0][0], expected)


def test_debug_and_production_cycle_return_same_blocks(debug_cycle):
    images = write_inputs(debug_cycle.input_directory, 9)
    models = debug_cycle.models
    models.classification_batches = [[create_classification(180)] * 2] * 2

    # 调试与生产入口分别处理相同图片，每个请求独立确定方向。
    summary = debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    prepared_images = [
        debug_cycle.engine._prepare_image(image) for image in images
    ]
    production_results = debug_cycle.engine.process_preprocessed_cycle(prepared_images)

    assert summary["success"] == 9
    assert len(models.classification_calls) == 2
    assert [len(call[0]) for call in models.detection_calls] == [8, 1, 8, 1]
    for identifier, production_result in enumerate(production_results, start=1):
        debug_result = read_result(debug_cycle.output_directory, identifier)
        assert debug_result["ocr"]["blocks"] == production_result["blocks"]
