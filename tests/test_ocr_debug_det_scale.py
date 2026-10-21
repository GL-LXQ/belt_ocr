"""验证调试入口只调整 DET 内部检测分辨率。"""

import copy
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


def create_polygons():
    """生成位于所有测试图片内部的两个横向文字框。"""
    return [
        np.array([[12, 15], [132, 15], [132, 35], [12, 35]], dtype=np.float32),
        np.array([[12, 50], [132, 50], [132, 70], [12, 70]], dtype=np.float32),
    ]


class RecordingModels:
    """记录真实后端传给各模拟模型的输入及参数。"""

    def __init__(self):
        self.detection_calls = []
        self.classification_calls = []
        self.recognition_calls = []
        self.direction = 0

    def detect(self, *, input, batch_size, **kwargs):
        """保留 DET 调用参数并返回增强图坐标下的文字框。"""
        self.detection_calls.append({
            "images": input,
            "batch_size": batch_size,
            "parameters": kwargs,
        })
        return [{"dt_polys": create_polygons()} for image in input]

    def classify(self, *, input, batch_size):
        """记录分类裁剪图并返回本周期固定方向。"""
        self.classification_calls.append((input, batch_size))
        return [
            {
                "label_names": [f"{self.direction}_degree"],
                "scores": [0.99],
            }
            for image in input
        ]

    def recognize(self, *, input, batch_size):
        """记录识别裁剪图并返回有效文字。"""
        self.recognition_calls.append((input, batch_size))
        return [{"rec_text": "BELT123", "rec_score": 0.99} for image in input]


@pytest.fixture
def create_debug_environment(tmp_path, monkeypatch):
    """创建使用真实引擎和后端的独立调试环境。"""
    def create_environment(**detection_settings):
        # 将三个模型替换为记录输入的模拟模型。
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

        # 保留原始尺寸，设置可核对的检测阈值及批大小。
        configuration = AppConfig(
            preprocess=PreprocessConfig(steps=[GrayscaleStep()])
        )
        configuration.ocr.image_batch_size = 2
        configuration.ocr.recognition_batch_size = 5
        configuration.ocr.text_det_thresh = 0.31
        configuration.ocr.text_det_box_thresh = 0.57
        configuration.ocr.text_det_unclip_ratio = 1.73
        for name, value in detection_settings.items():
            setattr(configuration.ocr, name, value)
        backend = PaddleOCRBackend(configuration.ocr)
        engine = BeltOCREngine(configuration, backend=backend)

        # 让所有图片通过既有初筛，继续执行完整周期。
        monkeypatch.setattr(
            debug,
            "analyze_no_text_frame",
            lambda image: NoTextFilterResult(False, 8, 5, [], None),
        )
        monkeypatch.setattr(
            debug,
            "analyze_edge_text",
            lambda image, debug_path: EdgeFilterResult(
                False, (0, 100), 240, 100, .03, 7, 2., 10, 20, 10, 30, 0, 0, []
            ),
        )
        input_directory = tmp_path / "input"
        input_directory.mkdir(exist_ok=True)
        return SimpleNamespace(
            models=models,
            constructors=constructors,
            engine=engine,
            input_directory=input_directory,
            output_directory=tmp_path / "output",
        )

    return create_environment


def write_input_images(directory, dimensions):
    """保存指定高宽且带有不对称像素的测试图片。"""
    images = []
    for identifier, (height, width) in enumerate(dimensions, start=1):
        image = np.full((height, width, 3), identifier, dtype=np.uint8)
        image[15:25, 12:72] = 100 + identifier
        image[50:60, 12:72] = 150 + identifier
        debug.write_image(directory / f"{identifier:03d}.bmp", image)
        images.append(image)
    return images


def read_image_result(output_directory, identifier):
    """读取指定图片的调试结果和结果目录。"""
    directory = output_directory / f"image_{identifier:03d}_{identifier:03d}"
    result = json.loads((directory / "result.json").read_text(encoding="utf-8"))
    return result, directory


@pytest.mark.parametrize("scale", [1.0, 1.5, 2.0])
@pytest.mark.parametrize(
    "dimensions",
    [
        [(102, 244)],
        [(100, 240), (100, 240), (100, 240)],
        [(100, 240), (160, 200), (96, 320)],
    ],
    ids=["single", "multiple", "mixed_dimensions"],
)
def test_scale_reaches_detection_without_changing_other_models(
    create_debug_environment, monkeypatch, scale, dimensions
):
    environment = create_debug_environment()
    models = environment.models
    originals = write_input_images(environment.input_directory, dimensions)
    monkeypatch.setattr(debug, "DEFAULT_DET_SCALE", scale)
    models.direction = 180
    original_backend = environment.engine.backend
    original_detection = original_backend._detection
    original_parameters = original_backend._detection_kwargs.copy()
    original_configuration = environment.engine.config.model_dump()
    input_path = (
        environment.input_directory / "001.bmp"
        if len(originals) == 1 else environment.input_directory
    )

    summary = debug.run_debug(
        input_path, environment.output_directory, engine=environment.engine
    )

    # 按现有批次补齐后的实际高宽计算目标短边。
    assert summary["success"] == len(originals)
    assert summary["failed"] == summary["review_required"] == 0
    assert summary["det_scale"] == scale
    expected_batch_count = (len(originals) + 1) // 2
    assert len(models.detection_calls) == expected_batch_count
    detection_batches = [
        batch for batch in summary["batches"] if batch["stage"] == "detection"
    ]
    for batch_number, call in enumerate(models.detection_calls):
        batch_images = originals[batch_number * 2:batch_number * 2 + 2]
        padded_height = max(image.shape[0] for image in batch_images)
        padded_width = max(image.shape[1] for image in batch_images)
        assert call["batch_size"] == 2
        assert [image.shape[:2] for image in call["images"]] == [
            (padded_height, padded_width)
        ] * len(batch_images)
        expected_parameters = original_parameters.copy()
        if scale > 1:
            expected_parameters.update({
                "limit_type": "min",
                "limit_side_len": round(min(padded_height, padded_width) * scale),
            })
        assert call["parameters"] == expected_parameters

        # 批次诊断只记录配置目标，未采集的内部尺寸明确留空。
        resolution = detection_batches[batch_number]["det_resolution"]
        assert resolution["det_scale"] == scale
        assert resolution["padded_input_height"] == padded_height
        assert resolution["padded_input_width"] == padded_width
        assert resolution["limit_type"] == expected_parameters["limit_type"]
        assert resolution["limit_side_len"] == expected_parameters["limit_side_len"]
        assert resolution["internal_input_size"] is None
        assert "模型内部实际输入尺寸未采集" in resolution["input_size_note"]
        assert resolution["prediction_elapsed_ms"] >= 0

        # 检测输入仅沿用后端补边，不提前放大或改写增强图像素。
        for original, detection_image in zip(batch_images, call["images"]):
            height, width = original.shape[:2]
            np.testing.assert_array_equal(detection_image[:height, :width], original)

    # 分类保持一次调用，识别保持原批次及原始文字框裁剪尺寸。
    assert len(models.classification_calls) == 1
    assert len(models.classification_calls[0][0]) == 2
    assert models.classification_calls[0][1] == 2
    assert len(models.recognition_calls) == expected_batch_count
    expected_crops = [
        PaddleOCRBackend._crop_polygon(image, polygon)
        for image in originals
        for polygon in create_polygons()
    ]
    for crop, expected in zip(models.classification_calls[0][0], expected_crops):
        np.testing.assert_array_equal(crop, expected)
    recognition_crops = [
        image for call in models.recognition_calls for image in call[0]
    ]
    assert len(recognition_crops) == len(expected_crops)
    for crop, expected in zip(recognition_crops, expected_crops):
        np.testing.assert_array_equal(crop, cv2.rotate(expected, cv2.ROTATE_180))
    assert all(call[1] == 5 for call in models.recognition_calls)

    # 模型和配置均保持原对象，原图坐标与诊断文件继续正常输出。
    assert environment.engine.backend is original_backend
    assert original_backend._detection is original_detection
    assert original_backend._detection_kwargs == original_parameters
    assert environment.engine.config.model_dump() == original_configuration
    environment.constructors.TextDetection.assert_called_once()
    environment.constructors.TextRecognition.assert_called_once()
    environment.constructors.TextLineOrientationClassification.assert_called_once()
    assert (environment.output_directory / "summary.json").is_file()
    assert (environment.output_directory / "debug.log").is_file()
    for identifier, original in enumerate(originals, start=1):
        result, directory = read_image_result(
            environment.output_directory, identifier
        )
        assert [line["bbox"] for line in result["ocr"]["raw_lines"]] == [
            [12, 15, 132, 35],
            [12, 50, 132, 70],
        ]
        assert [line["bbox"] for line in result["ocr"]["lines"]] == [
            [12, 15, 132, 35],
            [12, 50, 132, 70],
        ]
        np.testing.assert_array_equal(
            debug.read_image(directory / "model_input.png"), original
        )
        assert (directory / result["ocr"]["detection_image"]).is_file()
        resolution = result["ocr"]["det_resolution"]
        assert resolution["enhanced_height"] == original.shape[0]
        assert resolution["enhanced_width"] == original.shape[1]
        assert resolution["det_scale"] == scale
        assert resolution["internal_input_size"] is None

    # 日志保留实验倍率、配置目标、真实增强图尺寸及模型调用耗时。
    log_text = (environment.output_directory / "debug.log").read_text(
        encoding="utf-8"
    )
    assert f"本次DET实验倍率：{scale:g}" in log_text
    assert "limit_type=" in log_text
    assert "limit_side_len=" in log_text
    assert "DET模型调用耗时：" in log_text
    assert "DET尺寸说明：" not in log_text
    for height, width in dimensions:
        assert f"原始增强图{width}×{height}" in log_text


@pytest.mark.parametrize(
    "detection_settings",
    [
        {"text_det_limit_type": "min", "text_det_limit_side_len": 333},
        {"text_det_limit_type": None, "text_det_limit_side_len": None},
    ],
    ids=["configured_min", "model_defaults"],
)
def test_scale_one_preserves_existing_detection_size_settings(
    create_debug_environment, monkeypatch, detection_settings
):
    environment = create_debug_environment(**detection_settings)
    write_input_images(environment.input_directory, [(100, 240)])
    monkeypatch.setattr(debug, "DEFAULT_DET_SCALE", 1.0)
    original_parameters = environment.engine.backend._detection_kwargs.copy()

    summary = debug.run_debug(
        environment.input_directory,
        environment.output_directory,
        engine=environment.engine,
    )

    assert summary["success"] == 1
    assert environment.models.detection_calls[0]["parameters"] == original_parameters


@pytest.mark.parametrize(
    "scale",
    [-1, 0, 0.99, float("nan"), float("inf"), float("-inf"), "1.5", None, True],
)
def test_invalid_scale_fails_before_detection(
    create_debug_environment, monkeypatch, scale
):
    environment = create_debug_environment()
    write_input_images(environment.input_directory, [(100, 240)])
    monkeypatch.setattr(debug, "DEFAULT_DET_SCALE", scale)

    with pytest.raises(ValueError, match="DEFAULT_DET_SCALE"):
        debug.run_debug(
            environment.input_directory,
            environment.output_directory,
            engine=environment.engine,
        )

    assert not environment.models.detection_calls
    assert not environment.models.classification_calls
    assert not environment.models.recognition_calls


def test_default_outputs_are_isolated_and_explicit_output_is_preserved(
    create_debug_environment, monkeypatch, tmp_path
):
    environment = create_debug_environment()
    write_input_images(environment.input_directory, [(100, 240)])
    monkeypatch.setattr(debug, "__file__", str(tmp_path / "debug_ocr_image.py"))
    saved_summaries = {}

    # 连续运行三个倍率，保留每个倍率已保存的结果。
    scale_directories = [
        (1.0, "scale_1_0"),
        (1.5, "scale_1_5"),
        (2.0, "scale_2_0"),
    ]
    for scale, directory_name in scale_directories:
        monkeypatch.setattr(debug, "DEFAULT_DET_SCALE", scale)
        debug.run_debug(environment.input_directory, engine=environment.engine)
        output_directory = tmp_path / "output" / directory_name
        result, directory = read_image_result(output_directory, 1)
        assert result["status"] == "success"
        assert (directory / "model_input.png").is_file()
        assert (directory / result["ocr"]["detection_image"]).is_file()
        assert (output_directory / "debug.log").is_file()
        saved_summaries[output_directory / "summary.json"] = (
            output_directory / "summary.json"
        ).read_bytes()
    for path, contents in saved_summaries.items():
        assert path.read_bytes() == contents

    # 显式指定的目录保持原来的落盘位置。
    explicit_directory = tmp_path / "explicit"
    debug.run_debug(
        environment.input_directory, explicit_directory, engine=environment.engine
    )
    assert (explicit_directory / "summary.json").is_file()
    assert (explicit_directory / "image_001_001" / "result.json").is_file()
    assert not list(explicit_directory.glob("scale_*"))


def test_saves_actual_paddlex_resized_image(create_debug_environment, monkeypatch):
    """从 PaddleX 真正执行的 Resize 阶段保存图像，而不是额外插值生成。"""
    environment = create_debug_environment()
    write_input_images(environment.input_directory, [(100, 240), (100, 240)])
    monkeypatch.setattr(debug, "DEFAULT_DET_SCALE", 1.5)

    original_resize_outputs = []

    def resize_step(*, imgs, limit_side_len, limit_type, max_side_limit):
        assert limit_type == "min"
        assert limit_side_len == 150
        assert max_side_limit == 4000
        resized = [
            cv2.resize(image, (352, 160), interpolation=cv2.INTER_LINEAR)
            for image in imgs
        ]
        original_resize_outputs.extend(image.copy() for image in resized)
        return resized, [None] * len(resized)

    predictor = SimpleNamespace(
        max_side_limit=4000,
        pre_tfs={"Resize": resize_step},
    )
    detection = environment.engine.backend._detection
    original_predict = detection.predict
    detection.paddlex_predictor = predictor

    def predict_through_resize(*, input, batch_size, **kwargs):
        # 模拟 PaddleX 在归一化之前实际调用 Resize 的过程。
        predictor.pre_tfs["Resize"](
            imgs=[cv2.cvtColor(image, cv2.COLOR_BGR2RGB) for image in input],
            limit_side_len=kwargs["limit_side_len"],
            limit_type=kwargs["limit_type"],
            max_side_limit=kwargs.get("max_side_limit", 4000),
        )
        return original_predict(input=input, batch_size=batch_size, **kwargs)

    detection.predict = predict_through_resize
    summary = debug.run_debug(
        environment.input_directory,
        environment.output_directory,
        engine=environment.engine,
    )

    assert summary["success"] == 2
    assert len(environment.models.detection_calls) == 1
    assert predictor.pre_tfs["Resize"] is resize_step
    assert len(original_resize_outputs) == 2
    for index, resized_rgb in enumerate(original_resize_outputs, start=1):
        result, directory = read_image_result(environment.output_directory, index)
        assert result["ocr"]["det_resized_input"] == "det/det_resized_input.png"
        resized_path = directory / result["ocr"]["det_resized_input"]
        assert resized_path.is_file()
        np.testing.assert_array_equal(
            debug.read_image(resized_path),
            cv2.cvtColor(resized_rgb, cv2.COLOR_RGB2BGR),
        )
        assert result["ocr"]["det_resolution"]["internal_input_size"] == {
            "width": 352,
            "height": 160,
        }
        assert debug.read_image(directory / "model_input.png").shape[:2] == (100, 240)
    log = (environment.output_directory / "debug.log").read_text(encoding="utf-8")
    assert "DET实际缩放图352×160" in log
    assert "DET尺寸说明：" not in log


def test_resize_processor_is_restored_after_detection_error():
    """推理失败也不能留下调试替换的 PaddleX 处理器。"""
    def resize_step(*, imgs, **kwargs):
        return imgs, [None] * len(imgs)

    predictor = SimpleNamespace(
        max_side_limit=4000,
        pre_tfs={"Resize": resize_step},
    )

    def failing_predict(*, input, batch_size, **kwargs):
        predictor.pre_tfs["Resize"](imgs=input)
        raise RuntimeError("模拟 DET 推理失败")

    detection = SimpleNamespace(paddlex_predictor=predictor, predict=failing_predict)
    debug_detection = debug.DebugTextDetection(detection, 1.5)
    with pytest.raises(RuntimeError, match="模拟 DET 推理失败"):
        debug_detection.predict(
            input=[np.zeros((100, 240, 3), dtype=np.uint8)],
            batch_size=1,
            limit_type="max",
            limit_side_len=1280,
        )
    assert predictor.pre_tfs["Resize"] is resize_step


def test_debug_scaling_does_not_change_later_production_calls(
    create_debug_environment, monkeypatch
):
    environment = create_debug_environment()
    images = write_input_images(environment.input_directory, [(100, 240)])
    monkeypatch.setattr(debug, "DEFAULT_DET_SCALE", 2.0)
    backend = environment.engine.backend
    parameters = backend._detection_kwargs.copy()

    # 调试请求结束后，再通过原引擎执行正式周期。
    debug.run_debug(
        environment.input_directory,
        environment.output_directory,
        engine=environment.engine,
    )
    prepared_images = [environment.engine._prepare_image(image) for image in images]
    results = environment.engine.process_preprocessed_cycle(prepared_images)

    assert len(results) == 1
    assert len(environment.models.detection_calls) == 2
    assert environment.models.detection_calls[0]["parameters"]["limit_type"] == "min"
    assert environment.models.detection_calls[1]["parameters"] == parameters
    assert backend._detection_kwargs == parameters


@pytest.mark.parametrize(
    "scale, expected_limit, expected_maximum",
    [(1.0, 2560, 4000), (1.5, 150, 4000), (2.0, 200, 4800)],
)
def test_wide_image_raises_maximum_only_when_target_exceeds_default(
    create_debug_environment, scale, expected_limit, expected_maximum
):
    environment = create_debug_environment()
    backend = environment.engine.backend
    detection = backend._detection
    detection.paddlex_predictor = SimpleNamespace(max_side_limit=4000, pre_tfs={})
    image = np.full((100, 2400, 3), 50, dtype=np.uint8)
    original_parameters = backend._detection_kwargs.copy()

    # 用调试后端执行原有检测步骤，按目标长边决定是否覆盖最大边。
    debug_backend = copy.copy(backend)
    debug_detection = debug.DebugTextDetection(detection, scale)
    debug_backend._detection = debug_detection
    regions = debug_backend._detect_regions([image])
    call = environment.models.detection_calls[0]
    expected_parameters = original_parameters.copy()
    if scale > 1:
        expected_parameters.update({
            "limit_type": "min",
            "limit_side_len": expected_limit,
        })
    if expected_maximum > 4000:
        expected_parameters["max_side_limit"] = expected_maximum
    assert call["parameters"] == expected_parameters
    assert debug_detection.last_prediction["limit_side_len"] == expected_limit
    assert debug_detection.last_prediction["max_side_limit"] == expected_maximum
    assert len(regions) == 2
    np.testing.assert_array_equal(call["images"][0], image)

    # 后续正式检测继续使用原参数，模型默认最大边没有被改写。
    backend._detect_regions([image])
    assert len(environment.models.detection_calls) == 2
    assert environment.models.detection_calls[1]["parameters"] == original_parameters
    assert backend._detection is detection
    assert backend._detection_kwargs == original_parameters
    assert detection.paddlex_predictor.max_side_limit == 4000
