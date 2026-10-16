import json
import random
import sqlite3
from contextlib import closing
from pathlib import Path

from scripts.generate_ocr_history_data import (
    PAGE_BATCH_TEXT,
    PAGE_EIGHT_TEXT,
    PAGE_THREE_TEXT,
    RANDOM_SEED,
    build_fixed_records,
    build_manifest,
    build_production_records,
    clean_history_fixture,
    generate_history_fixture,
)
from src.repo.cycle_record_repo import CycleRecordRepo


def test_fixed_records_keep_original_and_reviewed_texts(tmp_path: Path) -> None:
    records = {record.cycle_id: record for record in build_fixed_records(tmp_path)}

    assert records["T07"].recognized_lines[0] == "2926214D"
    assert records["T07"].reviewed_lines[0] == "2926214C"
    assert records["T08"].recognized_lines[1] == "832"
    assert records["T08"].reviewed_lines[1] == "834"
    assert records["T09"].recognized_lines == ()
    assert records["T09"].needs_review is True
    assert records["T09"].reviewed_at is None


def test_production_records_have_stable_counts_and_page_group(tmp_path: Path) -> None:
    records = build_production_records(
        400,
        tmp_path,
        random.Random(RANDOM_SEED),
    )

    page_records = [record for record in records if record.cycle_id.startswith("PAGE")]
    assert len(records) == 400
    assert len(page_records) == 45
    assert all(
        record.recognized_lines[:3] == (
            PAGE_BATCH_TEXT,
            PAGE_EIGHT_TEXT,
            PAGE_THREE_TEXT,
        )
        for record in page_records
    )
    assert all(record.recognized_lines[3] == "14" for record in page_records)
    assert any("032" in record.recognized_lines for record in records)


def test_stress_mode_adds_three_thousand_production_records(tmp_path: Path) -> None:
    records = build_production_records(
        3400,
        tmp_path,
        random.Random(RANDOM_SEED),
    )

    assert len(records) == 3400
    assert len([record for record in records if record.cycle_id.startswith("PAGE")]) == 45


def test_manifest_lists_fixed_queries_and_page_slices(tmp_path: Path) -> None:
    production_records = build_production_records(
        400,
        tmp_path,
        random.Random(RANDOM_SEED),
    )
    records = production_records + build_fixed_records(tmp_path)

    manifest = build_manifest(tmp_path, "basic", records, 400)
    query_cases = {case["name"]: case for case in manifest["query_cases"]}

    assert manifest["record_count"] == 410
    assert query_cases["fixed_exact_8_3_long"]["expected_cycle_ids"] == [
        "T07",
        "T06",
        "T01",
    ]
    assert query_cases["fixed_exact_8_3_long_and_2"]["expected_cycle_ids"] == [
        "T07",
        "T01",
    ]
    assert query_cases["fixed_contains_8_832_and_3_832"]["expected_cycle_ids"] == []
    assert query_cases["fixed_batch_20261017_and_3_832"]["expected_cycle_ids"] == ["T05"]
    assert query_cases["page_exact_combination"]["expected_total"] == 45
    assert len(query_cases["page_exact_combination"]["expected_pages"]) == 3


def test_generate_fixture_writes_queryable_database(tmp_path: Path) -> None:
    output_root = tmp_path / "ocr-history-test"
    result = generate_history_fixture(output_root)
    database_path = Path(result["database_path"])

    with closing(sqlite3.connect(database_path)) as connection, connection:
        assert connection.execute("SELECT COUNT(*) FROM cycle_records").fetchone()[0] == 410
        reviewed_lines = connection.execute(
            "SELECT reviewed_lines FROM cycle_records WHERE cycle_id = ?",
            ("T07",),
        ).fetchone()[0]
    assert json.loads(reviewed_lines)[0] == "2926214C"

    repository = CycleRecordRepo(database_path)
    page = repository.get_record_page(
        text_query="6868214C",
        text_match_mode="exact",
        text_length="8",
        additional_text_conditions=[("3", "731"), ("long", "BATCHPAGE20261016")],
        limit=20,
    )
    assert page["total"] == 45
    assert len(page["records"]) == 20

    clean_history_fixture(output_root)
    assert not output_root.exists()

