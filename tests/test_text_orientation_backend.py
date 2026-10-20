"""使用模拟模型验证周期文字方向、批量推理和周期隔离。"""

import logging
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
import numpy as np
import pytest

from src.ocr_pipeline.backends.paddle_ocr_backend import PaddleOCRBackend
from src.ocr_pipeline.config import OCRConfig
from src.ocr_pipeline.types import TextOrientationUnknownError
import src.ocr_pipeline.backends.paddle_ocr_backend as backend_module


def create_polygon(left=12, top=15, width=120, height=20):
    """生成不贴边的模拟文字框。"""
    return np.array([
        [left, top], [left + width, top],
        [left + width, top + height], [left, top + height],
    ], dtype=np.float32)


def create_images(count):
    """生成带图片编号和不对称像素的增强图片。"""
    images = []
    for image_number in range(1, count + 1):
        image = np.full((100, 240, 3), image_number, dtype=np.uint8)
        image[15:25, 12:72] = 120 + image_number
        images.append(image)
    return images


def create_classification(direction, confidence=0.99):
    """生成包含官方标签和置信度的单个分类结果。"""
    return {
        "label_names": [f"{direction}_degree"],
        "scores": [confidence],
        "class_ids": np.array([[0], [1]]),
    }


class SimulatedModels:
    """记录三个模型的批次输入并返回指定检测与分类结果。"""

    def __init__(self):
        self.polygons = {}
        self.classification_batches = []
        self.detection_calls = []
        self.classification_calls = []
        self.recognition_calls = []
        self.events = []

    def detect(self, *, input, batch_size, **kwargs):
        """根据图片编号返回检测框并记录批次大小。"""
        self.detection_calls.append((input, batch_size))
        self.events.append("detect")
        return [
            {
                "dt_polys": self.polygons.get(
                    int(image[0, 0, 0]), [create_polygon()]
                ),
            }
            for image in input
        ]

    def classify(self, *, input, batch_size):
        """返回当前预设分类批次或抛出模型异常。"""
        self.classification_calls.append((input, batch_size))
        self.events.append("classify")
        result = self.classification_batches.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def recognize(self, *, input, batch_size):
        """为所有输入裁剪图返回识别文字。"""
        self.recognition_calls.append((input, batch_size))
        self.events.append("recognize")
        return [
            {
                "rec_text": f"TEXT{image_number}",
                "rec_score": 0.98,
            }
            for image_number, image in enumerate(input)
        ]


@pytest.fixture
def simulated_backend(monkeypatch):
    """使用模拟模型构造真实后端，不初始化或下载模型。"""
    models = SimulatedModels()
    constructors = SimpleNamespace(
        TextDetection=Mock(return_value=SimpleNamespace(predict=models.detect)),
        TextLineOrientationClassification=Mock(
            return_value=SimpleNamespace(predict=models.classify)
        ),
        TextRecognition=Mock(return_value=SimpleNamespace(predict=models.recognize)),
    )
    monkeypatch.setitem(sys.modules, "paddleocr", constructors)
    backend = PaddleOCRBackend(OCRConfig(
        device="gpu:0", engine="paddle", image_batch_size=2,
        recognition_batch_size=3,
    ))
    return SimpleNamespace(
        backend=backend, models=models, constructors=constructors,
    )


@pytest.mark.parametrize("direction", [0, 180])
def test_reliable_pair_corrects_all_crops_once(
    simulated_backend, direction, caplog, monkeypatch
):
    models = simulated_backend.models
    images = create_images(5)
    originals = [image.copy() for image in images]
    models.classification_batches = [[create_classification(direction)] * 2]
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(backend_module, "perf_counter", Mock(side_effect=[1.0, 1.0286]))

    output = simulated_backend.backend.predict_cycle(images)

    # 核对检测、方向分类和识别的批量调用次数及顺序。
    assert [len(call[0]) for call in models.detection_calls] == [2, 2, 1]
    assert [call[1] for call in models.detection_calls] == [2, 2, 2]
    assert [call[1] for call in models.classification_calls] == [2]
    assert [len(call[0]) for call in models.recognition_calls] == [2, 2, 1]
    assert [call[1] for call in models.recognition_calls] == [3, 3, 3]
    assert models.events.index("classify") < models.events.index("recognize")

    # 核对每张图片的裁剪像素、原始坐标和输入图片没有变化。
    recognized_images = [
        image for call in models.recognition_calls for image in call[0]
    ]
    for image, original, crop, lines in zip(
        images, originals, recognized_images, output
    ):
        expected = PaddleOCRBackend._crop_polygon(original, create_polygon())
        if direction == 180:
            expected = cv2.rotate(expected, cv2.ROTATE_180)
        np.testing.assert_array_equal(crop, expected)
        np.testing.assert_array_equal(image, original)
        assert lines[0].bbox == [12, 15, 132, 35]
    assert caplog.messages == [
        f"OCR文字方向判断，方向：{direction}°，分类调用：1次，耗时：28.6ms"
    ]
    assert caplog.records[0].levelno == logging.DEBUG


@pytest.mark.parametrize(
    "initial_scores, supplemental_scores, expected_batch_sizes, confirmed",
    [
        ([0.99, 0.5], [0.95], [2, 1], True),
        ([0.5, 0.5], [0.96, 0.98], [2, 2], True),
        ([0.99, 0.5], [0.5], [2, 1], False),
        ([0.5, 0.5], [0.95, 0.5], [2, 2], False),
    ],
)
def test_supplement_only_runs_one_new_batch(
    simulated_backend, initial_scores, supplemental_scores,
    expected_batch_sizes, confirmed, caplog,
):
    models = simulated_backend.models
    models.classification_batches = [
        [create_classification(180, score) for score in initial_scores],
        [create_classification(180, score) for score in supplemental_scores],
    ]
    images = create_images(6)
    caplog.set_level(logging.DEBUG)

    if confirmed:
        assert len(simulated_backend.backend.predict_cycle(images)) == 6
    else:
        with pytest.raises(TextOrientationUnknownError):
            simulated_backend.backend.predict_cycle(images)
        assert models.recognition_calls == []

    assert [call[1] for call in models.classification_calls] == expected_batch_sizes
    classified_images = [
        image for call in models.classification_calls for image in call[0]
    ]
    assert len({id(image) for image in classified_images}) == len(classified_images)
    assert len(models.detection_calls) == 3
    expected_direction = "180°" if confirmed else "无法确定"
    assert caplog.messages[0].startswith(
        f"OCR文字方向判断，方向：{expected_direction}，分类调用：2次，耗时："
    )
    assert caplog.messages[0].endswith("ms")


@pytest.mark.parametrize("supplemental", [False, True])
def test_any_reliable_conflict_requires_review(simulated_backend, supplemental):
    models = simulated_backend.models
    models.classification_batches = [
        [create_classification(0), create_classification(180, 0.5)]
        if supplemental else [create_classification(0), create_classification(180)],
        [create_classification(180)],
    ]
    with pytest.raises(TextOrientationUnknownError, match="^无法确定文字方向。$"):
        simulated_backend.backend.predict_cycle(create_images(4))

    assert len(models.classification_calls) == (2 if supplemental else 1)
    assert models.recognition_calls == []


@pytest.mark.parametrize("available_count", [0, 1])
def test_insufficient_regions_never_runs_recognition(
    simulated_backend, available_count, caplog,
):
    models = simulated_backend.models
    models.polygons = {
        image_number: [create_polygon()] if image_number <= available_count else []
        for image_number in range(1, 5)
    }
    caplog.set_level(logging.DEBUG)
    with pytest.raises(TextOrientationUnknownError):
        simulated_backend.backend.predict_cycle(create_images(4))
    assert len(models.detection_calls) == 2
    assert models.classification_calls == []
    assert models.recognition_calls == []
    assert caplog.messages == [
        "OCR文字方向判断，方向：无法确定，分类调用：0次，耗时：0.0ms"
    ]


def test_candidates_can_come_from_later_detection_batches(simulated_backend):
    models = simulated_backend.models
    models.polygons = {1: [], 2: [], 3: [], 4: [create_polygon()]}
    models.classification_batches = [[create_classification(0)] * 2]

    output = simulated_backend.backend.predict_cycle(create_images(5))

    assert [len(lines) for lines in output] == [0, 0, 0, 1, 1]
    assert len(models.detection_calls) == 3
    assert [call[1] for call in models.classification_calls] == [2]
    assert len(models.recognition_calls) == 2


def test_candidates_prefer_two_long_lines_from_same_image(simulated_backend):
    models = simulated_backend.models
    first_polygon = create_polygon(width=180)
    second_polygon = create_polygon(top=50, width=160)
    other_image_polygon = create_polygon(width=40)
    models.polygons = {
        1: [first_polygon, second_polygon],
        2: [other_image_polygon],
    }
    models.classification_batches = [[create_classification(0)] * 2]
    images = create_images(2)

    simulated_backend.backend.predict_cycle(images)

    selected_crops = models.classification_calls[0][0]
    np.testing.assert_array_equal(
        selected_crops[0], PaddleOCRBackend._crop_polygon(images[0], first_polygon)
    )
    np.testing.assert_array_equal(
        selected_crops[1],
        PaddleOCRBackend._crop_polygon(images[0], second_polygon),
    )
    assert len(models.recognition_calls[0][0]) == 3


@pytest.mark.parametrize("supplemental_count", [1, 2])
def test_supplemental_candidates_can_remain_in_same_image(
    simulated_backend, supplemental_count,
):
    models = simulated_backend.models
    models.polygons = {
        1: [
            create_polygon(top=15 + index * 20, width=180 - index * 20, height=12)
            for index in range(4)
        ],
        2: [create_polygon(width=40)],
    }
    models.classification_batches = [
        [
            create_classification(0, 0.99 if supplemental_count == 1 else 0.5),
            create_classification(0, 0.5),
        ],
        [create_classification(0)] * supplemental_count,
    ]
    images = create_images(2)

    simulated_backend.backend.predict_cycle(images)

    # 补判继续使用同图中较长的新框，不优先切换到另一张图片。
    assert [call[1] for call in models.classification_calls] == [2, supplemental_count]
    supplemental_crops = models.classification_calls[1][0]
    for crop, polygon in zip(
        supplemental_crops, models.polygons[1][2:2 + supplemental_count]
    ):
        np.testing.assert_array_equal(
            crop, PaddleOCRBackend._crop_polygon(images[0], polygon)
        )
    assert len(models.detection_calls) == 1
    assert len(models.recognition_calls) == 1


@pytest.mark.parametrize(
    "polygons",
    [
        [create_polygon(width=2, height=2), create_polygon(top=50, width=3, height=2)],
        [
            create_polygon(width=8, height=10),
            create_polygon(top=50, width=9, height=10),
        ],
        [create_polygon(left=0), create_polygon(left=0, top=50)],
    ],
)
def test_small_vertical_and_edge_crops_remain_valid_candidates(
    simulated_backend, polygons,
):
    models = simulated_backend.models
    models.polygons = {1: polygons}
    models.classification_batches = [[create_classification(0)] * 2]

    output = simulated_backend.backend.predict_cycle(create_images(1))

    assert len(output[0]) == 2
    assert [call[1] for call in models.classification_calls] == [2]
    assert len(models.recognition_calls[0][0]) == 2


def test_edge_crops_have_lower_priority_without_being_discarded(simulated_backend):
    models = simulated_backend.models
    edge_polygon = create_polygon(left=0, width=210)
    first_inner_polygon = create_polygon(top=45, width=100)
    second_inner_polygon = create_polygon(top=72, width=80)
    models.polygons = {
        1: [edge_polygon, first_inner_polygon, second_inner_polygon],
    }
    models.classification_batches = [[create_classification(0)] * 2]
    images = create_images(1)

    output = simulated_backend.backend.predict_cycle(images)

    selected_crops = models.classification_calls[0][0]
    for selected_crop, polygon in zip(
        selected_crops, [first_inner_polygon, second_inner_polygon]
    ):
        np.testing.assert_array_equal(
            selected_crop, PaddleOCRBackend._crop_polygon(images[0], polygon)
        )
    assert len(output[0]) == 3
    assert len(models.recognition_calls[0][0]) == 3


@pytest.mark.parametrize("lower_priority", ["vertical", "edge"])
def test_candidates_preserve_horizontal_and_inner_priorities(
    simulated_backend, lower_priority,
):
    models = simulated_backend.models
    models.polygons = {
        1: [create_polygon(width=120), create_polygon(top=50, width=110)],
        2: [
            create_polygon(width=8, height=10)
            if lower_priority == "vertical" else create_polygon(left=0),
        ],
    }
    models.classification_batches = [[create_classification(0)] * 2]

    images = create_images(2)
    simulated_backend.backend.predict_cycle(images)

    selected_crops = models.classification_calls[0][0]
    for selected_crop, polygon in zip(selected_crops, models.polygons[1]):
        np.testing.assert_array_equal(
            selected_crop, PaddleOCRBackend._crop_polygon(images[0], polygon)
        )


def test_empty_detection_crops_are_not_used_for_classification(simulated_backend):
    models = simulated_backend.models
    models.polygons = {
        1: [create_polygon(width=0, height=0), create_polygon()],
    }
    with pytest.raises(TextOrientationUnknownError):
        simulated_backend.backend.predict_cycle(create_images(1))
    assert models.classification_calls == []
    assert models.recognition_calls == []


def test_different_image_sizes_keep_per_batch_padding_and_original_indices(
    simulated_backend,
):
    models = simulated_backend.models
    models.classification_batches = [[create_classification(180)] * 2]
    images = create_images(3)
    images[1] = images[1][:75, :180]
    images[2] = images[2][:50, :150]

    output = simulated_backend.backend.predict_cycle(images)

    assert [image.shape for image in models.detection_calls[0][0]] == [
        (100, 240, 3), (100, 240, 3),
    ]
    assert models.detection_calls[1][0][0].shape == (50, 150, 3)
    assert [len(lines) for lines in output] == [1, 1, 1]
    assert all(lines[0].bbox == [12, 15, 132, 35] for lines in output)


def test_same_backend_rechecks_every_cycle(simulated_backend):
    models = simulated_backend.models
    images = create_images(2)
    models.classification_batches = [
        [create_classification(direction)] * 2 for direction in (180, 0, 180)
    ]

    for direction in (180, 0, 180):
        simulated_backend.backend.predict_cycle(images)
        expected = PaddleOCRBackend._crop_polygon(images[0], create_polygon())
        if direction == 180:
            expected = cv2.rotate(expected, cv2.ROTATE_180)
        np.testing.assert_array_equal(models.recognition_calls[-1][0][0], expected)
    assert len(models.classification_calls) == 3


def test_failed_and_unknown_cycles_leave_no_direction(simulated_backend):
    models = simulated_backend.models
    models.classification_batches = [
        [create_classification(180)] * 2,
        [create_classification(0), create_classification(180)],
        RuntimeError("CLS 推理失败"),
        [create_classification(0)] * 2,
    ]
    images = create_images(2)
    simulated_backend.backend.predict_cycle(images)
    with pytest.raises(TextOrientationUnknownError):
        simulated_backend.backend.predict_cycle(images)
    with pytest.raises(RuntimeError, match="CLS 推理失败"):
        simulated_backend.backend.predict_cycle(images)
    simulated_backend.backend.predict_cycle(images)

    assert len(models.recognition_calls) == 2
    expected = PaddleOCRBackend._crop_polygon(images[0], create_polygon())
    np.testing.assert_array_equal(models.recognition_calls[-1][0][0], expected)


def test_confidence_threshold_accepts_official_float32_boundary(simulated_backend):
    models = simulated_backend.models
    models.classification_batches = [[create_classification(0, np.float32(0.90))] * 2]
    assert len(simulated_backend.backend.predict_cycle(create_images(2))) == 2
    assert len(models.classification_calls) == 1


@pytest.mark.parametrize("failure_kind", ["count", "label", "score"])
def test_invalid_classifier_output_is_a_model_failure(
    simulated_backend, failure_kind,
):
    result = create_classification(0)
    if failure_kind == "label":
        result["label_names"] = ["90_degree"]
    elif failure_kind == "score":
        result["scores"] = [float("nan")]
    simulated_backend.models.classification_batches = [
        [result] if failure_kind == "count" else [result, result],
    ]
    with pytest.raises(RuntimeError):
        simulated_backend.backend.predict_cycle(create_images(2))
    assert simulated_backend.models.recognition_calls == []


def test_classifier_uses_existing_device_and_engine(simulated_backend):
    arguments = (
        simulated_backend.constructors.TextLineOrientationClassification
        .call_args.kwargs
    )
    assert arguments == {
        "model_name": "PP-LCNet_x0_25_textline_ori",
        "device": "gpu:0",
        "engine": "paddle",
        "enable_hpi": False,
        "enable_mkldnn": False,
        "topk": 1,
    }


def test_backend_defaults_to_project_model_cache(simulated_backend, monkeypatch):
    """验证未指定缓存时，模型初始化使用项目缓存目录。"""
    # 清除外部设置并记录检测模型初始化时的缓存位置。
    monkeypatch.delenv("PADDLE_PDX_CACHE_HOME", raising=False)
    cache_directories = []
    simulated_backend.constructors.TextDetection.side_effect = (
        lambda **arguments: cache_directories.append(
            os.environ["PADDLE_PDX_CACHE_HOME"]
        ) or SimpleNamespace(predict=simulated_backend.models.detect)
    )

    # 创建后端并核对实际采用的缓存目录。
    PaddleOCRBackend(OCRConfig())

    expected_directory = Path(__file__).resolve().parents[1] / ".cache" / "paddlex"
    assert cache_directories == [str(expected_directory)]
    assert os.environ["PADDLE_PDX_CACHE_HOME"] == str(expected_directory)


def test_backend_keeps_explicit_model_cache(simulated_backend, monkeypatch, tmp_path):
    """验证后端保留操作者显式指定的模型缓存目录。"""
    cache_directory = str(tmp_path / "configured-model-cache")
    monkeypatch.setenv("PADDLE_PDX_CACHE_HOME", cache_directory)

    PaddleOCRBackend(OCRConfig())

    assert os.environ["PADDLE_PDX_CACHE_HOME"] == cache_directory


def test_classifier_load_failure_is_not_direction_unknown(simulated_backend):
    simulated_backend.constructors.TextLineOrientationClassification.side_effect = (
        RuntimeError("CLS 模型加载失败")
    )
    with pytest.raises(RuntimeError, match="CLS 模型加载失败"):
        PaddleOCRBackend(OCRConfig())


def test_configurable_threshold_is_applied_to_each_cycle(simulated_backend):
    backend = PaddleOCRBackend(OCRConfig(orientation_confidence_threshold=0.95))
    models = simulated_backend.models
    models.classification_batches = [[create_classification(0, 0.94)] * 2]

    with pytest.raises(TextOrientationUnknownError):
        backend.predict_cycle(create_images(2))
    assert models.recognition_calls == []


def test_separate_workers_keep_parallel_cycle_directions_independent(
    simulated_backend,
):
    first_backend = simulated_backend.backend
    first_models = simulated_backend.models
    first_models.classification_batches = [[create_classification(180)] * 2]

    # 为第二个 Worker 建立独立模型实例和相反的周期方向。
    second_models = SimulatedModels()
    second_models.classification_batches = [[create_classification(0)] * 2]
    second_backend = PaddleOCRBackend(OCRConfig(image_batch_size=2))
    second_backend._detection = SimpleNamespace(predict=second_models.detect)
    second_backend._orientation = SimpleNamespace(predict=second_models.classify)
    second_backend._recognition = SimpleNamespace(predict=second_models.recognize)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(backend.predict_cycle, create_images(2))
            for backend in (first_backend, second_backend)
        ]
        assert all(len(future.result(timeout=5)) == 2 for future in futures)
    first_crop = first_models.recognition_calls[0][0][0]
    second_crop = second_models.recognition_calls[0][0][0]
    np.testing.assert_array_equal(first_crop, cv2.rotate(second_crop, cv2.ROTATE_180))
