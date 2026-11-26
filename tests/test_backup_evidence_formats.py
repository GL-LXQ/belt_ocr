"""验证证据备份、校验和恢复完整保留 JPG、JPEG 与 BMP。"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.backup_cycles import create_backup, restore_backup, verify_backup
from src.database import initialize_database_schema
from src.repo.cycle_record_repo import CycleRecordRepo
from src.evidence_storage import FREQUENCY_IMAGE_PATH


@pytest.fixture(name="backup_source")
def create_backup_source(tmp_path: Path):
    """创建包含一条周期记录的真实数据库与证据目录。"""
    # 初始化业务数据库和本轮证据目录。
    database_path = tmp_path / "business.sqlite3"
    evidence_root = tmp_path / "evidence"
    evidence_directory = evidence_root / "2026" / "10" / "20" / "1" / "cycle-1"
    evidence_directory.mkdir(parents=True)
    initialize_database_schema(database_path)

    # 写入记录中授权的绝对证据目录。
    month_path = CycleRecordRepo(database_path).ensure_month_database("2026-10-20T00:00:01+00:00")
    with closing(sqlite3.connect(month_path)) as connection, connection:
        connection.execute(
            "INSERT INTO cycle_records "
            "(cycle_id, machine_id, start_time, finish_time, recognized_lines, "
            "evidence_directory) VALUES (?, ?, ?, ?, ?, ?)",
            (
                "cycle-1",
                "1",
                "2026-10-20T00:00:00+00:00",
                "2026-10-20T00:00:01+00:00",
                '["OCRTEXT"]',
                str(evidence_directory),
            ),
        )
    return SimpleNamespace(
        database_path=database_path,
        month_path=month_path,
        evidence_root=evidence_root,
        evidence_directory=evidence_directory,
    )


@pytest.mark.parametrize(
    "filenames",
    [
        ("frame-1.jpg",),
        ("frame-1.bmp",),
        ("frame-1.jpg", "frame-2.JPEG", "frame-3.BMP"),
    ],
)
def test_backup_and_restore_preserve_all_evidence_formats(
    tmp_path: Path, backup_source, filenames: tuple[str, ...]
) -> None:
    # 为每张证据准备不同内容，并保留不属于图片的旁文件。
    original_contents = {filename: filename.encode("ascii") for filename in filenames}
    for filename, content in original_contents.items():
        (backup_source.evidence_directory / filename).write_bytes(content)
    notes_path = backup_source.evidence_directory / "notes.txt"
    notes_path.write_bytes(b"keep notes")

    # 执行实际 SQLite 快照和证据复制。
    backup_directory = create_backup(
        backup_source.database_path,
        backup_source.evidence_root,
        tmp_path / "backup",
    )
    manifest = json.loads((backup_directory / "manifest.json").read_text("utf-8"))
    relative_directory = Path(manifest["records"][0]["backup_directory"])
    backup_images = backup_directory / relative_directory

    # 备份清单与实际图片均包含全部格式，没有遗漏 BMP。
    assert manifest["image_count"] == len(filenames)
    assert {
        Path(item["path"]).name
        for item in manifest["files"]
        if item["path"].startswith("evidence/")
    } == set(filenames)
    assert verify_backup(backup_directory)["image_count"] == len(filenames)
    for filename, content in original_contents.items():
        assert (backup_images / filename).read_bytes() == content

    # 恢复后继续校验完整文件和重映射的证据目录。
    restored_directory = restore_backup(backup_directory, tmp_path / "restored")
    assert verify_backup(restored_directory)["image_count"] == len(filenames)
    restored_images = restored_directory / relative_directory
    assert {image.name for image in restored_images.iterdir()} == set(filenames)
    for filename, content in original_contents.items():
        assert (restored_images / filename).read_bytes() == content
        assert (backup_source.evidence_directory / filename).read_bytes() == content

    restored_database_path = restored_directory / "cycles" / backup_source.month_path.name
    with closing(sqlite3.connect(restored_database_path)) as connection:
        restored_path = connection.execute(
            "SELECT evidence_directory FROM cycle_records WHERE cycle_id='cycle-1'"
        ).fetchone()[0]
    assert restored_path == str(restored_images)
    assert notes_path.read_bytes() == b"keep notes"


def test_backup_reports_supported_formats_when_evidence_is_missing(
    tmp_path: Path, backup_source
) -> None:
    with pytest.raises(ValueError, match="缺少 JPG / JPEG / BMP 证据"):
        create_backup(
            backup_source.database_path,
            backup_source.evidence_root,
            tmp_path / "backup",
        )


def test_restore_preserves_all_months_and_their_evidence(tmp_path: Path, backup_source) -> None:
    # 为两个不同月份准备实际图片。
    (backup_source.evidence_directory / "october.jpg").write_bytes(b"october")
    previous_directory = backup_source.evidence_root / "2025" / "08" / "16" / "1" / "previous-cycle"
    previous_directory.mkdir(parents=True)
    (previous_directory / "august.jpg").write_bytes(b"august")

    # 为旧月份写入一条可通过文字查询的周期。
    finish_time = "2025-08-16T12:00:00+00:00"
    repo = CycleRecordRepo(backup_source.database_path)
    previous_month = repo.ensure_month_database(finish_time)
    with closing(sqlite3.connect(previous_month)) as connection, connection:
        connection.execute(
            "INSERT INTO cycle_records (cycle_id, machine_id, start_time, finish_time, recognized_lines, "
            "evidence_directory) VALUES (?, ?, ?, ?, ?, ?)",
            ("previous-cycle", "1", finish_time, finish_time, '["OCRTEXT"]', str(previous_directory)),
        )

    # 从已校验的备份恢复全部月份。
    backup = create_backup(backup_source.database_path, backup_source.evidence_root, tmp_path / "backup")
    restored = restore_backup(backup, tmp_path / "restored")
    assert verify_backup(restored)["cycle_count"] == 2

    # 从恢复库跨月查找原文字，打开各自的恢复图片目录。
    restored_repo = CycleRecordRepo(restored / "measurements.sqlite3")
    rows = restored_repo.get_record_page(text_query="OCRTEXT")["records"]
    assert [row["cycle_id"] for row in rows] == ["cycle-1", "previous-cycle"]
    for row, name in zip(rows, ("october", "august"), strict=True):
        directory = Path(row["evidence_directory"])
        assert directory.is_relative_to(restored / "evidence")
        assert (directory / f"{name}.jpg").read_bytes() == name.encode()
    for month_path in restored_repo.list_month_databases():
        with closing(sqlite3.connect(month_path)) as connection:
            assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def test_backup_and_restore_preserve_frequency_evidence(tmp_path: Path, backup_source) -> None:
    # 准备皮带图、表屏截图和相应的记录字段。
    evidence_directory = backup_source.evidence_directory
    (evidence_directory / "frame.jpg").write_bytes(b"belt")
    frequency_path = evidence_directory / FREQUENCY_IMAGE_PATH
    frequency_path.parent.mkdir()
    frequency_path.write_bytes(b"frequency")
    with closing(sqlite3.connect(backup_source.month_path)) as connection, connection:
        connection.execute("UPDATE cycle_records SET frequency_image_path = ?", (FREQUENCY_IMAGE_PATH,))

    # 备份与恢复均保留截图及记录中的相对路径。
    backup = create_backup(backup_source.database_path, backup_source.evidence_root, tmp_path / "backup")
    restored = restore_backup(backup, tmp_path / "restored")
    for directory in (backup, restored):
        assert verify_backup(directory)["image_count"] == 2
        manifest = json.loads((directory / "manifest.json").read_text("utf-8"))
        restored_evidence = directory / manifest["records"][0]["backup_directory"]
        assert (restored_evidence / FREQUENCY_IMAGE_PATH).read_bytes() == b"frequency"
        with closing(sqlite3.connect(directory / "cycles" / backup_source.month_path.name)) as connection:
            assert connection.execute("SELECT frequency_image_path FROM cycle_records").fetchone() == (
                FREQUENCY_IMAGE_PATH,
            )
