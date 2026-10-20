import sys
import types

import numpy as np
from paddlex.inference.pipelines.components.common.crop_image_regions import CropByPolys
from paddlex.inference.pipelines.components.common.sort_boxes import SortQuadBoxes

from src.ocr_pipeline.backends.paddle_ocr_backend import PaddleOCRBackend
from src.ocr_pipeline.config import OCRConfig


class FakeDetection:
    calls = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def predict(self, *, input, batch_size, **kwargs):
        self.calls.append((input, batch_size, kwargs))
        return [
            {"res": {"dt_polys": np.array([[[5, 5], [25, 5], [25, 15], [5, 15]]])}}
            for _ in input
        ]


class FakeRecognition:
    calls = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def predict(self, *, input, batch_size):
        self.calls.append((input, batch_size))
        return [{"res": {"rec_text": f"T{index}", "rec_score": index / 10 + 0.5}}
                for index, _ in enumerate(input)]


class FakeOrientation:
    """为批量方向判断返回一致的正向结果。"""

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def predict(self, *, input, batch_size):
        return [
            {
                "label_names": ["0_degree"],
                "scores": [0.99],
            }
            for image in input
        ]


def test_predict_cycle_merges_regions_across_images(monkeypatch):
    FakeDetection.calls.clear()
    FakeRecognition.calls.clear()
    monkeypatch.setitem(sys.modules, "paddleocr", types.SimpleNamespace(
        TextDetection=FakeDetection,
        TextLineOrientationClassification=FakeOrientation,
        TextRecognition=FakeRecognition,
    ))
    backend = PaddleOCRBackend(OCRConfig(image_batch_size=8, recognition_batch_size=8))
    images = [np.zeros((30, 40, 3), dtype=np.uint8) for image_index in range(3)]
    output = backend.predict_cycle(images)

    assert len(FakeDetection.calls) == 1
    assert len(FakeDetection.calls[0][0]) == 3
    assert len(FakeRecognition.calls) == 1
    assert len(FakeRecognition.calls[0][0]) == 3
    assert FakeRecognition.calls[0][1] == 8
    assert [[line.text for line in lines] for lines in output] == [["T0"], ["T1"], ["T2"]]
    assert all(line.bbox == [5, 5, 25, 15] for lines in output for line in lines)


def test_crop_polygon_matches_paddlex_for_rotated_boxes():
    image = np.arange(120 * 160 * 3, dtype=np.uint8).reshape(120, 160, 3)
    polygons = [
        np.array([[10, 10], [70, 12], [68, 28], [8, 26]], dtype=np.float32),
        np.array([[90, 15], [105, 5], [120, 35], [105, 45]], dtype=np.float32),
        np.array([[20, 80], [35, 75], [45, 110], [30, 115]], dtype=np.float32),
    ]
    official_cropper = CropByPolys(det_box_type="quad")

    for polygon in polygons:
        expected = official_cropper(image, [polygon.tolist()])[0]
        actual = PaddleOCRBackend._crop_polygon(image, polygon)
        np.testing.assert_array_equal(actual, expected)


def test_sort_polygons_matches_paddlex_height_tie_breaking():
    polygons = [
        np.array([[60, 105], [80, 105], [80, 115], [60, 115]], dtype=np.float32),
        np.array([[10, 100], [30, 100], [30, 110], [10, 110]], dtype=np.float32),
        np.array([[15, 120], [35, 120], [35, 130], [15, 130]], dtype=np.float32),
        np.array([[5, 130], [25, 130], [25, 140], [5, 140]], dtype=np.float32),
    ]

    expected = SortQuadBoxes()(polygons)
    actual = PaddleOCRBackend._sort_polygons(polygons)

    assert all(np.array_equal(left, right) for left, right in zip(actual, expected))
