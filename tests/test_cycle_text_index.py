"""验证周期文字普通索引、FTS5 索引、迁移和事务同步。"""

import json
import sqlite3
from pathlib import Path

import pytest

from src.config_util import AppConfig
from src.database import Database
from src.repo.cycle_record_repo import CycleRecord, CycleRecordRepo
from src.repo.machine_repo import MachineRepo
from src.service.cycle_record_service import (
    CycleRecordService,
    CycleReviewAlreadyCompletedError,
)


@pytest.fixture
def text_index_database(
    tmp_path: Path,
) -> tuple[Database, CycleRecordService, Path]:
    """创建使用正式数据库入口的文字索引测试数据库。

    Args:
        tmp_path: pytest 提供的临时目录。

    Returns:
        返回示例：
            (
                Database(...),  # 已初始化业务数据库的数据库对象
                CycleRecordService(...),  # 使用同一数据库的周期记录服务
                Path(".../measurements.sqlite3"),  # 临时业务数据库路径
            )
    """
    # 使用临时配置初始化机器表、周期记录表和文字索引表。
    config = AppConfig(
        database_path=tmp_path / "measurements.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
    )
    database = Database(config)
    database.initialize_result_database()
    service = CycleRecordService(CycleRecordRepo(config.database_path))
    return database, service, config.database_path


def build_cycle_record(
    database_path: Path,
    cycle_id: str,
    machine_id: str,
    finish_time: str,
    recognized_lines: tuple[str, ...],
    needs_review: bool = False,
) -> CycleRecord:
    """构造文字索引测试使用的周期记录。

    Args:
        database_path: 测试业务数据库路径。
        cycle_id: 周期编号。
        machine_id: 机器编号。
        finish_time: 周期结束时间。
        recognized_lines: 正式 OCR 文字。
        needs_review: 是否需要人工复核。

    Returns:
        CycleRecord(...)  # 已填写测试所需字段的周期记录
    """
    return CycleRecord(
        machine_id=machine_id,
        cycle_id=cycle_id,
        start_time=finish_time,
        finish_time=finish_time,
        recognized_lines=recognized_lines,
        final_frequency_hz=50.0,
        measurement_frequencies=(),
        evidence_directory=database_path.parent / "evidence" / cycle_id,
        needs_review=needs_review,
        review_reason="测试待复核" if needs_review else None,
    )


def list_cycle_ids(
    service: CycleRecordService,
    text_query: str,
    text_match_mode: str,
    text_length: int | None = None,
) -> tuple[str, ...]:
    """查询文字并返回按历史排序的周期编号。

    Args:
        service: 周期记录查询服务。
        text_query: 查询文字。
        text_match_mode: contains 或 exact 匹配方式。
        text_length: 查询文字行的完整长度。

    Returns:
        ("cycle-2", "cycle-1")  # 当前查询命中的周期编号
    """
    result = service.list_records(
        text_query=text_query,
        text_match_mode=text_match_mode,
        text_length=text_length,
    )
    return tuple(record["cycle_id"] for record in result["records"])


@pytest.fixture
def records_with_all_text_lengths(
    text_index_database: tuple[Database, CycleRecordService, Path],
) -> tuple[Database, CycleRecordService, Path]:
    """写入包含 20、8、3、2 位文字的周期记录。

    Args:
        text_index_database: 已初始化的文字索引测试数据库。

    Returns:
        (Database(...), CycleRecordService(...), Path(...))  # 已写入测试数据的对象
    """
    database, service, database_path = text_index_database
    records = (
        build_cycle_record(
            database_path,
            "length-cycle-1",
            "1",
            "2026-01-01T00:01:00+00:00",
            ("ABCDEFGHIJKLMNOPQRST", "2926215C", "003", "12"),
        ),
        build_cycle_record(
            database_path,
            "length-cycle-2",
            "1",
            "2026-01-01T00:02:00+00:00",
            ("ABCDEFGHIJKLMNOPQRST", "2926215C", "003", "12"),
        ),
        build_cycle_record(
            database_path,
            "length-cycle-3",
            "2",
            "2026-01-01T00:03:00+00:00",
            ("UVWXYZABCDEFGHIJKLMN", "87654321", "004", "99"),
        ),
    )
    for record in records:
        database.write_cycle_record(record)
    return database, service, database_path


@pytest.mark.parametrize(
    ("text_query", "text_length", "expected_cycle_ids"),
    [
        ("ABCDEFGHIJKLMNOPQRST", 20, ("length-cycle-2", "length-cycle-1")),
        ("2926215C", 8, ("length-cycle-2", "length-cycle-1")),
        ("003", 3, ("length-cycle-2", "length-cycle-1")),
        ("12", 2, ("length-cycle-2", "length-cycle-1")),
        ("87654321", 8, ("length-cycle-3",)),
        ("292621", 8, ()),
        ("2926215C", 3, ()),
    ],
)
def test_exact_text_matches_each_supported_length(
    records_with_all_text_lengths: tuple[Database, CycleRecordService, Path],
    text_query: str,
    text_length: int,
    expected_cycle_ids: tuple[str, ...],
) -> None:
    """验证不同位数的完整文字匹配和位数筛选。

    Args:
        records_with_all_text_lengths: 包含各支持文字位数的测试记录。
        text_query: 完整文字或不完整文字查询值。
        text_length: 查询文字位数。
        expected_cycle_ids: 预期命中的周期编号。

    Returns:
        None  # 断言完整匹配结果
    """
    _, service, _ = records_with_all_text_lengths
    assert list_cycle_ids(service, text_query, "exact", text_length) == expected_cycle_ids


def test_exact_text_does_not_match_an_incomplete_line(
    records_with_all_text_lengths: tuple[Database, CycleRecordService, Path],
) -> None:
    """验证完整匹配不会把文字片段当作完整文字。

    Args:
        records_with_all_text_lengths: 包含完整文字的测试记录。

    Returns:
        None  # 断言不完整查询没有命中周期
    """
    _, service, _ = records_with_all_text_lengths
    assert list_cycle_ids(service, "2926", "exact") == ()


@pytest.fixture
def records_with_contains_text(
    text_index_database: tuple[Database, CycleRecordService, Path],
) -> tuple[Database, CycleRecordService, Path]:
    """写入覆盖文字位置、特殊字符和同周期多行命中的周期记录。

    Args:
        text_index_database: 已初始化的文字索引测试数据库。

    Returns:
        (Database(...), CycleRecordService(...), Path(...))  # 已写入测试数据的对象
    """
    database, service, database_path = text_index_database
    records = (
        build_cycle_record(
            database_path,
            "contains-cycle-1",
            "1",
            "2026-01-01T00:01:00+00:00",
            ("STARTABCEND", "MID12345TAIL", "XYZTAIL", "A%B", "A"),
        ),
        build_cycle_record(
            database_path,
            "contains-cycle-2",
            "1",
            "2026-01-01T00:02:00+00:00",
            ("NOISE", "XABY", "A", "Z"),
        ),
        build_cycle_record(
            database_path,
            "contains-cycle-3",
            "2",
            "2026-01-01T00:03:00+00:00",
            ("NOHIT",),
        ),
    )
    for record in records:
        database.write_cycle_record(record)
    return database, service, database_path


@pytest.mark.parametrize(
    ("text_query", "expected_cycle_ids"),
    [
        ("A", ("contains-cycle-2", "contains-cycle-1")),
        ("AB", ("contains-cycle-2", "contains-cycle-1")),
        ("ABC", ("contains-cycle-1",)),
        ("123", ("contains-cycle-1",)),
        ("TAIL", ("contains-cycle-1",)),
        ("END", ("contains-cycle-1",)),
        ("XABY", ("contains-cycle-2",)),
        ("a%b", ("contains-cycle-1",)),
    ],
)
def test_contains_text_matches_literal_substrings_without_duplicate_cycles(
    records_with_contains_text: tuple[Database, CycleRecordService, Path],
    text_query: str,
    expected_cycle_ids: tuple[str, ...],
) -> None:
    """验证不同长度的字面包含匹配及周期去重。

    Args:
        records_with_contains_text: 包含不同文字位置和多行命中的测试记录。
        text_query: 包含匹配查询值。
        expected_cycle_ids: 预期命中的周期编号。

    Returns:
        None  # 断言包含匹配结果和周期总数
    """
    _, service, _ = records_with_contains_text
    result = service.list_records(text_query=text_query, text_match_mode="contains")
    assert tuple(record["cycle_id"] for record in result["records"]) == expected_cycle_ids
    assert result["total"] == len(expected_cycle_ids)


def test_text_query_combines_date_machine_status_length_and_pagination(
    text_index_database: tuple[Database, CycleRecordService, Path],
) -> None:
    """验证文字与时间、机器、复核状态、位数和分页同时筛选。

    Args:
        text_index_database: 已初始化的文字索引测试数据库。

    Returns:
        None  # 断言组合筛选的结果和总数
    """
    database, service, database_path = text_index_database
    records = (
        build_cycle_record(
            database_path,
            "filters-before-start",
            "1",
            "2026-01-01T23:59:59+00:00",
            ("2926215C",),
            True,
        ),
        build_cycle_record(
            database_path,
            "filters-in-range-1",
            "1",
            "2026-01-02T00:00:00+00:00",
            ("2926215C", "ABC"),
            True,
        ),
        build_cycle_record(
            database_path,
            "filters-in-range-2",
            "1",
            "2026-01-02T01:00:00+00:00",
            ("2926215C", "ABC"),
            True,
        ),
        build_cycle_record(
            database_path,
            "filters-at-end",
            "1",
            "2026-01-03T00:00:00+00:00",
            ("2926215C", "ABC"),
            True,
        ),
        build_cycle_record(
            database_path,
            "filters-other-machine",
            "2",
            "2026-01-02T02:00:00+00:00",
            ("2926215C", "ABC"),
            True,
        ),
        build_cycle_record(
            database_path,
            "filters-reviewed",
            "1",
            "2026-01-02T03:00:00+00:00",
            ("2926215C", "ABC"),
            True,
        ),
    )
    for record in records:
        database.write_cycle_record(record)
    service.complete_review("filters-reviewed")

    repository = service.cycle_record_repo
    first_page = repository.get_record_page(
        "pending",
        "1",
        limit=1,
        offset=0,
        start_finish_time="2026-01-02T00:00:00+00:00",
        end_finish_time="2026-01-03T00:00:00+00:00",
        text_query="2926215C",
        text_match_mode="contains",
        text_length=8,
    )
    second_page = repository.get_record_page(
        "pending",
        "1",
        limit=1,
        offset=1,
        start_finish_time="2026-01-02T00:00:00+00:00",
        end_finish_time="2026-01-03T00:00:00+00:00",
        text_query="2926215C",
        text_match_mode="contains",
        text_length=8,
    )

    assert first_page["total"] == 2
    assert second_page["total"] == 2
    assert [record["cycle_id"] for record in first_page["records"]] == [
        "filters-in-range-2"
    ]
    assert [record["cycle_id"] for record in second_page["records"]] == [
        "filters-in-range-1"
    ]

    reviewed_result = repository.get_record_page(
        "reviewed",
        "1",
        text_query="2926215C",
        text_match_mode="exact",
        text_length=8,
    )
    assert reviewed_result["total"] == 1
    assert reviewed_result["records"][0]["cycle_id"] == "filters-reviewed"


def test_manual_review_replaces_index_and_preserves_original_text(
    text_index_database: tuple[Database, CycleRecordService, Path],
) -> None:
    """验证人工修改、确认原文和重复复核的索引结果。

    Args:
        text_index_database: 已初始化的文字索引测试数据库。

    Returns:
        None  # 断言人工复核前后的索引和原始文字
    """
    database, service, database_path = text_index_database
    editable_record = build_cycle_record(
        database_path,
        "review-edit",
        "1",
        "2026-01-01T00:01:00+00:00",
        ("ORIGINAL",),
        True,
    )
    confirmed_record = build_cycle_record(
        database_path,
        "review-confirm",
        "1",
        "2026-01-01T00:02:00+00:00",
        ("KEEPORIGINAL",),
        True,
    )
    database.write_cycle_record(editable_record)
    database.write_cycle_record(confirmed_record)

    assert list_cycle_ids(service, "ORIGINAL", "exact") == ("review-edit",)
    service.complete_review("review-edit", "new belt\nNEW BELT")
    assert list_cycle_ids(service, "NEWBELT", "exact") == ("review-edit",)
    assert list_cycle_ids(service, "ORIGINAL", "exact") == ()

    edited_record = service.get_record("review-edit")["record"]
    assert edited_record["recognized_lines"] == ("ORIGINAL",)
    assert edited_record["reviewed_lines"] == ("NEWBELT", "NEWBELT")

    with pytest.raises(CycleReviewAlreadyCompletedError):
        service.complete_review("review-edit", "OTHER")
    assert list_cycle_ids(service, "NEWBELT", "exact") == ("review-edit",)

    service.complete_review("review-confirm")
    assert list_cycle_ids(service, "KEEPORIGINAL", "exact") == ("review-confirm",)
    confirmed = service.get_record("review-confirm")["record"]
    assert confirmed["recognized_lines"] == ("KEEPORIGINAL",)
    assert confirmed["reviewed_lines"] is None
    with pytest.raises(CycleReviewAlreadyCompletedError):
        service.complete_review("review-confirm")


def test_cycle_delete_removes_plain_and_fts_text_index_rows(
    text_index_database: tuple[Database, CycleRecordService, Path],
) -> None:
    """验证删除周期记录时普通文字索引和 FTS5 结果一起删除。

    Args:
        text_index_database: 已初始化的文字索引测试数据库。

    Returns:
        None  # 断言普通索引和 FTS5 索引均已删除
    """
    database, service, database_path = text_index_database
    database.write_cycle_record(
        build_cycle_record(
            database_path,
            "delete-cycle",
            "1",
            "2026-01-01T00:01:00+00:00",
            ("DELETE-ME",),
        )
    )
    connection = sqlite3.connect(database_path)
    try:
        connection.execute("DELETE FROM cycle_records WHERE cycle_id = ?", ("delete-cycle",))
        connection.commit()
        assert connection.execute(
            "SELECT COUNT(*) FROM cycle_text_index WHERE cycle_id = ?",
            ("delete-cycle",),
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM cycle_text_fts WHERE cycle_text_fts MATCH ?",
            ('"DELETE-ME"',),
        ).fetchone()[0] == 0
    finally:
        connection.close()
    assert list_cycle_ids(service, "DELETE-ME", "exact") == ()


def test_historical_records_migrate_to_deduplicated_effective_text_index(
    tmp_path: Path,
) -> None:
    """验证历史记录迁移优先使用人工文字且重复初始化保持幂等。

    Args:
        tmp_path: pytest 提供的临时目录。

    Returns:
        None  # 断言历史文字迁移、去重和重复初始化结果
    """
    database_path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(database_path) as connection:
        MachineRepo.create_table(connection)
        connection.execute("""
            CREATE TABLE cycle_records (
                cycle_id TEXT PRIMARY KEY,
                machine_id TEXT NOT NULL,
                start_time TEXT NOT NULL,
                finish_time TEXT NOT NULL,
                recognized_lines TEXT NOT NULL,
                final_frequency_hz REAL,
                measurement_frequencies TEXT NOT NULL DEFAULT '[]',
                evidence_directory TEXT NOT NULL,
                needs_review INTEGER NOT NULL DEFAULT 0,
                review_reason TEXT,
                reviewed_at TEXT,
                reviewed_lines TEXT
            )
        """)
        connection.executemany(
            "INSERT INTO cycle_records (cycle_id, machine_id, start_time, finish_time, "
            "recognized_lines, evidence_directory, reviewed_lines) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "migrated-reviewed",
                    "1",
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:01:00+00:00",
                    json.dumps(["OLD", "2926215C"]),
                    str(tmp_path / "reviewed"),
                    json.dumps(["REVIEWED", "REVIEWED", "003"]),
                ),
                (
                    "migrated-recognized",
                    "1",
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:02:00+00:00",
                    json.dumps(["2926215C", "2926216C", "2926216C", "003"]),
                    str(tmp_path / "recognized"),
                    None,
                ),
            ],
        )
        CycleRecordRepo.initialize_schema(connection)
        connection.commit()

        migrated_rows = connection.execute(
            "SELECT cycle_id, text_length, text_value FROM cycle_text_index "
            "ORDER BY cycle_id, text_value"
        ).fetchall()
        assert migrated_rows == [
            ("migrated-recognized", 3, "003"),
            ("migrated-recognized", 8, "2926215C"),
            ("migrated-recognized", 8, "2926216C"),
            ("migrated-reviewed", 3, "003"),
            ("migrated-reviewed", 8, "REVIEWED"),
        ]
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1

        CycleRecordRepo.initialize_schema(connection)
        connection.commit()
        assert connection.execute("SELECT COUNT(*) FROM cycle_text_index").fetchone()[0] == 5

    service = CycleRecordService(CycleRecordRepo(database_path))
    assert list_cycle_ids(service, "OLD", "exact") == ()
    assert list_cycle_ids(service, "REVIEWED", "exact") == ("migrated-reviewed",)
    assert list_cycle_ids(service, "2621", "contains") == ("migrated-recognized",)


def test_cycle_write_failure_rolls_back_record_plain_index_and_fts(
    text_index_database: tuple[Database, CycleRecordService, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证周期写入异常时周期记录、普通索引和 FTS5 结果一起回滚。

    Args:
        text_index_database: 已初始化的文字索引测试数据库。
        monkeypatch: pytest 提供的临时方法替换工具。

    Returns:
        None  # 断言事务失败后各相关表均未留下数据
    """
    database, _, database_path = text_index_database
    record = build_cycle_record(
        database_path,
        "rollback-cycle",
        "1",
        "2026-01-01T00:01:00+00:00",
        ("ROLLBACK",),
    )
    original_insert = CycleRecordRepo.insert_or_verify_record

    def insert_then_fail(
        connection: sqlite3.Connection,
        cycle_id: str,
        record_values: tuple[str | int | float | None, ...],
    ) -> bool:
        """先执行真实周期插入，再模拟事务后续步骤失败。

        Args:
            connection: 当前周期写入事务的数据库连接。
            cycle_id: 本次写入的周期编号。
            record_values: 周期记录数据库列值。

        Returns:
            bool  # 真实插入函数返回值，执行后会抛出测试异常
        """
        original_insert(connection, cycle_id, record_values)
        raise RuntimeError("测试写入失败")

    monkeypatch.setattr(CycleRecordRepo, "insert_or_verify_record", insert_then_fail)
    with pytest.raises(RuntimeError, match="测试写入失败"):
        database.write_cycle_record(record)

    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM cycle_records WHERE cycle_id = ?",
            ("rollback-cycle",),
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM cycle_text_index WHERE cycle_id = ?",
            ("rollback-cycle",),
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM cycle_text_fts WHERE cycle_text_fts MATCH ?",
            ('"ROLLBACK"',),
        ).fetchone()[0] == 0


@pytest.mark.xfail(
    strict=True,
    reason="当前生产逻辑在 cycle_text_fts 缺失后重建时未先执行 FTS5 rebuild",
)
def test_reinitialize_recovers_when_fts_table_is_missing(tmp_path: Path) -> None:
    """验证普通文字索引存在但 FTS5 表缺失时可以恢复初始化。

    Args:
        tmp_path: pytest 提供的临时目录。

    Returns:
        None  # 断言重新初始化后 FTS5 可以查询已有文字
    """
    database_path = tmp_path / "missing-fts.sqlite3"
    with sqlite3.connect(database_path) as connection:
        CycleRecordRepo.initialize_schema(connection)
        connection.execute(
            "INSERT INTO cycle_records (cycle_id, machine_id, start_time, finish_time, "
            "recognized_lines, evidence_directory) VALUES (?, ?, ?, ?, ?, ?)",
            (
                "missing-fts-cycle",
                "1",
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:01:00+00:00",
                json.dumps(["RECOVER-ME"]),
                str(tmp_path / "evidence"),
            ),
        )
        connection.commit()
        connection.execute("DROP TABLE cycle_text_fts")
        connection.commit()

        CycleRecordRepo.initialize_schema(connection)
        connection.commit()
        assert connection.execute(
            "SELECT COUNT(*) FROM cycle_text_fts WHERE cycle_text_fts MATCH ?",
            ('"RECOVER-ME"',),
        ).fetchone()[0] == 1
