import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
from PIL import Image

from src.database import Database, initialize_database_schema
from src.evidence_storage import FREQUENCY_IMAGE_PATH, cleanup_evidence_write, save_evidence_images
from src.exceptions import EvidenceWriteError, MvsError
from src.models import CycleFrame
from src.repo.cycle_record_repo import CycleRecord
from src.runtime.machine_runtime import MachineRuntime


def create_cycle_frame(frame_id: str) -> CycleFrame:
    return CycleFrame(
        cycle_id="cycle-1",
        capture_id="capture-1",
        camera_serial="camera-1",
        frame_id=frame_id,
        captured_at="2026-10-11T00:00:00+00:00",
        captured_monotonic=1.0,
        camera_frame=object(),
    )


def create_cycle_record(evidence_directory: Path) -> CycleRecord:
    return CycleRecord(
        machine_id="machine-1",
        cycle_id="cycle-1",
        start_time="2026-10-11T00:00:00+00:00",
        finish_time="2026-10-11T00:00:01+00:00",
        recognized_lines=("ABC",),
        final_frequency_hz=1.0,
        measurement_frequencies=(),
        evidence_directory=evidence_directory,
        needs_review=False,
        review_reason=None,
    )


@pytest.mark.parametrize("evidence_image_format", ["jpg", "bmp"])
@pytest.mark.parametrize("failure_stage", ["encoding", "image", "database"])
@pytest.mark.parametrize("directory_exists", [False, True])
@pytest.mark.parametrize("shared_date_directory", [False, True])
def test_save_failure_cleans_only_new_images_and_empty_directories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str,
    directory_exists: bool,
    shared_date_directory: bool,
    evidence_image_format: str,
) -> None:
    # 准备当前周期的年月日目录。
    evidence_root = tmp_path / "evidence"
    date_directory = evidence_root / "2026" / "10" / "11"

    # 在同日或其他年份保留其他机器、周期的图片。
    protected_date_directory = (
        date_directory
        if shared_date_directory
        else evidence_root / "2025" / "10" / "11"
    )
    protected_directories = (
        protected_date_directory / "machine-1" / "existing-cycle",
        protected_date_directory / "machine-2" / "other-cycle",
        evidence_root / "20261011" / "machine-1" / "old-cycle",
    )
    for directory in protected_directories:
        directory.mkdir(parents=True)
        (directory / "existing.jpg").write_bytes(b"existing")
        (directory / "existing.bmp").write_bytes(b"existing-bmp")

    # 按场景准备当前周期已有目录和文件。
    current_directory = date_directory / "machine-1" / "new-cycle"
    if directory_exists:
        current_directory.mkdir(parents=True)
        (current_directory / "existing.jpg").write_bytes(b"existing")
        (current_directory / "existing.bmp").write_bytes(b"existing-bmp")
        (current_directory / "notes.txt").write_bytes(b"notes")

    # 使用临时数据库执行正常的保存事务。
    database_path = tmp_path / "database.sqlite3"
    initialize_database_schema(database_path)
    runtime = MachineRuntime.__new__(MachineRuntime)
    runtime.config = SimpleNamespace(evidence_image_format=evidence_image_format)
    runtime.camera = SimpleNamespace(encode_image=Mock(return_value=b"new"))
    runtime.database = Database(SimpleNamespace(database_path=database_path))
    frames = (create_cycle_frame("new-frame-1"), create_cycle_frame("new-frame-2"))

    # 在第二张图片编码、替换或数据库插入时触发失败。
    if failure_stage == "encoding":
        runtime.camera.encode_image.side_effect = [b"new", MvsError("encode failed")]
        expected_error = MvsError
        expected_message = "encode failed"
    elif failure_stage == "image":
        original_replace = os.replace

        def fail_second_image(source_path: Path, destination_path: Path) -> None:
            failed_image = current_directory / f"new-frame-2.{evidence_image_format}"
            if destination_path == failed_image:
                raise OSError("image write failed")
            original_replace(source_path, destination_path)

        monkeypatch.setattr(os, "replace", fail_second_image)
        expected_error = EvidenceWriteError
        expected_message = "证据图片写入失败"
    else:
        with closing(sqlite3.connect(database_path)) as connection, connection:
            connection.execute(
                "CREATE TRIGGER reject_cycle_record BEFORE INSERT ON cycle_records "
                "BEGIN SELECT RAISE(ABORT, 'database rejected'); END"
            )
        expected_error = sqlite3.IntegrityError
        expected_message = "database rejected"

    with pytest.raises(expected_error, match=expected_message):
        runtime.save_evidence_images_and_cycle_record(
            create_cycle_record(current_directory), frames
        )

    # 只移除本次新建的图片和目录，保留已有文件。
    if directory_exists:
        assert {path.name for path in current_directory.iterdir()} == {
            "existing.jpg",
            "existing.bmp",
            "notes.txt",
        }
        assert (current_directory / "existing.jpg").read_bytes() == b"existing"
        assert (current_directory / "existing.bmp").read_bytes() == b"existing-bmp"
        assert (current_directory / "notes.txt").read_bytes() == b"notes"
    else:
        assert not current_directory.exists()
        if shared_date_directory:
            assert current_directory.parent.is_dir()
        else:
            assert not (evidence_root / "2026").exists()

    # 回滚完成后其他机器、周期和旧结构的图片均保持原内容。
    for directory in protected_directories:
        assert (directory / "existing.jpg").read_bytes() == b"existing"
        assert (directory / "existing.bmp").read_bytes() == b"existing-bmp"

    # 每帧只尝试一次指定格式，失败后不切换编码方式。
    assert runtime.camera.encode_image.call_count == 2
    for encode_call in runtime.camera.encode_image.call_args_list:
        assert encode_call.kwargs == {"image_format": evidence_image_format}

    # 失败周期不写入数据库记录。
    with closing(sqlite3.connect(database_path)) as connection:
        record_count = connection.execute("SELECT COUNT(*) FROM cycle_records")
        assert record_count.fetchone() == (0,)


@pytest.mark.parametrize("evidence_image_format", [None, "jpg", "bmp"])
def test_existing_images_are_not_reported_as_new(
    tmp_path: Path, evidence_image_format: str | None
) -> None:
    # 按默认格式或指定格式准备已保存图片。
    evidence_directory = tmp_path / "evidence/2026/10/11/machine-1/cycle-1"
    evidence_directory.mkdir(parents=True)
    image_suffix = evidence_image_format or "jpg"
    existing_image = evidence_directory / f"frame-1.{image_suffix}"
    existing_image.write_bytes(b"existing")

    # 已有文件不重新编码，也不登记为本次新建文件。
    encode_image = Mock(return_value=b"replacement")
    format_options = (
        {"evidence_image_format": evidence_image_format}
        if evidence_image_format is not None
        else {}
    )
    result = save_evidence_images(
        evidence_directory,
        (create_cycle_frame("frame-1"),),
        encode_image,
        **format_options,
    )

    assert result.created_image_paths == ()
    assert result.created_directory_paths == ()
    assert existing_image.read_bytes() == b"existing"
    encode_image.assert_not_called()


@pytest.mark.parametrize("frequency_exists", [False, True])
def test_frequency_evidence_is_jpeg_and_rollback_preserves_existing_files(tmp_path: Path, frequency_exists: bool):
    # 单独准备周期目录和表屏截图。
    evidence_directory = tmp_path / "cycle-1"
    frequency_path = evidence_directory / FREQUENCY_IMAGE_PATH
    if frequency_exists:
        frequency_path.parent.mkdir(parents=True)
        Image.new("RGB", (8, 6)).save(frequency_path)
        previous_content = frequency_path.read_bytes()
    frequency_image = np.full((12, 20, 3), (0, 210, 240), dtype=np.uint8)

    # 设置皮带图为 BMP，表屏图一律保存为 JPEG。
    result = save_evidence_images(evidence_directory, (), Mock(), "bmp", frequency_image=frequency_image)
    with Image.open(frequency_path) as decoded:
        assert decoded.format == "JPEG"
        assert decoded.size == ((8, 6) if frequency_exists else (20, 12))
        if not frequency_exists:
            red, green, blue = decoded.getpixel((0, 0))
            assert red > green > blue

    # 回滚只移除本次登记的新文件和目录。
    cleanup_evidence_write(result)
    if frequency_exists:
        assert frequency_path.read_bytes() == previous_content
    else:
        assert not evidence_directory.exists()


@pytest.mark.parametrize("database_rejects", [False, True])
def test_runtime_commits_frequency_evidence_with_record(tmp_path: Path, database_rejects: bool) -> None:
    # 准备一个已有皮带图的周期目录。
    evidence_directory = tmp_path / "cycle-1"
    evidence_directory.mkdir()
    existing_image = evidence_directory / "existing.bmp"
    existing_image.write_bytes(b"existing")
    frequency_path = evidence_directory / FREQUENCY_IMAGE_PATH
    record = replace(create_cycle_record(evidence_directory), frequency_image_path=FREQUENCY_IMAGE_PATH)

    # 使用正式的周期证据保存流程和数据库。
    database_path = tmp_path / "database.sqlite3"
    initialize_database_schema(database_path)
    runtime = MachineRuntime.__new__(MachineRuntime)
    runtime.config = SimpleNamespace(evidence_image_format="bmp")
    runtime.camera = SimpleNamespace(encode_image=Mock(return_value=b"belt"))
    runtime.database = Database(SimpleNamespace(database_path=database_path))
    frames = (create_cycle_frame("new-frame"),)
    frequency_image = np.full((12, 20, 3), (0, 210, 240), dtype=np.uint8)

    # 数据库拒写时回滚本次新图，保留原有证据文件。
    if database_rejects:
        with closing(sqlite3.connect(database_path)) as connection, connection:
            connection.execute(
                "CREATE TRIGGER reject_cycle_record BEFORE INSERT ON cycle_records "
                "BEGIN SELECT RAISE(ABORT, 'database rejected'); END"
            )
        with pytest.raises(sqlite3.IntegrityError, match="database rejected"):
            runtime.save_evidence_images_and_cycle_record(record, frames, frequency_image=frequency_image)
        assert list(evidence_directory.iterdir()) == [existing_image]
        assert runtime.database.cycle_record_repo.get_record(record.cycle_id) is None
        return

    # 周期提交后可按已登记的相对路径读取表屏 JPEG。
    runtime.save_evidence_images_and_cycle_record(record, frames, frequency_image=frequency_image)
    saved = runtime.database.cycle_record_repo.get_record(record.cycle_id)
    assert saved["frequency_image_path"] == FREQUENCY_IMAGE_PATH
    assert (evidence_directory / "new-frame.bmp").read_bytes() == b"belt"
    with Image.open(frequency_path) as decoded:
        assert decoded.format == "JPEG"
        assert decoded.size == (20, 12)


def test_cycle_record_migration_preserves_legacy_record_and_adds_frequency_image_path(tmp_path: Path) -> None:
    # 在临时数据库中恢复旧版周期表结构。
    database_path = tmp_path / "database.sqlite3"
    initialize_database_schema(database_path)
    database = Database(SimpleNamespace(database_path=database_path))
    record = create_cycle_record(tmp_path / "cycle-1")
    database.write_cycle_record(record)
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute("ALTER TABLE cycle_records DROP COLUMN frequency_image_path")

    # 初始化旧库后保留已有证据字段，新增截图路径为空。
    initialize_database_schema(database_path)
    legacy = database.cycle_record_repo.get_record(record.cycle_id)
    assert legacy["evidence_directory"] == str(record.evidence_directory)
    assert legacy["frequency_image_path"] is None

    # 新周期保存相对路径并支持幂等写入。
    new_record = replace(record, cycle_id="cycle-2", frequency_image_path=FREQUENCY_IMAGE_PATH)
    database.write_cycle_record(new_record)
    database.write_cycle_record(new_record)
    saved = database.cycle_record_repo.get_record(new_record.cycle_id)
    assert saved["frequency_image_path"] == FREQUENCY_IMAGE_PATH
