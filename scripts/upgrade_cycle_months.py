"""停机后将本地验收用的 v3 周期月库逐月升级为 v4。"""

import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.exceptions import MonthSchemaError
from src.repo.cycle_record_repo import CycleRecordRepo
from src.repo.sqlite_config import DATABASE_WRITE_LOCK, SQLITE_BUSY_TIMEOUT_SECONDS


def upgrade_cycle_month(month_path: Path) -> bool:
    """在独立事务中追加预审字段和索引。返回是否升级了该月。"""
    target = month_path.resolve().as_uri() + "?mode=rw"
    with DATABASE_WRITE_LOCK, closing(
        sqlite3.connect(target, timeout=SQLITE_BUSY_TIMEOUT_SECONDS, uri=True)
    ) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version == CycleRecordRepo.TEXT_INDEX_SCHEMA_VERSION:
            return False
        if version != 3:
            raise MonthSchemaError(f"月库 {month_path.name} 的版本为 {version}，仅支持从 v3 升级。")

        # 保留原有业务行和文字索引，仅追加预审数据。
        connection.execute("ALTER TABLE cycle_records ADD COLUMN model_review_suggestion TEXT")
        connection.execute(
            "ALTER TABLE cycle_records ADD COLUMN model_review_error TEXT "
            + CycleRecordRepo.MODEL_REVIEW_CONSTRAINT
        )
        CycleRecordRepo.create_model_review_index(connection)
        connection.execute(f"PRAGMA user_version = {CycleRecordRepo.TEXT_INDEX_SCHEMA_VERSION}")
        return True


def main() -> int:
    """读取离线验收数据目录，并逐月汇报升级结果。"""
    parser = argparse.ArgumentParser(description="停机后升级 BeltVision 本地验收月库")
    parser.add_argument("database_directory", type=Path, help="包含 cycles 子目录的业务数据库目录")
    arguments = parser.parse_args()
    repository = CycleRecordRepo(arguments.database_directory / "beltvision.sqlite3")
    if not repository.month_directory.is_dir():
        parser.error(f"月库目录不存在：{repository.month_directory}")
    for month_path in repository.list_month_databases():
        try:
            changed = upgrade_cycle_month(month_path)
        except (MonthSchemaError, OSError, sqlite3.Error) as error:
            parser.exit(1, f"{month_path.name}：{error}\n")
        print(f"{month_path.name}：{'已升级' if changed else '已是当前版本'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
