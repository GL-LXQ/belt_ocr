"""验证离线位移调试使用生产测量并按顺序浏览。"""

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
        "camera: {displacement_filter: {min_shift_px: 50, min_response: 0.45}}\n",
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
    """提供含贴边、位移不足、达标和无字的相邻帧序列。"""
    # 模拟无字和边缘规则，保留两种实际阶段结果的序列化方式。
    monkeypatch.setattr(debug, "analyze_no_text_frame", lambda image: NoTextFilterResult(
        int(image[0, 0]) == 5, 5, 3, [], None,
    ))
    edge_filter = Mock(side_effect=lambda image: EdgeFilterResult(
        int(image[0, 0]) == 2, (0, 192), 1280, 192, .03, 38, 8, 10, 20, 40, 30, 0, 0, [],
    ))
    monkeypatch.setattr(debug, "analyze_edge_text", edge_filter)

    # 逐帧测得 20、20、12 px 和最后一个低响应候选。
    phase = Mock(side_effect=[((5, 0), .9), ((5, 0), .9), ((3, 0), .9), ((25, 0), .1)])
    monkeypatch.setattr(cv2, "phaseCorrelate", phase)
    paths = [create_picture(tmp_path, f"{number:02d}.png", number) for number in range(1, 6)]
    return paths, phase, edge_filter


def test_replay_uses_single_production_measurement_for_every_adjacent_pair(
    tmp_path, configuration_path, phase_sequence,
):
    """回放含基础淘汰帧，保留实际单步和选帧前累计量。"""
    # 在独立目录生成可还原每帧处理的报告。
    paths, phase, edge_filter = phase_sequence
    output_directory = tmp_path / "结果"
    report = debug.run_displacement_debug(paths, output_directory, configuration_path=configuration_path)
    frames = report["frames"]

    # 前置淘汰仍推进相邻测量，最后的低响应不计入累计。
    assert [frame["decision"] for frame in frames] == [
        "keep_first", "discard_edge", "discard_insufficient_shift", "keep_shifted", "discard_no_text",
    ]
    assert [frame["displacement"]["shift_x"] for frame in frames] == [None, 20, 20, 12, 100]
    assert [frame["displacement"]["accumulated_shift_px"] for frame in frames] == [0, 20, 40, 52, 0]
    assert frames[-1]["edge"] is None
    assert not frames[-1]["displacement"]["measurement_valid"]
    assert edge_filter.call_count == phase.call_count == 4

    # 保存准确的源图条带和原尺寸对照。
    assert frames[3]["displacement"]["motion_box"] == [0, 29, 1280, 144]
    assert json.loads((output_directory / "report.json").read_text(encoding="utf-8")) == report
    assert all((output_directory / frame["comparison_image"]).is_file() for frame in frames)


def test_roi_input_preserves_dimensions_and_sensor_rows(tmp_path, configuration_path):
    """相机已裁剪图使用实拍尺寸和配置的传感器行号。"""
    # 使用默认传感器行偏移和已经裁剪的 120 行输入。
    input_path = create_picture(tmp_path, "roi.png", 15, height=120)
    report = debug.run_displacement_debug(
        [input_path], tmp_path / "out", configuration_path=configuration_path, input_is_roi=True,
    )
    frame = report["frames"][0]
    assert frame["roi_size"] == [1280, 120]
    assert frame["roi_offset"] == [0, 436]
    assert frame["displacement"]["motion_box"] == [0, 29, 1280, 120]


def test_disabled_displacement_never_measures_or_picks_a_reference(tmp_path, configuration_path, phase_sequence):
    """关闭位移过滤时，前置筛选合格的帧直接保留。"""
    paths, phase, _ = phase_sequence
    settings = yaml.safe_load(configuration_path.read_text(encoding="utf-8"))
    settings["camera"]["displacement_filter"]["enabled"] = False
    configuration_path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    report = debug.run_displacement_debug(paths[:3], tmp_path / "output", configuration_path=configuration_path)
    assert [frame["decision"] for frame in report["frames"]] == ["keep_disabled", "discard_edge", "keep_disabled"]
    assert all(frame["displacement"] is None for frame in report["frames"])
    phase.assert_not_called()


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
    """浏览控件同步上一张、当前帧、累计值和选帧结果。"""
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
