"""验证离线位移调试的真实匹配坐标、初筛顺序和基准变化。"""

from dataclasses import replace
import json
from pathlib import Path
import shutil
import subprocess
import sys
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
    assert frames[2]["previous_measurement"]["reference_name"] == "02.png"
    assert frames[2]["previous_measurement"]["result"]["shift_x"] == 32
    assert frames[2]["baseline_measurement"]["reference_name"] == "01.png"
    assert frames[2]["baseline_measurement"]["result"]["shift_x"] == 100

    # 验证保存的区域来自下采样模板和实际匹配点。
    assert frames[2]["debug"]["reference_box"] == [19, 5, 240, 52]
    assert frames[2]["debug"]["match_box"] == [44, 5, 265, 52]
    assert frames[2]["debug"]["search_box"] == [0, 0, 320, 57]
    assert json.loads((output_directory / "report.json").read_text(encoding="utf-8")) == report
    comparison = Image.open(output_directory / frames[2]["comparison_image"])
    assert comparison.getpixel((196, 334)) == (255, 178, 45)


def test_prefilters_leave_production_baseline_unchanged(tmp_path, configuration_path, monkeypatch):
    """验证前置淘汰帧只补充观测，不推进生产基准。"""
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
    assert no_text_frame["baseline_measurement"]["quality"] == "low_contrast"
    assert no_text_frame["baseline_measurement"]["result"]["shift_x"] is not None
    assert no_text_frame["baseline_measurement"]["result"]["match_score"] is not None
    assert edge_frame["baseline_measurement"]["result"] is not None
    assert last_frame["baseline_before"] == first_frame["image_name"]
    assert last_frame["displacement"]["shift_x"] == 100


def test_filtered_frame_has_two_measurements_without_advancing_production_baseline(tmp_path, configuration_path):
    """验证触边帧继续观测，两种位移采用各自参考图且不改变实际基准。"""
    # 在正常平移序列的第二张图片左侧额外添加触边文字。
    input_paths = [
        create_belt_image(tmp_path, "01.png", 200),
        create_belt_image(tmp_path, "02.png", 228),
        create_belt_image(tmp_path, "03.png", 268),
        create_belt_image(tmp_path, "04.png", 300),
    ]
    edge_image = np.array(Image.open(input_paths[1]))
    cv2.putText(edge_image, "86", (0, 115), cv2.FONT_HERSHEY_SIMPLEX, 1.4, 215, 3, cv2.LINE_AA)
    Image.fromarray(edge_image).save(input_paths[1])

    # 执行完整初筛并检查触边帧的两种独立观测。
    output_directory = tmp_path / "output"
    report = debug.run_displacement_debug(input_paths, output_directory, configuration_path=configuration_path)
    first_frame, edge_frame, third_frame, last_frame = report["frames"]
    assert edge_frame["decision"] == "discard_edge"
    assert edge_frame["displacement"] is None
    assert edge_frame["baseline_after"] == first_frame["image_name"]
    assert edge_frame["previous_measurement"]["result"]["shift_x"] == 28
    assert edge_frame["baseline_measurement"]["result"]["shift_x"] == 28

    # 触边帧仍成为相邻观测的参考图，生产基准继续保持第一张。
    assert third_frame["previous_measurement"]["reference_name"] == "02.png"
    assert third_frame["previous_measurement"]["result"]["shift_x"] == 40
    assert third_frame["baseline_measurement"]["reference_name"] == "01.png"
    assert third_frame["baseline_measurement"]["result"]["shift_x"] == 68
    assert last_frame["previous_measurement"]["result"]["shift_x"] == 32
    assert last_frame["baseline_measurement"]["result"]["shift_x"] == 100
    assert last_frame["baseline_after"] == "04.png"
    assert (output_directory / edge_frame["previous_comparison_image"]).is_file()


def test_low_contrast_observation_still_computes_shift_and_similarity():
    """验证低对比度原始图也计算候选位移和相似度，并标为不可靠。"""
    reference_image = np.full((228, 1280), 15, dtype=np.uint8)
    current_image = np.full((228, 1280), 25, dtype=np.uint8)
    config = DisplacementFilterConfig()

    # 使用独立观测取得数值，同时保留生产对比度阈值。
    measurement = debug.measure_frame_displacement(reference_image, current_image, "reference.png", config)
    assert measurement["quality"] == "low_contrast"
    assert measurement["result"]["shift_x"] is not None
    assert measurement["result"]["match_score"] is not None
    assert measurement["debug"]["search_box"] == [0, 0, 320, 57]
    assert config.min_landmark_std == 8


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


def test_main_without_arguments_uses_paths_defined_in_script(tmp_path, configuration_path, monkeypatch):
    """验证无参数启动时使用脚本顶部路径，且不受当前工作目录影响。"""
    # 在默认输入目录中按相反创建顺序保存两张图片。
    input_directory = tmp_path / "默认图片"
    input_directory.mkdir()
    create_belt_image(input_directory, "02.png", 300)
    create_belt_image(input_directory, "01.png", 200)

    # 设置文件内默认路径，并从其他目录无参数启动。
    output_directory = tmp_path / "默认输出"
    monkeypatch.setattr(debug, "DEFAULT_INPUT_PATH", input_directory)
    monkeypatch.setattr(debug, "DEFAULT_CONFIGURATION_PATH", configuration_path)
    monkeypatch.setattr(debug, "DEFAULT_OUTPUT_DIRECTORY", output_directory)
    monkeypatch.setattr(sys, "argv", ["debug_displacement_filter.py"])
    monkeypatch.chdir(tmp_path)
    assert debug.main() == 0

    # 核对实际处理顺序、配置文件和默认输出页面。
    report_path = next(output_directory.glob("displacement-*/report.json"))
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["configuration_path"] == str(configuration_path.resolve())
    assert [frame["image_name"] for frame in report["frames"]] == ["01.png", "02.png"]
    assert report["summary"]["retained_count"] == 2
    assert report_path.with_name("index.html").is_file()


def test_report_navigation_updates_metrics_and_images(tmp_path, configuration_path):
    """验证浏览页面的按钮和选择框同步切换图像、指标及基准。"""
    node_path = shutil.which("node")
    if node_path is None:
        pytest.skip("浏览页面交互测试需要 Node.js")

    # 创建触边、位移不足、位移达标和无字帧的完整浏览序列。
    paths = [
        create_belt_image(tmp_path, "01.png", 200),
        create_belt_image(tmp_path, "02.png", 228),
        create_belt_image(tmp_path, "03.png", 268),
        create_belt_image(tmp_path, "04.png", 300),
        create_belt_image(tmp_path, "05.png", None),
    ]
    edge_image = np.array(Image.open(paths[1]))
    cv2.putText(edge_image, "86", (0, 115), cv2.FONT_HERSHEY_SIMPLEX, 1.4, 215, 3, cv2.LINE_AA)
    Image.fromarray(edge_image).save(paths[1])

    # 将实际计算生成的页面交给 Node.js 验证切帧和两种对照方式。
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
