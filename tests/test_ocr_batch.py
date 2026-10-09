"""验证 OCR 多图批处理的分组、顺序和配置。"""

import sys
from types import SimpleNamespace

import numpy as np
import pytest
from pydantic import ValidationError

from src.ocr.config import AppConfig, FilterConfig, OCRConfig, PreprocessConfig
from src.ocr.backends.paddle_backend import PaddleOCRBackend
from src.ocr.engine import BeltOCREngine
from src.ocr.types import OCRLine


class RecordingBackend:
    """记录批次输入并返回可区分的文字行。"""

    def __init__(self):
        self.batch_sizes = []

    def predict_batch(self, images):
        """记录批次大小并为每张图片返回可区分文字。

        Args:
            images: 当前批次的图片数组。

        Returns:
            [[OCRLine(...)], ...]  # 每张图片对应的文字行
        """
        self.batch_sizes.append(len(images))
        return [
            [OCRLine(str(int(image[0, 0, 0])), [0, 0, 1, 1], 0.95)]
            for image in images
        ]

    def predict(self, image):
        """复用批量入口提供单图兼容接口。

        Args:
            image: 待识别的图片数组。

        Returns:
            [OCRLine(...)]  # 当前图片的文字行
        """
        return self.predict_batch([image])[0]


@pytest.mark.parametrize(
    ("image_count", "expected_batch_sizes"),
    [(0, []), (1, [1]), (7, [7]), (8, [8]), (9, [8, 1]), (16, [8, 8]), (17, [8, 8, 1]), (50, [8, 8, 8, 8, 8, 8, 2])],
)
def test_process_images_batches_in_order(image_count, expected_batch_sizes):
    """确认多图 OCR 按配置分批且结果顺序与输入一致。

    Args:
        image_count: 输入图片数量。
        expected_batch_sizes: 预期的批次大小序列。

    Returns:
        None  # 批次大小、结果数量和文字顺序均已核对
    """
    backend = RecordingBackend()
    config = AppConfig(
        preprocess=PreprocessConfig(enabled=False),
        filters=FilterConfig(discard_edge_lines=False),
    )
    engine = BeltOCREngine(config, backend=backend)
    images = [np.full((4, 6, 3), index, dtype=np.uint8) for index in range(image_count)]

    results = engine.process_images(images)

    assert backend.batch_sizes == expected_batch_sizes
    assert len(results) == image_count
    assert [result["blocks"][0]["lines"][0]["text"] for result in results] == [
        str(index) for index in range(image_count)
    ]


@pytest.mark.parametrize("field_name", ["image_batch_size", "recognition_batch_size"])
def test_ocr_batch_sizes_must_be_positive(field_name):
    """确认两种 OCR 批大小拒绝非正数。

    Args:
        field_name: 待校验的批大小字段名。

    Returns:
        None  # 非正数配置已被拒绝
    """
    with pytest.raises(ValidationError):
        OCRConfig(**{field_name: 0})


def test_paddle_backend_configures_official_pipeline_batch(monkeypatch):
    """确认 PaddleOCR 初始化时同时设置产线和文字检测批大小。

    Args:
        monkeypatch: pytest 提供的模块替换工具。

    Returns:
        None  # PaddleOCR 收到的 PaddleX 配置已核对
    """
    loaded_pipeline_names = []

    def fake_load_pipeline_config(pipeline_name):
        loaded_pipeline_names.append(pipeline_name)
        return {
            "pipeline_name": "OCR",
            "text_type": "general",
            "SubModules": {
                "TextDetection": {"module_name": "text_detection"},
                "TextRecognition": {"module_name": "text_recognition"},
            },
        }

    class FakePaddleOCR:
        """记录 PaddleOCR 初始化参数的替身。"""

        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.pipeline_name = kwargs["paddlex_config"]["pipeline_name"]

    monkeypatch.setitem(sys.modules, "paddleocr", SimpleNamespace(PaddleOCR=FakePaddleOCR))
    monkeypatch.setitem(
        sys.modules,
        "paddlex.inference",
        SimpleNamespace(load_pipeline_config=fake_load_pipeline_config),
    )
    ocr_config = OCRConfig(
        image_batch_size=4,
        recognition_batch_size=6,
        device="cpu",
        detection_model="det_model",
        recognition_model="rec_model",
    )
    backend = PaddleOCRBackend(ocr_config)

    paddlex_config = backend._ocr.kwargs["paddlex_config"]
    assert loaded_pipeline_names == ["OCR"]
    assert backend._ocr.pipeline_name == "OCR"
    assert paddlex_config["pipeline_name"] == "OCR"
    assert paddlex_config["batch_size"] == 4
    assert paddlex_config["SubModules"]["TextDetection"]["batch_size"] == 4
    assert backend._ocr.kwargs["text_detection_model_name"] == "det_model"
    assert backend._ocr.kwargs["text_recognition_model_name"] == "rec_model"
    assert backend._ocr.kwargs["text_recognition_batch_size"] == 6
    assert backend._ocr.kwargs["device"] == "cpu"
