"""验证文字行方向实验的图像变换、配对和统计口径。"""

import json
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest

from ocr_debug import debug_textline_orientation as debug


class RecordingClassifier:
    """记录推理输入，并给每张图返回方向标签和置信度。"""

    def __init__(self, predictions):
        self.predictions = iter(predictions)
        self.calls = []

    def predict(self, *, input, batch_size, topk):
        self.calls.append((input, batch_size, topk))
        predictions = [next(self.predictions) for _ in input]

        # PaddleX 的批量 class_ids 可能在每项重复整批矩阵，应读取本项 label_names。
        class_ids = np.asarray([[int(direction == 0)] for direction, _ in predictions])
        return [
            {
                "class_ids": class_ids,
                "label_names": [f"{direction}_degree"],
                "scores": np.asarray([confidence]),
            }
            for direction, confidence in predictions
        ]


def write_crop(path, height, width, start):
    """生成四角和行列各异的无损图片，便于核对实际翻转像素。"""
    pixels = np.arange(start, start + height * width * 3, dtype=np.int64)
    image = pixels.astype(np.uint8).reshape(height, width, 3)
    path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imencode(".png", image)[1].tofile(path)
    return image


def test_cli_pairs_in_order_across_batches_and_groups(monkeypatch, tmp_path):
    """目录递归、Unicode 和变换顺序应反映在对应帧的结果和分组中。"""
    input_directory = tmp_path / "实验裁图"
    output_directory = tmp_path / "结果"
    inputs = [
        ("00.png", ".", write_crop(input_directory / "00.png", 7, 12, 5)),
        ("单行/内层/一.png", "单行", write_crop(input_directory / "单行/内层/一.png", 8, 10, 11)),
        ("粘连/一.png", "粘连", write_crop(input_directory / "粘连/一.png", 9, 11, 25)),
    ]
    (input_directory / "说明.txt").write_text("无标签", encoding="utf-8")
    predictions = [
        (0, .99), (180, .75), (180, .74), (0, .92),
        (180, .98), (0, .73), (0, .72), (0, .91),
        (0, .97), (0, .71), (180, .70), (0, .90),
    ]
    classifier = RecordingClassifier(predictions)
    model_requests = []

    def create_classifier(model_name, model_dir, device):
        model_requests.append((model_name, Path(model_dir), device))
        return classifier

    model_directory = tmp_path / "自定义模型"
    model_directory.mkdir()
    monkeypatch.setattr(debug, "create_classifier", create_classifier)
    monkeypatch.setattr(sys, "argv", [
        "debug_textline_orientation.py", "--input", str(input_directory), "--batch-size", "2",
        "--model-name", "demo_classifier", "--model-dir", str(model_directory), "--device", "cpu",
        "--output", str(output_directory),
    ])
    assert debug.main() == 0
    assert model_requests == [("demo_classifier", model_directory, "cpu")]
    assert [(len(images), batch_size, topk) for images, batch_size, topk in classifier.calls] == [
        (8, 8, 1), (4, 4, 1),
    ]

    # 原图、倒置、反相、倒置反相依次进入同一外层批次。
    actual_inputs = [image for images, _, _ in classifier.calls for image in images]
    for input_index, (_, _, original) in enumerate(inputs):
        rotated = cv2.rotate(original, cv2.ROTATE_180)
        expected = [original, rotated, 255 - original, 255 - rotated]
        for actual, variant in zip(actual_inputs[input_index * 4 : input_index * 4 + 4], expected):
            np.testing.assert_array_equal(actual, variant)

    (report_path,) = output_directory.glob("*.json")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert [(entry["image"], entry["group"]) for entry in report["images"]] == [
        (relative_path, group) for relative_path, group, _ in inputs
    ]
    for index, entry in enumerate(report["images"]):
        _, _, original = inputs[index]
        assert (entry["height"], entry["width"]) == original.shape[:2]
        assert entry["amortized_ms"] >= 0
        for polarity, start_index in (("original", 0), ("inverted", 2)):
            pair = entry[polarity]
            input_prediction = predictions[index * 4 + start_index]
            rotated_prediction = predictions[index * 4 + start_index + 1]
            assert pair["input"] == {"direction": input_prediction[0], "confidence": input_prediction[1]}
            assert pair["rotated"] == {"direction": rotated_prediction[0], "confidence": rotated_prediction[1]}
            assert pair["consistent"] == (input_prediction[0] != rotated_prediction[0])
    first, second, third = report["images"]
    assert first["batch_index"] == second["batch_index"] < third["batch_index"]
    assert first["amortized_ms"] == second["amortized_ms"]
    for polarity in ("original", "inverted"):
        summary = report["summary"][polarity]
        assert summary["consistent_pairs"] == 2
        assert summary["consistency_rate"] == pytest.approx(2 / 3)
        assert set(summary["confidence"]) == {"min", "p10", "median", "p90", "max"}
        assert summary.get("absolute_accuracy") is None
    assert set(report["groups"]) == {".", "单行", "粘连"}
    assert report["groups"]["粘连"]["original"]["consistent_pairs"] == 0
    assert report["groups"]["单行"]["inverted"]["consistent_pairs"] == 0


@pytest.mark.parametrize(
    ("predicted_directions", "consistent", "accuracy"),
    [((180, 0), True, 0), ((0, 0), False, .5)],
)
def test_cli_distinguishes_consistency_from_accuracy(monkeypatch, tmp_path, predicted_directions, consistent, accuracy):
    """区分双向一致但全错，以及固定预测 0° 的偏置。"""
    image_path = tmp_path / "单行.png"
    write_crop(image_path, 8, 12, 5)
    output_directory = tmp_path / "结果"
    classifier = RecordingClassifier(list(zip(predicted_directions, (.98, .96))))
    monkeypatch.setattr(debug, "create_classifier", lambda *args, **kwargs: classifier)
    monkeypatch.setattr(sys, "argv", [
        "debug_textline_orientation.py", "--input", str(image_path), "--known-direction", "0",
        "--no-invert", "--output", str(output_directory),
    ])
    assert debug.main() == 0
    assert [(len(images), batch_size, topk) for images, batch_size, topk in classifier.calls] == [(2, 2, 1)]
    (report_path,) = output_directory.glob("*.json")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["images"][0]["original"]["consistent"] is consistent
    assert "inverted" not in report["images"][0]
    assert "inverted" not in report["summary"]
    assert report["summary"]["original"]["consistency_rate"] == float(consistent)
    assert report["summary"]["original"]["absolute_accuracy"] == accuracy


def test_cli_writes_unique_reports_only_on_request(monkeypatch, tmp_path, capsys):
    """缺省仅打印摘要，显式请求默认输出目录才生成 JSON。"""
    image_path = tmp_path / "测试.png"
    write_crop(image_path, 8, 12, 5)
    output_directory = tmp_path / "默认输出"
    monkeypatch.setattr(debug, "DEFAULT_OUTPUT_DIRECTORY", output_directory)
    monkeypatch.setattr(
        debug, "create_classifier", lambda *args, **kwargs: RecordingClassifier([(0, .98), (180, .96)])
    )
    arguments = ["debug_textline_orientation.py", "--input", str(image_path), "--no-invert"]
    monkeypatch.setattr(sys, "argv", arguments)
    assert debug.main() == 0
    assert not output_directory.exists()
    assert "测试.png" in capsys.readouterr().out

    monkeypatch.setattr(sys, "argv", [*arguments, "--output"])
    assert debug.main() == 0
    assert debug.main() == 0
    assert len(list(output_directory.glob("*.json"))) == 2


def test_cli_rejects_an_unreadable_crop(monkeypatch, tmp_path):
    image_path = tmp_path / "损坏的裁图.png"
    image_path.write_bytes(b"not an image")
    classifier = RecordingClassifier([])
    monkeypatch.setattr(debug, "create_classifier", lambda *args, **kwargs: classifier)
    monkeypatch.setattr(sys, "argv", ["debug_textline_orientation.py", "--input", str(image_path)])

    with pytest.raises(ValueError, match="图片解码失败.*损坏的裁图.png"):
        debug.main()
    assert classifier.calls == []


def test_read_bgr_image_decodes_grayscale_with_unicode_path(tmp_path):
    image_path = tmp_path / "灰度裁图.png"
    pixels = np.arange(24, dtype=np.uint8).reshape(4, 6)
    cv2.imencode(".png", pixels)[1].tofile(image_path)

    np.testing.assert_array_equal(debug.read_bgr_image(image_path), cv2.cvtColor(pixels, cv2.COLOR_GRAY2BGR))


def test_read_top_prediction_rejects_an_unknown_orientation():
    result = {"label_names": ["90_degree"], "scores": [.98]}
    with pytest.raises(ValueError, match="方向模型返回无效标签或置信度.*裁图.png"):
        debug.read_top_prediction(result, "裁图.png")
