"""验证测量查询索引的新库创建、旧库补齐和重复初始化。"""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from src.repo.measurement_record_repo import MeasurementRecordRepo


EXPECTED_INDEX_COLUMNS = {
    "idx_measurement_records_finish_session": [
        ("finish_time", 1),
        ("session_id", 1),
    ],
    "idx_measurement_records_machine_finish_session": [
        ("machine_id", 0),
        ("finish_time", 1),
        ("session_id", 1),
    ],
}


def assert_measurement_indexes(connection: sqlite3.Connection) -> None:
    """核对两个查询索引的键列、排序方向和非唯一属性。

    Args:
        connection: 已初始化测量表的数据库连接。

    Returns:
        返回示例：
            None  # 两个查询索引的完整定义已核对
    """
    # 核对查询索引数量、非唯一属性和完整索引属性。
    indexes = connection.execute("PRAGMA index_list(measurement_records)").fetchall()
    query_indexes = {index[1]: index for index in indexes if index[3] == "c"}
    assert set(query_indexes) == set(EXPECTED_INDEX_COLUMNS)
    for index_name, expected_columns in EXPECTED_INDEX_COLUMNS.items():
        assert query_indexes[index_name][2] == 0
        assert query_indexes[index_name][4] == 0

        # 只核对显式键列，排除 SQLite 附加的 rowid。
        index_columns = connection.execute(f"PRAGMA index_xinfo({index_name})")
        key_columns = [
            (column[2], column[3]) for column in index_columns if column[5] == 1
        ]
        assert key_columns == expected_columns


@pytest.mark.parametrize(
    ("table_state", "existing_index"),
    [
        ("new", None),
        ("complete", None),
        ("without_review_columns", None),
        ("complete", "idx_measurement_records_finish_session"),
        ("complete", "idx_measurement_records_machine_finish_session"),
        ("without_review_columns", "idx_measurement_records_finish_session"),
        ("without_review_columns", "idx_measurement_records_machine_finish_session"),
    ],
)
def test_initialize_measurement_indexes(
    tmp_path: Path,
    table_state: str,
    existing_index: str | None,
) -> None:
    """验证新旧表和部分索引已存在时可完整初始化并保留原记录。

    Args:
        tmp_path: pytest 提供的临时目录。
        table_state: 新表、完整旧表或缺少人工复核列的旧表。
        existing_index: 预先存在的一个查询索引，None 表示没有查询索引。

    Returns:
        返回示例：
            None  # 索引定义、原记录和关闭重开后的重复初始化均已验证
    """
    # 建立隔离数据库并准备旧表原记录的快照。
    database_path = tmp_path / "measurements.sqlite3"
    original_columns = []
    original_records = []
    with closing(sqlite3.connect(database_path)) as connection, connection:
        if table_state != "new":
            # 按原始生产表结构创建尚未添加查询索引的旧表。
            connection.execute("""
                CREATE TABLE measurement_records (
                    session_id TEXT PRIMARY KEY,
                    machine_id TEXT NOT NULL,
                    start_time TEXT NOT NULL,
                    finish_time TEXT NOT NULL,
                    recognized_lines TEXT NOT NULL,
                    final_frequency_hz REAL,
                    measurement_frequencies TEXT NOT NULL DEFAULT '[]',
                    evidence_directory TEXT NOT NULL,
                    needs_review INTEGER NOT NULL DEFAULT 0,
                    review_reason TEXT
                )
            """)

            # 完整旧表包含两个人工复核字段。
            if table_state == "complete":
                connection.execute(
                    "ALTER TABLE measurement_records ADD COLUMN reviewed_at TEXT"
                )
                connection.execute(
                    "ALTER TABLE measurement_records ADD COLUMN reviewed_lines TEXT"
                )

            # 写入正常、待复核和可保存人工结论的旧记录。
            connection.executemany(
                "INSERT INTO measurement_records "
                "(session_id, machine_id, start_time, finish_time, recognized_lines, "
                "final_frequency_hz, evidence_directory, needs_review, review_reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        f"session-{record_number}",
                        str(record_number % 2),
                        "2026-09-27T08:00:00+00:00",
                        "2026-09-27T08:01:00+00:00",
                        '["原始文字"]',
                        50.0,
                        f"evidence/session-{record_number}",
                        int(record_number > 0),
                        "待确认" if record_number > 0 else None,
                    )
                    for record_number in range(3)
                ],
            )

            # 为完整旧表保存一条已复核记录。
            if table_state == "complete":
                connection.execute(
                    "UPDATE measurement_records SET reviewed_at = ?, "
                    "reviewed_lines = ? WHERE session_id = ?",
                    ("2026-09-27T09:00:00+00:00", '["人工文字"]', "session-2"),
                )

            # 保存全部原字段和原记录供初始化后逐项核对。
            columns = connection.execute("PRAGMA table_info(measurement_records)")
            original_columns = [column[1] for column in columns]
            original_records = connection.execute(
                "SELECT * FROM measurement_records ORDER BY session_id"
            ).fetchall()

        # 模拟只完成一个索引的旧库。
        if existing_index is not None:
            index_columns = ", ".join(
                f"{column_name} {'DESC' if descending else 'ASC'}"
                for column_name, descending in EXPECTED_INDEX_COLUMNS[existing_index]
            )
            connection.execute(
                f"CREATE INDEX {existing_index} "
                f"ON measurement_records ({index_columns})"
            )

    # 关闭旧库连接后初始化，再验证当前连接内的重复初始化。
    with closing(sqlite3.connect(database_path)) as connection, connection:
        MeasurementRecordRepo.create_table(connection)
        assert_measurement_indexes(connection)
        MeasurementRecordRepo.create_table(connection)
        assert_measurement_indexes(connection)

    # 重开连接后再次初始化并核对持久化字段和索引。
    with closing(sqlite3.connect(database_path)) as connection, connection:
        MeasurementRecordRepo.create_table(connection)
        assert_measurement_indexes(connection)
        columns = {
            column[1]
            for column in connection.execute("PRAGMA table_info(measurement_records)")
        }
        assert {"reviewed_at", "reviewed_lines"} <= columns

        # 对比全部原字段，确认索引初始化没有修改旧记录。
        if original_columns:
            saved_records = connection.execute(
                f"SELECT {', '.join(original_columns)} "
                "FROM measurement_records ORDER BY session_id"
            ).fetchall()
            assert saved_records == original_records
        else:
            assert connection.execute(
                "SELECT COUNT(*) FROM measurement_records"
            ).fetchone()[0] == 0

        # 缺少人工复核列的旧记录补列后保持未填写状态。
        if table_state == "without_review_columns":
            review_values = connection.execute(
                "SELECT reviewed_at, reviewed_lines FROM measurement_records"
            ).fetchall()
            assert review_values == [(None, None)] * 3
