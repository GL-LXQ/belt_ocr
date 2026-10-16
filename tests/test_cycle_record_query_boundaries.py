import json
import sqlite3
from contextlib import closing
from pathlib import Path

from src.database import initialize_database_schema
from src.repo.cycle_record_repo import CycleRecordRepo


def create_query_boundary_repository(tmp_path: Path) -> CycleRecordRepo:
    database_path = tmp_path / "query-boundaries.sqlite3"
    initialize_database_schema(database_path)
    records = [
        (
            "date-before",
            "1",
            "2026-10-15T23:59:59+00:00",
            ["PAGE", "WRONG"],
            0,
            None,
            None,
        ),
        (
            "date-start",
            "1",
            "2026-10-16T00:00:00+00:00",
            ["PAGE", "PENDING"],
            1,
            None,
            None,
        ),
        (
            "date-end",
            "2",
            "2026-10-16T23:59:59+00:00",
            ["WRONG", "REVIEWED"],
            1,
            "2026-10-16T23:59:59+00:00",
            ["FINAL"],
        ),
        (
            "date-next",
            "2",
            "2026-10-17T00:00:00+00:00",
            ["PAGE", "NEXT"],
            0,
            None,
            None,
        ),
    ]
    with closing(sqlite3.connect(database_path)) as connection, connection:
        for cycle_id, machine_id, finish_time, lines, needs_review, reviewed_at, reviewed_lines in records:
            connection.execute(
                "INSERT INTO cycle_records ("
                "cycle_id, machine_id, start_time, finish_time, recognized_lines, "
                "final_frequency_hz, evidence_directory, measurement_frequencies, "
                "needs_review, reviewed_at, reviewed_lines"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    cycle_id,
                    machine_id,
                    finish_time,
                    finish_time,
                    json.dumps(lines),
                    50.0,
                    str(tmp_path / cycle_id),
                    "[]",
                    needs_review,
                    reviewed_at,
                    json.dumps(reviewed_lines) if reviewed_lines is not None else None,
                ),
            )
    return CycleRecordRepo(database_path)


def get_cycle_ids(repository: CycleRecordRepo, **filters: object) -> list[str]:
    page = repository.get_record_page(limit=20, **filters)
    return [record["cycle_id"] for record in page["records"]]


def test_finish_time_range_is_inclusive_at_start_and_exclusive_at_end(tmp_path: Path) -> None:
    repository = create_query_boundary_repository(tmp_path)

    page = repository.get_record_page(
        start_finish_time="2026-10-16T00:00:00+00:00",
        end_finish_time="2026-10-17T00:00:00+00:00",
        limit=20,
    )

    assert page["total"] == 2
    assert [record["cycle_id"] for record in page["records"]] == ["date-end", "date-start"]


def test_review_status_distinguishes_normal_pending_and_reviewed_records(tmp_path: Path) -> None:
    repository = create_query_boundary_repository(tmp_path)

    assert get_cycle_ids(repository, review_status="normal") == ["date-next", "date-before"]
    assert get_cycle_ids(repository, review_status="pending") == ["date-start"]
    assert get_cycle_ids(repository, review_status="reviewed") == ["date-end"]


def test_reviewed_lines_replace_original_lines_in_text_index(tmp_path: Path) -> None:
    repository = create_query_boundary_repository(tmp_path)

    assert get_cycle_ids(
        repository,
        text_query="FINAL",
        text_match_mode="exact",
        text_length=5,
    ) == ["date-end"]
    assert get_cycle_ids(
        repository,
        text_query="WRONG",
        text_match_mode="exact",
    ) == ["date-before"]

