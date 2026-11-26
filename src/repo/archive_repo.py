"""读取待归档周期，保存月度台账的提交位置和上次执行结果。"""

from collections.abc import Iterator
from contextlib import closing
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import sqlite3

from src.repo.sqlite_config import DATABASE_WRITE_LOCK, SQLITE_BUSY_TIMEOUT_SECONDS, configure_sqlite_connection


ARCHIVE_BATCH_SIZE = 100


class ArchiveRepo:
    """访问主业务库中的归档数据。"""

    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path

    @staticmethod
    def initialize_schema(connection: sqlite3.Connection) -> None:
        """在现有建库事务中建立唯一一行归档状态。"""
        connection.execute("""
            CREATE TABLE IF NOT EXISTS cycle_archive_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                last_run TEXT,
                pending_csv TEXT,
                csv_offset INTEGER
            )
        """)
        connection.execute("INSERT OR IGNORE INTO cycle_archive_state (id) VALUES (1)")

    def connect(self) -> sqlite3.Connection:
        """打开归档连接，并在提交时同步台账追加位置。"""
        connection = sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        configure_sqlite_connection(connection)
        connection.execute("PRAGMA synchronous=FULL")
        connection.row_factory = sqlite3.Row
        return connection

    def read_last_run(self) -> dict | None:
        """读取上次实际执行的摘要。"""
        with closing(self.connect()) as connection:
            content = connection.execute("SELECT last_run FROM cycle_archive_state").fetchone()[0]
            return json.loads(content) if content else None

    def save_last_run(self, summary: dict) -> None:
        """保存执行时间、触发方式、条数和结果提示。"""
        content = json.dumps(summary, ensure_ascii=False)
        with DATABASE_WRITE_LOCK, closing(self.connect()) as connection, connection:
            connection.execute("UPDATE cycle_archive_state SET last_run = ?", (content,))

    def has_expired_records(self, cutoff: date) -> bool:
        """按本地完成日期检查是否存在早于保留月份的记录。

        Args:
            cutoff: 首个保留月份的第一天。

        Returns:
            找到首条到期记录时返回 True。
        """
        # 用结束时间索引缩小范围，留出时间戳中不同时区的日期差。
        upper_bound = (cutoff + timedelta(days=2)).isoformat()
        with closing(self.connect()) as connection:
            times = connection.execute(
                "SELECT finish_time FROM cycle_records WHERE finish_time < ? ORDER BY finish_time",
                (upper_bound,),
            )
            return any(datetime.fromisoformat(row[0]).astimezone().date() < cutoff for row in times)

    @staticmethod
    def iter_expired_batches(connection: sqlite3.Connection, cutoff: date) -> Iterator[tuple[str, list]]:
        """按结束时间游标分批取数，每批只交付同一自然月的记录。

        Args:
            connection: 当前归档任务的数据库连接。
            cutoff: 首个保留月份的第一天。

        Returns:
            每次产出月份及该批周期和本地完成日。
        """
        # 游标会越过失败记录，本次任务不重复尝试。
        cursor = ("", "")
        upper_bound = (cutoff + timedelta(days=2)).isoformat()
        while True:
            rows = connection.execute("""
                SELECT finish_time, cycle_id, machine_id, evidence_directory FROM cycle_records
                WHERE (finish_time, cycle_id) > (?, ?) AND finish_time < ?
                ORDER BY finish_time, cycle_id LIMIT ?
            """, (*cursor, upper_bound, ARCHIVE_BATCH_SIZE)).fetchall()
            if not rows:
                return
            cursor = (rows[-1]["finish_time"], rows[-1]["cycle_id"])

            # 按实际本地完成日期过滤月界，再把同月记录交给落盘流程。
            months = {}
            for row in rows:
                finish = datetime.fromisoformat(row["finish_time"]).astimezone().date()
                if finish < cutoff:
                    months.setdefault(finish.strftime("%Y-%m"), []).append((row, finish.strftime("%d")))
            yield from months.items()

    @staticmethod
    def read_ledger_records(connection: sqlite3.Connection, cycle_ids: list[str]) -> list[sqlite3.Row]:
        """在删除事务中读取当前机器名称与最新复核结果。"""
        placeholders = ",".join("?" for _ in cycle_ids)
        return connection.execute(f"""
            SELECT record.cycle_id, record.machine_id, record.start_time, record.finish_time,
                   COALESCE(machine.machine_name, record.machine_id) AS machine_name,
                   record.recognized_lines, record.reviewed_lines, record.frequency_image_path,
                   record.final_frequency_hz, record.original_frequency_hz, record.reviewed_frequency_hz,
                   record.needs_review, record.review_reason, record.reviewed_at
            FROM cycle_records AS record LEFT JOIN machine ON CAST(machine.id AS TEXT) = record.machine_id
            WHERE record.cycle_id IN ({placeholders}) ORDER BY record.finish_time, record.cycle_id
        """, cycle_ids).fetchall()
