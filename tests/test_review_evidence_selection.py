import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.database import initialize_database_schema
from src.evidence_storage import FREQUENCY_IMAGE_PATH
from src.exceptions import ConflictError, NotFoundError, ValidationError
from src.repo.cycle_record_repo import CycleRecord, CycleRecordRepo
from src.repo.sqlite_config import DATABASE_WRITE_LOCK
from src.service.cycle_record_service import CycleRecordService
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
    record = CycleRecord(
        machine_id="machine-1",
        cycle_id=cycle_id,
        start_time="2026-10-16T00:00:00+00:00",
        finish_time="2026-10-16T00:00:01+00:00",
        recognized_lines=("OCR",),
        final_frequency_hz=50.0,
        evidence_directory=evidence_directory,
        measurement_frequencies=(),
        needs_review=True,
        review_reason="需要复核",
    )
    values = CycleRecordRepo.serialize_record_values(record)
    month_path = CycleRecordRepo(database_path).ensure_month_database(record.finish_time)
    with closing(sqlite3.connect(month_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        CycleRecordRepo.insert_or_verify_record(connection, cycle_id, values)
    return CycleRecordService(CycleRecordRepo(database_path)), evidence_directory


def add_images(directory: Path, *filenames: str) -> None:
    for filename in filenames:
        (directory / filename).write_bytes(b"jpeg")


def get_image_id(service: CycleRecordService, filename: str) -> str:
    return EvidenceService.build_image_id("cycle-1", filename)


def create_review_client(service: CycleRecordService, *, raise_server_exceptions: bool = True) -> TestClient:
    """使用正式应用处理复核请求。"""
    token = "r" * 32
    application = create_app(service.cycle_record_repo.database_path.parent, token=token)
    application.state.cycle_record_service = service
    return TestClient(
        application,
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 50000),
        headers={"Authorization": f"Bearer {token}"},
        raise_server_exceptions=raise_server_exceptions,
    )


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


def test_review_cleanup_keeps_frequency_evidence(tmp_path: Path) -> None:
    # 准备待复核皮带图及独立的表屏截图。
    service, directory = create_review_service(tmp_path)
    add_images(directory, "retained.jpg", "extra.jpg")
    frequency_path = directory / FREQUENCY_IMAGE_PATH
    frequency_path.parent.mkdir()
    frequency_path.write_bytes(b"frequency")

    # 频率截图编号不可用于选择留存皮带图。
    frequency_id = EvidenceService.build_image_id("cycle-1", FREQUENCY_IMAGE_PATH)
    with pytest.raises(ValidationError, match="不属于当前周期"):
        service.complete_review("cycle-1", None, [frequency_id])

    # 复核只清理周期目录当前层的皮带图。
    result = service.complete_review("cycle-1", None, [get_image_id(service, "retained.jpg")])
    assert result["deleted_count"] == 1
    assert not (directory / "extra.jpg").exists()
    assert (directory / "retained.jpg").read_bytes() == b"jpeg"
    assert frequency_path.read_bytes() == b"frequency"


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

    with pytest.raises(ValidationError, match="至少选择"):
        service.complete_review("cycle-1", None, [])
    with pytest.raises(ValidationError, match="不属于当前周期"):
        service.complete_review("cycle-1", None, ["other-cycle-image"])

    assert {path.name for path in directory.iterdir()} == {"1.jpg", "2.jpg"}
    assert service.get_record("cycle-1")["record"]["reviewed_at"] is None


def test_review_rejects_other_cycle_image_id(tmp_path: Path) -> None:
    service, directory = create_review_service(tmp_path)
    add_images(directory, "1.jpg")

    with pytest.raises(ValidationError, match="不属于当前周期"):
        service.complete_review(
            "cycle-1", None, [EvidenceService.build_image_id("cycle-2", "1.jpg")]
        )


def test_review_rejects_missing_directory(tmp_path: Path) -> None:
    service, directory = create_review_service(tmp_path)
    directory.rmdir()

    with pytest.raises(NotFoundError, match="证据目录"):
        service.complete_review("cycle-1", None, [get_image_id(service, "1.jpg")])


@pytest.mark.parametrize("failure_method", ["complete_review", "update_evidence_cleanup_status"])
def test_database_failure_preserves_review_and_evidence_consistency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure_method: str,
) -> None:
    service, directory = create_review_service(tmp_path)
    add_images(directory, "1.jpg", "2.jpg")

    def fail_database(*args, **kwargs):
        raise sqlite3.OperationalError("database locked")

    # 通过正式应用检查写入故障的响应。
    client = create_review_client(service, raise_server_exceptions=False)
    review_url = "/api/v1/records/cycle-1/review"
    payload = {
        "selected_image_ids": [get_image_id(service, "1.jpg")],
        "reviewed_frequency_hz": None,
    }
    with monkeypatch.context() as database_fault:
        database_fault.setattr(service.cycle_record_repo, failure_method, fail_database)
        response = client.post(review_url, json=payload)

    # 复核写入失败时保留原图片。
    record = service.get_record("cycle-1")["record"]
    assert record["original_frequency_hz"] == 50.0
    if failure_method == "complete_review":
        assert response.status_code == 500
        assert response.json()["message"] == "服务处理失败，请查看本机日志后重试。"
        assert record["reviewed_at"] is None
        assert not record["frequency_reviewed"] and record["final_frequency_hz"] == 50.0
        assert {path.name for path in directory.iterdir()} == {"1.jpg", "2.jpg"}
        return

    # 清理状态写入失败时返回成功和待清理标记。
    assert response.status_code == 200
    assert response.json()["success"] is True
    assert response.json()["data"]["cleanup_pending"] is True

    # 本机日志记录原始数据库异常。
    assert any(
        entry.name == "src.service.evidence_service"
        and entry.exc_info is not None
        and isinstance(entry.exc_info[1], sqlite3.OperationalError)
        and str(entry.exc_info[1]) == "database locked"
        for entry in caplog.records
    )

    # 清理状态写入失败时保留已提交的复核和留存清单。
    assert record["reviewed_at"] is not None
    assert record["frequency_reviewed"] and record["final_frequency_hz"] is None
    assert record["retained_evidence_filenames"] == ["1.jpg"]
    assert record["evidence_cleanup_pending"] is True
    assert {path.name for path in directory.iterdir()} == {"1.jpg"}

    # 重提同一周期返回重复复核标记。
    response = client.post(review_url, json=payload)
    assert response.status_code == 409
    assert response.json()["data"] is True

    # 数据库恢复后重试清理并写入完成状态。
    response = client.post(f"{review_url}/cleanup")
    assert response.status_code == 200
    assert response.json()["data"]["cleanup_pending"] is False
    assert service.get_record("cycle-1")["record"]["evidence_cleanup_pending"] is False
    assert {path.name for path in directory.iterdir()} == {"1.jpg"}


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


def test_stopped_monitoring_cleanup_status_uses_shared_write_lock(tmp_path, monkeypatch):
    service, directory = create_review_service(tmp_path)
    add_images(directory, "retained.jpg", "old.jpg")
    save_status = service.cycle_record_repo.update_evidence_cleanup_status

    def save_under_lock(*args, **kwargs):
        assert DATABASE_WRITE_LOCK.locked()
        return save_status(*args, **kwargs)

    monkeypatch.setattr(service.cycle_record_repo, "update_evidence_cleanup_status", save_under_lock)
    result = service.complete_review("cycle-1", None, [get_image_id(service, "retained.jpg")])

    assert result["deleted_count"] == 1 and not result["cleanup_pending"]


@pytest.mark.parametrize("operation", ["review", "retry"])
def test_sweep_skips_cycle_during_manual_cleanup(tmp_path, monkeypatch, operation):
    service, directory = create_review_service(tmp_path)
    add_images(directory, "retained.jpg", "old.jpg")
    if operation == "retry":
        assert service.cycle_record_repo.complete_review("cycle-1", "2026-10-16", None, '["retained.jpg"]')
    cleanup = EvidenceService.cleanup_unretained_images
    manual_started = Event()
    resume_manual = Event()

    def pause_manual(evidence_service, cycle_id, **options):
        if options.get("automatic"):
            return cleanup(evidence_service, cycle_id, **options)
        manual_started.set()
        assert resume_manual.wait(3)
        return cleanup(evidence_service, cycle_id, **options)

    monkeypatch.setattr(EvidenceService, "cleanup_unretained_images", pause_manual)
    with ThreadPoolExecutor() as executor:
        if operation == "review":
            manual = executor.submit(service.complete_review, "cycle-1", None, [get_image_id(service, "retained.jpg")])
        else:
            manual = executor.submit(service.retry_evidence_cleanup, "cycle-1")
        try:
            assert manual_started.wait(3)
            assert service.get_record("cycle-1")["record"]["evidence_cleanup_pending"]
            service.cleanup_pending_evidence(Event())
            assert (directory / "old.jpg").is_file()
        finally:
            resume_manual.set()
        assert not manual.result(timeout=3)["cleanup_pending"]

    assert {path.name for path in directory.iterdir()} == {"retained.jpg"}


def test_manual_retry_waits_for_automatic_cleanup_to_save_status(tmp_path, monkeypatch):
    service, directory = create_review_service(tmp_path)
    add_images(directory, "retained.jpg", "old.jpg")
    assert service.cycle_record_repo.complete_review("cycle-1", "2026-10-16", None, '["retained.jpg"]')
    save_status = service.update_evidence_cleanup_status
    saving_status = Event()
    resume_save = Event()
    manual_started = Event()

    def pause_automatic_write(cycle_id, pending, failed_count, **options):
        if options.get("month_path") is not None:
            saving_status.set()
            assert resume_save.wait(3)
        return save_status(cycle_id, pending, failed_count, **options)

    def retry_manually():
        manual_started.set()
        return service.retry_evidence_cleanup("cycle-1")

    monkeypatch.setattr(service, "update_evidence_cleanup_status", pause_automatic_write)
    with ThreadPoolExecutor() as executor:
        automatic = executor.submit(service.cleanup_pending_evidence, Event())
        try:
            assert saving_status.wait(3)
            assert not (directory / "old.jpg").exists()
            assert service.get_record("cycle-1")["record"]["evidence_cleanup_pending"]
            manual = executor.submit(retry_manually)
            assert manual_started.wait(3)
            with pytest.raises(TimeoutError):
                manual.result(timeout=0.05)
        finally:
            resume_save.set()
        automatic.result(timeout=3)
        assert manual.result(timeout=3) == {"deleted_count": 0, "failed_count": 0, "cleanup_pending": False}

    assert not service.get_record("cycle-1")["record"]["evidence_cleanup_pending"]


def test_sweep_preserves_pending_when_directory_is_moved(tmp_path, monkeypatch, caplog):
    service, directory = create_review_service(tmp_path)
    assert service.cycle_record_repo.complete_review("cycle-1", "2026-10-16", None, '["retained.jpg"]')
    directory.rmdir()
    save_status = Mock(wraps=service.cycle_record_repo.update_evidence_cleanup_status)
    monkeypatch.setattr(service.cycle_record_repo, "update_evidence_cleanup_status", save_status)

    # 反复巡检已移走的证据无需写库或产生日志。
    for _ in range(2):
        service.cleanup_pending_evidence(Event())
    save_status.assert_not_called()
    assert not caplog.records
    assert service.get_record("cycle-1")["record"]["evidence_cleanup_pending"]

    # 手动重试仍回写原有的失败状态。
    assert service.retry_evidence_cleanup("cycle-1") == {
        "deleted_count": 0, "failed_count": 1, "cleanup_pending": True,
    }
    save_status.assert_called_once()


def test_sweep_isolates_incompatible_month_and_invalid_record(tmp_path, caplog):
    service, valid_directory = create_review_service(tmp_path)
    _, invalid_directory = create_review_service(tmp_path, cycle_id="cycle-invalid")
    for directory in (valid_directory, invalid_directory):
        add_images(directory, "retained.jpg", "old.jpg")

    repo = service.cycle_record_repo
    assert repo.complete_review("cycle-1", "2026-10-16", None, '["retained.jpg"]')
    assert repo.complete_review("cycle-invalid", "2026-10-16", None, '["../retained.jpg"]')
    valid_month = repo.find_record_month("cycle-1")
    old_month = repo.month_directory / "2099-01.sqlite3"
    with closing(sqlite3.connect(old_month)) as connection, connection:
        connection.execute("CREATE TABLE legacy (cycle_id TEXT)")
        connection.execute("PRAGMA user_version=2")
    old_contents = old_month.read_bytes()

    # 从空定位缓存启动巡检，更晚月份的旧库不能挡住有效月份。
    service = CycleRecordService(CycleRecordRepo(repo.database_path))
    service.cleanup_pending_evidence(Event())

    assert old_month.read_bytes() == old_contents
    assert "2099-01.sqlite3" in caplog.text and "cycle-invalid" in caplog.text
    assert service.cycle_record_repo.get_record("cycle-invalid", month_path=valid_month)["evidence_cleanup_pending"]
    assert not service.cycle_record_repo.get_record("cycle-1", month_path=valid_month)["evidence_cleanup_pending"]
    assert {path.name for path in invalid_directory.iterdir()} == {"retained.jpg", "old.jpg"}
    assert {path.name for path in valid_directory.iterdir()} == {"retained.jpg"}


def test_completed_review_cannot_be_submitted_again_and_old_record_is_not_cleaned(
    tmp_path: Path,
) -> None:
    service, directory = create_review_service(tmp_path)
    add_images(directory, "1.jpg", "2.jpg")
    service.complete_review("cycle-1", None, [get_image_id(service, "1.jpg")])

    with pytest.raises(ConflictError) as raised:
        service.complete_review(
            "cycle-1",
            "BATCH20261016G\n1234567A\n003\n45",
            [get_image_id(service, "2.jpg")],
        )
    assert raised.value.data is True

    old_service, old_directory = create_review_service(tmp_path / "old")
    add_images(old_directory, "1.jpg", "2.jpg")
    old_service.cycle_record_repo.complete_review(
        "cycle-1", "2026-10-11T00:00:00+00:00", None, None
    )
    with pytest.raises(ConflictError, match="留存证据清单"):
        old_service.retry_evidence_cleanup("cycle-1")
    assert {path.name for path in old_directory.iterdir()} == {"1.jpg", "2.jpg"}


def test_review_reports_conflict_when_another_review_removes_selected_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 为两个复核请求各准备一张证据图片。
    service, directory = create_review_service(tmp_path)
    add_images(directory, "1.jpg", "2.jpg")
    retained_image_id = get_image_id(service, "1.jpg")
    removed_image_id = get_image_id(service, "2.jpg")
    validate_selected_images = EvidenceService.validate_selected_images

    def finish_other_review(evidence_service: EvidenceService, cycle_id: str, selected_ids: list[str]) -> list[str]:
        """在当前请求校验证据前完成另一份复核。"""
        if selected_ids == [removed_image_id]:
            service.complete_review(cycle_id, None, [retained_image_id])
        return validate_selected_images(evidence_service, cycle_id, selected_ids)

    # 请求复核的图片在第一次读取记录后被另一个请求清理。
    monkeypatch.setattr(EvidenceService, "validate_selected_images", finish_other_review)
    client = create_review_client(service)
    response = client.post("/api/v1/records/cycle-1/review", json={"selected_image_ids": [removed_image_id]})

    # 保留先完成的复核结果并返回重复复核标记。
    assert response.status_code == 409
    assert response.json() == {
        "success": False,
        "data": True,
        "message": "该记录已完成复核。",
    }
    assert service.get_record("cycle-1")["record"]["retained_evidence_filenames"] == ["1.jpg"]
    assert {path.name for path in directory.iterdir()} == {"1.jpg"}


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

