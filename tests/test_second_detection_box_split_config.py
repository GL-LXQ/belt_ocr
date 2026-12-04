from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from src.ocr_pipeline.config import OCRConfig, SecondDetectionBoxSplitConfig, load_ocr_pipeline_config


def test_split_defaults_agree_with_repository_yaml():
    configuration_path = Path(__file__).resolve().parents[1] / "config" / "config.yaml"
    expected_yaml = {
        "enabled": True,
        "min_split_box_height": 24,
        "max_skew_angle": 6.0,
        "valley_ratio": 0.25,
        "min_gap_height": 3,
        "min_line_height": 12,
        "min_height_ratio": 0.68,
    }
    expected_defaults = {
        **expected_yaml,
        "deskew_min_width": 45,
        "narrow_deskew_min_width": 20,
        "coarse_angle_step": 2.0,
        "fine_angle_step": 0.5,
        "glare_clip_percentile": 95.0,
        "min_contrast": 15.0,
        "min_band_height": 6,
        "pad_px": 3,
    }
    document = yaml.safe_load(configuration_path.read_text(encoding="utf-8"))

    assert document["ocr"]["second_det_box_split"] == expected_yaml
    assert OCRConfig().second_det_box_split.model_dump() == expected_defaults
    assert load_ocr_pipeline_config(configuration_path).ocr.second_det_box_split.model_dump() == expected_defaults


def test_yaml_allows_overrides_without_changing_merge_switch(tmp_path):
    configuration_path = tmp_path / "config.yaml"
    overrides = {
        "enabled": False,
        "max_skew_angle": 0,
        "min_gap_height": 0,
        "deskew_min_width": 50,
        "narrow_deskew_min_width": 22,
        "coarse_angle_step": 3.0,
        "fine_angle_step": 0.75,
        "glare_clip_percentile": 90.0,
        "min_contrast": 20.0,
        "min_band_height": 8,
        "pad_px": 0,
    }
    document = {
        "ocr": {"second_det_box_split": overrides, "second_det_box_merge": {"enabled": True}},
        "roi": {"x": 0, "y": 0, "w": 128, "h": 96},
    }
    configuration_path.write_text(yaml.safe_dump(document), encoding="utf-8")

    configuration = load_ocr_pipeline_config(configuration_path).ocr

    assert configuration.second_det_box_split.model_dump(include=overrides.keys()) == overrides
    assert configuration.second_det_box_split.min_split_box_height == 24
    assert configuration.second_det_box_merge.enabled is True


@pytest.mark.parametrize(
    "field,value",
    [
        ("enabled", "true"),
        ("enabled", 1),
        ("min_split_box_height", 24.0),
        ("min_split_box_height", -1),
        ("max_skew_angle", -1),
        ("max_skew_angle", 45),
        ("valley_ratio", "0.25"),
        ("valley_ratio", True),
        ("valley_ratio", 1.1),
        ("min_gap_height", -1),
        ("min_line_height", 0),
        ("min_height_ratio", -0.01),
        ("deskew_min_width", 0),
        ("narrow_deskew_min_width", -1),
        ("coarse_angle_step", 0),
        ("fine_angle_step", 0.00001),
        ("fine_angle_step", 91),
        ("glare_clip_percentile", 101),
        ("min_contrast", 256),
        ("min_band_height", 0),
        ("pad_px", -1),
        ("unknown_setting", 1),
    ],
)
def test_split_configuration_rejects_invalid_parameters(field, value):
    with pytest.raises(ValidationError, match=field):
        SecondDetectionBoxSplitConfig.model_validate({field: value})


@pytest.mark.parametrize("invalid_value", [float("nan"), float("inf"), float("-inf")])
def test_split_yaml_rejects_nonfinite_values(tmp_path, invalid_value):
    configuration_path = tmp_path / "config.yaml"
    document = {
        "ocr": {"second_det_box_split": {"fine_angle_step": invalid_value}},
        "roi": {"x": 0, "y": 0, "w": 128, "h": 96},
    }
    configuration_path.write_text(yaml.safe_dump(document), encoding="utf-8")

    with pytest.raises(ValidationError, match=r"ocr\.second_det_box_split\.fine_angle_step"):
        load_ocr_pipeline_config(configuration_path)
