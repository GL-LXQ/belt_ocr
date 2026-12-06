"""验证模型建议、历史检索与人工结案之间的边界。"""

import asyncio
from datetime import datetime, timedelta, timezone
from threading import Event
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.config_util import AppConfig
from src.database import Database, initialize_database_schema
from src.evidence_storage import FREQUENCY_IMAGE_PATH
from src.repo.cycle_record_repo import CycleRecord
from src.repo.sqlite_config import DATABASE_WRITE_LOCK
from src.service import model_review_service
from src.service.cycle_record_service import CycleRecordService
from src.service.evidence_service import EvidenceService
from src.service.model_review_service import ModelReviewService
from test_review_evidence_selection import create_review_client


@pytest.fixture
def archive(tmp_path):
    """建一个包含日常采集写入路径的独立验收库。"""
    config = AppConfig(
        database_path=tmp_path / "database.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
    )
    initialize_database_schema(config.database_path)
    database = Database(config)
    records = CycleRecordService(database.cycle_record_repo, database_provider=lambda: database)
    return database, records, ModelReviewService(records)


def add_cycle(
    database, cycle_id, *, finish_time=None, recognized_lines=(), reason="未识别出有效文字",
    final_frequency_hz=None, filenames=("1.jpg", "2.jpg"), frequency_image=False,
):
    """按生产写入格式准备证据和待复核周期。"""
    finish_time = finish_time or (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    directory = database.config.evidence_directory / cycle_id
    directory.mkdir(parents=True)
    for filename in filenames:
        (directory / filename).write_bytes(b"belt frame")
    if frequency_image:
        path = directory / FREQUENCY_IMAGE_PATH
        path.parent.mkdir()
        path.write_bytes(b"frequency frame")
    record = CycleRecord(
        machine_id="1", cycle_id=cycle_id, start_time=finish_time, finish_time=finish_time,
        recognized_lines=recognized_lines, final_frequency_hz=final_frequency_hz, measurement_frequencies=(),
        evidence_directory=directory, needs_review=reason is not None, review_reason=reason,
        frequency_image_path=FREQUENCY_IMAGE_PATH if frequency_image else None,
    )
    database.write_cycle_record(record)
    return record


@pytest.mark.asyncio
async def test_mock_results_and_search_only_change_after_human_confirmation(archive):
    database, records, reviews = archive
    record = add_cycle(database, "blank-ocr", frequency_image=True)
    record_day = datetime.fromisoformat(record.finish_time).astimezone().date()
    summary_now = datetime.fromisoformat(record.finish_time) + timedelta(seconds=1)
    assert records.list_records(review_status="pending")["total"] == 1
    assert records.get_daily_summary(record_day)["pending_review_count"] == 1
    assert records.get_overview_summary("today", now=summary_now)["today_pending_review_count"] == 1
    assert await reviews.review_cycle(record.cycle_id, Event()) == "succeeded"
    current = records.get_record(record.cycle_id)["record"]
    assert current["reviewed_lines"] is None and current["reviewed_at"] is None
    assert current["model_review_suggestion"]["items"] == [{"category": "long", "text": "MOCK00001"}]
    assert (record.evidence_directory / "2.jpg").is_file()
    assert records.list_records(review_status="pending")["total"] == 0
    assert records.list_records(review_status="model_reviewed")["total"] == 1
    assert records.get_daily_summary(record_day)["pending_review_count"] == 0
    assert records.get_overview_summary("today", now=summary_now)["today_pending_review_count"] == 0
    assert records.list_records(text_query="MOCK00001")["total"] == 0

    preview = reviews.confirmation_preview([record.cycle_id])
    assert preview["retained_count"] == preview["delete_count"] == 1
    assert preview["missing_eight_count"] == preview["missing_frequency_count"] == 1
    result, = reviews.confirm(preview["entries"])["entries"]
    assert result["status"] == "succeeded" and result["deleted_count"] == 1
    current = records.get_record(record.cycle_id)["record"]
    assert current["reviewed_items"] == [{"category": "long", "text": "MOCK00001"}]
    assert current["model_review_suggestion"] is current["model_review_error"] is None
    assert current["final_frequency_hz"] is None and not current["frequency_reviewed"]
    assert records.list_records(text_query="MOCK00001")["total"] == 1
    assert records.list_records(review_status="model_reviewed")["total"] == 0
    assert (record.evidence_directory / FREQUENCY_IMAGE_PATH).is_file()


@pytest.mark.asyncio
async def test_failed_rerun_is_not_an_auto_candidate_and_new_revision_is_unique(archive):
    database, records, reviews = archive
    record = add_cycle(database, "rerun", recognized_lines=("1234567A",), filenames=("1.jpg",))
    assert record.cycle_id in reviews.list_candidates()
    assert await reviews.review_cycle(record.cycle_id, Event()) == "succeeded"
    before = reviews.confirmation_preview([record.cycle_id])
    assert before["missing_eight_count"] == 0

    (record.evidence_directory / "1.jpg").unlink()
    assert await reviews.review_cycle(record.cycle_id, Event()) == "failed"
    failed = records.get_record(record.cycle_id)["record"]
    assert failed["model_review_suggestion"] is None
    assert "没有可读取" in failed["model_review_error"]
    assert records.list_records(review_status="pending")["total"] == 1
    assert records.list_records(review_status="model_reviewed")["total"] == 0
    assert record.cycle_id not in reviews.list_candidates()

    (record.evidence_directory / "1.jpg").write_bytes(b"belt")
    assert await reviews.review_cycle(record.cycle_id, Event(), automatic=True) == "skipped"
    assert await reviews.review_cycle(record.cycle_id, Event()) == "succeeded"
    assert reviews.confirmation_preview([record.cycle_id])["entries"] != before["entries"]
    stale, = reviews.confirm(before["entries"])["entries"]
    assert stale["status"] == "skipped" and "变化" in stale["reason"]
    assert records.get_record(record.cycle_id)["record"]["reviewed_at"] is None


def test_auto_candidate_scan_uses_ocr_reasons_and_finish_range(archive):
    database, _, reviews = archive
    now = datetime.now(timezone.utc)
    for cycle_id, days, reason in (
        ("too-old", 31, "初筛无合格图片"),
        ("older", 10, "无法确定文字方向"),
        ("newer", 1, "缺少 8位；相机采集中途断帧；缺少频率"),
        ("capture-gap", 1, "相机采集中途断帧"),
        ("capture-gap-and-frequency", 1, "相机采集中途断帧；缺少频率"),
        ("frequency", 1, "缺少频率"),
        ("unknown", 1, "历史原因"),
        ("normal", 1, None),
    ):
        add_cycle(database, cycle_id, finish_time=(now - timedelta(days=days)).isoformat(), reason=reason)
    assert reviews.list_candidates() == ["newer", "older"]
    cancelled = Event()
    cancelled.set()
    assert reviews.list_candidates(cancelled) == []


@pytest.mark.parametrize("submission", ["single", "batch"])
def test_model_review_http_start_confirm_and_search(archive, tmp_path, submission):
    database, _, _ = archive
    cycle = add_cycle(database, "http-cycle")
    (tmp_path / "config.yaml").write_text(
        "application:\n  database_path: database.sqlite3\n  evidence_directory: evidence\n"
        "camera:\n  mvs_development_directory: .\n",
        encoding="utf-8",
    )
    token = "r" * 32
    app = create_app(tmp_path, token=token)
    with TestClient(
        app, base_url="http://127.0.0.1/api/v1/", client=("127.0.0.1", 50001),
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        selection = {"cycle_ids": [cycle.cycle_id]}
        started = client.post("model-review/start", json=selection)
        assert started.status_code == 200
        job = started.json()["data"]["model_review"]
        assert job["status"] == "running" and job["total"] == 1
        deadline = monotonic() + 5
        while job["status"] != "idle" and monotonic() < deadline:
            sleep(0.02)
            job = client.get("state").json()["data"]["model_review"]
        assert job["status"] == "idle" and job["succeeded"] == 1

        pending = client.get("records", params={"review_status": "model_reviewed"}).json()["data"]
        assert pending["total"] == 1
        suggestion = pending["records"][0]["model_review_suggestion"]
        assert (cycle.evidence_directory / "2.jpg").is_file()
        if submission == "single":
            # 原有单条接口接收人工确认的文字和不透明图片编号。
            image_id = EvidenceService.build_image_id(cycle.cycle_id, suggestion["retained_filenames"][0])
            response = client.post(f"records/{cycle.cycle_id}/review", json={
                "reviewed_items": suggestion["items"], "selected_image_ids": [image_id],
            })
            assert response.status_code == 200
            assert response.json()["data"]["deleted_count"] == 1
        else:
            preview = client.post("model-review/confirmation-preview", json=selection)
            assert preview.status_code == 200
            entries = preview.json()["data"]["entries"]
            assert entries[0]["revision"] == suggestion["revision"]
            confirmed = client.post("model-review/confirm", json={"entries": entries})
            assert confirmed.status_code == 200
            assert confirmed.json()["data"]["entries"][0]["deleted_count"] == 1
        assert not (cycle.evidence_directory / "2.jpg").exists()
        search = client.get("records", params={"text_query": "MOCK00001"}).json()["data"]
        assert search["records"][0]["reviewed_items"] == [{"category": "long", "text": "MOCK00001"}]


@pytest.mark.asyncio
async def test_pending_inference_after_human_completion_is_discarded(archive, monkeypatch):
    database, records, reviews = archive
    record = add_cycle(database, "race")
    entered, proceed = asyncio.Event(), asyncio.Event()

    async def pause_inference(_record, _files, _cancel_event):
        entered.set()
        await proceed.wait()
        return {
            "items": [{"category": "8", "text": "1234567A"}],
            "retained_filenames": ["1.jpg"],
            "model_id": "mock",
        }

    monkeypatch.setattr(model_review_service, "suggest_model_review", pause_inference)
    running = asyncio.create_task(reviews.review_cycle(record.cycle_id, Event()))
    await asyncio.wait_for(entered.wait(), timeout=2)
    image_id = EvidenceService.build_image_id(record.cycle_id, "1.jpg")
    records.complete_review(record.cycle_id, selected_image_ids=[image_id])
    proceed.set()
    assert await running == "skipped"
    current = records.get_record(record.cycle_id)["record"]
    assert current["reviewed_at"] is not None
    assert current["model_review_suggestion"] is current["model_review_error"] is None


@pytest.mark.asyncio
async def test_cancel_during_rerun_keeps_the_original_suggestion(archive, monkeypatch):
    database, records, reviews = archive
    record = add_cycle(database, "cancelled")
    assert await reviews.review_cycle(record.cycle_id, Event()) == "succeeded"
    saved = records.get_record(record.cycle_id)["record"]["model_review_suggestion"]
    entered = asyncio.Event()

    async def wait_for_cancel(_record, _files, _cancel_event):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(model_review_service, "suggest_model_review", wait_for_cancel)
    cancel_event = Event()
    running = asyncio.create_task(reviews.review_cycle(record.cycle_id, cancel_event))
    await asyncio.wait_for(entered.wait(), timeout=2)
    cancel_event.set()
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert records.get_record(record.cycle_id)["record"]["model_review_suggestion"] == saved


@pytest.mark.asyncio
async def test_cancel_while_waiting_for_database_write_leaves_record_untouched(archive, monkeypatch):
    database, records, reviews = archive
    record = add_cycle(database, "waiting")
    save_result = reviews._save_result
    entered = asyncio.Event()
    loop = asyncio.get_running_loop()

    def wait_for_write_lock(*arguments):
        loop.call_soon_threadsafe(entered.set)
        return save_result(*arguments)

    monkeypatch.setattr(reviews, "_save_result", wait_for_write_lock)
    cancel_event = Event()
    with DATABASE_WRITE_LOCK:
        running = asyncio.create_task(reviews.review_cycle(record.cycle_id, cancel_event))
        await asyncio.wait_for(entered.wait(), timeout=2)
        cancel_event.set()
        assert await asyncio.wait_for(running, timeout=2) == "cancelled"
    current = records.get_record(record.cycle_id)["record"]
    assert current["model_review_suggestion"] is current["model_review_error"] is None


@pytest.mark.asyncio
async def test_confirm_is_independent_and_checks_revision_at_update(archive, monkeypatch):
    database, records, reviews = archive
    old = add_cycle(database, "changing")
    gone = add_cycle(database, "missing")
    accepts = add_cycle(database, "accepts", final_frequency_hz=12.5)
    for record in (old, gone, accepts):
        assert await reviews.review_cycle(record.cycle_id, Event()) == "succeeded"
    preview = reviews.confirmation_preview([old.cycle_id, gone.cycle_id, accepts.cycle_id])
    (gone.evidence_directory / "1.jpg").unlink()
    validate = EvidenceService.validate_selected_images

    def rewrite_after_validation(evidence, cycle_id, image_ids):
        names = validate(evidence, cycle_id, image_ids)
        if cycle_id == old.cycle_id:
            # 模拟在读取通过之后、条件更新之前已有模型写回抢先完成。
            repo = database.cycle_record_repo
            with DATABASE_WRITE_LOCK:
                data = repo.get_record(cycle_id)["model_review_suggestion"]
                new_suggestion = data.replace(preview["entries"][0]["revision"], "new")
                assert repo.save_model_review(cycle_id, new_suggestion, None, Event())
        return names

    monkeypatch.setattr(EvidenceService, "validate_selected_images", rewrite_after_validation)
    outcomes = reviews.confirm(preview["entries"])["entries"]
    assert [outcome["status"] for outcome in outcomes] == ["skipped", "failed", "succeeded"]
    assert (old.evidence_directory / "2.jpg").is_file()
    assert (gone.evidence_directory / "2.jpg").is_file()
    assert not (accepts.evidence_directory / "2.jpg").exists()
    assert records.get_record(accepts.cycle_id)["record"]["final_frequency_hz"] == 12.5


@pytest.mark.asyncio
async def test_batch_confirmation_separates_cleanup_pending_from_commit_failure(archive, monkeypatch):
    database, records, reviews = archive
    record = add_cycle(database, "cleanup")
    assert await reviews.review_cycle(record.cycle_id, Event()) == "succeeded"
    preview = reviews.confirmation_preview([record.cycle_id])

    # 模拟未留存图的删除失败，人工结案和留图清单仍已提交。
    def fail_delete(_evidence, paths):
        return 0, [(path, PermissionError("locked")) for path in paths], False

    monkeypatch.setattr(EvidenceService, "_delete_evidence_files", fail_delete)
    outcome, = reviews.confirm(preview["entries"])["entries"]
    assert outcome["status"] == "succeeded"
    assert outcome["cleanup_pending"] and outcome["cleanup_failed_count"] == 1
    current = records.get_record(record.cycle_id)["record"]
    assert current["reviewed_at"] is not None and current["retained_evidence_filenames"] == ["1.jpg"]


@pytest.mark.asyncio
async def test_cross_month_filter_and_evidence_sort_only_apply_to_matching_revision(archive):
    database, records, reviews = archive
    jan = add_cycle(database, "jan", finish_time="2026-01-16T12:00:00+00:00")
    feb = add_cycle(database, "feb", finish_time="2026-02-16T12:00:00+00:00", filenames=("1.jpg", "2.jpg", "3.jpg"))
    database.write_cycle_record(feb)  # 按新版本再次接收一致的采集写入。
    for record in (jan, feb):
        # 首个文件打不开有效内容，模型推荐后面的首张可读图。
        (record.evidence_directory / "1.jpg").write_bytes(b"")
        assert await reviews.review_cycle(record.cycle_id, Event()) == "succeeded"
    assert [
        records.list_records(review_status="model_reviewed", page=page, page_size=1)["records"][0]["cycle_id"]
        for page in (1, 2)
    ] == ["feb", "jan"]
    revision = records.get_record("feb")["record"]["model_review_suggestion"]["revision"]
    client = create_review_client(records)
    path = "/api/v1/records/feb/evidence?page_size=1"
    matching = client.get(path + f"&suggestion_revision={revision}").json()["data"]
    stale = client.get(path + "&suggestion_revision=old").json()["data"]
    assert matching["images"][0]["filename"] == "2.jpg"
    assert matching["recommended_image_ids"] == [matching["images"][0]["image_id"]]
    assert matching["suggestion_revision"] == revision
    assert stale["images"][0]["filename"] == "1.jpg"
    assert stale["recommended_image_ids"] == [] and stale["suggestion_revision"] is None
