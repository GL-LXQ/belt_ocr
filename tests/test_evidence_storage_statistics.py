"""验证证据保存的周期汇总计时和完整写入检查。"""

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src import evidence_storage
from src.exceptions import EvidenceWriteError


@pytest.mark.parametrize("image_format", ["jpg", "bmp"])
@pytest.mark.parametrize("write_fails", [False, True])
def test_storage_logs_cycle_totals_without_per_frame_info(
    tmp_path, monkeypatch, caplog, image_format, write_fails
):
    """每轮以 DEBUG 汇总编码、写入和总耗时，失败也记录已用时间。"""
    # 固定时钟并准备两张原始帧。
    clock = SimpleNamespace(seconds=0.0)
    monkeypatch.setattr(
        evidence_storage, "time", SimpleNamespace(perf_counter=lambda: clock.seconds)
    )
    frames = tuple(
        SimpleNamespace(frame_id=f"frame-{number}", camera_frame=object())
        for number in (1, 2)
    )
    caplog.set_level(logging.DEBUG, logger=evidence_storage.__name__)

    def encode_image(camera_frame):
        clock.seconds += 0.02
        return b"encoded"

    def save_image(image_data, image_path):
        clock.seconds += 0.03
        if write_fails:
            raise OSError("磁盘写入失败")

    # 执行一轮保存，写入失败时沿用证据故障分类。
    monkeypatch.setattr(evidence_storage, "save_evidence_image", save_image)
    if write_fails:
        with pytest.raises(EvidenceWriteError):
            evidence_storage.save_evidence_images(
                tmp_path, frames, encode_image, image_format
            )
    else:
        evidence_storage.save_evidence_images(
            tmp_path, frames, encode_image, image_format
        )

    # 只有一条周期汇总日志，且格式、数量和分段计时正确。
    records = [
        record for record in caplog.records
        if record.name == evidence_storage.__name__
    ]
    assert len(records) == 1
    assert records[0].levelno == logging.DEBUG
    message = records[0].getMessage()
    assert f"格式：{image_format.upper()}，图片 2 张" in message
    if write_fails:
        assert "已写入 0 张" in message
        assert "编码累计 20.0 ms，磁盘写入累计 30.0 ms，总耗时 50.0 ms" in message
    else:
        assert "已写入 2 张" in message
        assert "编码累计 40.0 ms，磁盘写入累计 60.0 ms，总耗时 100.0 ms" in message


@pytest.mark.parametrize("image_format", ["jpg", "bmp"])
def test_incomplete_file_write_rolls_back_temporary_file(
    tmp_path, monkeypatch, image_format
):
    """短写不能生成正式证据，临时文件在失败后清理。"""
    # 模拟文件只接受部分字节。
    evidence_file = Mock()
    evidence_file.write.return_value = 2
    evidence_file.__enter__ = Mock(return_value=evidence_file)
    evidence_file.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(Path, "open", Mock(return_value=evidence_file))
    image_path = tmp_path / f"frame-1.{image_format}"
    temporary_path = image_path.with_suffix(f".{image_format}.partial")
    temporary_path.touch()

    # 短写触发错误并移除临时文件，不发布正式证据。
    with pytest.raises(OSError, match="未完整写入"):
        evidence_storage.save_evidence_image(b"complete-image", image_path)
    assert not image_path.exists()
    assert not temporary_path.exists()
    evidence_file.flush.assert_not_called()
