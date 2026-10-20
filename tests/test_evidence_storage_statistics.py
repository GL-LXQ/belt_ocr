"""验证证据保存的周期汇总计时和完整写入检查。"""

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src import evidence_storage
from src.exceptions import EvidenceWriteError, ImageEncodingError, MvsError
from src.logging_config import RuntimeLogFormatter


@pytest.mark.parametrize("image_format", ["jpg", "bmp"])
@pytest.mark.parametrize(
    (
        "failed_image_number",
        "expected_written_count",
        "expected_encoding_ms",
        "expected_writing_ms",
        "expected_total_ms",
    ),
    [(None, 2, 40, 60, 100), (1, 0, 20, 30, 50), (2, 1, 40, 60, 100)],
)
def test_storage_logs_cycle_totals_without_per_frame_info(
    tmp_path,
    monkeypatch,
    caplog,
    image_format,
    failed_image_number,
    expected_written_count,
    expected_encoding_ms,
    expected_writing_ms,
    expected_total_ms,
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

    # 准备独立于保存目录的机器和完整周期身份。
    evidence_directory = tmp_path / "unrelated-evidence-location"
    machine_id = "2"
    cycle_id = "07e3da173ed140bb80d2a76b3bce3e3f"
    attempted_image_paths = []

    def encode_image(camera_frame):
        clock.seconds += 0.02
        return b"encoded"

    def save_image(image_data, image_path):
        # 记录本帧写入尝试。
        clock.seconds += 0.03
        attempted_image_paths.append(image_path)

        # 在指定帧模拟磁盘写入失败。
        if len(attempted_image_paths) == failed_image_number:
            raise OSError("磁盘写入失败")

        # 写入本次模拟保存的图片。
        image_path.parent.mkdir(parents=True, exist_ok=True)
        image_path.write_bytes(image_data)

    # 执行一轮保存，写入失败时沿用证据故障分类。
    monkeypatch.setattr(evidence_storage, "save_evidence_image", save_image)
    if failed_image_number is not None:
        with pytest.raises(EvidenceWriteError):
            evidence_storage.save_evidence_images(
                evidence_directory,
                frames,
                encode_image,
                image_format,
                machine_id=machine_id,
                cycle_id=cycle_id,
            )
        assert not evidence_directory.exists()
    else:
        evidence_storage.save_evidence_images(
            evidence_directory,
            frames,
            encode_image,
            image_format,
            machine_id=machine_id,
            cycle_id=cycle_id,
        )
        assert len(tuple(evidence_directory.iterdir())) == expected_written_count

    # 只有一条周期汇总日志，且格式、数量和分段计时正确。
    records = [
        record for record in caplog.records
        if record.name == evidence_storage.__name__
    ]
    assert len(records) == 1
    assert records[0].levelno == logging.DEBUG
    message = records[0].getMessage()
    if failed_image_number is None:
        expected_result = f"已写入：{expected_written_count}张"
    else:
        expected_result = (
            f"失败前写入：{expected_written_count}张，结果：写入失败，已尝试清理"
        )
    assert message == (
        f"证据保存统计，格式：{image_format.upper()}，图片：2张，"
        f"{expected_result}，编码：{expected_encoding_ms:.1f}ms，"
        f"写盘：{expected_writing_ms:.1f}ms，总耗时：{expected_total_ms:.1f}ms"
    )
    assert "保存完成" not in message
    assert "保存成功" not in message

    # 汇总日志沿用调用者身份，并由既有格式器生成机器周期前缀。
    assert records[0].machine_id == machine_id
    assert records[0].cycle_id == cycle_id
    formatted_message = RuntimeLogFormatter(detailed=True).format(records[0])
    assert f"【机2·07e3da17】{message}" in formatted_message
    assert f"[machine_id={machine_id} cycle_id={cycle_id}]" in formatted_message


@pytest.mark.parametrize("image_format", ["jpg", "bmp"])
@pytest.mark.parametrize("failed_image_number", [1, 2])
@pytest.mark.parametrize("encoding_error_type", [MvsError, ValueError])
def test_encoding_failure_logs_pre_failure_writes_and_preserves_error(
    tmp_path,
    monkeypatch,
    caplog,
    image_format,
    failed_image_number,
    encoding_error_type,
):
    """编码失败保留故障分类和原始统计，不将清理尝试写成成功。"""
    # 固定计时并准备两张待保存图片。
    clock = SimpleNamespace(seconds=0.0)
    monkeypatch.setattr(
        evidence_storage, "time", SimpleNamespace(perf_counter=lambda: clock.seconds)
    )
    frames = tuple(
        SimpleNamespace(frame_id=f"frame-{number}", camera_frame=object())
        for number in (1, 2)
    )
    evidence_directory = tmp_path / "evidence"
    encoding_error = encoding_error_type("相机编码异常")
    attempted_frames = []
    caplog.set_level(logging.DEBUG, logger=evidence_storage.__name__)

    def encode_image(camera_frame):
        """累计每张编码耗时，在指定图片触发原始编码异常。"""
        clock.seconds += 0.02
        attempted_frames.append(camera_frame)
        if len(attempted_frames) == failed_image_number:
            raise encoding_error
        return b"encoded"

    def save_image(image_data, image_path):
        """记录实际成功写入的文件和写盘耗时。"""
        clock.seconds += 0.03
        image_path.parent.mkdir(parents=True, exist_ok=True)
        image_path.write_bytes(image_data)

    # SDK 异常直接传播，其他编码异常仍包装为原有编码故障。
    monkeypatch.setattr(evidence_storage, "save_evidence_image", save_image)
    expected_error_type = (
        MvsError if encoding_error_type is MvsError else ImageEncodingError
    )
    with pytest.raises(expected_error_type) as exception_info:
        evidence_storage.save_evidence_images(
            evidence_directory,
            frames,
            encode_image,
            image_format,
            machine_id="2",
            cycle_id="encoding-failure-cycle",
        )
    if encoding_error_type is MvsError:
        assert exception_info.value is encoding_error
    else:
        assert exception_info.value.__cause__ is encoding_error
    assert not evidence_directory.exists()

    # 失败统计沿用实际写入数量和每段原始计时。
    statistics_records = [
        record for record in caplog.records
        if record.getMessage().startswith("证据保存统计")
    ]
    assert len(statistics_records) == 1
    record = statistics_records[0]
    written_count = failed_image_number - 1
    encoding_duration_ms = failed_image_number * 20
    writing_duration_ms = written_count * 30
    total_duration_ms = encoding_duration_ms + writing_duration_ms
    assert record.getMessage() == (
        f"证据保存统计，格式：{image_format.upper()}，图片：2张，"
        f"失败前写入：{written_count}张，结果：写入失败，已尝试清理，"
        f"编码：{encoding_duration_ms:.1f}ms，写盘：{writing_duration_ms:.1f}ms，"
        f"总耗时：{total_duration_ms:.1f}ms"
    )
    assert record.levelno == logging.DEBUG
    assert record.machine_id == "2"
    assert record.cycle_id == "encoding-failure-cycle"


@pytest.mark.parametrize("image_format", ["jpg", "bmp"])
def test_cleanup_failure_preserves_files_original_error_and_failure_log(
    tmp_path, monkeypatch, caplog, image_format
):
    """删除证据失败时保留真实残留和原始写入故障，只声明已尝试清理。"""
    # 固定计时，并保留第一张证据路径及两个独立帧。
    clock = SimpleNamespace(seconds=0.0)
    monkeypatch.setattr(
        evidence_storage, "time", SimpleNamespace(perf_counter=lambda: clock.seconds)
    )
    evidence_directory = tmp_path / "evidence"
    first_image_path = evidence_directory / f"frame-1.{image_format}"
    frames = tuple(
        SimpleNamespace(frame_id=f"frame-{number}", camera_frame=object())
        for number in (1, 2)
    )
    write_error = OSError("第二张证据写盘失败")
    cleanup_error = PermissionError("第一张证据无法删除")
    original_unlink = Path.unlink
    caplog.set_level(logging.DEBUG, logger=evidence_storage.__name__)

    def encode_image(camera_frame):
        clock.seconds += 0.02
        return b"encoded"

    def save_image(image_data, image_path):
        """第一张正常保存，第二张保留原始写盘异常。"""
        clock.seconds += 0.03
        if image_path != first_image_path:
            raise write_error
        image_path.parent.mkdir(parents=True, exist_ok=True)
        image_path.write_bytes(image_data)

    def fail_first_image_cleanup(image_path, missing_ok=False):
        """第一张证据模拟无删除权限，其他路径保持原有删除方式。"""
        if image_path == first_image_path:
            raise cleanup_error
        return original_unlink(image_path, missing_ok=missing_ok)

    # 保留真实清理流程，仅替换失败的图片写盘和文件删除边界。
    monkeypatch.setattr(evidence_storage, "save_evidence_image", save_image)
    monkeypatch.setattr(Path, "unlink", fail_first_image_cleanup)
    with pytest.raises(EvidenceWriteError) as exception_info:
        evidence_storage.save_evidence_images(
            evidence_directory,
            frames,
            encode_image,
            image_format,
            machine_id="2",
            cycle_id="cleanup-failure-cycle",
        )
    assert exception_info.value.__cause__ is write_error
    assert first_image_path.read_bytes() == b"encoded"
    assert not (evidence_directory / f"frame-2.{image_format}").exists()

    # 清理故障仍保留 ERROR 和原始堆栈。
    cleanup_records = [
        record for record in caplog.records
        if record.getMessage().startswith("证据图片清理失败")
    ]
    assert len(cleanup_records) == 1
    assert cleanup_records[0].levelno == logging.ERROR
    assert cleanup_records[0].exc_info[1] is cleanup_error

    # DEBUG 统计说明失败前计数和清理尝试，不宣称保存或清理成功。
    statistics_records = [
        record for record in caplog.records
        if record.getMessage().startswith("证据保存统计")
    ]
    assert len(statistics_records) == 1
    statistics_record = statistics_records[0]
    assert statistics_record.getMessage() == (
        f"证据保存统计，格式：{image_format.upper()}，图片：2张，"
        "失败前写入：1张，结果：写入失败，已尝试清理，"
        "编码：40.0ms，写盘：60.0ms，总耗时：100.0ms"
    )
    assert statistics_record.levelno == logging.DEBUG
    assert statistics_record.machine_id == "2"
    assert statistics_record.cycle_id == "cleanup-failure-cycle"
    assert all(
        success_message not in record.getMessage()
        for success_message in ("已写入：", "保存成功", "清理成功", "清理完成")
        for record in caplog.records
    )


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
