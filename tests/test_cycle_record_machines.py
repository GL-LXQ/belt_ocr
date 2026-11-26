import json
import sqlite3
from contextlib import closing
from pathlib import Path

from src.database import initialize_database_schema
from src.repo.cycle_record_repo import CycleRecordRepo


def create_machine_repository(tmp_path: Path) -> CycleRecordRepo:
    database_path = tmp_path / "database.sqlite3"
    initialize_database_schema(database_path)
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.executemany(
            "INSERT INTO machine (id, machine_name, camera_serial, frequency_meter_serial, is_deleted) "
            "VALUES (?, ?, ?, ?, ?)",
            [(1, "乙号机", "camera-1", "meter-1", 0), (2, "甲号机", "camera-2", "meter-2", 1)],
        )
    finish_time = "2026-10-16T12:00:00+00:00"
    month_path = CycleRecordRepo(database_path).ensure_month_database(finish_time)
    with closing(sqlite3.connect(month_path)) as connection, connection:
        records = [("cycle-1", "1"), ("cycle-2", "1"), ("cycle-3", "2"), ("cycle-4", "missing")]
        connection.executemany(
            "INSERT INTO cycle_records (cycle_id, machine_id, start_time, finish_time, recognized_lines, "
            "final_frequency_hz, measurement_frequencies, evidence_directory, machine_name) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(cycle_id, machine_id, finish_time, finish_time, json.dumps([]), 50.0, "[]", cycle_id,
               "原甲号机" if machine_id == "2" else None)
             for cycle_id, machine_id in records],
        )
    return CycleRecordRepo(database_path)


def test_list_record_machines_deduplicates_records_and_keeps_missing_machines(tmp_path: Path) -> None:
    repository = create_machine_repository(tmp_path)

    assert repository.list_record_machines() == [
        {"machine_id": "missing", "machine_name": "missing"},
        {"machine_id": "1", "machine_name": "乙号机"},
        {"machine_id": "2", "machine_name": "原甲号机"},
    ]
