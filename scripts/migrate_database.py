"""将旧业务库和异常库安全合并为统一数据库。"""

import argparse
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import tempfile
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.repo.abnormal_event_repo import AbnormalEventRepo


def check_database(database_path: Path) -> None:
    """检查源数据库可读且完整。

    Args:
        database_path: 待读取的 SQLite 文件。

    Returns:
        None  # 数据库检查通过
    """
    if not database_path.is_file():
        raise FileNotFoundError(f"源数据库不存在：{database_path}")
    with closing(sqlite3.connect(database_path, timeout=0.2)) as connection:
        result = connection.execute("PRAGMA integrity_check").fetchone()
        if result != ("ok",):
            raise ValueError(f"数据库完整性检查失败：{database_path}")
        connection.execute("BEGIN IMMEDIATE")
        connection.rollback()


def copy_abnormal_events(target_path: Path, source_path: Path) -> None:
    """把旧异常事件表及其历史记录复制到目标数据库。

    Args:
        target_path: 临时统一数据库路径。
        source_path: 旧异常数据库路径。

    Returns:
        None  # 异常事件已合并
    """
    with closing(sqlite3.connect(target_path)) as target, closing(sqlite3.connect(source_path)) as source:
        with target:
            AbnormalEventRepo.initialize_schema(target)
            source_columns = [row[1] for row in source.execute("PRAGMA table_info(abnormal_events)")]
            if not source_columns:
                return
            target_columns = [row[1] for row in target.execute("PRAGMA table_info(abnormal_events)")]
            shared_columns = [column for column in target_columns if column in source_columns]
            placeholders = ", ".join("?" for _ in shared_columns)
            columns_sql = ", ".join(shared_columns)
            rows = source.execute(
                f"SELECT {columns_sql} FROM abnormal_events ORDER BY abnormal_event_id"
            ).fetchall()
            target.executemany(
                f"INSERT INTO abnormal_events ({columns_sql}) VALUES ({placeholders})", rows
            )
            target.execute(
                "UPDATE sqlite_sequence SET seq = (SELECT COALESCE(MAX(abnormal_event_id), 0) "
                "FROM abnormal_events) WHERE name = 'abnormal_events'"
            )


def migrate_database(source_database: Path, source_recovery: Path, target_database: Path) -> Path:
    """在临时文件中合并两个旧数据库并原子发布目标文件。

    Args:
        source_database: 旧业务数据库路径。
        source_recovery: 旧异常数据库路径。
        target_database: 新统一数据库路径。

    Returns:
        Path  # 已发布的统一数据库路径
    """
    source_database = source_database.resolve(strict=True)
    source_recovery = source_recovery.resolve(strict=True)
    target_database = target_database.resolve()
    if target_database.exists():
        raise FileExistsError(f"迁移目标已存在，拒绝覆盖：{target_database}")
    check_database(source_database)
    check_database(source_recovery)
    target_database.parent.mkdir(parents=True, exist_ok=True)
    temporary_directory = Path(
        tempfile.mkdtemp(prefix="beltvision-migration-", dir=target_database.parent)
    )
    temporary_database = temporary_directory / target_database.name
    temporary_recovery = temporary_directory / "recovery.sqlite3"
    try:
        with closing(sqlite3.connect(source_database)) as source, closing(
            sqlite3.connect(temporary_database)
        ) as target:
            source.backup(target)
        with closing(sqlite3.connect(source_recovery)) as source, closing(
            sqlite3.connect(temporary_recovery)
        ) as normalized:
            source.backup(normalized)
        with closing(sqlite3.connect(temporary_recovery)) as normalized:
            with normalized:
                AbnormalEventRepo.initialize_schema(normalized)
        copy_abnormal_events(temporary_database, temporary_recovery)
        with closing(sqlite3.connect(temporary_database)) as connection:
            if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise ValueError("迁移后数据库完整性检查失败")
            connection.execute("PRAGMA wal_checkpoint(FULL)")
            connection.execute("PRAGMA journal_mode=DELETE")
        shutil.move(str(temporary_database), str(target_database))
        return target_database
    finally:
        shutil.rmtree(temporary_directory, ignore_errors=True)


def main() -> int:
    """解析命令行参数并执行数据库迁移。

    Args:
        无外部参数，参数由命令行解析器读取。

    Returns:
        int  # 成功退出码
    """
    parser = argparse.ArgumentParser(description="合并 BeltVision 两个旧 SQLite 数据库")
    parser.add_argument("--source-database", type=Path, required=True, help="旧业务数据库")
    parser.add_argument("--source-recovery", type=Path, required=True, help="旧异常数据库")
    parser.add_argument("--target", type=Path, required=True, help="统一数据库目标路径")
    arguments = parser.parse_args()
    migrate_database(arguments.source_database, arguments.source_recovery, arguments.target)
    print(f"迁移完成：{arguments.target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
