"""验证离线位移调试复用生产锚点相位去重并按顺序浏览。"""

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
from src.ocr_pipeline.image_filters import EdgeFilterResult, NoTextFilterResult


@pytest.fixture
def configuration_path(tmp_path):
    """生成与默认相机 ROI 一致的配置。"""
    config = tmp_path / "config.yaml"
    config.write_text(
        "roi: {x: 0, y: 436, w: 1280, h: 192}\n"
        "camera: {displacement_filter: {min_shift_px: 100, min_response: 0.45}}\n",
        encoding="utf-8",
    )
    return config


def create_picture(directory: Path, filename: str, value: int, *, height: int = 640) -> Path:
    """保存带帧号标识的灰度输入图片。"""
    path = directory / filename
    Image.fromarray(np.full((height, 1280), value, dtype=np.uint8)).save(path)
    return path


@pytest.fixture
def phase_sequence(tmp_path, monkeypatch):
    """提供含贴边、位移不足、位移达标、无字与低响应宽进的 6 帧序列。"""
    # 模拟无字和边缘规则：帧 5 无字淘汰，帧 2 贴边淘汰。
    monkeypatch.setattr(debug, "analyze_no_text_frame", lambda image, **options: NoTextFilterResult(
        int(image[0, 0]) == 5, 5, 3, [], None,
    ))
    edge_filter = Mock(side_effect=lambda image, **options: EdgeFilterResult(
        int(image[0, 0]) == 2, (0, 192), 1280, 192, 0.03, 38, 8, 10, 20, 40, 30, 0, 0, [],
    ))
    monkeypatch.setattr(debug, "analyze_edge_text", edge_filter)

    # 仅合格的帧 3、4、6 参与基准比对：帧 3 位移 40px 筛除，帧 4 位移 120px 保留，帧 6 低响应放行。
    phase = Mock(side_effect=[((10.0, 0.0), 0.9), ((30.0, 0.0), 0.9), ((5.0, 0.0), 0.1)])
    monkeypatch.setattr(cv2, "phaseCorrelate", phase)
    paths = [create_picture(tmp_path, f"{number:02d}.png", number) for number in range(1, 7)]
    return paths, phase, edge_filter


def test_replay_decouples_prefilters_and_compares_eligible_frames_to_baseline(
    tmp_path, configuration_path, phase_sequence,
):
    """前置淘汰帧不进入相位计算，合格帧直接相对基准帧去重并记录基准变更。"""
    paths, phase, edge_filter = phase_sequence
    output_directory = tmp_path / "结果"
    report = debug.run_displacement_debug(paths, output_directory, configuration_path=configuration_path)
    frames = report["frames"]

    # 帧 2（贴边）与帧 5（无字）无位移记录，帧 3、4 与基准帧 1 比对，帧 6 与新基准帧 4 比对。
    assert [frame["decision"] for frame in frames] == [
        "keep_first",
        "discard_edge",
        "discard_insufficient_shift",
        "keep_shifted",
        "discard_no_text",
        "keep_low_response",
    ]
    assert frames[1]["displacement"] is None
    assert frames[4]["displacement"] is None
    assert frames[4]["edge"] is None
    assert frames[2]["displacement"]["baseline_frame_index"] == 1
    assert frames[2]["displacement"]["shift_x"] == 40.0
    assert frames[2]["displacement"]["baseline_updated"] is False
    assert frames[3]["displacement"]["baseline_frame_index"] == 1
    assert frames[3]["displacement"]["shift_x"] == 120.0
    assert frames[3]["displacement"]["baseline_updated"] is True
    assert frames[5]["displacement"]["baseline_frame_index"] == 4
    assert frames[5]["displacement"]["baseline_updated"] is True
    assert edge_filter.call_count == 5
    assert phase.call_count == 3

    # 保存准确的源图条带和原尺寸对照图。
    assert frames[3]["displacement"]["motion_box"] == [0, 29, 1280, 144]
    assert json.loads((output_directory / "report.json").read_text(encoding="utf-8")) == report
    assert all((output_directory / frame["comparison_image"]).is_file() for frame in frames)


def test_roi_input_preserves_dimensions_and_sensor_rows(tmp_path, configuration_path, monkeypatch):
    """相机已裁剪图使用实拍尺寸和配置的传感器行号。"""
    passed = NoTextFilterResult(False, 5, 3, [], None)
    monkeypatch.setattr(debug, "analyze_no_text_frame", lambda image, **options: passed)
    monkeypatch.setattr(
        debug,
        "analyze_edge_text",
        lambda image, **options: EdgeFilterResult(False, (0, 120), 1280, 120, 0.03, 38, 8, 10, 20, 40, 30, 0, 0, []),
    )
    input_path = create_picture(tmp_path, "roi.png", 15, height=120)
    report = debug.run_displacement_debug(
        [input_path], tmp_path / "out", configuration_path=configuration_path, input_is_roi=True,
    )
    frame = report["frames"][0]
    assert frame["roi_size"] == [1280, 120]
    assert frame["roi_offset"] == [0, 436]
    assert frame["displacement"]["motion_box"] == [0, 29, 1280, 120]


@pytest.mark.parametrize("legacy_enabled", [False, True])
def test_replay_uses_yaml_band_and_ignores_legacy_switch(tmp_path, configuration_path, phase_sequence, legacy_enabled):
    """旧开关两种取值都执行位移去重，并按 YAML 绝对行号截取条带。"""
    paths, phase, _ = phase_sequence
    settings = yaml.safe_load(configuration_path.read_text(encoding="utf-8"))
    settings["camera"]["displacement_filter"].update(enabled=legacy_enabled, motion_roi_top=490, motion_roi_bottom=540)
    configuration_path.write_text(yaml.safe_dump(settings), encoding="utf-8")

    # 检查真实测量次数、重复帧判定及相对图片的条带坐标。
    report = debug.run_displacement_debug(paths[:3], tmp_path / "output", configuration_path=configuration_path)
    decisions = [frame["decision"] for frame in report["frames"]]
    assert decisions == ["keep_first", "discard_edge", "discard_insufficient_shift"]
    assert report["frames"][2]["displacement"]["motion_box"] == [0, 54, 1280, 104]
    assert "enabled" not in report["displacement_config"]
    phase.assert_called_once()


def test_explicit_order_and_limit(tmp_path, configuration_path, phase_sequence):
    """显式输入保持给定顺序，并尊重回放上限。"""
    paths, phase, _ = phase_sequence
    report = debug.run_displacement_debug(
        [paths[2], paths[0]], tmp_path / "output", configuration_path=configuration_path, limit=1,
    )
    assert [frame["image_name"] for frame in report["frames"]] == ["03.png"]
    phase.assert_not_called()


def test_main_without_arguments_uses_paths_defined_in_script(tmp_path, configuration_path, monkeypatch):
    """默认读图和输出目录与调用时的工作目录无关。"""
    # 倒序创建图片，目录回放按文件名排序。
    input_directory = tmp_path / "默认图片"
    input_directory.mkdir()
    create_picture(input_directory, "02.png", 2)
    create_picture(input_directory, "01.png", 1)

    # 从其他目录使用无参数入口。
    output_directory = tmp_path / "默认输出"
    monkeypatch.setattr(debug, "DEFAULT_INPUT_PATH", input_directory)
    monkeypatch.setattr(debug, "DEFAULT_CONFIGURATION_PATH", configuration_path)
    monkeypatch.setattr(debug, "DEFAULT_OUTPUT_DIRECTORY", output_directory)
    monkeypatch.setattr(sys, "argv", ["debug_displacement_filter.py"])
    monkeypatch.chdir(tmp_path)
    assert debug.main() == 0

    # 核对默认配置路径、图片顺序和浏览入口。
    report_path = next(output_directory.glob("displacement-*/report.json"))
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["configuration_path"] == str(configuration_path.resolve())
    assert [frame["image_name"] for frame in report["frames"]] == ["01.png", "02.png"]
    assert report_path.with_name("index.html").is_file()


def test_report_navigation_updates_metrics_and_images(tmp_path, configuration_path, phase_sequence):
    """浏览控件同步基准帧、当前帧、净位移和去重结果。"""
    node_path = shutil.which("node")
    if node_path is None:
        pytest.skip("浏览页面交互测试需要 Node.js")

    # 把真实调试输出交给浏览交互测试脚本。
    paths, _, _ = phase_sequence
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
