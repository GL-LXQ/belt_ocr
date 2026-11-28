"""验证历史查询局部索引、机器跳跃查询、总数封顶及 SQLite 并发写优化。"""

import json
import sqlite3
import threading
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.config_util import AppConfig
from src.database import Database, initialize_database_schema
from src.exceptions import MonthSchemaError
from src.repo import cycle_record_repo as cycle_record_repo_module
from src.repo.cycle_record_repo import CycleRecord, CycleRecordRepo, FrequencyRevision
from src.repo.machine_repo import MachineRepo
from src.repo.sqlite_config import (
    SQLITE_BUSY_TIMEOUT_SECONDS,
    SQLITE_CACHE_SIZE_KIB,
    configure_sqlite_connection,
)
from src.service.cycle_record_service import CycleRecordService
from src.service.evidence_service import EvidenceService


def create_database(tmp_path: Path) -> Database:
    """初始化测试数据库并返回统一数据库管理对象。"""
    database_path = tmp_path / "runtime.db"
    initialize_database_schema(database_path)
    config = AppConfig(
        database_path=database_path,
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
    )
    return Database(config)


def insert_cycle_record(
    database: Database,
    cycle_id: str,
    *,
    machine_id: str = "1",
    finish_time: str = "2026-10-11T08:00:00+00:00",
    needs_review: bool = False,
    evidence_directory: Path | None = None,
) -> None:
    """写入一条测试周期记录。"""
    record = CycleRecord(
        machine_id=machine_id,
        cycle_id=cycle_id,
        start_time=finish_time,
        finish_time=finish_time,
        recognized_lines=("BATCH2026A",),
        final_frequency_hz=50.0,
        measurement_frequencies=({"value_hz": 50.0},),
        evidence_directory=evidence_directory or Path(f"evidence/{cycle_id}"),
        needs_review=needs_review,
        review_reason="缺少频率" if needs_review else None,
    )
    database.write_cycle_record(record)


def test_partial_indexes_exist_and_serve_review_status_queries(tmp_path: Path) -> None:
    database = create_database(tmp_path)
    database_path = database.cycle_record_repo.ensure_month_database("2026-10-11T08:00:00+00:00")

    # 确认两个局部索引均已创建，且在旧库升级时也能幂等补齐。
    with closing(sqlite3.connect(database_path)) as connection:
        connection.execute("DROP INDEX idx_cycle_records_pending_finish_cycle")
        connection.execute("DROP INDEX idx_cycle_records_reviewed_finish_cycle")
        connection.commit()
    with closing(sqlite3.connect(database_path)) as connection, connection:
        CycleRecordRepo.initialize_schema(connection)

    with closing(sqlite3.connect(database_path)) as connection:
        index_names = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='cycle_records'"
            )
        }
        assert "idx_cycle_records_pending_finish_cycle" in index_names
        assert "idx_cycle_records_reviewed_finish_cycle" in index_names

        # 检查待复核与已复核的分页、封顶统计和时间范围查询均命中局部索引。
        pending_count_plan = " ".join(
            row[-1]
            for row in connection.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT COUNT(*) FROM ("
                "SELECT 1 FROM cycle_records AS record "
                "WHERE record.needs_review = 1 AND record.reviewed_at IS NULL LIMIT 10001)"
            )
        )
        pending_page_plan = " ".join(
            row[-1]
            for row in connection.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT record.cycle_id FROM cycle_records AS record "
                "WHERE record.needs_review = 1 AND record.reviewed_at IS NULL "
                "AND record.finish_time >= ? AND record.finish_time < ? "
                "ORDER BY record.finish_time DESC, record.cycle_id DESC LIMIT 20 OFFSET 0",
                ("2026-10-01T00:00:00+00:00", "2026-10-12T00:00:00+00:00"),
            )
        )
        reviewed_page_plan = " ".join(
            row[-1]
            for row in connection.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT record.cycle_id FROM cycle_records AS record "
                "WHERE record.needs_review = 1 AND record.reviewed_at IS NOT NULL "
                "ORDER BY record.finish_time DESC, record.cycle_id DESC LIMIT 20 OFFSET 0"
            )
        )

    assert "idx_cycle_records_pending_finish_cycle" in pending_count_plan
    assert "idx_cycle_records_pending_finish_cycle" in pending_page_plan
    assert "idx_cycle_records_reviewed_finish_cycle" in reviewed_page_plan


@pytest.mark.parametrize("has_reviewed_index", [True, False])
def test_pending_evidence_cleanup_scans_reviewed_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_reviewed_index: bool
) -> None:
    database = create_database(tmp_path)
    repository = database.cycle_record_repo
    reviewed_at = "2026-10-11T08:05:00+00:00"
    retained = '["1.jpg"]'
    cases = [
        ("candidate", True, reviewed_at, retained, 1),
        ("normal", False, reviewed_at, retained, 1),
        ("unreviewed", True, None, retained, 1),
        ("cleaned", True, reviewed_at, retained, 0),
        ("old-review", True, reviewed_at, None, 1),
        ("empty-list", True, reviewed_at, "[]", 1),
        ("empty-value", True, reviewed_at, "", 1),
    ]
    for cycle_id, needs_review, *_ in cases:
        insert_cycle_record(database, cycle_id, needs_review=needs_review)
    month_path = repository.list_month_databases()[0]
    with repository.open_month_database(month_path) as connection, connection:
        connection.executemany(
            "UPDATE cycle_records SET reviewed_at = ?, retained_evidence_filenames = ?, "
            "evidence_cleanup_pending = ? WHERE cycle_id = ?",
            [
                (reviewed_at, retained, pending, cycle_id)
                for cycle_id, _, reviewed_at, retained, pending in cases
            ],
        )
        if not has_reviewed_index:
            connection.execute("DROP INDEX idx_cycle_records_reviewed_finish_cycle")

    # 核对真实恢复查询从只读连接取数，并复用可用的已复核索引。
    open_month = repository.open_month_database
    query_plan = []

    @contextmanager
    def trace_month(path, *, read_only=False):
        assert read_only
        with open_month(path, read_only=read_only) as connection:
            statements = []
            connection.set_trace_callback(statements.append)
            yield connection
            connection.set_trace_callback(None)
            for statement in statements:
                query_plan.extend(row[-1] for row in connection.execute("EXPLAIN QUERY PLAN " + statement))

    monkeypatch.setattr(repository, "open_month_database", trace_month)
    assert repository.list_pending_evidence_cleanup(month_path) == ["candidate"]
    if has_reviewed_index:
        assert any("idx_cycle_records_reviewed_finish_cycle" in entry for entry in query_plan)


def test_known_month_cleanup_bypasses_incompatible_month(tmp_path: Path) -> None:
    database = create_database(tmp_path)
    insert_cycle_record(database, "cycle-cleanup", needs_review=True)
    repository = CycleRecordRepo(database.config.database_path)
    month_path = repository.list_month_databases()[0]
    assert repository.complete_review("cycle-cleanup", "2026-10-11T08:05:00+00:00", None, '["1.jpg"]')
    repository = CycleRecordRepo(database.config.database_path)

    # 独立创建较新的旧版月库，恢复可明确定位到兼容月份。
    incompatible_path = repository.month_directory / "2026-11.sqlite3"
    with closing(sqlite3.connect(incompatible_path)) as connection, connection:
        connection.execute("PRAGMA user_version = 2")
    original_bytes = incompatible_path.read_bytes()
    with pytest.raises(MonthSchemaError, match="2026-11.sqlite3"):
        repository.list_pending_evidence_cleanup(incompatible_path)
    with pytest.raises(MonthSchemaError, match="2026-11.sqlite3"):
        repository.get_record("cycle-cleanup")

    assert repository.list_pending_evidence_cleanup(month_path) == ["cycle-cleanup"]
    assert repository.get_record("cycle-cleanup", month_path=month_path)["evidence_cleanup_pending"] == 1
    assert repository.update_evidence_cleanup_status("cycle-cleanup", False, 0, month_path=month_path)
    assert repository.list_pending_evidence_cleanup(month_path) == []
    assert incompatible_path.read_bytes() == original_bytes


def test_list_record_machines_uses_loose_index_scan_and_preserves_semantics(tmp_path: Path) -> None:
    database = create_database(tmp_path)
    repo = CycleRecordRepo(database.config.database_path)
    machine_repo = MachineRepo(database.config.database_path)

    # 空表返回空列表。
    assert repo.list_record_machines() == []

    # 创建两台机器并软删除其中一台，再写入正常、软删除及无主机器的历史记录。
    first_id = str(machine_repo.insert("二号机", "CAM-1", "FREQ-1"))
    second_id = str(machine_repo.insert("一号机", "CAM-2", "FREQ-2"))

    insert_cycle_record(database, "cycle-a", machine_id=first_id, finish_time="2026-10-11T08:00:01+00:00")
    insert_cycle_record(database, "cycle-b", machine_id=first_id, finish_time="2026-10-11T08:00:02+00:00")
    insert_cycle_record(database, "cycle-c", machine_id=second_id, finish_time="2026-10-11T08:00:03+00:00")
    insert_cycle_record(database, "cycle-d", machine_id="legacy-9", finish_time="2026-10-11T08:00:04+00:00")

    machine_repo.soft_delete(int(second_id))

    # 返回所有出现过的机器并按名称与编号稳定排序。
    assert repo.list_record_machines() == [
        {
            "machine_id": "legacy-9",
            "machine_name": "legacy-9",
        },
        {
            "machine_id": second_id,
            "machine_name": "一号机",
        },
        {
            "machine_id": first_id,
            "machine_name": "二号机",
        },
    ]

    # 验证执行计划按机器索引跳跃查找，不扫描全表。
    with closing(sqlite3.connect(repo.find_record_month("cycle-a"))) as connection:
        plan = " ".join(
            row[-1]
            for row in connection.execute(
                "EXPLAIN QUERY PLAN "
                "WITH RECURSIVE historical_machines(machine_id) AS ("
                "SELECT MIN(machine_id) FROM cycle_records "
                "UNION ALL "
                "SELECT ("
                "SELECT MIN(machine_id) FROM cycle_records "
                "WHERE machine_id > historical_machines.machine_id"
                ") FROM historical_machines "
                "WHERE historical_machines.machine_id IS NOT NULL"
                ") SELECT history.machine_id FROM historical_machines AS history "
                "WHERE history.machine_id IS NOT NULL"
            )
        )
    assert "SEARCH cycle_records USING COVERING INDEX idx_cycle_records_machine_finish_cycle" in plan
    assert "SCAN cycle_records" not in plan


def test_record_page_caps_total_and_pagination_at_limit(tmp_path: Path) -> None:
    database = create_database(tmp_path)
    repo = CycleRecordRepo(database.config.database_path)
    service = CycleRecordService(repo, max_total_count=5)

    # 先写入 5 条记录，达到上限时立即标记封顶。
    base_time = datetime(2026, 10, 11, 8, 0, tzinfo=timezone.utc)
    for index in range(5):
        finish_time = (base_time + timedelta(seconds=index)).isoformat()
        insert_cycle_record(database, f"cycle-{index + 1}", finish_time=finish_time)

    exact_limit_page = service.list_records(page=1, page_size=3)
    assert exact_limit_page["total"] == 5
    assert exact_limit_page["total_capped"] is True
    assert exact_limit_page["total_pages"] == 2
    assert [row["cycle_id"] for row in exact_limit_page["records"]] == ["cycle-5", "cycle-4", "cycle-3"]

    # 再写入第 6 条记录，总数封顶为 5 且末页严格截断到前 5 条。
    insert_cycle_record(
        database,
        "cycle-6",
        finish_time=(base_time + timedelta(seconds=5)).isoformat(),
    )
    first_page = service.list_records(page=1, page_size=3)
    second_page = service.list_records(page=2, page_size=3)
    beyond_cap_page = service.list_records(page=3, page_size=3)

    assert first_page["total"] == 5
    assert first_page["total_capped"] is True
    assert first_page["total_pages"] == 2
    assert [row["cycle_id"] for row in first_page["records"]] == ["cycle-6", "cycle-5", "cycle-4"]

    assert second_page["total"] == 5
    assert second_page["total_capped"] is True
    assert [row["cycle_id"] for row in second_page["records"]] == ["cycle-3", "cycle-2"]

    assert beyond_cap_page["total"] == 5
    assert beyond_cap_page["total_capped"] is True
    assert beyond_cap_page["records"] == []


def test_default_ten_thousand_cap_on_large_dataset(tmp_path: Path) -> None:
    database = create_database(tmp_path)
    repo = CycleRecordRepo(database.config.database_path)
    service = CycleRecordService(repo)

    # 在相邻两个月分别写入 5000 和 5005 条记录。
    september = datetime(2026, 9, 15, 12, tzinfo=timezone.utc)
    october = datetime(2026, 10, 15, 12, tzinfo=timezone.utc)
    for base_time, indices in ((september, range(5000)), (october, range(5000, 10_005))):
        month_path = repo.ensure_month_database(base_time.isoformat())
        rows = []
        for index in indices:
            finish_time = (base_time + timedelta(seconds=index)).isoformat()
            rows.append((f"bulk-{index:05d}", "1", finish_time, finish_time, "[]", f"evidence/bulk-{index:05d}"))

        with closing(sqlite3.connect(month_path)) as connection, connection:
            connection.executemany(
                "INSERT INTO cycle_records "
                "(cycle_id, machine_id, start_time, finish_time, recognized_lines, evidence_directory) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )

    # 封顶后的第一页和跨月接缝按完成时间倒序。
    first_page = service.list_records(page=1, page_size=20)
    assert first_page["total"] == 10_000
    assert first_page["total_capped"] is True
    assert first_page["total_pages"] == 500
    assert len(first_page["records"]) == 20

    boundary_page = service.list_records(page=251, page_size=20)
    assert [row["cycle_id"] for row in boundary_page["records"]] == [
        f"bulk-{index:05d}" for index in range(5004, 4984, -1)
    ]

    # 每页 18 条时第 556 页应只返回剩余的 10 条记录（555 * 18 + 10 = 10000）。
    last_page_18 = service.list_records(page=556, page_size=18)
    assert last_page_18["total"] == 10_000
    assert last_page_18["total_capped"] is True
    assert last_page_18["total_pages"] == 556
    assert len(last_page_18["records"]) == 10
    assert last_page_18["records"][-1]["cycle_id"] == "bulk-00005"

    # 越过封顶页码直接返回空列表。
    overflow_page = service.list_records(page=501, page_size=20)
    assert overflow_page["records"] == []
    assert overflow_page["total"] == 10_000
    assert overflow_page["total_capped"] is True


@pytest.mark.parametrize("pending", [True, False])
def test_sqlite_connection_tuning_and_unified_write_lock_for_review(tmp_path: Path, pending: bool) -> None:
    database = create_database(tmp_path)

    # 确认统一连接配置应用了 15 秒锁超时、NORMAL 同步、64MB 缓存和内存临时表。
    with closing(
        sqlite3.connect(database.config.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
    ) as connection:
        configure_sqlite_connection(connection)
        assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 15_000
        assert connection.execute("PRAGMA synchronous").fetchone()[0] == 1
        assert connection.execute("PRAGMA cache_size").fetchone()[0] == SQLITE_CACHE_SIZE_KIB
        assert connection.execute("PRAGMA temp_store").fetchone()[0] == 2

    # 准备一条待复核记录及证据图片。
    evidence_directory = tmp_path / "evidence" / "cycle-lock"
    evidence_directory.mkdir(parents=True)
    (evidence_directory / "1.jpg").write_bytes(b"img-1")
    (evidence_directory / "2.jpg").write_bytes(b"img-2")
    insert_cycle_record(
        database,
        "cycle-lock",
        needs_review=pending,
        evidence_directory=evidence_directory,
    )

    service = CycleRecordService(
        CycleRecordRepo(database.config.database_path),
        database_provider=lambda: database,
    )
    image_id = EvidenceService.build_image_id("cycle-lock", "1.jpg")

    # 持有监测写锁期间，两类人工提交都要等待。
    started = threading.Event()
    finished = threading.Event()
    review_result: dict = {}

    def submit_frequency() -> None:
        started.set()
        if pending:
            review_result.update(service.complete_review("cycle-lock", None, [image_id], frequency_text="133.25"))
        else:
            service.update_frequency("cycle-lock", "133.25")
        finished.set()

    with database._database_write_lock:
        worker = threading.Thread(target=submit_frequency)
        worker.start()
        assert started.wait(1)
        assert not finished.wait(0.05)
    worker.join(2)

    # 解除写锁后读数生效，只有完整复核会清理证据。
    assert finished.is_set()
    if pending:
        assert review_result["retained_count"] == 1
        assert review_result["deleted_count"] == 1
        assert review_result["cleanup_pending"] is False
    saved_record = service.get_record("cycle-lock")["record"]
    assert saved_record["original_frequency_hz"] == 50.0
    assert saved_record["final_frequency_hz"] == saved_record["reviewed_frequency_hz"] == 133.25
    assert bool(saved_record["reviewed_at"]) is pending
    assert saved_record["evidence_cleanup_pending"] is False


@pytest.mark.parametrize("method_name", ["complete_review", "update_evidence_cleanup_status", "update_frequency"])
def test_cycle_record_writes_retry_once_on_sqlite_busy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    method_name: str,
) -> None:
    database = create_database(tmp_path)
    repo = CycleRecordRepo(database.config.database_path)
    insert_cycle_record(database, "cycle-retry", needs_review=True)
    if method_name != "complete_review":
        assert repo.complete_review(
            "cycle-retry",
            "2026-10-11T08:05:00+00:00",
            None,
            json.dumps(["1.jpg"]),
        )

    real_connect = cycle_record_repo_module.sqlite3.connect
    connect_calls = 0

    def connect_once_busy(database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS, **options):
        nonlocal connect_calls
        connect_calls += 1
        if connect_calls == 1:
            raise sqlite3.OperationalError("database is locked")
        return real_connect(database_path, timeout=timeout, **options)

    monkeypatch.setattr(cycle_record_repo_module.sqlite3, "connect", connect_once_busy)
    if method_name == "complete_review":
        updated = repo.complete_review(
            "cycle-retry",
            "2026-10-11T08:05:00+00:00",
            None,
            json.dumps(["1.jpg"]),
        )
    elif method_name == "update_frequency":
        updated = repo.update_frequency("cycle-retry", FrequencyRevision(None))
    else:
        updated = repo.update_evidence_cleanup_status("cycle-retry", False, 0)

    assert updated is True
    # 完成复核前首次定位月库，后续操作复用已定位的周期。
    assert connect_calls == (3 if method_name == "complete_review" else 2)


def test_records_api_exposes_total_capped_field(tmp_path: Path) -> None:
    database = create_database(tmp_path)
    base_time = datetime(2026, 10, 11, 8, 0, tzinfo=timezone.utc)
    for index in range(3):
        insert_cycle_record(
            database,
            f"api-{index}",
            finish_time=(base_time + timedelta(seconds=index)).isoformat(),
        )

    service = CycleRecordService(
        CycleRecordRepo(database.config.database_path),
        max_total_count=2,
    )
    token = "t" * 32
    machine_service = Mock(
        machine_repo=Mock(database_path=database.config.database_path),
        list_machines=Mock(return_value={"machines": []}),
    )
    app = create_app(
        tmp_path,
        token=token,
        machine_service=machine_service,
        cycle_record_service=service,
        abnormal_event_service=Mock(abnormal_event_repo=Mock()),
        configuration_service=Mock(),
    )
    with TestClient(
        app,
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 50000),
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        response = client.get("/api/v1/records")

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["total"] == 2
    assert payload["total_capped"] is True
    assert payload["total_pages"] == 1
    assert len(payload["records"]) == 2


def test_create_app_wires_runtime_database_provider_for_cycle_record_service(tmp_path: Path) -> None:
    configuration_file = tmp_path / "config.yaml"
    database_path = tmp_path / "runtime.db"
    evidence_path = tmp_path / "evidence"
    configuration_file.write_text(
        "application:\n"
        f"  database_path: {database_path.as_posix()}\n"
        f"  evidence_directory: {evidence_path.as_posix()}\n"
        "camera:\n"
        f"  mvs_development_directory: {tmp_path.as_posix()}\n",
        encoding="utf-8",
    )
    app = create_app(tmp_path, token="t" * 32)
    with TestClient(app):
        assert app.state.cycle_record_service.database_provider == app.state.runtime_host.get_runtime_database

