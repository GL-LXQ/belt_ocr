"""验证 PaddleX 原后处理直接保存概率图，调试入口只设置输出目录。"""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
import numpy as np
import pytest
from paddlex.inference.models.text_detection.processors import DBPostProcess

from ocr_debug import debug_ocr_image as debug
from src.ocr_pipeline.backends.paddle_ocr_backend import PaddleOCRBackend
from src.ocr_pipeline.config import AppConfig, GrayscaleStep, PreprocessConfig
from src.ocr_pipeline.image_filters import EdgeFilterResult, NoTextFilterResult
from src.ocr_pipeline.ocr_engine import BeltOCREngine


PROBABILITY_DIRECTORY_KEY = "BELTVISION_DET_PROBABILITY_DIR"


@pytest.fixture
def probability_maps():
    """生成包含阈值边界和越界分数的三张概率图。"""
    probability = np.array(
        [
            [-0.1, 0.0, 0.24, 0.25, 0.26, 0.29],
            [0.30, 0.31, 0.34, 0.35, 0.36, 0.39],
            [0.40, 0.41, 0.5, 0.7, 1.0, 1.1],
            [0.1, 0.2, 0.3, 0.4, 0.8, 0.9],
        ],
        dtype=np.float32,
    )
    return [np.roll(probability, index, axis=1) for index in range(3)]


@pytest.mark.parametrize("image_count", [1, 3])
def test_real_postprocess_saves_exact_probability_and_preserves_results(
    tmp_path, monkeypatch, probability_maps, image_count
):
    # 使用真实后处理，单独替换轮廓步骤以核对传入的概率和阈值。
    output_directory = tmp_path / "中文概率图"
    monkeypatch.setenv(PROBABILITY_DIRECTORY_KEY, str(output_directory))
    postprocess = DBPostProcess(thresh=0.31, box_thresh=0.57, unclip_ratio=1.73)
    expected_boxes = np.array([[[1, 2], [3, 2], [3, 4], [1, 4]]])
    expected_scores = [0.91]
    boxes_from_bitmap = Mock(return_value=(expected_boxes, expected_scores))
    monkeypatch.setattr(postprocess, "boxes_from_bitmap", boxes_from_bitmap)
    predictions = np.stack(probability_maps[:image_count])[:, np.newaxis]
    original_predictions = predictions.copy()
    image_shapes = [np.array([80, 160, 1, 1])] * image_count

    result_boxes, result_scores = postprocess([predictions], image_shapes)

    # 每张图片各保存一次，原预测和原轮廓返回值保持不变。
    directories = sorted(output_directory.iterdir())
    assert len(directories) == image_count
    assert boxes_from_bitmap.call_count == image_count
    assert postprocess.thresh == 0.31
    assert postprocess.box_thresh == 0.57
    assert postprocess.unclip_ratio == 1.73
    np.testing.assert_array_equal(predictions, original_predictions)
    for index, directory in enumerate(directories):
        probability = probability_maps[index]
        assert directory.name.startswith(f"image_{index + 1:06d}_")
        assert result_boxes[index] is expected_boxes
        assert result_scores[index] is expected_scores
        saved_probability = np.load(directory / "det_probability.npy")
        np.testing.assert_array_equal(saved_probability, probability)
        assert saved_probability.dtype == np.float32

        # 热力图只裁剪可视化分数，原始浮点分数保持完整。
        probability_pixels = (np.clip(probability, 0, 1) * 255).astype(np.uint8)
        expected_heatmap = cv2.applyColorMap(probability_pixels, cv2.COLORMAP_JET)
        np.testing.assert_array_equal(
            debug.read_image(directory / "det_probability.png"), expected_heatmap
        )
        for threshold in [0.25, 0.30, 0.35, 0.40]:
            expected_binary = (probability > threshold).astype(np.uint8) * 255
            np.testing.assert_array_equal(
                debug.read_image(directory / f"det_binary_{threshold:.2f}.png"),
                expected_binary,
            )

        # 原后处理仍使用实际检测阈值及源图坐标尺寸。
        call_arguments = boxes_from_bitmap.call_args_list[index].args
        np.testing.assert_array_equal(call_arguments[0], probability)
        np.testing.assert_array_equal(call_arguments[1], probability > 0.31)
        assert call_arguments[2:] == (160, 80, 0.57, 1.73)
        assert len(list(directory.iterdir())) == 6


def test_continuous_batches_and_new_instances_do_not_overwrite(
    tmp_path, monkeypatch, probability_maps
):
    output_directory = tmp_path / "probability"
    monkeypatch.setenv(PROBABILITY_DIRECTORY_KEY, str(output_directory))
    first_postprocess = DBPostProcess()
    second_postprocess = DBPostProcess()
    for postprocess in [first_postprocess, second_postprocess]:
        monkeypatch.setattr(
            postprocess, "boxes_from_bitmap", Mock(return_value=([], []))
        )

    # 同一实例连续执行两个 Batch，再由另一实例从首张编号继续保存。
    first_postprocess(
        [np.stack(probability_maps[:2])[:, np.newaxis]], [[80, 160, 1, 1]] * 2
    )
    original_files = {
        path: path.read_bytes()
        for path in output_directory.rglob("*") if path.is_file()
    }
    first_postprocess([probability_maps[2][np.newaxis, np.newaxis]], [[80, 160, 1, 1]])
    second_postprocess([probability_maps[0][np.newaxis, np.newaxis]], [[80, 160, 1, 1]])

    # 递增编号和独立目录共同保留每次后处理输出。
    directories = sorted(output_directory.iterdir())
    assert len(directories) == 4
    assert len(list(output_directory.glob("image_000001_*"))) == 2
    assert len(list(output_directory.glob("image_000002_*"))) == 1
    assert len(list(output_directory.glob("image_000003_*"))) == 1
    for path, contents in original_files.items():
        assert path.read_bytes() == contents
    assert sum(len(list(directory.iterdir())) for directory in directories) == 24


def test_direct_postprocess_defaults_to_working_directory(
    tmp_path, monkeypatch, probability_maps
):
    monkeypatch.delenv(PROBABILITY_DIRECTORY_KEY, raising=False)
    monkeypatch.chdir(tmp_path)
    postprocess = DBPostProcess()
    monkeypatch.setattr(postprocess, "boxes_from_bitmap", Mock(return_value=([], [])))

    postprocess([probability_maps[0][np.newaxis, np.newaxis]], [[80, 160, 1, 1]])

    directories = list((tmp_path / "det_probability").iterdir())
    assert len(directories) == 1
    np.testing.assert_array_equal(
        np.load(directories[0] / "det_probability.npy"), probability_maps[0]
    )


@pytest.fixture
def probability_environment(tmp_path, monkeypatch, probability_maps):
    """将真实 PaddleX 后处理接入模拟 DET，保留项目引擎与裁剪流程。"""
    postprocess = DBPostProcess()
    monkeypatch.setattr(postprocess, "boxes_from_bitmap", Mock(return_value=([], [])))
    # 模拟模型内部 Resize，保留实际返回的像素供诊断采集。
    def resize_images(*, imgs):
        resized_images = [cv2.resize(image, (192, 64)) for image in imgs]
        return resized_images, [None] * len(imgs)

    predictor = SimpleNamespace(
        pre_tfs={"Resize": resize_images}, post_op=postprocess
    )
    polygons = [
        np.array([[12, 15], [132, 15], [132, 35], [12, 35]], dtype=np.float32),
        np.array([[12, 50], [132, 50], [132, 70], [12, 70]], dtype=np.float32),
    ]
    detection_calls = []
    classification_calls = []
    recognition_calls = []
    directory_values = []

    # 在原后处理入口直接保存，不允许调试包装器替换后处理对象。
    def predict_detection(*, input, batch_size, **kwargs):
        assert predictor.post_op is postprocess
        predictor.pre_tfs["Resize"](
            imgs=[cv2.cvtColor(image, cv2.COLOR_BGR2RGB) for image in input]
        )
        directory_values.append(os.environ.get(PROBABILITY_DIRECTORY_KEY))
        detection_calls.append((input, batch_size, kwargs.copy()))
        batch_maps = [probability_maps[int(image[0, 0, 0]) - 1] for image in input]
        predictions = np.stack(batch_maps)[:, np.newaxis]
        postprocess([predictions], [[80, 160, 1, 1]] * len(input), **{
            name: kwargs[name] for name in ["thresh", "box_thresh", "unclip_ratio"]
        })
        return [{"dt_polys": polygons} for image in input]

    def predict_classification(*, input, batch_size):
        classification_calls.append((input, batch_size))
        return [{"label_names": ["0_degree"], "scores": [0.99]} for image in input]

    def predict_recognition(*, input, batch_size):
        recognition_calls.append((input, batch_size))
        return [{"rec_text": "BELT123", "rec_score": 0.99} for image in input]

    # 模拟模型初始化，维持真实后端与原有增强图尺寸。
    detection = SimpleNamespace(paddlex_predictor=predictor, predict=predict_detection)
    constructors = SimpleNamespace(
        TextDetection=Mock(return_value=detection),
        TextLineOrientationClassification=Mock(
            return_value=SimpleNamespace(predict=predict_classification)
        ),
        TextRecognition=Mock(
            return_value=SimpleNamespace(predict=predict_recognition)
        ),
    )
    monkeypatch.setitem(sys.modules, "paddleocr", constructors)
    configuration = AppConfig(preprocess=PreprocessConfig(steps=[GrayscaleStep()]))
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
        polygons=polygons,
        detection_calls=detection_calls,
        classification_calls=classification_calls,
        recognition_calls=recognition_calls,
        directory_values=directory_values,
        input_directory=input_directory,
        output_directory=tmp_path / "调试输出",
    )


@pytest.mark.parametrize("image_count", [1, 3])
def test_debug_routes_direct_outputs_without_replacing_postprocess(
    probability_environment, monkeypatch, image_count
):
    environment = probability_environment
    monkeypatch.setenv(PROBABILITY_DIRECTORY_KEY, "original_probability_directory")
    dimensions = [(100, 240), (120, 200), (96, 320)]
    original_images = []

    # 保存尺寸不同且裁剪区域不对称的原始图片。
    for image_index, (height, width) in enumerate(dimensions[:image_count], start=1):
        image = np.full((height, width, 3), image_index, dtype=np.uint8)
        image[15:25, 12:72] = 100 + image_index
        image[50:60, 12:72] = 150 + image_index
        original_images.append(image)
        debug.write_image(environment.input_directory / f"{image_index:03d}.bmp", image)
    original_parameters = environment.engine.backend._detection_kwargs.copy()
    original_configuration = environment.engine.config.model_dump()
    summary = debug.run_debug(
        environment.input_directory,
        environment.output_directory,
        engine=environment.engine,
    )

    # 所有 Batch 使用本次调试目录，结束后恢复原环境设置。
    probability_directory = environment.output_directory / "det_probability"
    batch_count = (image_count + 1) // 2
    assert summary["success"] == image_count
    assert summary["failed"] == summary["review_required"] == 0
    assert environment.directory_values == [str(probability_directory)] * batch_count
    assert os.environ[PROBABILITY_DIRECTORY_KEY] == "original_probability_directory"
    directories = sorted(probability_directory.iterdir())
    assert len(directories) == image_count
    for directory, expected in zip(directories, environment.probability_maps):
        np.testing.assert_array_equal(
            np.load(directory / "det_probability.npy"), expected
        )

    # 单图和多图只执行原有模型调用，正式配置保持原样。
    assert len(environment.detection_calls) == batch_count
    assert environment.postprocess.boxes_from_bitmap.call_count == image_count
    assert environment.predictor.post_op is environment.postprocess
    assert len(environment.classification_calls) == 1
    assert len(environment.recognition_calls) == batch_count
    assert environment.engine.backend._detection is environment.detection
    assert environment.engine.backend._detection_kwargs == original_parameters
    assert environment.engine.config.model_dump() == original_configuration
    for images, batch_size, parameters in environment.detection_calls:
        assert parameters["thresh"] == 0.31
        assert parameters["box_thresh"] == 0.57
        assert parameters["unclip_ratio"] == 1.73
        assert batch_size == 2

    # 增强图和检测坐标保持原样，结果里不残留旧的概率采集元数据。
    for image_index, original in enumerate(original_images, start=1):
        directory = environment.output_directory / (
            f"image_{image_index:03d}_{image_index:03d}"
        )
        result = json.loads((directory / "result.json").read_text(encoding="utf-8"))
        assert "det_probability" not in result["ocr"]
        assert [line["bbox"] for line in result["ocr"]["raw_lines"]] == [
            [12, 15, 132, 35],
            [12, 50, 132, 70],
        ]
        np.testing.assert_array_equal(
            debug.read_image(directory / "model_input.png"), original
        )
        assert (directory / result["ocr"]["detection_image"]).is_file()
        assert not list((directory / "det").glob("det_probability*"))

    # CLS 和 REC 使用原增强图裁剪，没有按概率图尺寸缩放。
    expected_crops = [
        PaddleOCRBackend._crop_polygon(image, polygon)
        for image in original_images
        for polygon in environment.polygons
    ]
    for crop, expected in zip(environment.classification_calls[0][0], expected_crops):
        np.testing.assert_array_equal(crop, expected)
    recognition_crops = [
        image for call in environment.recognition_calls for image in call[0]
    ]
    assert len(recognition_crops) == len(expected_crops)
    for crop, expected in zip(recognition_crops, expected_crops):
        np.testing.assert_array_equal(crop, expected)
    assert (environment.output_directory / "summary.json").is_file()
    log_text = (environment.output_directory / "debug.log").read_text(encoding="utf-8")
    assert str(probability_directory) in log_text


@pytest.mark.parametrize("original_directory", [None, "previous_probability_output"])
def test_debug_restores_probability_directory_after_detection_error(
    probability_environment, monkeypatch, original_directory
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
        assert Path(os.environ[PROBABILITY_DIRECTORY_KEY]) == (
            environment.output_directory / "det_probability"
        )
        assert environment.predictor.post_op is environment.postprocess
        raise RuntimeError("模拟 DET 推理失败")

    environment.detection.predict = Mock(side_effect=failing_detection)
    summary = debug.run_debug(
        environment.input_directory,
        environment.output_directory,
        engine=environment.engine,
    )

    assert summary["failed"] == 1
    assert os.environ.get(PROBABILITY_DIRECTORY_KEY) == original_directory
    assert environment.predictor.post_op is environment.postprocess
    environment.detection.predict.assert_called_once()
    assert not environment.classification_calls
    assert not environment.recognition_calls


def test_two_stage_debug_artifacts_and_real_probability_sources(
    probability_environment,
):
    environment = probability_environment
    original_predict = environment.detection.predict
    original_resize = environment.predictor.pre_tfs["Resize"]
    original_directory = os.environ.get(PROBABILITY_DIRECTORY_KEY)
    original_parameters = environment.engine.backend._detection_kwargs.copy()
    first_polygons = [
        np.array([[100, 15], [140, 15], [140, 35], [100, 35]], dtype=np.float32),
        np.array([[600, 50], [640, 50], [640, 70], [600, 70]], dtype=np.float32),
    ]
    second_polygons = [
        np.array([[10, 15], [40, 15], [40, 35], [10, 35]], dtype=np.float32),
        np.array([[10, 50], [40, 50], [40, 70], [10, 70]], dtype=np.float32),
    ]
    planned_polygons = iter([
        [first_polygons, []], [second_polygons], [second_polygons], [second_polygons],
    ])

    # 保留真实概率导出，仅为两次检测安排不同的模拟文字框。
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
        two_stage_det_enabled=True,
    )

    # 原引擎保持单次检测配置，仅本次调试启用两阶段。
    assert summary["success"] == 2
    assert summary["two_stage_det_enabled"]
    assert not environment.engine.backend._two_stage_det_enabled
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

        # 实际裁剪输入保持原图完整高度和像素。
        enhanced = debug.read_image(directory / "model_input.png")
        for crop_index, crop in enumerate(information["crops"]):
            assert crop["source_image_index"] == image_index
            assert crop["cycle_image_index"] == image_index - 1
            assert crop["height"] == 100
            group_directory = f"det/second_det_groups/group_{crop_index + 1:02d}"
            assert crop["input_image"] == f"{group_directory}/input.png"
            assert crop["detection_image"] == f"{group_directory}/det_result.png"
            np.testing.assert_array_equal(
                debug.read_image(directory / crop["input_image"]),
                enhanced[:, crop["crop_x1"]:crop["crop_x2"]],
            )
            assert (directory / crop["detection_image"]).is_file()
            restored = [
                record for record in information["second"]["candidates"]
                if record["crop_index"] == crop_index
            ]
            for record, polygon in zip(restored, crop["boxes"]):
                np.testing.assert_array_equal(record["original_polygon"], polygon)
                np.testing.assert_array_equal(
                    record["polygon"], np.array(polygon) + [crop["crop_x1"], 0]
                )

        # 两阶段概率文件均来自真实后处理，按各自原图和裁剪阶段归档。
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
            assert len(stage["probability_files"]) == 6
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

    # 保留第一次真实导出，第二次模拟模型推理失败。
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
        two_stage_det_enabled=True,
    )

    directory = environment.output_directory / "image_001_001"
    result = json.loads((directory / "result.json").read_text(encoding="utf-8"))
    information = result["ocr"]["two_stage_det"]
    assert summary["failed"] == 1
    assert information["first"]["status"] == "success"
    assert information["second"]["status"] == "failed"
    assert information["crops"][0]["status"] == "failed"
    assert (directory / "det/first_det_result.png").is_file()
    assert (directory / "det/second_det_groups/group_01/input.png").is_file()
    assert not (directory / "det/second_det_mapped_result.png").exists()
    assert not environment.classification_calls
    assert not environment.recognition_calls
