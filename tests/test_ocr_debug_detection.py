"""验证调试入口沿用 DET 配置并保留真实尺寸诊断。"""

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
from src.ocr_pipeline.config import GrayscaleStep, OcrPipelineConfig, PreprocessConfig, ROIConfig
from src.ocr_pipeline.image_filters import EdgeFilterResult, NoTextFilterResult
from src.ocr_pipeline.ocr_engine import BeltOCREngine


def create_polygons():
    """生成位于所有测试图片内部的两个横向文字框。"""
    return [
        np.array([[12, 15], [112, 15], [112, 45], [12, 45]], dtype=np.float32),
        np.array([[150, 50], [190, 50], [190, 80], [150, 80]], dtype=np.float32),
    ]


class RecordingModels:
    """记录真实后端传给各模拟模型的输入及参数。"""

    def __init__(self):
        self.detection_calls = []
        self.recognition_calls = []

    def detect(self, *, input, batch_size, **kwargs):
        """保留 DET 调用参数并返回增强图坐标下的文字框。"""
        self.detection_calls.append({
            "images": input,
            "batch_size": batch_size,
            "parameters": kwargs,
        })
        return [{"dt_polys": create_polygons()} for image in input]

    def recognize(self, *, input, batch_size):
        """记录识别裁剪图并返回有效文字。"""
        self.recognition_calls.append((input, batch_size))
        return [{"rec_text": "BELT123", "rec_score": 0.99} for image in input]


@pytest.fixture
def create_debug_environment(tmp_path, monkeypatch):
    """创建使用真实引擎和后端的独立调试环境。"""
    def create_environment(**detection_settings):
        # 将检测和识别模型替换为记录输入的模拟模型。
        models = RecordingModels()
        constructors = SimpleNamespace(
            TextDetection=Mock(return_value=SimpleNamespace(predict=models.detect)),
            TextRecognition=Mock(
                return_value=SimpleNamespace(predict=models.recognize)
            ),
        )
        monkeypatch.setitem(sys.modules, "paddleocr", constructors)

        # 保留原始尺寸，设置可核对的检测阈值及批大小。
        configuration = OcrPipelineConfig(
            roi=ROIConfig(x=0, y=0, w=240, h=100),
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
            lambda image, **options: NoTextFilterResult(False, 8, 5, [], None),
        )
        monkeypatch.setattr(
            debug,
            "analyze_edge_text",
            lambda image, **options: EdgeFilterResult(
                False, (0, image.shape[0]), image.shape[1], image.shape[0], .03, 7, 2., 10, 20, 0, 30, 0, 0, []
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




@pytest.mark.parametrize(
    "detection_settings",
    [
        {"text_det_limit_type": "min", "text_det_limit_side_len": 333},
        {"text_det_limit_type": None, "text_det_limit_side_len": None},
    ],
    ids=["configured_min", "model_defaults"],
)
def test_preserves_existing_detection_size_settings(
    create_debug_environment, detection_settings
):
    environment = create_debug_environment(**detection_settings)
    write_input_images(environment.input_directory, [(100, 240)])
    original_parameters = environment.engine.backend._detection_kwargs.copy()

    summary = debug.run_debug(
        environment.input_directory,
        environment.output_directory,
        engine=environment.engine,
    )

    assert summary["success"] == 1
    assert environment.models.detection_calls[0]["parameters"] == original_parameters


def test_default_output_preserves_history_and_explicit_output(
    create_debug_environment, monkeypatch, tmp_path
):
    environment = create_debug_environment()
    write_input_images(environment.input_directory, [(100, 240)])
    monkeypatch.setattr(debug, "__file__", str(tmp_path / "debug_ocr_image.py"))

    # 保存历史实验文件和当前目录中的用户文件。
    historical_file = tmp_path / "output/scale_1_0/summary.json"
    historical_file.parent.mkdir(parents=True)
    historical_file.write_text("历史结果", encoding="utf-8")
    output_directory = tmp_path / "output"
    user_file = output_directory / "notes.txt"
    user_file.write_text("用户文件", encoding="utf-8")

    # 重复运行默认目录，只清理本工具管理的旧结果。
    for iteration in range(2):
        debug.run_debug(environment.input_directory, engine=environment.engine)
        result, directory = read_image_result(output_directory, 1)
        assert result["status"] == "success"
        assert (directory / "model_input.png").is_file()
        assert (output_directory / "summary.json").is_file()
        assert historical_file.read_text(encoding="utf-8") == "历史结果"
        assert user_file.read_text(encoding="utf-8") == "用户文件"

    # 显式指定的目录保持原来的落盘位置。
    explicit_directory = tmp_path / "explicit"
    debug.run_debug(
        environment.input_directory, explicit_directory, engine=environment.engine
    )
    assert (explicit_directory / "summary.json").is_file()
    assert (explicit_directory / "image_001_001/result.json").is_file()


def test_saves_actual_paddlex_resized_image(create_debug_environment):
    """从 PaddleX 真正执行的 Resize 阶段保存图像，而不是额外插值生成。"""
    environment = create_debug_environment()
    write_input_images(environment.input_directory, [(100, 240), (100, 240)])

    original_resize_outputs = []

    def resize_step(*, imgs, limit_side_len, limit_type, max_side_limit):
        assert limit_type == "max"
        assert limit_side_len == 2560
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
    assert len(environment.models.detection_calls) == 3
    assert predictor.pre_tfs["Resize"] is resize_step
    assert len(original_resize_outputs) == 4
    for index, resized_rgb in enumerate(original_resize_outputs[:2], start=1):
        result, directory = read_image_result(environment.output_directory, index)
        stage = result["ocr"]["two_stage_det"]["first"]
        assert stage["resized_input"] == "det/first_det_resized_input.png"
        resized_path = directory / stage["resized_input"]
        assert resized_path.is_file()
        np.testing.assert_array_equal(
            debug.read_image(resized_path),
            cv2.cvtColor(resized_rgb, cv2.COLOR_RGB2BGR),
        )
        assert stage["resolution"]["internal_input_size"] == {
            "width": 352,
            "height": 160,
        }
        assert debug.read_image(directory / "model_input.png").shape[:2] == (100, 240)
    log = (environment.output_directory / "debug.log").read_text(encoding="utf-8")
    assert "PaddleX 实际缩放图" in log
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
    debug_detection = debug.DebugTextDetection(detection)
    with pytest.raises(RuntimeError, match="模拟 DET 推理失败"):
        debug_detection.predict(
            input=[np.zeros((100, 240, 3), dtype=np.uint8)],
            batch_size=1,
            limit_type="max",
            limit_side_len=1280,
        )
    assert predictor.pre_tfs["Resize"] is resize_step


def test_debug_does_not_change_later_production_calls(create_debug_environment):
    environment = create_debug_environment()
    images = write_input_images(environment.input_directory, [(100, 240)])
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
    assert len(environment.models.detection_calls) == 4
    assert environment.models.detection_calls[0]["parameters"] == parameters
    assert environment.models.detection_calls[1]["parameters"] == parameters
    assert backend._detection_kwargs == parameters


def test_wide_image_preserves_model_limits(create_debug_environment):
    environment = create_debug_environment()
    backend = environment.engine.backend
    detection = backend._detection
    detection.paddlex_predictor = SimpleNamespace(max_side_limit=4000, pre_tfs={})
    image = np.full((100, 2400, 3), 50, dtype=np.uint8)
    original_parameters = backend._detection_kwargs.copy()

    # 用调试后端执行原有检测步骤，核对检测结果和原始尺寸参数。
    debug_backend = copy.copy(backend)
    debug_detection = debug.DebugTextDetection(detection)
    debug_backend._detection = debug_detection
    regions = debug_backend._detect_polygons([image])
    call = environment.models.detection_calls[0]
    expected_parameters = original_parameters.copy()
    assert call["parameters"] == expected_parameters
    assert debug_detection.last_prediction["limit_side_len"] == 2560
    assert debug_detection.last_prediction["max_side_limit"] == 4000
    assert len(regions[0]) == 2
    np.testing.assert_array_equal(call["images"][0], image)

    # 后续正式检测继续使用原参数，模型默认最大边没有被改写。
    backend._detect_polygons([image])
    assert len(environment.models.detection_calls) == 2
    assert environment.models.detection_calls[1]["parameters"] == original_parameters
    assert backend._detection is detection
    assert backend._detection_kwargs == original_parameters
    assert detection.paddlex_predictor.max_side_limit == 4000




@pytest.mark.parametrize("limit_type", ["min", "max"])
def test_detection_forwards_explicit_limits_and_results(limit_type):
    # 配置显式尺寸上限和模拟模型返回值。
    images = [np.ones((100, 2400, 3), dtype=np.uint8)]
    parameters = {
        "limit_type": limit_type,
        "limit_side_len": 960,
        "max_side_limit": 2048,
        "thresh": 0.31,
    }
    expected_results = [{"dt_polys": create_polygons()}]
    detection = SimpleNamespace(predict=Mock(return_value=expected_results))
    debug_detection = debug.DebugTextDetection(detection)

    # 包装器原样传递输入和参数，并保留模型返回的检测对象。
    results = debug_detection.predict(input=images, batch_size=2, **parameters)
    detection.predict.assert_called_once_with(input=images, batch_size=2, **parameters)
    assert detection.predict.call_args.kwargs["input"] is images
    assert results[0] is expected_results[0]
    assert debug_detection.last_prediction["max_side_limit"] == 2048
