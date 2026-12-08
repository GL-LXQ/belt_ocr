"""验证正常和已复核周期的事后编辑、全文检索同步、校验和写锁串行。"""

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.config_util import AppConfig, read_configuration_settings
from src.database import Database
from src.evidence_storage import FREQUENCY_IMAGE_PATH
from src.exceptions import CommitIntegrityConflictError, HistoryReadError, MonthSchemaError
from src.repo.cycle_record_repo import CycleRecord
from src.repo.sqlite_config import DATABASE_WRITE_LOCK
from src.service import cycle_record_service
from src.service.cycle_record_service import CycleRecordService
from src.service.evidence_service import EvidenceService


def make_item(category: str, text: str) -> dict[str, str]:
    """构造单条人工分类文字请求项。"""
    return {
        "category": category,
        "text": text,
    }


@pytest.fixture(name="edit_api")
def open_edit_api(tmp_path: Path):
    """通过正式应用读取测试配置并准备带鉴权的接口客户端。"""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "application:\n  database_path: main.db\n  evidence_directory: evidence\n"
        "camera:\n  mvs_development_directory: sdk\n"
        "frequency:\n  minimum_frequency_hz: 120.29\n  maximum_frequency_hz: 150.25\n",
        encoding="utf-8",
    )
    database = Database(AppConfig(**read_configuration_settings(tmp_path)))

    token = "e" * 32
    headers = {
        "Authorization": f"Bearer {token}",
    }
    with TestClient(
        create_app(tmp_path, token=token),
        base_url="http://127.0.0.1/api/v1/",
        client=("127.0.0.1", 50001),
        headers=headers,
    ) as client:
        yield client, database


def insert_cycle(
    database: Database,
    cycle_id: str,
    *,
    lines: tuple[str, ...] = ("BATCH20261016G", "1234567A", "003", "45"),
    backup_lines: tuple[str, ...] = (),
    frequency: float | None = 133.0,
    pending: bool = False,
    finish_time: str = "2026-10-10T00:00:01+00:00",
    review_reason: str = "请复核",
) -> CycleRecord:
    """写入一条带皮带图和表屏图的周期记录。"""
    directory = database.config.evidence_directory / cycle_id
    (directory / FREQUENCY_IMAGE_PATH).parent.mkdir(parents=True)
    for filename in ("keep.jpg", "extra.jpg", FREQUENCY_IMAGE_PATH):
        (directory / filename).write_bytes(filename.encode())

    cycle = CycleRecord(
        machine_id="1",
        cycle_id=cycle_id,
        start_time=(datetime.fromisoformat(finish_time) - timedelta(seconds=1)).isoformat(),
        finish_time=finish_time,
        recognized_lines=lines,
        backup_lines=backup_lines,
        final_frequency_hz=frequency,
        measurement_frequencies=(),
        evidence_directory=directory,
        needs_review=pending,
        review_reason=review_reason if pending else None,
        frequency_image_path=FREQUENCY_IMAGE_PATH,
    )
    database.write_cycle_record(cycle)
    return cycle


@pytest.mark.parametrize(("frequency", "reason", "status"), [
    (133.0, "缺少 8位", "reviewed"),
    (133.0, "缺少 >8位", "reviewed"),
    (133.0, "缺少 >8位；缺少 8位", "reviewed"),
    (None, "缺少 >8位", "pending"),
    (133.0, "缺少 >8位；缺少 8位；缺少频率", "pending"),
])
def test_rescan_reuses_reviewed_text_index_and_preserves_original_cycle(edit_api, frequency, reason, status):
    client, database = edit_api
    cycle = insert_cycle(
        database, "cycle-rescan", frequency=frequency, pending=True, review_reason=reason,
        backup_lines=("BACKUPTEXT", "2345678A"),
        finish_time=(datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
    )
    service = CycleRecordService(database.cycle_record_repo)
    month_path = database.cycle_record_repo.find_record_month(cycle.cycle_id)
    path = f"records/{cycle.cycle_id}"
    before = client.get(path).json()["data"]["record"]
    items = [make_item("long", "RESCANNED01"), make_item("8", "9876543B")]
    assert service.list_rescan_candidates() == [(month_path, cycle.cycle_id)]
    assert service.list_rescan_candidates(lookback=timedelta(hours=48)) == [(month_path, cycle.cycle_id)]
    expected_outcome = "reviewed" if status == "reviewed" else "pending_review"
    assert service.save_rescan_result(cycle.cycle_id, month_path, items, ["keep.jpg"], threading.Event()) == (
        expected_outcome
    )
    other_items = [make_item("long", "RESCANNED02"), make_item("8", "2222222B")]
    assert service.save_rescan_result(cycle.cycle_id, month_path, other_items, ["keep.jpg"], threading.Event()) == (
        "not_updated"
    )

    # 采集原值仍参与幂等校验，只用重扫文字更新 FTS5 和状态。
    database.write_cycle_record(cycle)
    record = client.get(path).json()["data"]["record"]
    assert record["recognized_lines"] == list(cycle.recognized_lines)
    assert record["review_reason"] == reason
    assert record["reviewed_items"] == items
    assert record["review_baseline"] != before["review_baseline"]
    assert (record["reviewed_at"] is not None) == (status == "reviewed")
    assert record["needs_review"] is True
    assert record["retained_evidence_filenames"] == (["keep.jpg"] if status == "reviewed" else None)
    assert not record["evidence_cleanup_pending"]
    assert record["evidence_cleanup_failed_count"] == 0
    evidence = client.get(path + "/evidence").json()["data"]
    expected_names = {"keep.jpg"} if status == "reviewed" else {"keep.jpg", "extra.jpg"}
    assert {image["filename"] for image in evidence["images"]} == expected_names
    assert evidence["frequency_image"]["filename"] == "frequency.jpg"
    assert (cycle.evidence_directory / "keep.jpg").read_bytes() == b"keep.jpg"
    assert (cycle.evidence_directory / FREQUENCY_IMAGE_PATH).read_bytes() == FREQUENCY_IMAGE_PATH.encode()
    assert (cycle.evidence_directory / "extra.jpg").is_file() == (status == "pending")
    formal_match = client.get("records", params={"text_query": "CANNED", "review_status": status})
    backup_match = client.get("records", params={"text_query": "BACKUP", "include_backup_text": True})
    assert formal_match.json()["data"]["total"] == 1
    assert backup_match.json()["data"]["total"] == 0

    # 旧草稿不能覆盖重扫，重新读取后仅补频会保留已写回的文字。
    payload = {
        "review_baseline": before["review_baseline"],
        "selected_image_ids": [
            EvidenceService.build_image_id(cycle.cycle_id, name) for name in ("keep.jpg", "extra.jpg")
        ],
        "reviewed_frequency_hz": "135.5",
    }
    stale_review = client.post(path + "/review", json=payload)
    assert stale_review.status_code == 409
    assert stale_review.json()["data"]["field"] == "review_baseline"
    cleanup = client.post(path + "/review/cleanup")
    assert cleanup.status_code == 200
    assert cleanup.json()["data"]["deleted_count"] == 0
    assert (cycle.evidence_directory / "extra.jpg").is_file() == (status == "pending")
    if status == "pending":
        payload["review_baseline"] = record["review_baseline"]
        assert client.post(path + "/review", json=payload).status_code == 200
        closed = client.get(path).json()["data"]["record"]
        assert closed["reviewed_items"] == items
        assert closed["final_frequency_hz"] == 135.5
        assert closed["reviewed_at"] is not None


def test_rescan_candidates_filter_time_and_pending_ocr_reason(edit_api):
    _, database = edit_api
    service = CycleRecordService(database.cycle_record_repo)
    now = datetime.now(timezone.utc)
    cases = (
        ("screening", "初筛无合格图片", 1),
        ("direction", "无法确定文字方向；缺少频率", 2),
        ("blank", "未识别出有效文字", 3),
        ("serial", "缺少 8位", 4),
        ("frequency", "缺少频率", 5),
        ("already-rescanned", "缺少 8位", 6),
        ("already-reviewed", "缺少 8位", 7),
        ("past-window", "缺少 8位", 31),
        ("in-future", "缺少 8位", -1),
        ("long", "缺少 >8位", 8),
        ("long-and-serial", "缺少 >8位；缺少 8位", 9),
        ("long-and-frequency", "缺少 >8位；缺少频率", 10),
    )
    for cycle_id, reason, age in cases:
        insert_cycle(
            database, cycle_id, pending=True, frequency=None, review_reason=reason,
            finish_time=(now - timedelta(days=age)).isoformat(),
        )
    repo = database.cycle_record_repo
    rescan_path = repo.find_record_month("already-rescanned")
    items = [make_item("long", "RESCANNED01"), make_item("8", "1234567A")]
    assert service.save_rescan_result("already-rescanned", rescan_path, items, ["keep.jpg"], threading.Event()) == (
        "pending_review"
    )
    assert repo.complete_review("already-reviewed", now.isoformat(), None, '["keep.jpg"]')
    candidates = service.list_rescan_candidates()
    assert [cycle_id for _, cycle_id in candidates] == [
        "screening", "direction", "blank", "serial", "long", "long-and-serial", "long-and-frequency",
    ]


def test_scheduled_rescan_candidates_use_exact_48_hour_window_across_months(edit_api, monkeypatch):
    _, database = edit_api
    service = CycleRecordService(database.cycle_record_repo)
    end_time = datetime(2026, 12, 2, 1, tzinfo=timezone.utc)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return end_time.astimezone(tz)

    monkeypatch.setattr(cycle_record_service, "datetime", FixedDatetime)
    cases = (
        ("outside-start", "缺少 8位", end_time - timedelta(hours=48, microseconds=1)),
        ("at-start", "缺少 >8位", end_time - timedelta(hours=48)),
        ("inside-window", "缺少 8位；缺少频率；缺少 >8位", end_time - timedelta(minutes=15)),
        ("frequency", "缺少频率", end_time - timedelta(minutes=10)),
        ("at-end", "缺少 8位", end_time),
        ("future", "缺少 8位", end_time + timedelta(minutes=1)),
    )
    for cycle_id, reason, finish_time in cases:
        insert_cycle(database, cycle_id, pending=True, review_reason=reason, finish_time=finish_time.isoformat())

    scheduled = service.list_rescan_candidates(lookback=timedelta(hours=48))
    assert [cycle_id for _, cycle_id in scheduled] == ["inside-window", "at-start"]
    assert len({month_path for month_path, _ in scheduled}) == 2
    assert [cycle_id for _, cycle_id in service.list_rescan_candidates()] == [
        "inside-window", "at-start", "outside-start",
    ]


@pytest.mark.parametrize("incompatible", [False, True])
def test_rescan_scan_reports_specific_unreadable_month(edit_api, incompatible):
    _, database = edit_api
    service = CycleRecordService(database.cycle_record_repo)
    cycle = insert_cycle(
        database, "cycle-rescan", pending=True, review_reason="缺少 8位",
        finish_time=(datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
    )
    month_path = database.cycle_record_repo.find_record_month(cycle.cycle_id)
    if incompatible:
        with closing(sqlite3.connect(month_path)) as connection, connection:
            connection.execute("PRAGMA user_version = 1")
    else:
        month_path.write_bytes(b"corrupt sqlite file")

    with pytest.raises(MonthSchemaError if incompatible else HistoryReadError, match=month_path.stem):
        service.list_rescan_candidates()
    with pytest.raises(MonthSchemaError if incompatible else HistoryReadError, match=month_path.stem):
        service.list_rescan_candidates(lookback=timedelta(hours=48))


def test_rescan_does_not_write_cancelled_or_manually_closed_cycle(edit_api):
    _, database = edit_api
    repo = database.cycle_record_repo
    service = CycleRecordService(repo)
    cycle = insert_cycle(database, "cycle-rescan", pending=True, review_reason="缺少 8位")
    month_path = repo.find_record_month(cycle.cycle_id)
    stop_requested = threading.Event()
    writing_started = threading.Event()
    items = [make_item("long", "RESCANNED01"), make_item("8", "9876543B")]

    def save_after_lock():
        writing_started.set()
        return service.save_rescan_result(cycle.cycle_id, month_path, items, ["keep.jpg"], stop_requested)

    with ThreadPoolExecutor() as executor:
        with DATABASE_WRITE_LOCK:
            completion = executor.submit(save_after_lock)
            assert writing_started.wait(3)
            stop_requested.set()
        assert completion.result(timeout=3) == "not_updated"
    record = repo.get_record(cycle.cycle_id)
    assert record["reviewed_lines"] is None
    assert record["retained_evidence_filenames"] is None
    assert not record["evidence_cleanup_pending"]
    assert (cycle.evidence_directory / "extra.jpg").is_file()
    stop_requested.clear()

    # 人工结案先完成时，重扫的条件更新保持人工结果和证据状态。
    manual = '[{"category":"8","text":"5555555C"}]'
    assert repo.complete_review(cycle.cycle_id, cycle.finish_time, manual, '["keep.jpg"]')
    assert service.save_rescan_result(cycle.cycle_id, month_path, items, ["extra.jpg"], stop_requested) == "not_updated"
    record = repo.get_record(cycle.cycle_id)
    assert record["reviewed_lines"] == manual
    assert json.loads(record["retained_evidence_filenames"]) == ["keep.jpg"]
    assert (cycle.evidence_directory / "keep.jpg").is_file()
    assert (cycle.evidence_directory / "extra.jpg").is_file()


def test_rescan_rolls_back_if_stopped_during_update(edit_api, monkeypatch):
    _, database = edit_api
    repo = database.cycle_record_repo
    service = CycleRecordService(repo)
    cycle = insert_cycle(database, "cycle-rescan", pending=True, review_reason="缺少 8位")
    month_path = repo.find_record_month(cycle.cycle_id)
    stop_requested = threading.Event()
    open_month = repo.open_month_database

    def stop_during_update(statement):
        if "UPDATE cycle_records" in statement:
            stop_requested.set()

    @contextmanager
    def open_month_with_trace(path, *, read_only=False):
        with open_month(path, read_only=read_only) as connection:
            if not read_only:
                connection.set_trace_callback(stop_during_update)
            yield connection

    monkeypatch.setattr(repo, "open_month_database", open_month_with_trace)
    items = [make_item("long", "RESCANNED01"), make_item("8", "9876543B")]
    assert service.save_rescan_result(cycle.cycle_id, month_path, items, ["keep.jpg"], stop_requested) == "not_updated"

    assert stop_requested.is_set()
    record = repo.get_record(cycle.cycle_id, month_path=month_path)
    assert record["reviewed_lines"] is None
    assert record["reviewed_at"] is None
    assert record["retained_evidence_filenames"] is None
    assert not record["evidence_cleanup_pending"]
    assert (cycle.evidence_directory / "extra.jpg").is_file()


def test_rescan_cleanup_holds_cycle_lock_through_pending_status(edit_api, monkeypatch):
    client, database = edit_api
    service = client.app.state.cycle_record_service
    cycle = insert_cycle(database, "cycle-rescan", pending=True, review_reason="缺少 8位")
    month_path = service.cycle_record_repo.find_record_month(cycle.cycle_id)
    original_cleanup = EvidenceService.cleanup_unretained_images

    def check_cleanup(evidence_service, cycle_id, **options):
        assert options["month_path"] == month_path
        assert service._get_cleanup_lock(cycle_id).locked()
        assert not DATABASE_WRITE_LOCK.locked()
        record = service.get_record(cycle_id, month_path=month_path)["record"]
        assert record["reviewed_at"] and record["retained_evidence_filenames"] == ["keep.jpg"]
        assert record["evidence_cleanup_pending"] and record["evidence_cleanup_failed_count"] == 0
        service.cleanup_pending_evidence(threading.Event())
        assert (cycle.evidence_directory / "extra.jpg").is_file()
        return original_cleanup(evidence_service, cycle_id, **options)

    monkeypatch.setattr(EvidenceService, "cleanup_unretained_images", check_cleanup)
    items = [make_item("long", "RESCANNED01"), make_item("8", "9876543B")]
    outcome = service.save_rescan_result(cycle.cycle_id, month_path, items, ["keep.jpg"], threading.Event())

    assert outcome == "reviewed"
    assert not (cycle.evidence_directory / "extra.jpg").exists()
    assert not service.get_record(cycle.cycle_id)["record"]["evidence_cleanup_pending"]


def test_old_rescan_without_retention_list_keeps_all_evidence(edit_api):
    client, database = edit_api
    service = client.app.state.cycle_record_service
    cycle = insert_cycle(database, "cycle-rescan", pending=True, review_reason="缺少 8位")
    month_path = service.cycle_record_repo.find_record_month(cycle.cycle_id)
    with closing(sqlite3.connect(month_path)) as connection, connection:
        connection.execute(
            "UPDATE cycle_records SET reviewed_at = ?, reviewed_lines = ? WHERE cycle_id = ?",
            (cycle.finish_time, '["RESCANNED01", "9876543B"]', cycle.cycle_id),
        )

    service.cleanup_pending_evidence(threading.Event())
    assert client.post(f"records/{cycle.cycle_id}/review/cleanup").json()["data"]["deleted_count"] == 0
    images = client.get(f"records/{cycle.cycle_id}/evidence").json()["data"]["images"]
    assert {image["filename"] for image in images} == {"keep.jpg", "extra.jpg"}
    assert (cycle.evidence_directory / "extra.jpg").is_file()


def test_manual_review_compares_baseline_inside_write_transaction(edit_api, monkeypatch):
    client, database = edit_api
    repo = database.cycle_record_repo
    cycle = insert_cycle(database, "cycle-rescan", pending=True, frequency=None, review_reason="缺少 8位；缺少频率")
    service = CycleRecordService(repo)
    month_path = repo.find_record_month(cycle.cycle_id)
    path = f"records/{cycle.cycle_id}"
    baseline = client.get(path).json()["data"]["record"]["review_baseline"]
    validate_images = EvidenceService.validate_selected_images

    def rescan_after_read(evidence_service, cycle_id, image_ids):
        filenames = validate_images(evidence_service, cycle_id, image_ids)
        items = [make_item("long", "RESCANNED01"), make_item("8", "9876543B")]
        assert service.save_rescan_result(cycle_id, month_path, items, ["keep.jpg"], threading.Event()) == (
            "pending_review"
        )
        return filenames

    monkeypatch.setattr(EvidenceService, "validate_selected_images", rescan_after_read)
    response = client.post(path + "/review", json={
        "review_baseline": baseline,
        "reviewed_items": [make_item("8", "1111111A")],
        "selected_image_ids": [EvidenceService.build_image_id(cycle.cycle_id, "keep.jpg")],
    })
    assert response.status_code == 409
    assert response.json()["data"]["field"] == "review_baseline"
    record = client.get(path).json()["data"]["record"]
    assert record["reviewed_lines"] == ["RESCANNED01", "9876543B"]
    assert record["reviewed_at"] is None
    assert (cycle.evidence_directory / "extra.jpg").is_file()


@pytest.mark.parametrize("reviewed", [False, True])
def test_post_hoc_edit_updates_text_frequency_and_search_index(edit_api, reviewed: bool):
    client, database = edit_api
    cycle = insert_cycle(database, "cycle-edit", frequency=133.125, pending=reviewed)
    if reviewed:
        review = {
            "reviewed_items": [
                make_item(">8", "BATCH20261016G"),
                make_item("8", "1234567A"),
                make_item("3", "003"),
                make_item("2", "45"),
            ],
            "selected_image_ids": [EvidenceService.build_image_id("cycle-edit", "keep.jpg")],
        }
        assert client.post("records/cycle-edit/review", json=review).status_code == 200
        (cycle.evidence_directory / "extra.jpg").write_bytes(b"extra.jpg")

    before = client.get("records/cycle-edit").json()["data"]["record"]
    expected_status = "reviewed" if reviewed else "normal"

    # 仅修改文字时，保留 3 位小数原读数且不改写状态和证据文件。
    text_only_payload = {
        "reviewed_items": [
            make_item(">8", "UPDATEDBELT01"),
            make_item("8", "7654321B"),
            make_item("3", "999"),
            make_item("2", "88"),
        ],
    }
    response = client.put("records/cycle-edit", json=text_only_payload)
    assert response.status_code == 200
    updated = response.json()["data"]["record"]
    assert updated["recognized_lines"] == list(cycle.recognized_lines)
    assert updated["reviewed_lines"] == ["UPDATEDBELT01", "7654321B", "999", "88"]
    assert updated["final_frequency_hz"] == 133.125
    assert updated["original_frequency_hz"] == 133.125
    assert updated["frequency_reviewed"] is False
    assert updated["needs_review"] is before["needs_review"]
    assert updated["reviewed_at"] == before["reviewed_at"]

    # 文字索引与 FTS5 立即同步：新文字可搜出，旧文字不再命中，状态筛选保持原状态。
    updated_search = {
        "text_query": "7654321B",
        "text_length": "8",
        "review_status": expected_status,
    }
    old_search = {
        "text_query": "1234567A",
    }
    assert client.get("records", params=updated_search).json()["data"]["total"] == 1
    assert client.get("records", params=old_search).json()["data"]["total"] == 0

    # 同时修改文字和频率并支持多次修改。
    both_payload = {
        "reviewed_items": [
            make_item("3", "777"),
        ],
        "reviewed_frequency_hz": "142.5",
    }
    response = client.put("records/cycle-edit", json=both_payload)
    assert response.status_code == 200
    second = response.json()["data"]["record"]
    assert second["reviewed_lines"] == ["777"]
    assert second["final_frequency_hz"] == 142.5
    assert second["original_frequency_hz"] == 133.125
    assert second["frequency_reviewed"] is True
    second_search = {
        "text_query": "777",
        "text_length": "3",
    }
    previous_search = {
        "text_query": "7654321B",
    }
    assert client.get("records", params=second_search).json()["data"]["total"] == 1
    assert client.get("records", params=previous_search).json()["data"]["total"] == 0

    # 全部文字和频率同时清空后，原始读数和原文保留，文字检索不再命中。
    clear_payload = {
        "reviewed_items": [],
        "reviewed_frequency_hz": None,
    }
    clear_response = client.put("records/cycle-edit", json=clear_payload)
    assert clear_response.status_code == 200
    cleared = clear_response.json()["data"]["record"]
    assert cleared["recognized_lines"] == list(cycle.recognized_lines)
    assert cleared["reviewed_lines"] == []
    assert cleared["reviewed_items"] == []
    assert cleared["original_frequency_hz"] == 133.125
    assert cleared["final_frequency_hz"] is None
    assert cleared["frequency_reviewed"] is True
    assert cleared["reviewed_at"] == before["reviewed_at"]
    cleared_text_search = {
        "text_query": "777",
    }
    status_search = {
        "review_status": expected_status,
    }
    assert client.get("records", params=cleared_text_search).json()["data"]["total"] == 0
    assert client.get("records", params=status_search).json()["data"]["total"] == 1

    # 事后编辑全程不改动已存证据文件。
    for filename in ("keep.jpg", "extra.jpg", FREQUENCY_IMAGE_PATH):
        assert (cycle.evidence_directory / filename).read_bytes() == filename.encode()


def test_post_hoc_edit_frequency_only_preserves_unmodified_reviewed_lines(edit_api):
    client, database = edit_api
    insert_cycle(database, "cycle-freq-only", frequency=133.0, pending=False)

    # 仅改频率时，不无故写入 reviewed_lines。
    payload = {
        "reviewed_frequency_hz": "135.25",
    }
    response = client.put("records/cycle-freq-only", json=payload)
    assert response.status_code == 200
    record = response.json()["data"]["record"]
    assert record["reviewed_lines"] is None
    assert record["reviewed_items"] is None
    assert record["original_frequency_hz"] == 133.0
    assert record["final_frequency_hz"] == 135.25
    assert record["needs_review"] is False
    assert record["reviewed_at"] is None


def test_post_hoc_edit_rejects_invalid_inputs_and_wrong_statuses(edit_api):
    client, database = edit_api
    insert_cycle(database, "cycle-normal", frequency=133.0, pending=False)
    insert_cycle(database, "cycle-pending", frequency=133.0, pending=True)
    before_normal = database.cycle_record_repo.get_record("cycle-normal")
    before_pending = database.cycle_record_repo.get_record("cycle-pending")

    # 缺少修订字段或携带多余字段返回 422。
    extra_field_payload = {
        "reviewed_items": [],
        "extra": 1,
    }
    assert client.put("records/cycle-normal", json={}).status_code == 422
    assert client.put("records/cycle-normal", json=extra_field_payload).status_code == 422

    # 文字非法时连带频率也不会写入。
    bad_text = {
        "reviewed_items": [make_item("3", "A B")],
        "reviewed_frequency_hz": "140",
    }
    assert client.put("records/cycle-normal", json=bad_text).status_code == 400
    assert database.cycle_record_repo.get_record("cycle-normal") == before_normal

    # 频率非法时连带文字也不会写入。
    bad_frequency = {
        "reviewed_items": [make_item("3", "999")],
        "reviewed_frequency_hz": "133.125",
    }
    assert client.put("records/cycle-normal", json=bad_frequency).status_code == 400
    assert database.cycle_record_repo.get_record("cycle-normal") == before_normal

    # 待复核记录返回 409，不存在记录返回 404。
    valid_payload = {
        "reviewed_items": [make_item("3", "999")],
    }
    assert client.put("records/cycle-pending", json=valid_payload).status_code == 409
    assert database.cycle_record_repo.get_record("cycle-pending") == before_pending
    assert client.put("records/missing", json=valid_payload).status_code == 404


def test_post_hoc_edit_uses_unified_database_write_lock(tmp_path: Path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "application:\n  database_path: main.db\n  evidence_directory: evidence\n"
        "camera:\n  mvs_development_directory: sdk\n"
        "frequency:\n  minimum_frequency_hz: 10\n  maximum_frequency_hz: 200\n",
        encoding="utf-8",
    )
    database = Database(AppConfig(**read_configuration_settings(tmp_path)))
    database.initialize()
    try:
        insert_cycle(database, "cycle-lock-edit", frequency=50.0, pending=False)
        service = CycleRecordService(
            database.cycle_record_repo,
            lambda: database,
            configuration_directory=tmp_path,
        )

        # 持有监测写锁期间，事后编辑必须排队等待，释放后写入生效。
        started = threading.Event()
        finished = threading.Event()

        def run_edit() -> None:
            started.set()
            service.update_record(
                "cycle-lock-edit",
                reviewed_items=[make_item("3", "888")],
                frequency_text="66.5",
            )
            finished.set()

        with database._database_write_lock:
            worker = threading.Thread(target=run_edit)
            worker.start()
            assert started.wait(1)
            assert not finished.wait(0.05)
        worker.join(2)

        assert finished.is_set()
        saved = service.get_record("cycle-lock-edit")["record"]
        assert saved["reviewed_lines"] == ("888",)
        assert saved["final_frequency_hz"] == 66.5
        assert saved["original_frequency_hz"] == 50.0
    finally:
        database.close()


def test_backup_search_matches_only_submitted_words_and_categories(edit_api):
    client, database = edit_api
    backups = ("BATCH7654321B", "7654321B", "7654320A")
    insert_cycle(database, "backup-search", backup_lines=backups)

    # 默认范围只查正式文字，备用长文本和编号只能在开启后命中。
    def search(term, *, category=None, include=True, additional=None):
        params = {
            "text_query": term,
        }
        if include:
            params["include_backup_text"] = "true"
        if category:
            params["text_length"] = category
        if additional:
            params["additional_text_conditions"] = json.dumps(additional)
        response = client.get("records", params=params)
        assert response.status_code == 200
        return response.json()["data"]["records"]

    term = " 765 4"
    assert search(term, include=False) == []
    matched = search(term)
    assert matched[0]["matched_backup_lines"] == list(backups)

    # 限定类别后避免标出另一类别中含有相同片段的备用文字。
    serial_hits = list(backups[1:])
    assert search(term, category="8")[0]["matched_backup_lines"] == serial_hits
    assert search("7654 321b", category="8")[0]["matched_backup_lines"] == [backups[1]]
    assert search("7654 321b")[0]["matched_backup_lines"] == list(backups[:2])
    assert search("003", category="3")[0]["matched_backup_lines"] == []
    assert search("", category="8")[0]["matched_backup_lines"] == []
    assert search("765", category="3") == []
    assert search("ba tch", include=False)[0]["matched_backup_lines"] == []
    assert search("ba tch")[0]["matched_backup_lines"] == []

    # 主条件和追加条件分别命中正式和备用文字，所有条件须在同一周期满足。
    additional = [
        {
            "length": "long",
            "text": "atch765",
        },
        {
            "length": "8",
            "text": term,
        },
    ]
    assert search("003", category="3", additional=additional)[0]["matched_backup_lines"] == [backups[0], *serial_hits]
    assert search("003", category="3", additional=additional, include=False) == []
    assert search("999", category="3", additional=additional) == []

    # 同一备用字被不限类别的主条件和附加条件命中时，只提示一次。
    overlap = search(term, additional=[{"length": "8", "text": term}])
    assert overlap[0]["matched_backup_lines"] == matched[0]["matched_backup_lines"]
    assert search("7", category="8")[0]["matched_backup_lines"] == []


def test_backup_hints_cover_only_unmet_conditions_per_record(edit_api):
    _, database = edit_api
    long_backup, serial_backup = "3M5528102A", "7102000A"
    backups = (long_backup, serial_backup)
    insert_cycle(database, "shared-prefix", lines=("3M552B102A", "1234567A"), backup_lines=backups)
    insert_cycle(database, "other-prefix", lines=("BATCH7102000A", "1234567A"), backup_lines=backups)
    service = CycleRecordService(database.cycle_record_repo)

    def search_hits(term, **filters):
        page = service.list_records(text_query=term, include_backup_text=True, **filters)
        return {row["cycle_id"]: row["matched_backup_lines"] for row in page["records"]}

    # 同一前缀在一条记录由正式字满足，在另一条记录需要备用字。
    assert search_hits("3m 552") == {
        "shared-prefix": [],
        "other-prefix": [long_backup],
    }

    # 两个条件各按自己的类别核对，正式长文本里的 102 不能满足 8 位条件。
    expected_hits = {
        "shared-prefix": [serial_backup],
        "other-prefix": [long_backup, serial_backup],
    }
    serial_condition = {
        "length": "8",
        "text": "102",
    }
    long_condition = {
        "length": "long",
        "text": "3M552",
    }
    assert search_hits("3M552", text_length="long", additional_text_conditions=[serial_condition]) == expected_hits
    assert search_hits("102", text_length="8", additional_text_conditions=[long_condition]) == expected_hits

    # 不限位数时正式长文本可以满足整个编号，限定 8 位时仍需备用编号。
    assert search_hits(serial_backup) == {
        "shared-prefix": [serial_backup],
        "other-prefix": [],
    }
    assert search_hits(serial_backup, text_length="8") == {
        "shared-prefix": [serial_backup],
        "other-prefix": [serial_backup],
    }


@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("edit_text", [False, True])
def test_backup_lifetime_on_review_edit_and_delete(edit_api, pending, edit_text):
    client, database = edit_api
    backups = ("BACKUPLONG01", "7654321B")
    cycle = insert_cycle(database, "backup-lifetime", backup_lines=backups, pending=pending)
    month_path = database.cycle_record_repo.find_record_month(cycle.cycle_id)
    path = f"records/{cycle.cycle_id}"

    # 直接读取 FTS5 命中行，检查复核和删除后不存在游离词条。
    def indexed_words(term):
        with closing(sqlite3.connect(month_path)) as connection:
            return connection.execute(
                "SELECT rowid FROM cycle_text_fts WHERE cycle_text_fts MATCH ? ORDER BY rowid",
                (term,),
            ).fetchall()

    original_rows = indexed_words("ACKUP")
    assert len(original_rows) == 1
    payload = {"reviewed_frequency_hz": "144.5"}
    manual_items = [make_item("8", "9999999C")]
    if edit_text:
        payload["reviewed_items"] = manual_items
    if pending:
        payload["selected_image_ids"] = [EvidenceService.build_image_id(cycle.cycle_id, "keep.jpg")]
        response = client.post(f"{path}/review", json=payload)
    else:
        response = client.put(path, json=payload)
    assert response.status_code == 200
    record = client.get(path).json()["data"]["record"]
    assert bool(record["reviewed_at"]) == pending
    assert record["backup_lines"] == ([] if edit_text else list(backups))
    assert record["reviewed_lines"] == (["9999999C"] if edit_text else None)
    assert indexed_words("ACKUP") == ([] if edit_text else original_rows)

    # 重复提交原始周期不重置人工结果，备用文字不同则属于提交冲突。
    database.write_cycle_record(cycle)
    with pytest.raises(CommitIntegrityConflictError):
        database.write_cycle_record(replace(cycle, backup_lines=()))

    # 保存人工文字后，完整备用编号和备用长文本片段都退出检索。
    assert client.put(path, json={"reviewed_items": [make_item("8", "8888888D")]}).status_code == 200
    for category, term in [("8", backups[1]), ("long", "ACKUP")]:
        params = {
            "text_query": term,
            "text_length": category,
            "include_backup_text": True,
        }
        assert client.get("records", params=params).json()["data"]["total"] == 0
    assert indexed_words("8888")
    assert indexed_words("9999") == []
    assert client.get(path).json()["data"]["record"]["backup_lines"] == []

    # 删除周期时同步清理其人工索引及 FTS5 内容。
    with closing(sqlite3.connect(month_path)) as connection, connection:
        connection.execute("DELETE FROM cycle_records WHERE cycle_id = ?", (cycle.cycle_id,))
        connection.execute("INSERT INTO cycle_text_fts(cycle_text_fts, rank) VALUES ('integrity-check', 1)")
    assert indexed_words("8888") == []


@pytest.mark.parametrize("pending", [False, True])
def test_explicit_clear_disables_original_and_backup_text(edit_api, pending):
    client, database = edit_api
    cycle = insert_cycle(database, "clear-all", backup_lines=("BACKUPLONG01",), pending=pending)
    path = f"records/{cycle.cycle_id}"
    payload = {"reviewed_items": []}
    if pending:
        payload["selected_image_ids"] = [EvidenceService.build_image_id(cycle.cycle_id, "keep.jpg")]
        response = client.post(f"{path}/review", json=payload)
    else:
        response = client.put(path, json=payload)
    assert response.status_code == 200

    # 后续只改频率也继续沿用人工清空的结果。
    response = client.put(path, json={"reviewed_frequency_hz": "144"})
    record = response.json()["data"]["record"]
    assert record["reviewed_lines"] == []
    assert record["backup_lines"] == []
    for term in ("BACKUP", "BATCH", "1234567A"):
        response = client.get("records", params={"text_query": term, "include_backup_text": True})
        assert response.json()["data"]["total"] == 0
