"""验证调试入口的诊断文件归档、模型输入和异常恢复。"""

import json
import os
import sys
from pathlib import Path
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


PROBABILITY_DIRECTORY_KEY = "BELTVISION_DET_PROBABILITY_DIR"


@pytest.fixture
def probability_maps():
    """生成可区分图片来源的两张概率图。"""
    return [np.full((4, 6), value, dtype=np.float32) for value in (0.25, 0.5)]


@pytest.fixture
def probability_environment(tmp_path, monkeypatch, probability_maps):
    """模拟第三方诊断文件输出，保留真实项目引擎与调试归档流程。"""
    postprocess = object()

    # 模拟模型内部 Resize，保留实际返回的像素供诊断采集。
    def resize_images(*, imgs):
        resized_images = [cv2.resize(image, (192, 64)) for image in imgs]
        return resized_images, [None] * len(imgs)

    predictor = SimpleNamespace(
        pre_tfs={"Resize": resize_images}, post_op=postprocess
    )
    polygons = [
        np.array([[12, 15], [112, 15], [112, 45], [12, 45]], dtype=np.float32),
        np.array([[150, 50], [190, 50], [190, 80], [150, 80]], dtype=np.float32),
    ]
    detection_calls = []
    recognition_calls = []
    directory_values = []

    # 记录实际模型输入和临时诊断目录。
    def predict_detection(*, input, batch_size, **kwargs):
        assert predictor.post_op is postprocess
        predictor.pre_tfs["Resize"](
            imgs=[cv2.cvtColor(image, cv2.COLOR_BGR2RGB) for image in input]
        )
        directory_values.append(os.environ.get(PROBABILITY_DIRECTORY_KEY))
        detection_calls.append((input, batch_size, kwargs.copy()))

        # 模拟第三方为每张图片生成独立概率文件。
        export_directory = Path(os.environ[PROBABILITY_DIRECTORY_KEY])
        for image_index, image in enumerate(input, start=1):
            probability = probability_maps[int(image.max()) - 1]
            image_directory = export_directory / f"image_{image_index:06d}"
            image_directory.mkdir(parents=True)
            np.save(image_directory / "det_probability.npy", probability)
            debug.write_image(image_directory / "det_probability.png", np.zeros(probability.shape, dtype=np.uint8))
        return [{"dt_polys": polygons} for image in input]

    def predict_recognition(*, input, batch_size):
        recognition_calls.append((input, batch_size))
        return [{"rec_text": "BELT123", "rec_score": 0.99} for image in input]

    # 模拟模型初始化，维持真实后端与原有增强图尺寸。
    detection = SimpleNamespace(paddlex_predictor=predictor, predict=predict_detection)
    constructors = SimpleNamespace(
        TextDetection=Mock(return_value=detection),
        TextRecognition=Mock(
            return_value=SimpleNamespace(predict=predict_recognition)
        ),
    )
    monkeypatch.setitem(sys.modules, "paddleocr", constructors)
    configuration = AppConfig(
        roi=ROIConfig(x=0, y=0, w=1000, h=100),
        preprocess=PreprocessConfig(steps=[GrayscaleStep()]),
    )
    configuration.ocr.image_batch_size = 2
    configuration.ocr.recognition_batch_size = 5
    configuration.ocr.text_det_thresh = 0.31
    configuration.ocr.text_det_box_thresh = 0.57
    configuration.ocr.text_det_unclip_ratio = 1.73
    backend = PaddleOCRBackend(configuration.ocr)
    engine = BeltOCREngine(configuration, backend=backend)

    # 让所有图片通过原有初筛，进入完整识别周期。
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
        engine=engine,
        detection=detection,
        predictor=predictor,
        postprocess=postprocess,
        probability_maps=probability_maps,
        detection_calls=detection_calls,
        recognition_calls=recognition_calls,
        directory_values=directory_values,
        input_directory=input_directory,
        output_directory=tmp_path / "调试输出",
    )


@pytest.mark.parametrize("original_directory", [None, "previous_probability_output"])
def test_debug_restores_probability_directory_after_detection_error(
    probability_environment,
    monkeypatch,
    original_directory,
):
    environment = probability_environment
    if original_directory is None:
        monkeypatch.delenv(PROBABILITY_DIRECTORY_KEY, raising=False)
    else:
        monkeypatch.setenv(PROBABILITY_DIRECTORY_KEY, original_directory)
    debug.write_image(
        environment.input_directory / "001.bmp",
        np.ones((100, 240, 3), dtype=np.uint8),
    )

    # 在检测入口核对临时路径，然后模拟模型异常。
    def failing_detection(*, input, batch_size, **kwargs):
        export_directory = Path(os.environ[PROBABILITY_DIRECTORY_KEY])
        assert export_directory.parent == environment.output_directory / "det_probability"
        assert export_directory.is_dir()
        assert environment.predictor.post_op is environment.postprocess
        raise RuntimeError("模拟 DET 推理失败")

    environment.detection.predict = Mock(side_effect=failing_detection)
    summary = debug.run_debug(
        environment.input_directory,
        environment.output_directory,
        engine=environment.engine,
    )

    assert summary["failed"] == 1
    assert summary["images"][0]["error"] == "RuntimeError: 模拟 DET 推理失败"
    assert os.environ.get(PROBABILITY_DIRECTORY_KEY) == original_directory
    assert environment.predictor.post_op is environment.postprocess
    environment.detection.predict.assert_called_once()
    assert not environment.recognition_calls


def test_two_stage_debug_artifacts_and_probability_file_mapping(probability_environment):
    environment = probability_environment
    original_predict = environment.detection.predict
    original_resize = environment.predictor.pre_tfs["Resize"]
    original_directory = os.environ.get(PROBABILITY_DIRECTORY_KEY)
    original_parameters = environment.engine.backend._detection_kwargs.copy()
    first_polygons = [
        np.array([[100, 15], [160, 15], [160, 45], [100, 45]], dtype=np.float32),
        np.array([[600, 50], [640, 50], [640, 80], [600, 80]], dtype=np.float32),
    ]
    second_polygons = [
        np.array([[10, 205], [40, 205], [40, 225], [10, 225]], dtype=np.float32),
        np.array([[10, 230], [40, 230], [40, 250], [10, 250]], dtype=np.float32),
    ]
    fallback_polygons = [
        np.array([[10, 15], [40, 15], [40, 35], [10, 35]], dtype=np.float32),
        np.array([[10, 50], [40, 50], [40, 70], [10, 70]], dtype=np.float32),
    ]
    planned_polygons = iter([
        [first_polygons, []], [second_polygons], [second_polygons], [fallback_polygons],
    ])

    # 保留诊断文件模拟输出，为两次检测安排各自输入坐标中的文字框。
    def predict_two_stages(**arguments):
        results = original_predict(**arguments)
        for result, polygons in zip(results, next(planned_polygons)):
            result["dt_polys"] = polygons
        return results

    environment.detection.predict = predict_two_stages
    for image_index in (1, 2):
        debug.write_image(
            environment.input_directory / f"{image_index:03d}.bmp",
            np.full((100, 1000, 3), image_index, dtype=np.uint8),
        )
    summary = debug.run_debug(
        environment.input_directory,
        environment.output_directory,
        engine=environment.engine,
    )

    # 原引擎和实际模型参数保持不变。
    assert summary["success"] == 2
    assert len(environment.detection_calls) == 4
    assert environment.predictor.pre_tfs["Resize"] is original_resize
    assert os.environ.get(PROBABILITY_DIRECTORY_KEY) == original_directory
    assert all(
        parameters == original_parameters
        for images, batch_size, parameters in environment.detection_calls
    )
    assert len(set(environment.directory_values)) == 4
    assert environment.postprocess is environment.predictor.post_op

    # 每张图片保留完整的坐标、裁剪依据和独立阶段文件。
    for image_index, crop_count in ((1, 2), (2, 1)):
        directory = environment.output_directory / (
            f"image_{image_index:03d}_{image_index:03d}"
        )
        result = json.loads((directory / "result.json").read_text(encoding="utf-8"))
        information = result["ocr"]["two_stage_det"]
        assert information["source_image_index"] == image_index
        assert information["first"]["status"] == "success"
        assert information["second"]["status"] == "success"
        assert information["first"]["elapsed_ms"] >= 0
        assert information["second"]["elapsed_ms"] >= 0
        assert information["full_image_fallback"] == (image_index == 2)
        assert len(information["crops"]) == crop_count
        assert information["first"]["box_count"] == (2 if image_index == 1 else 0)
        assert not information["second"]["deduplication_applied"]
        assert not (directory / "det/det_result.png").exists()
        assert result["ocr"]["det_crops"] == [
            f"det/second_det_crops/crop_{number:02d}.png"
            for number in range(1, crop_count * 2 + 1)
        ]
        assert all((directory / path).is_file() for path in result["ocr"]["det_crops"])
        for filename in (
            "first_det_result.png", "first_det_boxes.json", "group_result.png",
            "second_det_crop_bounds.png",
            "second_det_mapped_result.png",
            "second_det_mapped_boxes.json",
        ):
            assert (directory / "det" / filename).is_file()

        # 逐组核对左右裁剪和上下背景补齐后的实际输入。
        enhanced = debug.read_image(directory / "model_input.png")
        for crop_index, crop in enumerate(information["crops"]):
            assert crop["source_image_index"] == image_index
            assert crop["cycle_image_index"] == image_index - 1
            top_padding = 0 if image_index == 2 else (193, 158)[crop_index]
            assert crop["height"] == (100 if image_index == 2 else 448)
            group_directory = f"det/second_det_groups/group_{crop_index + 1:02d}"
            assert crop["input_image"] == f"{group_directory}/input.png"
            assert crop["detection_image"] == f"{group_directory}/det_result.png"
            expected_input = enhanced[:, crop["crop_x1"]:crop["crop_x2"]]
            if top_padding:
                expected_input = np.pad(expected_input, ((top_padding, 348 - top_padding), (0, 0), (0, 0)))
            np.testing.assert_array_equal(debug.read_image(directory / crop["input_image"]), expected_input)
            assert (directory / crop["detection_image"]).is_file()
            restored = [
                record for record in information["second"]["candidates"]
                if record["crop_index"] == crop_index
            ]
            for record, polygon in zip(restored, crop["boxes"]):
                np.testing.assert_array_equal(record["original_polygon"], polygon)
                np.testing.assert_array_equal(
                    record["polygon"], np.array(polygon) + [crop["crop_x1"], -top_padding]
                )

        # 两阶段诊断文件按各自原图和裁剪阶段归档。
        for stage_index, stage in enumerate(
            [information["first"], *information["crops"]]
        ):
            # 两阶段缩放图逐像素对应模型内部 Resize 的真实输出。
            input_path = stage.get("input_image", "model_input.png")
            expected_resized = cv2.resize(
                debug.read_image(directory / input_path), (192, 64)
            )
            np.testing.assert_array_equal(
                debug.read_image(directory / stage["resized_input"]), expected_resized
            )
            assert stage["resolution"]["internal_input_size"] == {
                "width": 192,
                "height": 64,
            }
            assert stage["resolution"]["prediction_elapsed_ms"] >= 0
            assert len(stage["probability_files"]) == 2
            expected_directory = (
                "det/probability/first_det" if stage_index == 0
                else f"det/probability/second_det/group_{stage_index:02d}"
            )
            assert all(
                Path(path).parent.as_posix() == expected_directory
                for path in stage["probability_files"]
            )
            probability_path = next(
                path for path in stage["probability_files"] if path.endswith(".npy")
            )
            np.testing.assert_array_equal(
                np.load(directory / probability_path),
                environment.probability_maps[image_index - 1],
            )
        final = json.loads(
            (directory / "det/second_det_mapped_boxes.json").read_text(encoding="utf-8")
        )
        assert final["final_boxes"] == information["second"]["final_boxes"]
        assert [record["polygon"] for record in final["final_boxes"]] == [
            record["polygon"] for record in result["ocr"]["detection_regions"]
        ]
    assert len(list(environment.output_directory.rglob("det_probability.npy"))) == 5


def test_two_stage_debug_retains_first_pass_on_second_failure(probability_environment):
    environment = probability_environment
    original_predict = environment.detection.predict
    call_count = 0

    # 保留第一次诊断输出，第二次模拟模型推理失败。
    def fail_second_detection(**arguments):
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise RuntimeError("第二次 DET 推理失败")
        return original_predict(**arguments)

    environment.detection.predict = fail_second_detection
    debug.write_image(
        environment.input_directory / "001.bmp",
        np.ones((100, 240, 3), dtype=np.uint8),
    )
    summary = debug.run_debug(
        environment.input_directory,
        environment.output_directory,
        engine=environment.engine,
    )

    directory = environment.output_directory / "image_001_001"
    result = json.loads((directory / "result.json").read_text(encoding="utf-8"))
    information = result["ocr"]["two_stage_det"]
    assert summary["failed"] == 1
    assert information["first"]["status"] == "success"
    assert information["second"]["status"] == "failed"
    assert information["crops"][0]["status"] == "failed"

    # 第二次失败后，第一次诊断文件仍然保留。
    assert len(information["first"]["probability_files"]) == 2
    assert all((directory / path).is_file() for path in information["first"]["probability_files"])
    assert (directory / "det/first_det_result.png").is_file()
    assert (directory / "det/second_det_groups/group_01/input.png").is_file()
    assert not (directory / "det/second_det_mapped_result.png").exists()
    assert not environment.recognition_calls
