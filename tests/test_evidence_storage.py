"""验证证据图片的批次清理边界和原子文件发布。"""

import os
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from src.camera.hikrobot_sdk import CameraFrame
from src.evidence_storage import EvidenceWriteError, save_evidence_image, save_evidence_images
from src.models import MeasurementFrame


@pytest.mark.parametrize("cleanup_failure", [False, True])
def test_image_failure_cleans_only_new_paths(tmp_path, monkeypatch, caplog, cleanup_failure):
    """保留已有图片，并清理成功新建和写入中途失败的图片。

    Args:
        tmp_path: pytest 提供的临时目录。
        monkeypatch: pytest 提供的属性替换工具。
        caplog: pytest 捕获的日志。
        cleanup_failure: 是否让首个新建图片清理失败。

    Returns:
        返回示例：
            None  # 已有图片未编码或删除，清理失败后仍处理后续路径
    """
    # 准备已有图片及按保存顺序排列的三帧。
    evidence_directory = tmp_path / "session-1"
    evidence_directory.mkdir()
    existing_path = evidence_directory / "frame-5.jpg"
    existing_path.write_bytes(b"existing-image")
    evidence_frames = tuple(
        MeasurementFrame(
            session_id="session-1",
            capture_id="capture-1",
            camera_serial="camera-1",
            frame_id=frame_id,
            captured_at="2026-09-23T00:00:00+00:00",
            captured_monotonic=0.0,
            camera_frame=Mock(spec=CameraFrame),
        )
        for frame_id in ("frame-5", "frame-9", "frame-2")
    )

    # 记录编码调用，最后一帧发布目标文件后抛出写入错误。
    encode_image = Mock(side_effect=[b"new-image", b"failed-image"])
    new_path = evidence_directory / "frame-9.jpg"
    failed_path = evidence_directory / "frame-2.jpg"
    write_error = OSError("目标图片生成后写入失败")

    def write_image_then_fail(image_data: bytes, image_path: Path) -> None:
        """执行真实文件发布，并在最后一张图片发布后抛出异常。

        Args:
            image_data: 当前图片文件字节。
            image_path: 当前图片目标路径。

        Returns:
            返回示例：
                None  # 首张新图片保存成功，末张图片发布后抛出测试异常
        """
        save_evidence_image(image_data, image_path)
        if image_path == failed_path:
            raise write_error

    # 按参数模拟首个新建图片无法清理。
    original_unlink = Path.unlink

    def unlink_image(image_path: Path, missing_ok: bool = False) -> None:
        """清理图片，或对首个新建图片模拟权限错误。

        Args:
            image_path: 待删除的文件路径。
            missing_ok: 是否允许文件不存在。

        Returns:
            返回示例：
                None  # 文件已删除，指定故障路径抛出测试异常
        """
        if cleanup_failure and image_path == new_path:
            raise OSError("测试图片清理权限不足")
        original_unlink(image_path, missing_ok=missing_ok)

    monkeypatch.setattr("src.evidence_storage.save_evidence_image", write_image_then_fail)
    monkeypatch.setattr(Path, "unlink", unlink_image)
    with pytest.raises(EvidenceWriteError, match="证据图片写入失败") as captured_error:
        save_evidence_images(evidence_directory, evidence_frames, encode_image)

    # 核对已有图片未编码，新帧保持传入顺序，错误保留原始异常链。
    assert encode_image.call_args_list == [
        call(evidence_frames[1].camera_frame),
        call(evidence_frames[2].camera_frame),
    ]
    assert captured_error.value.__cause__ is write_error
    assert existing_path.read_bytes() == b"existing-image"

    # 核对清理覆盖失败前已产生的目标文件，并继续处理后续路径。
    assert new_path.exists() is cleanup_failure
    assert not failed_path.exists()
    assert not list(evidence_directory.glob("*.partial"))
    if cleanup_failure:
        assert "证据图片清理失败" in caplog.text
        assert str(new_path) in caplog.text
        assert "测试图片清理权限不足" in caplog.text


@pytest.mark.parametrize("failure_target", [None, "fsync", "replace"])
def test_atomic_image_write_publishes_or_cleans_partial(tmp_path, monkeypatch, failure_target):
    """确认原子发布成功，或在刷盘和替换失败后清理临时文件。

    Args:
        tmp_path: pytest 提供的临时目录。
        monkeypatch: pytest 提供的属性替换工具。
        failure_target: 模拟失败的文件操作，None 表示正常写入。

    Returns:
        返回示例：
            None  # 成功时正式图片完整，失败时不留下图片或 partial 文件
    """
    # 记录刷盘和替换调用，并按参数注入一个磁盘故障。
    image_path = tmp_path / "session-1" / "frame-1.jpg"
    temporary_path = image_path.with_suffix(".jpg.partial")
    synchronize_file = Mock(wraps=os.fsync)
    replace_file = Mock(wraps=os.replace)
    write_error = OSError("测试磁盘故障")
    if failure_target == "fsync":
        synchronize_file.side_effect = write_error
    elif failure_target == "replace":
        replace_file.side_effect = write_error
    monkeypatch.setattr("src.evidence_storage.os.fsync", synchronize_file)
    monkeypatch.setattr("src.evidence_storage.os.replace", replace_file)

    # 执行单张图片写入，保留原文件操作异常。
    if failure_target is None:
        save_evidence_image(b"encoded-image", image_path)
        assert image_path.read_bytes() == b"encoded-image"
    else:
        with pytest.raises(OSError) as captured_error:
            save_evidence_image(b"encoded-image", image_path)
        assert captured_error.value is write_error
        assert not image_path.exists()

    # 核对原有临时路径、刷盘及替换步骤。
    synchronize_file.assert_called_once()
    if failure_target == "fsync":
        replace_file.assert_not_called()
    else:
        replace_file.assert_called_once_with(temporary_path, image_path)
    assert not temporary_path.exists()


def test_empty_frames_do_not_create_directory(tmp_path):
    """确认空帧批次不编码图片或创建证据目录。

    Args:
        tmp_path: pytest 提供的临时目录。

    Returns:
        返回示例：
            None  # 没有调用编码函数，也没有创建目录
    """
    evidence_directory = tmp_path / "empty-session"
    encode_image = Mock()
    save_evidence_images(evidence_directory, (), encode_image)
    encode_image.assert_not_called()
    assert not evidence_directory.exists()
