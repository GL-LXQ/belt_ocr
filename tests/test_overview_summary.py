"""验证三工位总览的只读聚合、周期边界和最新记录定位。"""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.database import initialize_database_schema
from src.repo.cycle_record_repo import CycleRecord, CycleRecordRepo
from src.repo.machine_repo import MachineRepo
from src.repo.sqlite_config import DATABASE_WRITE_LOCK
from src.service.cycle_record_service import CycleRecordService


@pytest.fixture
def service(tmp_path):
    path = tmp_path / "main.sqlite3"
    initialize_database_schema(path)
    return CycleRecordService(CycleRecordRepo(path))


def add_machine(service, name="一号机", enabled=True):
    return MachineRepo(service.cycle_record_repo.database_path).insert(name, "CAM" + name, "HZ" + name, enabled)


def add_record(service, machine_id, cycle_id, local_time, hz=None, *, needs_review=False, review_reason=None):
    repo = service.cycle_record_repo
    instant = datetime.fromisoformat(local_time).astimezone(timezone.utc).isoformat()
    record = CycleRecord(str(machine_id), cycle_id, instant, instant, ("1234567A", "02"), hz, (),
                         repo.database_path.parent, needs_review, review_reason)
    path = repo.ensure_month_database(instant)
    with repo.open_month_database(path) as connection, connection:
        repo.insert_or_verify_record(connection, cycle_id, repo.serialize_record_values(record))


@pytest.mark.parametrize(("period", "size", "current"), [("today", 24, 15), ("week", 7, 3), ("month", 29, 28)])
def test_empty_windows_keep_three_slots_and_future_null(service, period, size, current):
    summary = service.get_overview_summary(period, datetime(2024, 2, 29, 15, 56))
    assert summary["line"]["current_counts"] == [0] * (current + 1) + [None] * (size - current - 1)
    assert summary["line"]["previous_counts"] == [0] * (31 if period == "month" else size)
    assert [slot["machine_id"] for slot in summary["slots"]] == [None, None, None]
    assert summary["line"]["latest_record"] is None
    assert summary["line"]["change_percent"] is None
    assert not service.cycle_record_repo.month_directory.exists()


def test_today_uses_local_midnight_and_rolling_windows_across_year(service):
    machine_id = add_machine(service)
    times = [
        ("prior-cutoff", "2025-12-31T00:06:00"),
        ("prior-after", "2025-12-31T00:06:00.000001"),
        ("before-hour", "2025-12-31T23:05:59.999999"),
        ("hour-edge", "2025-12-31T23:06:00"),
        ("ten-edge", "2025-12-31T23:56:00"),
        ("midnight", "2026-01-01T00:00:00"),
        ("now", "2026-01-01T00:06:00"),
        ("future", "2026-01-01T00:06:00.000001"),
    ]
    for cycle_id, moment in times:
        add_record(service, machine_id, cycle_id, moment)
    summary = service.get_overview_summary("today", datetime(2026, 1, 1, 0, 6))
    counts = summary["line"]
    assert counts["total"] == 2
    assert counts["current_counts"] == [2] + [None] * 23
    assert counts["previous_total"] == 1
    assert counts["previous_counts"][0] == 2 and counts["previous_counts"][23] == 3
    assert counts["change_percent"] == 100
    assert (counts["recent_ten"], counts["recent_hour"]) == (3, 4)
    assert counts["latest_record"]["cycle_id"] == "now"
    assert counts["latest_record"]["recognized_lines"] == ["1234567A", "02"]
    assert counts["latest_record"]["final_frequency_hz"] is None


def test_week_compares_same_weekday_and_time_but_returns_full_previous_week(service):
    machine_id = add_machine(service)
    for cycle_id, moment in [
        ("prev-mon", "2025-12-22T00:00"), ("cutoff", "2025-12-25T15:56"),
        ("later", "2025-12-25T15:57"), ("sunday", "2025-12-28T23:59"),
        ("this-mon", "2025-12-29T05:00"), ("this-thu", "2026-01-01T15:55"),
    ]:
        add_record(service, machine_id, cycle_id, moment)
    summary = service.get_overview_summary("week", datetime(2026, 1, 1, 15, 56))
    assert summary["current_buckets"][0] == "2025-12-29"
    assert summary["current_buckets"][-1] == "2026-01-04"
    assert summary["elapsed_days"] == 4
    assert summary["line"]["previous_total"] == 2
    assert summary["line"]["previous_counts"] == [1, 0, 0, 2, 0, 0, 1]
    assert summary["line"]["current_counts"] == [1, 0, 0, 1, None, None, None]
    assert summary["line"]["change_percent"] == 0


def test_missing_current_month_keeps_last_hour_and_latest_record(service):
    machine_id = add_machine(service)
    add_record(service, machine_id, "last-night", "2025-12-31T23:58")
    summary = service.get_overview_summary("today", datetime(2026, 1, 1, 0, 4))
    assert summary["line"]["current_counts"] == [0] + [None] * 23
    assert summary["line"]["previous_counts"][23] == 1
    assert summary["line"]["previous_total"] == 0
    assert summary["line"]["recent_hour"] == summary["line"]["recent_ten"] == 1
    assert summary["line"]["latest_record"]["cycle_id"] == "last-night"
    assert not (service.cycle_record_repo.month_directory / "2026-01.sqlite3").exists()


@pytest.mark.parametrize(("year", "days"), [(2024, 29), (2025, 28)])
def test_shorter_previous_month_clamps_when_day_exceeds_its_last_day(service, year, days):
    machine_id = add_machine(service)
    add_record(service, machine_id, "morning", f"{year}-02-{days}T08:00")
    add_record(service, machine_id, "evening", f"{year}-02-{days}T23:59:59.999999")
    same_day = service.get_overview_summary("month", datetime(year, 3, days, 12))
    overflow = service.get_overview_summary("month", datetime(year, 3, 31, 12))
    assert same_day["line"]["previous_total"] == 1
    assert overflow["line"]["previous_total"] == 2
    assert len(overflow["line"]["previous_counts"]) == days
    assert overflow["line"]["previous_counts"][-1] == 2
    assert overflow["line"]["change_percent"] == -100


def test_only_mapped_machines_contribute_and_disabled_history_counts(service):
    ids = [add_machine(service, str(index), enabled=index != 2) for index in range(5)]
    MachineRepo(service.cycle_record_repo.database_path).soft_delete(ids[0])
    for index, machine_id in enumerate(ids):
        for number in range(index + 1):
            add_record(service, machine_id, f"{index}-{number}", f"2026-04-02T14:0{index}", hz=36.2)
    summary = service.get_overview_summary("today", datetime(2026, 4, 2, 16))
    assert [slot["machine_id"] for slot in summary["slots"]] == ids[1:4]
    assert [slot["total"] for slot in summary["slots"]] == [2, 3, 4]
    assert summary["slots"][1]["enabled"] is False
    assert summary["line"]["total"] == summary["line"]["current_counts"][14] == 9
    assert summary["line"]["latest_record"] == summary["slots"][2]["latest_record"]
    assert summary["line"]["latest_record"]["cycle_id"] == "3-3"
    assert summary["line"]["latest_record"]["final_frequency_hz"] == 36.2


def test_latest_reuses_month_reads_and_seeks_only_missing_machines(service, monkeypatch):
    machine_ids = [add_machine(service, str(index), enabled=index != 2) for index in range(3)]
    for machine_id, month in zip(machine_ids, ("2026-04", "2026-03", "2025-12"), strict=True):
        add_record(service, machine_id, month, month + "-01T12:00")
    # 该月只包含已找到的机台，更旧的无关月库不应在三机找齐后被打开。
    add_record(service, machine_ids[0], "middle", "2026-01-05T12:00")
    add_record(service, machine_ids[0], "too-old", "2025-11-01T12:00")
    repo = service.cycle_record_repo
    open_month = repo.open_month_database
    queries = {}

    @contextmanager
    def trace_month(path, *, read_only):
        assert read_only and path.stem not in queries
        with open_month(path, read_only=True) as connection:
            queries[path.stem] = []
            connection.set_trace_callback(queries[path.stem].append)
            yield connection

    monkeypatch.setattr(repo, "open_month_database", trace_month)
    summary = service.get_overview_summary("month", datetime(2026, 4, 15))
    assert list(queries) == ["2026-04", "2026-03", "2026-01", "2025-12"]
    assert sum("GROUP BY machine_id" in sql for month in queries.values() for sql in month) == 2
    for month, count in zip(queries.values(), (3, 2, 1, 1), strict=True):
        assert sum("LIMIT 1" in sql for sql in month) == count
    assert summary["slots"][2]["total"] == 0
    assert summary["slots"][2]["latest_record"]["cycle_id"] == "2025-12"
    assert summary["line"]["latest_record"] == summary["slots"][0]["latest_record"]

    with open_month(repo.month_directory / "2026-04.sqlite3", read_only=True) as connection:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("DELETE FROM cycle_records")
        plan = connection.execute(
            "EXPLAIN QUERY PLAN SELECT cycle_id FROM cycle_records WHERE machine_id = ? AND finish_time < ? "
            "ORDER BY finish_time DESC, cycle_id DESC LIMIT 1", ("1", "2027"),
        )
        assert any("idx_cycle_records_machine_finish_cycle" in row[-1] for row in plan)


def test_summary_reads_committed_snapshot_during_production_write(service):
    machine_id = add_machine(service)
    add_record(service, machine_id, "published", "2026-04-02T08:00", hz=42.5)
    repo = service.cycle_record_repo
    with ThreadPoolExecutor(max_workers=1) as workers:
        with DATABASE_WRITE_LOCK, repo.open_month_database(repo.month_directory / "2026-04.sqlite3") as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE cycle_records SET final_frequency_hz = 51 WHERE cycle_id = 'published'")
            query = workers.submit(service.get_overview_summary, "today", datetime(2026, 4, 2, 12))
            counts = query.result(timeout=3)["line"]
            assert counts["total"] == 1
            assert counts["latest_record"]["final_frequency_hz"] == 42.5


def test_latest_lookup_stops_at_damaged_month(service, caplog):
    recent = add_machine(service, "甲")
    older = add_machine(service, "乙")
    add_record(service, recent, "current", "2026-04-15T09:00", needs_review=True)
    add_record(service, older, "too-old", "2026-01-02T09:00")
    (service.cycle_record_repo.month_directory / "2026-02.sqlite3").write_bytes(b"damaged month")

    now = datetime(2026, 4, 15, 12)
    summary = service.get_overview_summary("today", now)
    assert summary["line"]["total"] == summary["today_pending_review_count"] == 1
    assert summary["slots"][0]["latest_record"]["cycle_id"] == "current"
    assert summary["slots"][1]["latest_record"] is None
    assert "2026-02.sqlite3" in caplog.text

    # 同一坏库一旦参与上期统计，必须终止请求。
    with pytest.raises(sqlite3.DatabaseError):
        service.get_overview_summary("month", datetime(2026, 3, 15))


@pytest.mark.parametrize(
    "failure",
    [OSError("disk I/O"), sqlite3.SQLITE_IOERR_READ, sqlite3.SQLITE_BUSY,
     sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_READONLY_CANTLOCK],
)
def test_latest_lookup_reports_external_read_failure(service, monkeypatch, caplog, failure):
    machine_id = add_machine(service)
    add_record(service, machine_id, "unreadable", "2026-01-02T09:00")
    if isinstance(failure, int):
        error = sqlite3.OperationalError("read failed")
        error.sqlite_errorcode = failure
    else:
        error = failure

    def fail_read(*args, **kwargs):
        raise error

    monkeypatch.setattr(service.cycle_record_repo, "open_month_database", fail_read)
    summary = service.get_overview_summary("today", datetime(2026, 4, 15))
    assert summary["slots"][0]["latest_record"] is None
    assert "2026-01.sqlite3" in caplog.text


def test_latest_lookup_propagates_sql_errors(service):
    machine_id = add_machine(service)
    add_record(service, machine_id, "old", "2026-01-02T09:00")
    repo = service.cycle_record_repo
    with repo.open_month_database(repo.month_directory / "2026-01.sqlite3") as connection:
        connection.execute("ALTER TABLE cycle_records RENAME COLUMN recognized_lines TO other_lines")

    with pytest.raises(sqlite3.OperationalError, match="no such column") as failure:
        service.get_overview_summary("today", datetime(2026, 4, 15))
    assert failure.value.sqlite_errorcode == sqlite3.SQLITE_ERROR


def test_broken_today_pending_month_without_registered_machines(service):
    repo = service.cycle_record_repo
    repo.month_directory.mkdir()
    (repo.month_directory / "2026-04.sqlite3").write_bytes(b"damaged month")
    with pytest.raises(sqlite3.DatabaseError):
        service.get_overview_summary("today", datetime(2026, 4, 15))


def test_overview_api_validates_period_and_preserves_month_version_check(service, tmp_path):
    token = "c" * 32
    app = create_app(tmp_path, token=token)
    app.state.cycle_record_service = service
    client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000),
                        headers={"Authorization": f"Bearer {token}"})
    add_machine(service)
    for period in ("today", "week", "month"):
        response = client.get("/api/v1/overview", params={"period": period})
        assert response.status_code == 200
        assert response.json()["data"]["period"] == period
        assert response.json()["data"]["slots"][0]["latest_record"] is None
    assert client.get("/api/v1/overview?period=year").status_code == 422
    repo = service.cycle_record_repo
    repo.month_directory.mkdir()
    with sqlite3.connect(repo.month_directory / "2000-01.sqlite3") as connection:
        connection.execute("PRAGMA user_version = 2")
    assert client.get("/api/v1/overview").status_code == 409


def test_overview_latest_record_includes_review_fields_and_today_pending_count(service):
    import json

    machine_a = add_machine(service, "一号机")
    machine_b = add_machine(service, "二号机")
    machine_c = add_machine(service, "三号机")

    # 昨日待复核不计入今日待复核，今日待复核计入，已复核不计入。
    add_record(service, machine_a, "yesterday-pending", "2026-04-01T23:50", needs_review=True, review_reason="缺少频率")
    add_record(service, machine_a, "today-reviewed", "2026-04-02T09:00", hz=118.5, needs_review=True, review_reason="缺少 8位")
    add_record(service, machine_b, "today-pending", "2026-04-02T10:00", hz=None, needs_review=True, review_reason="缺少频率")
    add_record(service, machine_c, "today-cleared", "2026-04-02T11:00", hz=120.0, needs_review=False)

    repo = service.cycle_record_repo
    reviewed_payload = json.dumps([
        {"category": "long", "text": "REVISED-MODEL"},
        {"category": "8", "text": "8765432B"},
        {"category": "3", "text": "321"},
        {"category": "2", "text": "99"},
    ], ensure_ascii=False)
    assert repo.complete_review("today-reviewed", "2026-04-02T01:30:00+00:00", reviewed_payload, "[]")
    service.update_frequency("today-cleared", "")
    assert repo.update_record("today-cleared", reviewed_lines="[]")

    summary = service.get_overview_summary("week", datetime(2026, 4, 2, 12, 0))
    assert summary["today_pending_review_count"] == 1

    latest_a = summary["slots"][0]["latest_record"]
    assert latest_a["reviewed_lines"] == ["REVISED-MODEL", "8765432B", "321", "99"]
    assert latest_a["reviewed_items"][0] == {"category": "long", "text": "REVISED-MODEL"}
    assert latest_a["needs_review"] is True
    assert latest_a["reviewed_at"] == "2026-04-02T01:30:00+00:00"

    latest_b = summary["slots"][1]["latest_record"]
    assert latest_b["reviewed_lines"] is None
    assert latest_b["reviewed_items"] is None
    assert latest_b["needs_review"] is True
    assert latest_b["reviewed_at"] is None
    assert latest_b["model_reviewed"] is False

    latest_c = summary["slots"][2]["latest_record"]
    assert latest_c["reviewed_lines"] == []
    assert latest_c["reviewed_items"] == []
    assert latest_c["needs_review"] is False
    assert latest_c["reviewed_at"] is None
    assert latest_c["model_reviewed"] is False
    assert latest_c["final_frequency_hz"] is None

    # 待复核记录写入模型预审建议后，总览单机标记与今日待复核计数同步排除。
    from threading import Event

    suggestion = json.dumps({"revision": "rev-1", "model_id": "mock", "items": []}, ensure_ascii=False)
    assert repo.save_model_review("today-pending", suggestion, None, Event())
    after_model = service.get_overview_summary("week", datetime(2026, 4, 2, 12, 0))
    assert after_model["today_pending_review_count"] == 0
    assert after_model["slots"][1]["latest_record"]["model_reviewed"] is True
