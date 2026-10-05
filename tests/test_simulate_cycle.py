"""验证开发模拟的图片输入和证据编码。"""

import threading
from pathlib import Path
import os
import runpy
import subprocess
import sys
from unittest.mock import patch

import cv2
import numpy as np
import pytest

from src.camera.hikrobot_sdk import PIXEL_TYPE_MONO8, convert_mono8_frame_to_array
from scripts.simulate_cycle import SimulatedCameraSdk, load_camera_frames


def test_bmp_and_jpg_are_loaded_as_mono8_frames(tmp_path: Path) -> None:
    """验证 BMP 和 JPG 都只把灰度原始像素交给相机帧。

    Args:
        tmp_path: pytest 提供的图片目录。

    Returns:
        返回示例：
            None  # 两种格式的原始像素、尺寸和帧编号已核对
    """
    # 在同一目录创建 BMP 和 JPG 测试图片。
    image_numpy = np.array(
        [[0, 40, 80, 120], [30, 90, 150, 210], [255, 200, 100, 50]],
        dtype=np.uint8,
    )
    bmp_path = tmp_path / "first.bmp"
    jpg_path = tmp_path / "second.jpg"
    assert cv2.imwrite(str(bmp_path), image_numpy)
    assert cv2.imwrite(str(jpg_path), image_numpy)

    # 按实际解码结果核对两张 Mono8 相机帧。
    frames = load_camera_frames(tmp_path, "camera-1")
    assert len(frames) == 2
    assert [frame.frame_number for frame in frames] == [1, 2]
    assert all(frame.pixel_type == PIXEL_TYPE_MONO8 for frame in frames)
    for frame, image_path in zip(frames, (bmp_path, jpg_path)):
        expected_image_numpy = cv2.imread(str(image_path), cv2.IMREAD_GRAYSCALE)
        assert (frame.width, frame.height) == (4, 3)
        assert len(frame.image_bytes) == frame.width * frame.height
        np.testing.assert_array_equal(
            convert_mono8_frame_to_array(frame), expected_image_numpy
        )


def test_simulated_camera_delivers_frames_and_encodes_jpg(tmp_path: Path) -> None:
    """验证模拟 SDK 按顺序返回 Mono8 帧并编码有效 JPG。

    Args:
        tmp_path: pytest 提供的图片目录。

    Returns:
        返回示例：
            None  # 取帧计数、结束状态和证据 JPG 已核对
    """
    # 准备两张编号不同的 BMP 输入帧。
    image_numpy = np.arange(80, dtype=np.uint8).reshape(8, 10)
    assert cv2.imwrite(str(tmp_path / "first.bmp"), image_numpy)
    assert cv2.imwrite(str(tmp_path / "second.bmp"), image_numpy)
    frames = load_camera_frames(tmp_path, "camera-1")
    camera_sdk = SimulatedCameraSdk("camera-1", frames)

    # 按顺序取出全部帧并确认无帧时返回 None。
    camera_sdk.start_grabbing()
    stop_requested = threading.Event()
    first_frame = camera_sdk.read_frame(stop_requested, 1)
    second_frame = camera_sdk.read_frame(stop_requested, 1)
    assert [first_frame.frame_number, second_frame.frame_number] == [1, 2]
    assert first_frame.received_monotonic > 0
    assert camera_sdk.read_frame(stop_requested, 1) is None
    assert camera_sdk.received_frame_count == 2
    camera_sdk.stop_grabbing()

    # 将已读取的原始帧编码成可读取的 JPG 文件内容。
    jpg_data = camera_sdk.encode_image(first_frame)
    encoded_image = np.frombuffer(jpg_data, dtype=np.uint8)
    decoded_image = cv2.imdecode(encoded_image, cv2.IMREAD_GRAYSCALE)
    assert jpg_data.startswith(b"\xff\xd8")
    assert decoded_image.shape == (8, 10)


def test_simulation_script_help_uses_real_entry(tmp_path):
    """在独立工作目录验证模拟脚本的真实命令入口。

    Args:
        tmp_path: 不包含业务配置的临时目录。

    Returns:
        None  # 参数帮助成功，不读取生产配置
    """
    script = Path(__file__).resolve().parents[1] / "scripts" / "simulate_cycle.py"
    result = subprocess.run(
        [sys.executable, str(script), "--help"],
        cwd=tmp_path,
        env=dict(os.environ, PYTHONIOENCODING="utf-8"),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "normal" in result.stdout and "review" in result.stdout


@pytest.mark.parametrize("scenario", ["normal", "review"])
def test_simulation_cli_prints_cycle_identity(scenario, monkeypatch, capsys):
    """用业务执行替身验证两个场景的命令参数和周期输出。

    Args:
        scenario: normal 或 review 场景。
        monkeypatch: 隔离命令行参数。
        capsys: 捕获脚本输出。

    Returns:
        None  # 主入口传入正确场景并读取 cycle_id，没有执行真实模拟
    """
    script = Path(__file__).resolve().parents[1] / "scripts" / "simulate_cycle.py"
    monkeypatch.setattr(sys, "argv", [str(script), scenario])

    def run_isolated_cycle(coroutine):
        """核对主流程参数并返回隔离结果。

        Args:
            coroutine: 命令入口创建的周期模拟协程。

        Returns:
            {
                "cycle_id": "retained-id",  # 周期编号
                "machine_id": "1",  # 机器编号
                "recognized_lines": [],  # OCR 文字
                "needs_review": True,  # 待复核状态
                "final_frequency_hz": 50.0,  # 最终频率
                "review_reason": "测试",  # 复核原因
                "evidence_directory": "isolated",  # 替身路径
                "evidence_count": 1,  # 图片数
            }
        """
        assert coroutine.cr_frame.f_locals["scenario"] == scenario
        coroutine.close()
        return {
            "cycle_id": "retained-id",
            "machine_id": "1",
            "recognized_lines": [],
            "needs_review": scenario == "review",
            "final_frequency_hz": 50.0,
            "review_reason": "测试" if scenario == "review" else None,
            "evidence_directory": "isolated",
            "evidence_count": 1,
        }

    with patch("asyncio.run", side_effect=run_isolated_cycle):
        runpy.run_path(str(script), run_name="__main__")
    assert "周期编号：retained-id" in capsys.readouterr().out
