import sys
import types

import numpy as np

from src.ocr.backends.paddle_backend import PaddleOCRBackend
from src.ocr.config import OCRConfig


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


def test_predict_batch_merges_regions_across_images(monkeypatch):
    FakeDetection.calls.clear()
    FakeRecognition.calls.clear()
    monkeypatch.setitem(sys.modules, "paddleocr", types.SimpleNamespace(
        TextDetection=FakeDetection,
        TextRecognition=FakeRecognition,
    ))
    backend = PaddleOCRBackend(OCRConfig(image_batch_size=8, recognition_batch_size=8))
    output = backend.predict_batch([np.zeros((30, 40, 3), dtype=np.uint8) for _ in range(3)])

    assert len(FakeDetection.calls) == 1
    assert len(FakeDetection.calls[0][0]) == 3
    assert len(FakeRecognition.calls) == 1
    assert len(FakeRecognition.calls[0][0]) == 3
    assert FakeRecognition.calls[0][1] == 8
    assert [[line.text for line in lines] for lines in output] == [["T0"], ["T1"], ["T2"]]
    assert all(line.bbox == [5, 5, 25, 15] for lines in output for line in lines)
