"""验证 YAML 中的统一终选置信度在四类文字中生效。"""

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from pydantic import ValidationError

from src.ocr_pipeline import load_ocr_pipeline_config
from src.ocr_pipeline.config import OCRConfig
from src.text_recognizer import TextRecognizer


@pytest.mark.parametrize("minimum_confidence", [0.8, 0.9, 0.95])
def test_yaml_threshold_controls_all_four_categories(tmp_path, minimum_confidence):
    # 从 YAML 配置创建正式识别器，使用无需加载模型的进程池。
    configuration_path = tmp_path / "config.yaml"
    configuration_path.write_text(
        f"ocr:\n  final_text_min_confidence: {minimum_confidence}\n"
        "roi:\n  x: 0\n  y: 0\n  w: 1280\n  h: 224\n",
        encoding="utf-8",
    )
    recognizer = TextRecognizer(tmp_path, ocr_pool=SimpleNamespace())
    frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-1")

    # 四类各准备一个恰好达到门槛的候选，以及多个低于门槛的不同内容。
    qualified_texts = ("ABCDEFGHI", "1234567A", "001", "14")
    rejected_texts = ("ABCDEFGHIJKLM", "1234568A", "007", "19")
    lines = [
        {
            "text": text,
            "confidence": minimum_confidence,
            "bbox": [index * 60, 0, index * 60 + 40, 20],
        }
        for index, text in enumerate(qualified_texts)
    ]
    rejected_lines = [
        {
            "text": text,
            "confidence": minimum_confidence - 0.00001,
            "bbox": [index * 60, 30, index * 60 + 40, 50],
        }
        for index, text in enumerate(rejected_texts)
    ] * 3
    frame_results = [{
        "frame_id": frame.frame_id,
        "blocks": [{"lines": lines + rejected_lines}],
    }]

    # 低于门槛的行不参与计票，四类均保留阈值边界上的文字。
    result = recognizer.generate_final_text_and_images(frame_results, (frame,))
    assert result.recognized_lines == qualified_texts
    assert result.selected_frames == (frame,)
    assert result.line_frame_ids == (("frame-1",),) * 4
    assert result.review_reason is None
    assert result.recognized_confidences == (minimum_confidence,) * 4

    # 四类都只有低于门槛的行时，不产生最终文字并进入复核。
    frame_results[0]["blocks"][0]["lines"] = rejected_lines
    result = recognizer.generate_final_text_and_images(frame_results, (frame,))
    assert result.recognized_lines == ()
    assert result.selected_frames == ()
    assert result.review_reason == "未识别出有效文字"


def test_default_and_production_yaml_use_point_nine():
    configuration_path = Path(__file__).resolve().parents[1] / "config" / "config.yaml"

    assert OCRConfig().final_text_min_confidence == 0.9
    assert load_ocr_pipeline_config(configuration_path).ocr.final_text_min_confidence == 0.9


@pytest.mark.parametrize("invalid_value", [-0.1, 1.1, True, None, "0.9", float("nan"), float("inf")])
def test_yaml_rejects_invalid_final_text_confidence(tmp_path, invalid_value):
    # 外部配置仅接受 0 到 1 之间的有限数值。
    configuration_path = tmp_path / "config.yaml"
    configuration_path.write_text(
        yaml.safe_dump({"ocr": {"final_text_min_confidence": invalid_value}}),
        encoding="utf-8",
    )

    with pytest.raises(ValidationError, match="final_text_min_confidence"):
        load_ocr_pipeline_config(configuration_path)
