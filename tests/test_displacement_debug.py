"""验证离线位移调试的真实匹配坐标、初筛顺序和基准变化。"""

from dataclasses import replace
import json
from pathlib import Path
import shutil
import subprocess
from unittest.mock import Mock

import cv2
import numpy as np
from PIL import Image
import pytest
import yaml

from ocr_debug import debug_displacement_filter as debug
from src.config_util import DisplacementFilterConfig
from src.ocr_pipeline.image_filters import CycleDisplacementFilter


@pytest.fixture(name="configuration_path")
def create_configuration_path(tmp_path):
    """创建不加载 OCR 模型的最小生产配置。"""
    settings = {
        "roi": {
            "x": 0,
            "y": 0,
            "w": 1280,
            "h": 228,
        },
        "preprocess": {
            "enabled": False,
        },
    }
    configuration_path = tmp_path / "config.yaml"
    configuration_path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    return configuration_path


def create_belt_image(directory: Path, filename: str, text_x: int | None = 200) -> Path:
    """保存一张指定文字位置的灰度皮带图，None 表示无字帧。"""
    image = np.full((228, 1280), 15, dtype=np.uint8)
    if text_x is not None:
        cv2.putText(image, "BELT20260414A", (text_x, 115), cv2.FONT_HERSHEY_SIMPLEX, 1.4, 215, 3, cv2.LINE_AA)
    image_path = directory / filename
    Image.fromarray(image).save(image_path)
    return image_path


def test_replay_preserves_baseline_until_shift_reaches_threshold(tmp_path, configuration_path):
    """验证不足 100px 的帧不更新基准，且图中匹配位置对应本次计算。"""
    # 按顺序保存基准、位移不足、刚好达标和新基准后的轻微位移。
    input_paths = [
        create_belt_image(tmp_path, "01.png", 200),
        create_belt_image(tmp_path, "02.png", 268),
        create_belt_image(tmp_path, "03.png", 300),
        create_belt_image(tmp_path, "04.png", 336),
    ]
    output_directory = tmp_path / "结果"
    report = debug.run_displacement_debug(input_paths, output_directory, configuration_path=configuration_path)
    frames = report["frames"]

    # 核对逐帧决策、累计位移和处理前后的基准身份。
    assert [frame["decision"] for frame in frames] == [
        "keep_first",
        "discard_insufficient_shift",
        "keep_shifted",
        "discard_insufficient_shift",
    ]
    assert [frame["baseline_before"] for frame in frames] == [None, "01.png", "01.png", "03.png"]
    assert [frame["baseline_after"] for frame in frames] == ["01.png", "01.png", "03.png", "03.png"]
    assert [frame["displacement"]["shift_x"] for frame in frames] == [None, 68, 100, 36]

    # 验证保存的区域来自下采样模板和实际匹配点。
    assert frames[2]["debug"]["reference_box"] == [19, 5, 240, 52]
    assert frames[2]["debug"]["match_box"] == [44, 5, 265, 52]
    assert frames[2]["debug"]["search_box"] == [0, 0, 320, 57]
    assert json.loads((output_directory / "report.json").read_text(encoding="utf-8")) == report
    comparison = Image.open(output_directory / frames[2]["comparison_image"])
    assert comparison.getpixel((196, 334)) == (255, 178, 45)


def test_prefilters_skip_matching_and_leave_baseline_unchanged(tmp_path, configuration_path, monkeypatch):
    """验证无字和边缘淘汰帧不进入位移匹配，也不推进基准。"""
    # 在两张合格文字图之间插入无字图及触边文字图。
    input_paths = [
        create_belt_image(tmp_path, "01.png", 200),
        create_belt_image(tmp_path, "02.png", None),
        create_belt_image(tmp_path, "03.png", 0),
        create_belt_image(tmp_path, "04.png", 300),
    ]
    edge_filter = Mock(wraps=debug.analyze_edge_text)
    monkeypatch.setattr(debug, "analyze_edge_text", edge_filter)
    report = debug.run_displacement_debug(input_paths, tmp_path / "output", configuration_path=configuration_path)
    first_frame, no_text_frame, edge_frame, last_frame = report["frames"]

    # 检查前置淘汰后的未执行阶段及最后一帧的有效位移。
    assert edge_filter.call_count == 3
    assert no_text_frame["decision"] == "discard_no_text"
    assert no_text_frame["edge"] is None
    assert edge_frame["decision"] == "discard_edge"
    assert no_text_frame["displacement"] is edge_frame["displacement"] is None
    assert no_text_frame["debug"] == edge_frame["debug"] == {}
    assert last_frame["baseline_before"] == first_frame["image_name"]
    assert last_frame["displacement"]["shift_x"] == 100


def test_debug_captures_existing_match_without_another_search(monkeypatch):
    """验证调试坐标来自同一次匹配，且不改变正式过滤结果。"""
    # 创建相同皮带图案的基准和位移图。
    baseline = np.full((228, 1280), 15, dtype=np.uint8)
    cv2.putText(baseline, "BELT20260414A", (200, 115), cv2.FONT_HERSHEY_SIMPLEX, 1.4, 215, 3, cv2.LINE_AA)
    shifted = cv2.warpAffine(baseline, np.float32([[1, 0, 100], [0, 1, 0]]), (1280, 228), borderValue=15)
    match_template = Mock(wraps=cv2.matchTemplate)
    monkeypatch.setattr(cv2, "matchTemplate", match_template)

    # 比较开启调试与常规调用的结果，并核对真实匹配次数。
    plain_filter = CycleDisplacementFilter()
    debug_filter = CycleDisplacementFilter()
    for image in (baseline, shifted):
        details = {}
        assert debug_filter.evaluate_frame(image, debug_details=details) == plain_filter.evaluate_frame(image)
    assert match_template.call_count == 2
    assert details["match_box"][0] == 44
    assert details["baseline_std"] is not None


@pytest.mark.parametrize("min_landmark_std", [8, 255])
def test_debug_distinguishes_low_score_and_skipped_matching(min_landmark_std):
    """验证低分候选匹配和低对比度未匹配分别保留相应调试状态。"""
    # 使用两张不同纹理图，构造低分放行或低对比度放行。
    generator = np.random.default_rng(10)
    images = [generator.integers(0, 256, (228, 1280), dtype=np.uint8) for _ in range(2)]
    config = replace(DisplacementFilterConfig(), min_landmark_std=min_landmark_std)
    displacement_filter = CycleDisplacementFilter(config)
    displacement_filter.evaluate_frame(images[0])
    details = {}
    result = displacement_filter.evaluate_frame(images[1], debug_details=details)

    # 未执行匹配时不填造搜索区域和匹配区域。
    expected_decision = "keep_low_contrast" if min_landmark_std == 255 else "keep_low_score"
    assert result.decision == expected_decision
    assert (details["match_box"] is None) == (min_landmark_std == 255)
    assert (details["search_box"] is None) == (min_landmark_std == 255)


def test_roi_input_explicit_order_and_limit(tmp_path, configuration_path):
    """验证已裁剪输入不再裁剪，并保留显式图片顺序与数量限制。"""
    # 让配置区域超出输入范围，确认 ROI 模式不会重复裁剪。
    settings = yaml.safe_load(configuration_path.read_text(encoding="utf-8"))
    settings["roi"]["y"] = 448
    configuration_path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    input_paths = [create_belt_image(tmp_path, "z.png"), create_belt_image(tmp_path, "a.png", 300)]

    # 只回放显式顺序中的第一张。
    report = debug.run_displacement_debug(
        input_paths,
        tmp_path / "output",
        configuration_path=configuration_path,
        input_is_roi=True,
        limit=1,
    )
    assert report["frames"][0]["image_name"] == "z.png"
    assert report["frames"][0]["roi_size"] == [1280, 228]
    assert report["frames"][0]["roi_offset"] == [0, 0]
    assert report["summary"]["image_count"] == 1


def test_disabled_displacement_filter_does_not_establish_baseline(tmp_path, configuration_path):
    """验证关闭位移过滤后直接保留前置合格帧，且不填造基准和匹配数据。"""
    # 在外部配置中关闭位移过滤。
    settings = yaml.safe_load(configuration_path.read_text(encoding="utf-8"))
    settings["camera"] = {
        "displacement_filter": {
            "enabled": False,
        },
    }
    configuration_path.write_text(yaml.safe_dump(settings), encoding="utf-8")

    # 相同图片均直接保留，位移基准始终为空。
    input_path = create_belt_image(tmp_path, "01.png")
    report = debug.run_displacement_debug(
        [input_path, input_path],
        tmp_path / "output",
        configuration_path=configuration_path,
    )
    assert [frame["decision"] for frame in report["frames"]] == ["keep_disabled", "keep_disabled"]
    assert all(frame["baseline_after"] is None for frame in report["frames"])
    assert all(frame["debug"] == {} for frame in report["frames"])


def test_report_navigation_updates_metrics_and_images(tmp_path, configuration_path):
    """验证浏览页面的按钮和选择框同步切换图像、指标及基准。"""
    node_path = shutil.which("node")
    if node_path is None:
        pytest.skip("浏览页面交互测试需要 Node.js")

    # 为页面交互测试生成两张位移达标的实算记录。
    paths = [create_belt_image(tmp_path, "01.png"), create_belt_image(tmp_path, "02.png", 300)]
    output_directory = tmp_path / "output"
    debug.run_displacement_debug(paths, output_directory, configuration_path=configuration_path)
    runner_path = Path(__file__).with_name("verify_displacement_report.cjs")
    completed = subprocess.run(
        [node_path, str(runner_path), str(output_directory / "index.html")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
