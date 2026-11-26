import sqlite3
import threading
import time
from pathlib import Path

import pytest

from src.config_util import AppConfig
from src.database import Database, initialize_database_schema
from src.enums import AbnormalHandlingStatus
from src.repo import abnormal_event_repo
from src.repo.cycle_record_repo import CycleRecord
from src.service.abnormal_event_service import AbnormalEventService


def make_database(tmp_path: Path) -> Database:
    database_path = tmp_path / "runtime.db"
    initialize_database_schema(database_path)
    config = AppConfig(
        database_path=database_path,
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
    )
    return Database(config)


def make_cycle_record(cycle_id: str = "cycle-1") -> CycleRecord:
    return CycleRecord(
        machine_id="machine-1",
        cycle_id=cycle_id,
        start_time="2026-10-11T00:00:00+00:00",
        finish_time="2026-10-11T00:00:01+00:00",
        recognized_lines=("ABC",),
        final_frequency_hz=12.5,
        measurement_frequencies=({"value_hz": 12.5},),
        evidence_directory=Path("evidence/cycle-1"),
        needs_review=False,
        review_reason=None,
    )


def test_cycle_and_abnormal_writes_share_database_write_lock(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    event_id = database.save_abnormal_event(
        "测试异常",
        machine_id="machine-1",
        cycle_id="cycle-1",
    )
    started = threading.Event()
    finished = threading.Event()

    def update_status() -> None:
        started.set()
        database.set_abnormal_event_handling(
            event_id,
            AbnormalHandlingStatus.HANDLED,
            time.time(),
        )
        finished.set()

    database._database_write_lock.acquire()
    worker = threading.Thread(target=update_status)
    worker.start()
    assert started.wait(1)
    assert not finished.wait(0.05)
    database._database_write_lock.release()
    worker.join(1)

    assert finished.is_set()
    assert database.abnormal_event_repo.get_event(event_id)["handling_status"] == "handled"


def test_concurrent_same_cycle_writes_are_idempotent(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    errors: list[Exception] = []

    def write_record() -> None:
        try:
            database.write_cycle_record(make_cycle_record())
        except Exception as error:
            errors.append(error)

    workers = [threading.Thread(target=write_record) for _ in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(2)

    assert errors == []
    with sqlite3.connect(database.cycle_record_repo.find_record_month("cycle-1")) as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM cycle_records WHERE cycle_id = ?",
            ("cycle-1",),
        ).fetchone()[0]
    assert count == 1


def test_abnormal_status_service_uses_current_database_write_entry(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    event_id = database.save_abnormal_event("测试异常", machine_id="machine-1")
    service = AbnormalEventService(
        database.abnormal_event_repo,
        database_provider=lambda: database,
    )

    result = service.set_handling_status(event_id, AbnormalHandlingStatus.HANDLED)

    assert result["event"]["abnormal_event_id"] == event_id
    assert result["event"]["handling_status"] == "handled"


@pytest.mark.parametrize("operation_name", ["insert", "set_handling_status"])
def test_busy_retries_once_with_new_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation_name: str,
) -> None:
    database = make_database(tmp_path)
    event_id = database.save_abnormal_event("原始异常", machine_id="machine-1")
    real_connect = abnormal_event_repo.sqlite3.connect
    connect_calls = 0

    def connect_once_busy(database_path, timeout=3):
        nonlocal connect_calls
        connect_calls += 1
        if connect_calls == 1:
            raise sqlite3.OperationalError("database is locked")
        return real_connect(database_path, timeout=timeout)

    monkeypatch.setattr(abnormal_event_repo.sqlite3, "connect", connect_once_busy)
    if operation_name == "insert":
        result = database.save_abnormal_event("重试异常", machine_id="machine-1")
        assert result != event_id
    else:
        result = database.set_abnormal_event_handling(
            event_id,
            AbnormalHandlingStatus.HANDLED,
            time.time(),
        )
        assert result["handling_status"] == "handled"
    assert connect_calls == 2


def test_non_busy_error_is_not_retried_and_lock_is_released(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = make_database(tmp_path)
    real_connect = abnormal_event_repo.sqlite3.connect
    connect_calls = 0

    def connect_with_failure(database_path, timeout=3):
        nonlocal connect_calls
        connect_calls += 1
        if connect_calls == 1:
            raise sqlite3.OperationalError("disk I/O error")
        return real_connect(database_path, timeout=timeout)

    monkeypatch.setattr(abnormal_event_repo.sqlite3, "connect", connect_with_failure)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        database.save_abnormal_event("失败异常", machine_id="machine-1")
    assert connect_calls == 1

    monkeypatch.setattr(abnormal_event_repo.sqlite3, "connect", real_connect)
    event_id = database.save_abnormal_event("后续异常", machine_id="machine-1")
    assert event_id > 0


def test_external_sqlite_lock_release_allows_status_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = make_database(tmp_path)
    event_id = database.save_abnormal_event("待处理异常", machine_id="machine-1")
    external_connection = sqlite3.connect(database.config.database_path)
    external_connection.execute("BEGIN IMMEDIATE")
    real_connect = abnormal_event_repo.sqlite3.connect

    def connect_with_short_busy_timeout(database_path, timeout=3):
        return real_connect(database_path, timeout=0.01)

    monkeypatch.setattr(abnormal_event_repo.sqlite3, "connect", connect_with_short_busy_timeout)
    worker_error: list[Exception] = []

    def update_status() -> None:
        try:
            database.set_abnormal_event_handling(
                event_id,
                AbnormalHandlingStatus.HANDLED,
                time.time(),
            )
        except Exception as error:
            worker_error.append(error)

    worker = threading.Thread(target=update_status)
    worker.start()
    time.sleep(0.05)
    external_connection.commit()
    external_connection.close()
    worker.join(2)

    assert worker_error == []
    assert database.abnormal_event_repo.get_event(event_id)["handling_status"] == "handled"
