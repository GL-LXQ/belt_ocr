import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from src.database import initialize_database_schema
from src.repo.cycle_record_repo import CycleRecordRepo
from src.service.cycle_record_service import (
    CycleRecordService,
    CycleRecordServiceError,
    CycleReviewAlreadyCompletedError,
)
from src.service.evidence_service import EvidenceService


def create_review_service(
    tmp_path: Path,
    date_directory: Path = Path("2026/10/11"),
    cycle_id: str = "cycle-1",
) -> tuple[CycleRecordService, Path]:
    # 创建记录指定的证据目录。
    database_path = tmp_path / "database.sqlite3"
    evidence_directory = tmp_path / "evidence" / date_directory / "machine-1" / cycle_id
    evidence_directory.mkdir(parents=True)

    # 初始化临时数据库。
    initialize_database_schema(database_path)

    # 将证据目录原样写入待复核记录。
    values = (
        "machine-1",
        "start",
        "finish",
        json.dumps(["OCR"]),
        50.0,
        str(evidence_directory),
        "[]",
        1,
        "需要复核",
    )
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        CycleRecordRepo.insert_or_verify_record(connection, cycle_id, values)
    return CycleRecordService(CycleRecordRepo(database_path)), evidence_directory


def add_images(directory: Path, *filenames: str) -> None:
    for filename in filenames:
        (directory / filename).write_bytes(b"jpeg")


def get_image_id(service: CycleRecordService, filename: str) -> str:
    return EvidenceService.build_image_id("cycle-1", filename)


@pytest.mark.parametrize("date_directory", [Path("20261011"), Path("2026/10/11")])
@pytest.mark.parametrize("image_format", ["jpg", "bmp"])
def test_review_keeps_selected_image_and_deletes_other_images(
    tmp_path: Path, date_directory: Path, image_format: str
) -> None:
    service, directory = create_review_service(tmp_path, date_directory)
    retained_filename = f"2.{image_format}"
    add_images(directory, f"1.{image_format}", retained_filename, "3.jpeg")

    result = service.complete_review(
        "cycle-1", None, [get_image_id(service, retained_filename)]
    )

    assert result["retained_count"] == 1
    assert result["deleted_count"] == 2
    assert [path.name for path in directory.iterdir()] == [retained_filename]
    images, state = EvidenceService(service).list_files("cycle-1")
    assert state == "available"
    assert [image.path.name for image in images] == [retained_filename]


def test_review_keeps_multiple_or_all_selected_images(tmp_path: Path) -> None:
    service, directory = create_review_service(tmp_path)
    add_images(directory, "1.jpg", "2.jpg", "3.jpg")
    evidence = EvidenceService(service)
    selected = [image.image_id for image in evidence.list_files("cycle-1")[0][:2]]

    result = service.complete_review(
        "cycle-1", "BATCH20261016G\n1234567A\n003\n45", selected
    )

    assert result["retained_count"] == 2
    assert {path.name for path in directory.iterdir()} == {"1.jpg", "2.jpg"}


def test_review_keeps_all_selected_images_without_deleting(tmp_path: Path) -> None:
    service, directory = create_review_service(tmp_path)
    add_images(directory, "1.jpg", "2.jpg")
    evidence = EvidenceService(service)
    selected = [image.image_id for image in evidence.list_files("cycle-1")[0]]

    result = service.complete_review("cycle-1", None, selected)

    assert result["deleted_count"] == 0
    assert result["cleanup_pending"] is False
    assert {path.name for path in directory.iterdir()} == {"1.jpg", "2.jpg"}


def test_review_rejects_empty_or_invalid_selection_without_changes(
    tmp_path: Path,
) -> None:
    service, directory = create_review_service(tmp_path)
    add_images(directory, "1.jpg", "2.jpg")

    with pytest.raises(CycleRecordServiceError, match="至少选择"):
        service.complete_review("cycle-1", None, [])
    with pytest.raises(CycleRecordServiceError, match="不属于当前周期"):
        service.complete_review("cycle-1", None, ["other-cycle-image"])

    assert {path.name for path in directory.iterdir()} == {"1.jpg", "2.jpg"}
    assert service.get_record("cycle-1")["record"]["reviewed_at"] is None


def test_review_rejects_other_cycle_image_id(tmp_path: Path) -> None:
    service, directory = create_review_service(tmp_path)
    add_images(directory, "1.jpg")

    with pytest.raises(CycleRecordServiceError, match="不属于当前周期"):
        service.complete_review(
            "cycle-1", None, [EvidenceService.build_image_id("cycle-2", "1.jpg")]
        )


def test_review_rejects_missing_directory(tmp_path: Path) -> None:
    service, directory = create_review_service(tmp_path)
    directory.rmdir()

    with pytest.raises(CycleRecordServiceError, match="证据目录"):
        service.complete_review("cycle-1", None, [get_image_id(service, "1.jpg")])


def test_database_failure_does_not_delete_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, directory = create_review_service(tmp_path)
    add_images(directory, "1.jpg", "2.jpg")

    def fail_database(*args, **kwargs):
        raise sqlite3.OperationalError("database locked")

    monkeypatch.setattr(service.cycle_record_repo, "complete_review", fail_database)
    with pytest.raises(CycleRecordServiceError, match="保存失败"):
        service.complete_review("cycle-1", None, [get_image_id(service, "1.jpg")])

    assert {path.name for path in directory.iterdir()} == {"1.jpg", "2.jpg"}


@pytest.mark.parametrize("date_directory", [Path("20261011"), Path("2026/10/11")])
@pytest.mark.parametrize("image_format", ["jpg", "bmp"])
def test_failed_cleanup_keeps_result_and_retry_uses_saved_list(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    date_directory: Path,
    image_format: str,
) -> None:
    service, directory = create_review_service(tmp_path, date_directory)
    retained_filename = f"1.{image_format}"
    blocked_filename = f"2.{image_format}"
    removed_filename = f"3.{image_format}"
    add_images(directory, retained_filename, blocked_filename, removed_filename)
    blocked_path = directory / blocked_filename
    original_unlink = Path.unlink

    def fail_one(path: Path, missing_ok: bool = False):
        if path == blocked_path:
            raise PermissionError("文件被占用")
        return original_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail_one)
    result = service.complete_review(
        "cycle-1", None, [get_image_id(service, retained_filename)]
    )
    monkeypatch.undo()

    assert result["cleanup_pending"] is True
    assert result["cleanup_failed_count"] == 1
    assert service.get_record("cycle-1")["record"]["reviewed_at"] is not None
    assert (directory / retained_filename).exists()
    assert (directory / blocked_filename).exists()

    retry_result = service.retry_evidence_cleanup("cycle-1")
    assert retry_result["cleanup_pending"] is False
    assert (directory / retained_filename).exists()
    assert not (directory / blocked_filename).exists()
    assert not (directory / removed_filename).exists()


def test_completed_review_cannot_be_submitted_again_and_old_record_is_not_cleaned(
    tmp_path: Path,
) -> None:
    service, directory = create_review_service(tmp_path)
    add_images(directory, "1.jpg", "2.jpg")
    service.complete_review("cycle-1", None, [get_image_id(service, "1.jpg")])

    with pytest.raises(CycleReviewAlreadyCompletedError):
        service.complete_review(
            "cycle-1",
            "BATCH20261016G\n1234567A\n003\n45",
            [get_image_id(service, "2.jpg")],
        )

    old_service, old_directory = create_review_service(tmp_path / "old")
    add_images(old_directory, "1.jpg", "2.jpg")
    old_service.cycle_record_repo.complete_review(
        "cycle-1", "2026-10-11T00:00:00+00:00", None, None
    )
    with pytest.raises(CycleRecordServiceError, match="留存证据清单"):
        old_service.retry_evidence_cleanup("cycle-1")
    assert {path.name for path in old_directory.iterdir()} == {"1.jpg", "2.jpg"}


def test_new_and_old_directories_coexist_without_cross_cycle_cleanup(
    tmp_path: Path,
) -> None:
    # 在同一数据库中保存新旧两种结构的证据目录。
    service, new_directory = create_review_service(tmp_path)
    old_service, old_directory = create_review_service(
        tmp_path, Path("20261011"), "old-cycle"
    )
    add_images(new_directory, "1.bmp", "2.bmp")
    add_images(old_directory, "1.jpg", "2.jpg")

    # 保留同日其他机器和同机器其他周期的图片。
    other_directories = (
        new_directory.parent / "other-cycle",
        new_directory.parent.parent / "machine-2" / "other-cycle",
    )
    for directory in other_directories:
        directory.mkdir(parents=True)
        add_images(directory, "1.jpg", "2.jpg")

    # 新旧记录均使用数据库保存的目录打开图片。
    evidence = EvidenceService(service)
    for cycle_id, directory in (
        ("cycle-1", new_directory),
        ("old-cycle", old_directory),
    ):
        images, state = evidence.list_files(cycle_id)
        assert state == "available"
        assert {image.path.parent for image in images} == {directory}
        image_file = evidence.open_image(cycle_id, images[0].image_id)[0]
        with closing(image_file):
            assert image_file.read() == b"jpeg"

    # 复核新周期后，仅删除该周期未留存的图片。
    result = service.complete_review("cycle-1", None, [get_image_id(service, "1.bmp")])
    assert result["deleted_count"] == 1
    assert {path.name for path in new_directory.iterdir()} == {"1.bmp"}
    for directory in (old_directory, *other_directories):
        assert {path.name for path in directory.iterdir()} == {"1.jpg", "2.jpg"}

    # 旧记录仍可独立复核并清理其原始目录。
    old_image_id = EvidenceService.build_image_id("old-cycle", "2.jpg")
    old_result = old_service.complete_review("old-cycle", None, [old_image_id])
    assert old_result["deleted_count"] == 1
    assert {path.name for path in old_directory.iterdir()} == {"2.jpg"}
    assert {path.name for path in new_directory.iterdir()} == {"1.bmp"}
    for directory in other_directories:
        assert {path.name for path in directory.iterdir()} == {"1.jpg", "2.jpg"}

