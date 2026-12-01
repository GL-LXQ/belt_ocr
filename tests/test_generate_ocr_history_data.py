import json
import random
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from scripts import verify_history_production_filters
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
from src.database import initialize_database_schema
from src.service.cycle_record_service import CycleRecordService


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
    assert query_cases["fixed_8_3_long"]["expected_cycle_ids"] == [
        "T07",
        "T06",
        "T01",
    ]
    assert query_cases["fixed_8_3_long_and_2"]["expected_cycle_ids"] == [
        "T07",
        "T01",
    ]
    assert query_cases["fixed_contains_8_832_and_3_832"]["expected_cycle_ids"] == []
    assert query_cases["fixed_batch_20261017_and_3_832"]["expected_cycle_ids"] == ["T05"]
    assert query_cases["page_combination"]["expected_total"] == 45
    assert len(query_cases["page_combination"]["expected_pages"]) == 3


def test_generate_fixture_writes_queryable_database(tmp_path: Path) -> None:
    output_root = tmp_path / "ocr-history-test"
    result = generate_history_fixture(output_root)
    database_path = Path(result["database_path"])

    repository = CycleRecordRepo(database_path)
    assert repository.get_record_page()["total"] == 410
    with closing(sqlite3.connect(database_path)) as connection:
        assert connection.execute("SELECT capture_fps FROM machine").fetchall() == [(None,)] * 4
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'machine_frame_rate_schedule'"
        ).fetchone() is None
    reviewed_lines = repository.get_record("T07")["reviewed_lines"]
    assert json.loads(reviewed_lines)[0] == {
        "category": "8",
        "text": "2926214C",
    }

    # 直接用生成清单中的条件查询，逐页核对记录顺序和总数。
    manifest = json.loads(Path(result["manifest_path"]).read_text(encoding="utf-8"))
    service = CycleRecordService(repository)
    for case in manifest["query_cases"]:
        expected_pages = case["expected_pages"] if "expected_pages" in case else [case["expected_cycle_ids"]]
        for number, expected_ids in enumerate(expected_pages, start=1):
            page = service.list_records(**case["conditions"], page=number, page_size=20)
            assert [row["cycle_id"] for row in page["records"]] == expected_ids, case["name"]
            assert page["total"] == case.get("expected_total", len(expected_ids)), case["name"]

    clean_history_fixture(output_root)
    assert not output_root.exists()


def test_verify_history_filters_on_monthly_fixture(tmp_path: Path, monkeypatch) -> None:
    # 用独立安装运行现场筛选校验脚本。
    generate_history_fixture(tmp_path)
    monkeypatch.setattr(verify_history_production_filters, "PROJECT_DIRECTORY", tmp_path)
    verify_history_production_filters.verify_history_filters()
    report_path = tmp_path / "runtime" / "history-filter-verification" / "results.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert len(report["results"]) == 17 and report["passed"]

    # 补充前的备份仍可查询，重复校验不再增加周期。
    before = CycleRecordRepo(Path(report["backup_path"]))
    assert before.get_record_page()["total"] == 410
    verify_history_production_filters.verify_history_filters()
    repeated = json.loads(report_path.read_text(encoding="utf-8"))
    assert repeated["added_cycles"] == [] and repeated["after_count"] == 411 and repeated["passed"]


@pytest.fixture
def business_database_path(tmp_path: Path) -> Path:
    """创建包含已有机器和业务记录的开发数据库。"""
    database_path = tmp_path / "business.sqlite3"
    initialize_database_schema(database_path)

    # 写入编号不连续且占用部分测试名称、序列号的已有机器。
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute(
            "INSERT INTO machine "
            "(id, machine_name, camera_serial, frequency_meter_serial, di_channel) "
            "VALUES (9, '皮带机 2', 'CAM-TEST-1', 'FREQ-3', 7)"
        )

    # 保留一条与模拟数据无关的已有业务记录。
    month_path = CycleRecordRepo(database_path).ensure_month_database("2026-10-12T00:01:00+00:00")
    with closing(sqlite3.connect(month_path)) as connection, connection:
        connection.execute(
            "INSERT INTO cycle_records "
            "(cycle_id, machine_id, start_time, finish_time, recognized_lines, "
            "evidence_directory) VALUES (?, ?, ?, ?, ?, ?)",
            (
                "existing-cycle",
                "9",
                "2026-10-12T00:00:00+00:00",
                "2026-10-12T00:01:00+00:00",
                '["EXISTINGTEXT"]',
                str(tmp_path / "existing-evidence"),
            ),
        )
    return database_path


def test_business_import_preserves_existing_records_and_machine_bindings(
    tmp_path: Path,
    business_database_path: Path,
) -> None:
    repository = CycleRecordRepo(business_database_path)
    original_record = repository.get_record("existing-cycle")

    # 向已有数据库追加模拟记录并保留导入前的快照。
    result = generate_history_fixture(
        tmp_path / "output",
        database_path=business_database_path,
        evidence_root=tmp_path / "evidence",
    )
    assert result["record_count"] == 410
    assert result["total_record_count"] == 411
    assert repository.get_record("existing-cycle") == original_record
    with closing(sqlite3.connect(result["backup_path"])) as connection:
        assert connection.execute("SELECT COUNT(*) FROM machine").fetchone()[0] == 1

    assert CycleRecordRepo(Path(result["backup_path"])).get_record_page()["total"] == 1

    # 核对机器编号映射和频率仪序列号使用已有绑定。
    with closing(sqlite3.connect(business_database_path)) as connection:
        channels = connection.execute("SELECT di_channel FROM machine ORDER BY id").fetchall()
        assert channels == [(7,), (None,), (None,), (None,)]
    with closing(sqlite3.connect(repository.find_record_month("T01"))) as connection:
        machine_id, measurement_json = connection.execute(
            "SELECT machine_id, measurement_frequencies "
            "FROM cycle_records WHERE cycle_id = 'T01'"
        ).fetchone()
    assert machine_id == "9"
    assert json.loads(measurement_json)[0]["frequency_meter_serial"] == "FREQ-3"


def test_business_import_rolls_back_machine_and_cycle_changes_on_duplicate(
    tmp_path: Path,
    business_database_path: Path,
) -> None:
    # 将已有周期改为固定验证编号，制造实际编号冲突。
    month_path = CycleRecordRepo(business_database_path).find_record_month("existing-cycle")
    with closing(sqlite3.connect(month_path)) as connection, connection:
        connection.execute(
            "UPDATE cycle_records SET cycle_id = 'T01' WHERE cycle_id = 'existing-cycle'"
        )

    with pytest.raises(sqlite3.IntegrityError):
        generate_history_fixture(tmp_path / "output", database_path=business_database_path)

    # 确认机器和周期记录都回滚，原始数据仍然保留。
    with closing(sqlite3.connect(business_database_path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM machine").fetchone()[0] == 1
    with closing(sqlite3.connect(month_path)) as connection:
        assert connection.execute("SELECT cycle_id FROM cycle_records").fetchall() == [("T01",)]

