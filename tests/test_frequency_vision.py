"""验证模板文件校验及表屏视觉接口的占位行为。"""

import logging

import numpy as np
import pytest

from src.frequency_vision import FrequencyFrameAnalysis, FrequencyVision


@pytest.fixture
def template_directory(tmp_path):
    """创建齐全的 0 至 9 模板文件。"""
    directory = tmp_path / "数字"
    directory.mkdir()
    extensions = {4: ".jpg", 9: ".jpeg"}
    for digit in range(10):
        (directory / f"{digit}{extensions.get(digit, '.png')}").touch()
    return directory


def test_accepts_complete_template_files_without_reading_images(template_directory):
    """模板存在即可通过，支持 PNG 及两种 JPEG 扩展名。"""
    assert isinstance(FrequencyVision(str(template_directory), 0.1, 1000), FrequencyVision)


def test_template_errors_identify_all_missing_files(template_directory):
    """校验失败时一次报告缺图，即使同名目录存在。"""
    (template_directory / "2.png").unlink()
    (template_directory / "2.png").mkdir()
    (template_directory / "8.png").unlink()
    with pytest.raises(ValueError, match=r"缺少模板.*2\.png.*8\.png"):
        FrequencyVision(template_directory, 0.1, 1000)


def test_missing_template_directory_reports_expected_files(tmp_path):
    """目录不存在时提示模板目录和缺失文件。"""
    directory = tmp_path / "未创建"
    with pytest.raises(ValueError, match=r"未创建.*缺少模板.*0\.png.*9\.png"):
        FrequencyVision(directory, 0.1, 1000)


def test_inspect_and_recognize_return_empty_placeholders(template_directory, caplog):
    """检测和认数均返回空结果，并分别输出中文调试日志。"""
    vision = FrequencyVision(template_directory, 0.1, 1000)
    caplog.set_level(logging.DEBUG, logger="src.frequency_vision")

    # 检测接口返回空分析结果。
    frame = np.full((3, 4, 3), (0, 255, 255), dtype=np.uint8)
    analysis = vision.inspect(frame)
    assert isinstance(analysis, FrequencyFrameAnalysis)
    assert not analysis.has_yellow and not analysis.is_wave
    assert analysis.main_mask.shape == (0, 0)

    # 认数入口只提供空读数。
    assert vision.recognize(analysis) is None
    assert "频率表屏检测接口占位" in caplog.text
    assert "频率数字识别接口占位" in caplog.text
