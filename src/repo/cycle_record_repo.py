"""管理周期结果表的字段转换、写入、历史查询和人工复核。"""

import json
import logging
import os
import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from src.exceptions import CommitIntegrityConflictError, HistoryReadError, MonthSchemaError
from src.repo.sqlite_config import (
    DATABASE_WRITE_LOCK,
    SQLITE_BUSY_TIMEOUT_SECONDS,
    configure_sqlite_connection,
    is_sqlite_busy_error,
)

logger = logging.getLogger(__name__)

# 只读连接也可能因 WAL 恢复、共享内存权限或文件锁而失败。
MONTH_READ_ERRORS = {
    sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_IOERR,
    sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_PERM,
}
WAL_READ_ERRORS = {
    sqlite3.SQLITE_READONLY_CANTLOCK, sqlite3.SQLITE_READONLY_CANTINIT, sqlite3.SQLITE_READONLY_RECOVERY,
    sqlite3.SQLITE_READONLY_DIRECTORY, sqlite3.SQLITE_READONLY_ROLLBACK,
}


def _note_month_failure(
    month_path: Path, error: OSError | sqlite3.Error, unavailable_months: list[str],
) -> None:
    """记录单月读取故障，SQL 参数等程序错误直接上抛。"""
    if isinstance(error, (sqlite3.InterfaceError, sqlite3.ProgrammingError, sqlite3.IntegrityError)):
        raise error
    unavailable_months.append(month_path.stem)
    logger.warning("历史查询跳过月库 %s，原因：%s", month_path.name, error)


def get_local_finish_date(finish_time: str) -> date:
    """将周期完成时刻转换为月库和照片目录共用的本地日期。"""
    return datetime.fromisoformat(finish_time).astimezone().date()


@dataclass(frozen=True)
class CycleRecord:
    """保存一轮周期需要写入数据库的业务字段。"""

    machine_id: str  # 机器编号
    cycle_id: str  # 周期编号
    start_time: str  # 本轮开始时间
    finish_time: str  # 本轮周期结束时间
    recognized_lines: tuple[str, ...]  # 仅含英文字母和数字的正式识别文字
    final_frequency_hz: float | None  # 最终频率
    measurement_frequencies: tuple[dict, ...]  # 频率明细
    evidence_directory: Path  # 本轮证据图片目录
    needs_review: bool  # 是否需要人工复核
    review_reason: str | None  # 人工复核原因
    frequency_image_path: str | None = None  # 表屏截图在证据目录内的相对路径
    machine_name: str | None = None  # 采集时的机台名称
    backup_lines: tuple[str, ...] = ()  # OCR 终选留下的备用检索文字


@dataclass(frozen=True)
class FrequencyRevision:
    """保存已确认的人工频率，空值表示明确清空。"""

    value_hz: float | None


class CycleRecordRepo:
    """管理周期结果表结构、正式记录写入、历史读取和人工复核。"""

    TEXT_INDEX_SCHEMA_VERSION = 4
    MODEL_REVIEW_CONSTRAINT = "CHECK (model_review_suggestion IS NULL OR model_review_error IS NULL)"
    MAX_RECORD_TOTAL_COUNT = 10_000
    FIXED_CATEGORY_MAX_LENGTHS = {
        "2": 2,
        "3": 3,
        "8": 8,
    }

    def __init__(self, database_path: Path) -> None:
        """保存周期结果所在的业务数据库路径。

        Args:
            database_path: 业务数据库文件路径。

        Returns:
            返回示例：
                None  # 周期结果表访问对象已初始化
        """
        self.database_path = database_path
        self.month_directory = database_path.parent / "cycles"
        self._last_location: tuple[str, Path] | None = None

    def ensure_month_database(self, finish_time: str) -> Path:
        """准备完成时间所在的月库，仅在首条记录到达时建库。

        Args:
            finish_time: 周期完成时间，含时区偏移。

        Returns:
            已具备完整表、索引和触发器的本地月份数据库路径。
        """
        local_date = get_local_finish_date(finish_time)
        month_path = self.month_directory / f"{local_date.isoformat()[:7]}.sqlite3"

        # 用主库事务锁串行处理不同机器或进程的首次建库。
        if not month_path.is_file():
            self.month_directory.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)) as guard, guard:
                guard.execute("BEGIN IMMEDIATE")
                if not month_path.is_file():
                    # 临时库完成建表并关闭 WAL 连接后，再发布到月份目录。
                    with TemporaryDirectory(dir=self.month_directory, ignore_cleanup_errors=True) as staging:
                        staged_path = Path(staging) / month_path.name
                        with closing(sqlite3.connect(staged_path)) as connection, connection:
                            connection.execute("PRAGMA journal_mode=WAL")
                            configure_sqlite_connection(connection)
                            self.initialize_schema(connection)

                        # 发布时短暂占用可重试，其他文件错误直接上报。
                        for retry_delay in (0.05, 0.05, None):
                            try:
                                staged_path.replace(month_path)
                            except PermissionError:
                                if retry_delay is None:
                                    raise
                                time.sleep(retry_delay)
                            else:
                                break
                    return month_path

        # 复用已有月库前检查版本，包括其他进程刚建好的月库。
        with self.open_month_database(month_path):
            return month_path

    @classmethod
    @contextmanager
    def open_month_database(cls, month_path: Path, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
        """打开已有月库并校验结构版本。

        Args:
            month_path: 本次查询或写入的月库路径。
            read_only: 使用只读连接。两种模式都要求月库文件已存在。

        Returns:
            以指定访问模式打开的当前版本月库连接。
        """
        mode = "ro" if read_only else "rw"
        target = month_path.resolve().as_uri() + f"?mode={mode}"
        with closing(sqlite3.connect(target, uri=True, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version != cls.TEXT_INDEX_SCHEMA_VERSION:
                raise MonthSchemaError(f"月库 {month_path.name} 结构已变更，请确认后使用新开发数据库。")
            configure_sqlite_connection(connection)
            yield connection

    def check_month_database(self, local_day: date) -> None:
        """在监测启动前检查已有月库的完整性和写入权限。

        Args:
            local_day: 现场当前的本地日期。

        Returns:
            月库尚未创建或已通过检查时正常返回。
        """
        month_path = self.month_directory / f"{local_day.isoformat()[:7]}.sqlite3"
        try:
            if month_path not in self.list_month_entries():
                return

            # 读完检查结果再取写锁，扫描期间允许其他连接完成人工复核。
            with self.open_month_database(month_path) as connection:
                results = connection.execute("PRAGMA quick_check(1)").fetchall()
                if results != [("ok",)]:
                    detail = "；".join(row[0] for row in results)
                    raise RuntimeError(f"月库 {month_path.name} 完整性检查失败：{detail}")

                # 零行更新能检出只读连接，释放写锁前显式结束试写事务。
                with DATABASE_WRITE_LOCK:
                    connection.execute("BEGIN IMMEDIATE")
                    try:
                        connection.execute("UPDATE cycle_records SET machine_name = machine_name WHERE 0")
                    finally:
                        connection.rollback()
        except (OSError, sqlite3.Error) as error:
            raise RuntimeError(f"月库 {month_path.name} 启动检查失败：{error}") from error

    def list_month_entries(self) -> list[Path]:
        """读取月库目录下的全部条目，保留目录访问错误。

        Args:
            无外部参数。

        Returns:
            目录条目的路径。目录尚未创建时返回空列表。
        """
        try:
            entries = os.scandir(self.month_directory)
        except FileNotFoundError:
            return []
        with entries:
            return [Path(entry.path) for entry in entries]

    def list_month_databases(self, start_time: str | None = None, end_time: str | None = None) -> list[Path]:
        """按本地自然月倒序列出与查询时间相交的已有月库。

        Args:
            start_time: 含起点的 UTC 时间，空值表示不限。
            end_time: 不含终点的 UTC 时间，空值表示不限。

        Returns:
            从新到旧的月库路径。
        """
        # 排他上界退回一个微秒，避免月末查询打开下个月库。
        first_month = get_local_finish_date(start_time).isoformat()[:7] if start_time else None
        last_month = None
        if end_time:
            last_instant = datetime.fromisoformat(end_time) - timedelta(microseconds=1)
            last_month = last_instant.astimezone().date().isoformat()[:7]

        # 只选取完整自然月文件，忽略 WAL 和临时文件。
        paths = []
        for path in self.list_month_entries():
            if not path.match("????-??.sqlite3"):
                continue
            month = path.stem
            if (first_month and month < first_month) or (last_month and month > last_month):
                continue
            if re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", month) and path.is_file():
                paths.append(path)
        return sorted(paths, reverse=True)

    def find_record_month(self, cycle_id: str) -> Path | None:
        """优先复用当前详情的月库，否则按月倒序查找周期主键。

        Args:
            cycle_id: 采集、模拟或手工提供的周期编号。

        Returns:
            所属月库路径。完整查询无匹配时为空，未能查全时抛出 HistoryReadError。
        """
        with self._locate_record(cycle_id) as match:
            return match[0] if match is not None else None

    def _iter_record_months(self, cycle_id: str) -> Iterator[Path]:
        """优先尝试缓存的月库，仅在未命中时枚举其余月份。"""
        location = self._last_location
        cached = location[1] if location and location[0] == cycle_id else None
        if cached is not None and cached.is_file():
            yield cached
        else:
            cached = None
        yield from (path for path in self.list_month_databases() if path != cached)

    @contextmanager
    def _locate_record(
        self,
        cycle_id: str,
        statement: str = "SELECT 1 FROM cycle_records WHERE cycle_id = ?",
        *,
        month_path: Path | None = None,
        write_attempt: int | None = None,
    ) -> Iterator[tuple[Path, sqlite3.Connection, sqlite3.Row] | None]:
        """在同一连接定位并交付周期，只有单月读取失败时才继续查找。

        Args:
            cycle_id: 要精确匹配的周期编号。
            statement: 主键或详情查询，均以周期编号为唯一参数。
            month_path: 后台巡检指定的月库，其访问错误由巡检处理。
            write_attempt: 写操作的尝试序号，首次定位遇忙时交还原有重试流程。

        Returns:
            提供命中的月库、连接和查询行，完整查询无匹配时提供空值。
        """
        unavailable_months = []
        paths = [month_path] if month_path is not None else self._iter_record_months(cycle_id)
        for path in paths:
            with ExitStack() as resources:
                try:
                    connection = resources.enter_context(
                        self.open_month_database(path, read_only=write_attempt is None)
                    )
                    connection.row_factory = sqlite3.Row
                    row = connection.execute(statement, (cycle_id,)).fetchone()
                except (OSError, sqlite3.Error) as error:
                    if month_path is not None:
                        raise
                    if (
                        write_attempt == 0
                        and isinstance(error, sqlite3.OperationalError)
                        and is_sqlite_busy_error(error)
                    ):
                        raise
                    _note_month_failure(path, error, unavailable_months)
                    continue

                # 缓存只决定先读哪一个文件，实际读到记录后才交给调用方执行操作。
                if row is not None:
                    if month_path is None:
                        self._last_location = (cycle_id, path)
                    yield path, connection, row
                    return

        if unavailable_months:
            raise HistoryReadError(sorted(unavailable_months, reverse=True))
        yield None

    def resolve_machine_names(self, records: list[dict]) -> None:
        """用在册机台名称、采集快照或机台编号填充显示名称。"""
        if not records:
            return

        # 在主库一次读取在册机台的现名。
        with closing(sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)) as connection:
            names = dict(connection.execute("SELECT CAST(id AS TEXT), machine_name FROM machine WHERE is_deleted = 0"))

        # 已删除的机台使用该条记录自己的快照。
        for record in records:
            machine_id = record["machine_id"]
            record["machine_name"] = names.get(machine_id) or record["machine_name"] or machine_id

    @staticmethod
    def initialize_schema(connection: sqlite3.Connection) -> None:
        """初始化月度周期记录、查询索引和同步触发器。

        Args:
            connection: 业务数据库初始化连接。

        Returns:
            返回示例：
                None  # 周期结果表、人工复核字段和查询索引已就绪
        """
        # 在调用方提交前保留全部结构和数据修改。
        if not connection.in_transaction:
            connection.execute("BEGIN IMMEDIATE")

        # 已有周期表必须与当前月库版本一致。
        record_columns = {row[1] for row in connection.execute("PRAGMA table_info(cycle_records)")}
        if record_columns:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version != CycleRecordRepo.TEXT_INDEX_SCHEMA_VERSION or "backup_lines" not in record_columns:
                raise MonthSchemaError("月库周期表结构已变更，请确认后使用新开发数据库。")

        # 创建周期记录表。
        connection.execute(f"""
            CREATE TABLE IF NOT EXISTS cycle_records (
                cycle_id TEXT PRIMARY KEY,
                machine_id TEXT NOT NULL,
                machine_name TEXT,
                start_time TEXT NOT NULL,
                finish_time TEXT NOT NULL,
                recognized_lines TEXT NOT NULL,
                backup_lines TEXT NOT NULL DEFAULT '[]',
                final_frequency_hz REAL,
                original_frequency_hz REAL,
                frequency_reviewed INTEGER NOT NULL DEFAULT 0,
                reviewed_frequency_hz REAL GENERATED ALWAYS AS (
                    CASE WHEN frequency_reviewed THEN final_frequency_hz END
                ),
                measurement_frequencies TEXT NOT NULL DEFAULT '[]',
                evidence_directory TEXT NOT NULL,
                frequency_image_path TEXT,
                needs_review INTEGER NOT NULL DEFAULT 0,
                review_reason TEXT,
                reviewed_at TEXT,
                reviewed_lines TEXT,
                retained_evidence_filenames TEXT,
                evidence_cleanup_pending INTEGER NOT NULL DEFAULT 0,
                evidence_cleanup_failed_count INTEGER NOT NULL DEFAULT 0,
                model_review_suggestion TEXT,
                model_review_error TEXT {CycleRecordRepo.MODEL_REVIEW_CONSTRAINT}
            );
        """)

        # 采集和批量导入都在首次插入时保存原始读数。
        connection.execute("""
            CREATE TRIGGER IF NOT EXISTS cycle_records_capture_frequency
            AFTER INSERT ON cycle_records
            WHEN NEW.frequency_reviewed = 0 AND NEW.final_frequency_hz IS NOT NULL AND NEW.original_frequency_hz IS NULL
            BEGIN
                UPDATE cycle_records SET original_frequency_hz = NEW.final_frequency_hz WHERE cycle_id = NEW.cycle_id;
            END
        """)

        # 创建按结束时间和周期编号倒序查询的索引。
        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_cycle_records_finish_cycle
            ON cycle_records (finish_time DESC, cycle_id DESC)
        """)

        # 创建按机器筛选并按结束时间和周期编号倒序查询的索引。
        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_cycle_records_machine_finish_cycle
            ON cycle_records (machine_id, finish_time DESC, cycle_id DESC)
        """)

        # 创建待复核记录局部索引，加速全库或时间范围内的待复核筛选与统计。
        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_cycle_records_pending_finish_cycle
            ON cycle_records (finish_time DESC, cycle_id DESC)
            WHERE needs_review = 1 AND reviewed_at IS NULL
        """)

        # 创建已复核记录局部索引，加速历史已复核记录筛选与统计。
        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_cycle_records_reviewed_finish_cycle
            ON cycle_records (finish_time DESC, cycle_id DESC)
            WHERE needs_review = 1 AND reviewed_at IS NOT NULL
        """)

        CycleRecordRepo.create_model_review_index(connection)

        # 创建类别索引和自动同步触发器。
        CycleRecordRepo.initialize_text_index_schema(connection)
        connection.execute(f"PRAGMA user_version = {CycleRecordRepo.TEXT_INDEX_SCHEMA_VERSION}")

    @staticmethod
    def create_model_review_index(connection: sqlite3.Connection) -> None:
        """创建历史筛选成功预审建议所用的局部索引。"""
        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_cycle_records_model_review_finish_cycle
            ON cycle_records (finish_time DESC, cycle_id DESC)
            WHERE needs_review = 1 AND reviewed_at IS NULL AND model_review_suggestion IS NOT NULL
        """)

    @staticmethod
    def initialize_text_index_schema(connection: sqlite3.Connection) -> None:
        """创建类别文字索引及 FTS5 同步机制，不迁移旧索引。

        Args:
            connection: 已开启初始化事务的业务数据库连接。

        Returns:
            None；旧索引结构不兼容时提示使用新开发数据库。
        """
        # 旧索引保留原样，由开发人员确认后重建数据库。
        columns = {row[1] for row in connection.execute("PRAGMA table_info(cycle_text_index)")}
        if columns and columns != {"id", "cycle_id", "text_category", "text_value", "text_source"}:
            raise MonthSchemaError("文字索引结构已变更，请确认后使用新开发数据库；现有数据库和证据图片未删除。")
        if not columns and connection.execute("SELECT 1 FROM cycle_records LIMIT 1").fetchone():
            raise MonthSchemaError("现有周期记录没有类别索引，请确认后使用新开发数据库，不自动迁移历史索引。")

        # 在创建正式表前确认当前 SQLite 支持 FTS5 trigram。
        connection.execute("DROP TABLE IF EXISTS temp.cycle_text_fts_probe")
        try:
            connection.execute(
                "CREATE VIRTUAL TABLE temp.cycle_text_fts_probe "
                "USING fts5(text_value, tokenize='trigram')"
            )
        except sqlite3.OperationalError as error:
            raise RuntimeError(
                "当前 SQLite 不支持 FTS5 trigram，无法初始化文字查询索引："
                f"{error}"
            ) from error
        finally:
            connection.execute("DROP TABLE IF EXISTS temp.cycle_text_fts_probe")

        # 创建保存有效文字的普通表。
        connection.execute("""
            CREATE TABLE IF NOT EXISTS cycle_text_index (
                id INTEGER PRIMARY KEY,
                cycle_id TEXT NOT NULL,
                text_category TEXT,
                text_value TEXT NOT NULL,
                text_source TEXT NOT NULL CHECK (text_source IN ('formal', 'backup')),
                FOREIGN KEY (cycle_id) REFERENCES cycle_records (cycle_id)
            )
        """)

        # 同周期同类别去重，无类别的旧文字也按内容去重。
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_cycle_text_index_unique_text
            ON cycle_text_index (cycle_id, COALESCE(text_category, ''), text_value)
        """)

        # 创建完整文字匹配索引。
        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_cycle_text_index_text_value
            ON cycle_text_index (text_value, text_category, text_source, cycle_id)
        """)

        # 创建使用外部内容表的 FTS5 trigram 索引。
        connection.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS cycle_text_fts
            USING fts5(
                text_value,
                content='cycle_text_index',
                content_rowid='id',
                tokenize='trigram'
            )
        """)

        # 维护文字索引到 FTS5 的新增、删除和修改同步。
        connection.execute("""
            CREATE TRIGGER IF NOT EXISTS cycle_text_index_after_insert
            AFTER INSERT ON cycle_text_index
            BEGIN
                INSERT INTO cycle_text_fts (rowid, text_value)
                VALUES (NEW.id, NEW.text_value);
            END
        """)
        connection.execute("""
            CREATE TRIGGER IF NOT EXISTS cycle_text_index_after_delete
            AFTER DELETE ON cycle_text_index
            BEGIN
                INSERT INTO cycle_text_fts (cycle_text_fts, rowid, text_value)
                VALUES ('delete', OLD.id, OLD.text_value);
            END
        """)
        connection.execute("""
            CREATE TRIGGER IF NOT EXISTS cycle_text_index_after_update
            AFTER UPDATE ON cycle_text_index
            BEGIN
                INSERT INTO cycle_text_fts (cycle_text_fts, rowid, text_value)
                VALUES ('delete', OLD.id, OLD.text_value);
                INSERT INTO cycle_text_fts (rowid, text_value)
                VALUES (NEW.id, NEW.text_value);
            END
        """)

        # OCR 沿用终选类别规则，人工分类结果直接读取保存的类别。
        select_effective_text = """
            SELECT NEW.cycle_id,
                CASE
                    WHEN NEW.reviewed_lines IS NULL THEN
                        CASE
                            WHEN length(line.value) > 8 THEN 'long'
                            WHEN length(line.value) IN (8, 3, 2) THEN CAST(length(line.value) AS TEXT)
                            ELSE NULL
                        END
                    WHEN line.type = 'object' THEN json_extract(line.value, '$.category')
                    ELSE NULL
                END,
                CASE WHEN line.type = 'object' THEN json_extract(line.value, '$.text') ELSE line.value END,
                'formal'
            FROM json_each(
                CASE
                    WHEN json_valid(COALESCE(NEW.reviewed_lines, NEW.recognized_lines))
                    THEN COALESCE(NEW.reviewed_lines, NEW.recognized_lines)
                    ELSE '[]'
                END
            ) AS line
            WHERE CASE
                WHEN line.type = 'text' THEN line.value <> ''
                WHEN line.type = 'object' THEN json_extract(line.value, '$.text') <> ''
                ELSE 0
            END
        """

        # 备用文字按终选长度归类，使用独立来源标记。
        select_effective_text += """
            UNION ALL
            SELECT NEW.cycle_id, CASE WHEN length(line.value) > 8 THEN 'long' ELSE '8' END, line.value, 'backup'
            FROM json_each(NEW.backup_lines) AS line
            WHERE NEW.reviewed_lines IS NULL
        """

        # 新增周期时生成有效文字索引。
        connection.execute(f"""
            CREATE TRIGGER IF NOT EXISTS cycle_records_after_insert_text_index
            AFTER INSERT ON cycle_records
            BEGIN
                INSERT OR IGNORE INTO cycle_text_index (cycle_id, text_category, text_value, text_source)
                {select_effective_text};
            END
        """)

        # 复核文字或类别变更时重建该周期的有效索引。
        connection.execute(f"""
            CREATE TRIGGER IF NOT EXISTS cycle_records_after_update_text_index
            AFTER UPDATE OF cycle_id, recognized_lines, reviewed_lines, backup_lines ON cycle_records
            WHEN OLD.cycle_id IS NOT NEW.cycle_id
                OR OLD.reviewed_lines IS NOT NEW.reviewed_lines
                OR (NEW.reviewed_lines IS NULL AND (OLD.recognized_lines IS NOT NEW.recognized_lines
                    OR OLD.backup_lines IS NOT NEW.backup_lines))
            BEGIN
                DELETE FROM cycle_text_index WHERE cycle_id = OLD.cycle_id;
                INSERT OR IGNORE INTO cycle_text_index (cycle_id, text_category, text_value, text_source)
                {select_effective_text};
            END
        """)

        # 删除周期时同步移除文字索引。
        connection.execute("""
            CREATE TRIGGER IF NOT EXISTS cycle_records_after_delete_text_index
            AFTER DELETE ON cycle_records
            BEGIN
                DELETE FROM cycle_text_index WHERE cycle_id = OLD.cycle_id;
            END
        """)

    @staticmethod
    def serialize_record_values(record: CycleRecord) -> tuple[str | int | float | None, ...]:
        """将周期记录转换为原始周期字段对应的数据库列值。

        Args:
            record: 本轮周期的业务字段和证据图片目录。

        Returns:
            返回示例：
                (
                    "1",  # 机器编号
                    "2026-10-05T00:00:00+00:00",  # 开始时间
                    "2026-10-05T00:00:01+00:00",  # 结束时间
                    '["2926215C", "003"]',  # 正式识别文字 JSON
                    50.0,  # 最终频率，没有时为 None
                    "evidence/session-1",  # 证据图片目录字符串
                    "[]",  # 频率明细 JSON
                    0,  # 是否需要人工复核
                    None,  # 人工复核原因
                    None,  # 表屏截图相对路径
                    "[]",  # 备用检索文字 JSON
                )
        """
        # 按周期表的原始字段顺序转换列值。
        return (
            record.machine_id,
            record.start_time,
            datetime.fromisoformat(record.finish_time).astimezone(timezone.utc).isoformat(),
            json.dumps(record.recognized_lines, ensure_ascii=False),
            record.final_frequency_hz,
            str(record.evidence_directory),
            json.dumps(record.measurement_frequencies, ensure_ascii=False, sort_keys=True),
            int(record.needs_review),
            record.review_reason,
            record.frequency_image_path,
            json.dumps(record.backup_lines, ensure_ascii=False),
        )

    @staticmethod
    def insert_or_verify_record(
        connection: sqlite3.Connection,
        cycle_id: str,
        record_values: tuple[str | int | float | None, ...],
        machine_name: str | None = None,
    ) -> bool:
        """在调用方事务中核对已有周期内容或插入新记录。

        Args:
            connection: 调用方已经开启事务的数据库连接。
            cycle_id: 本次提交的周期编号。
            record_values: 按周期字段顺序转换的数据库列值。
            machine_name: 写入时的机台名称快照。

        Returns:
            返回示例：
                True  # 本次已执行 INSERT，事务仍由调用方管理
                False  # 已存在内容相同的记录，本次没有新增
        """
        # 按原始采集值核对重复提交的周期。
        existing_record = connection.execute(
            "SELECT machine_id, start_time, finish_time, "
            "recognized_lines, original_frequency_hz, "
            "evidence_directory, measurement_frequencies, "
            "needs_review, review_reason, frequency_image_path, backup_lines "
            "FROM cycle_records WHERE cycle_id = ?",
            (cycle_id,),
        ).fetchone()

        # 已有记录时核对内容，一致则结束写入。
        if existing_record is not None:
            if existing_record != record_values:
                raise CommitIntegrityConflictError("同一周期的提交内容不一致。")
            return False

        # 写入本轮周期记录。
        connection.execute(
            "INSERT INTO cycle_records (cycle_id, machine_id, "
            "start_time, finish_time, recognized_lines, "
            "final_frequency_hz, evidence_directory, "
            "measurement_frequencies, needs_review, "
            "review_reason, frequency_image_path, backup_lines, machine_name) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (cycle_id, *record_values, machine_name),
        )
        return True

    def list_records(
        self,
        review_status: str | None = None,
        machine_id: str | None = None,
        limit: int = 20,
        offset: int = 0,
        start_finish_time: str | None = None,
        end_finish_time: str | None = None,
        *,
        text_query: str | None = None,
        text_length: str | int | None = None,
        additional_text_conditions: list[tuple[str, str]] | None = None,
        include_backup_text: bool = False,
    ) -> list[dict]:
        """按复核状态、机器、结束时间和有效文字分页读取周期历史。

        Args:
            review_status: None 表示全部，可选 normal、pending、model_reviewed、reviewed。
            machine_id: None 表示全部机器，否则筛选指定机器。
            limit: 本页最多读取的记录数。
            offset: 跳过的记录数。
            start_finish_time: 可选的 UTC 结束时间下界。
            end_finish_time: 可选的 UTC 结束时间排他上界。
            text_query: 已标准化的查询文字，None 表示不筛选文字。
            text_length: long、8、3、2 表示业务类别，None 表示不限类别。
            additional_text_conditions: 已标准化的附加文字条件。
            include_backup_text: 同时检索仍然有效的备用文字。

        Returns:
            返回示例：
                [{
                    "cycle_id": "session-1",  # 周期编号
                    "machine_id": "1",  # 机器编号
                    "machine_name": "皮带机 1",  # 机器名称或编号
                    "finish_time": "2026-09-27T08:00:00+00:00",  # 结束时间
                    "recognized_lines": '["ABC"]',  # 正式识别文字 JSON
                    "final_frequency_hz": 50.0,  # 最终频率
                    "evidence_directory": "evidence/1",  # 已存证据目录
                    "needs_review": 0,  # 是否需要人工复核
                    "reviewed_at": None,  # 人工复核时间
                    "reviewed_lines": None,  # 人工修改文字 JSON
                }]
        """
        page = self.get_record_page(
            review_status,
            machine_id,
            limit,
            offset,
            start_finish_time,
            end_finish_time,
            text_query=text_query,
            text_length=text_length,
            additional_text_conditions=additional_text_conditions,
            include_backup_text=include_backup_text,
        )
        # 旧接口只返回记录数组，无法随部分结果披露漏查月份。
        if page["unavailable_months"]:
            raise HistoryReadError(page["unavailable_months"])
        return page["records"]

    def get_record_page(
        self,
        review_status: str | None = None,
        machine_id: str | None = None,
        limit: int = 20,
        offset: int = 0,
        start_finish_time: str | None = None,
        end_finish_time: str | None = None,
        *,
        text_query: str | None = None,
        text_length: str | int | None = None,
        additional_text_conditions: list[tuple[str, str]] | None = None,
        include_backup_text: bool = False,
        max_total_count: int = MAX_RECORD_TOTAL_COUNT,
    ) -> dict:
        """按时间倒序跨月统计并读取当前页，每个月内使用同一读快照。

        Args:
            review_status: None 表示全部，可选 normal、pending、model_reviewed、reviewed。
            machine_id: None 表示全部机器，否则筛选指定机器。
            limit: 本页最多读取的记录数。
            offset: 跳过的记录数。
            start_finish_time: 可选的 UTC 结束时间下界。
            end_finish_time: 可选的 UTC 结束时间排他上界。
            text_query: 已标准化的查询文字，None 表示不筛选文字。
            text_length: long、8、3、2 表示业务类别，None 表示不限类别。
            additional_text_conditions: 已标准化的附加文字条件。
            include_backup_text: 同时检索仍然有效的备用文字。
            max_total_count: 总数统计与可翻页记录上限，达到时截断并标记 total_capped。

        Returns:
            返回示例：
                {
                    "records": [  # 当前页周期记录
                        {
                            "cycle_id": "session-1",  # 周期编号
                            "machine_id": "1",  # 机器编号
                            "machine_name": "皮带机 1",  # 机器名称或编号
                            "finish_time": "2026-09-27T08:00:00+00:00",  # 结束时间
                            "recognized_lines": '["ABC"]',  # 正式识别文字 JSON
                            "final_frequency_hz": 50.0,  # 最终频率
                            "evidence_directory": "evidence/1",  # 已存证据目录
                            "needs_review": 0,  # 是否需要人工复核
                            "reviewed_at": None,  # 人工复核时间
                            "reviewed_lines": None,  # 人工修改文字 JSON
                        },
                    ],
                    "total": 1,  # 各月累计命中数，最多为 max_total_count
                    "total_capped": False,  # 命中记录是否达到上限
                    "unavailable_months": [],  # 已尝试但未能读取的月份，按月倒序
                }
        """
        # 为统计和当前页生成同一组筛选条件。
        where_clause, parameters = self._build_record_filters(
            review_status,
            machine_id,
            start_finish_time,
            end_finish_time,
            text_query,
            text_length,
            additional_text_conditions,
            include_backup_text,
        )

        # 计算当前页在封顶范围内还能取多少行。
        total = 0
        records = []
        remaining_offset = offset
        page_limit = max(0, min(limit, max_total_count - offset))

        # 目录枚举错误上抛。每个月的统计与明细共用读快照。
        month_paths = self.list_month_databases(start_finish_time, end_finish_time)
        unavailable_months = []
        for month_path in month_paths:
            rows = []
            try:
                with self.open_month_database(month_path, read_only=True) as connection, connection:
                    connection.row_factory = sqlite3.Row
                    connection.execute("BEGIN")
                    month_count = connection.execute(
                        "SELECT COUNT(*) FROM (SELECT 1 FROM cycle_records AS record" + where_clause + " LIMIT ?)",
                        (*parameters, max_total_count - total),
                    ).fetchone()[0]
                    if remaining_offset < month_count and len(records) < page_limit:
                        rows = self._read_record_rows(
                            connection, where_clause, parameters, page_limit - len(records), remaining_offset,
                        )
            except (OSError, sqlite3.Error) as error:
                _note_month_failure(month_path, error, unavailable_months)
                continue

            # 明细也读成功后才累计本月结果，避免坏月占掉健康月的分页位置。
            records.extend(rows)
            remaining_offset = max(0, remaining_offset - month_count)
            total += month_count
            if total == max_total_count:
                break

        if unavailable_months and len(unavailable_months) == len(month_paths):
            raise HistoryReadError(unavailable_months)

        # 整页结果共用一次机台名称查询。
        self.resolve_machine_names(records)
        return {
            "records": records,
            "total": total,
            "total_capped": total == max_total_count,
            "unavailable_months": unavailable_months,
        }

    def _read_record_rows(
        self,
        connection: sqlite3.Connection,
        where_clause: str,
        parameters: list[str | int],
        limit: int,
        offset: int,
    ) -> list[dict]:
        """使用现有行字典连接读取周期记录及机器名称。

        Args:
            connection: 已设置 sqlite3.Row 的数据库连接。
            where_clause: 列表和统计共用的 WHERE 条件。
            parameters: 筛选条件对应的绑定参数。
            limit: 本页最多读取的记录数。
            offset: 跳过的记录数。

        Returns:
            返回示例：
                [{
                    "cycle_id": "session-1",  # 周期编号
                    "machine_id": "1",  # 机器编号
                    "machine_name": "皮带机 1",  # 机器名称或编号
                    "finish_time": "2026-09-27T08:00:00+00:00",  # 结束时间
                    "recognized_lines": '["ABC"]',  # 正式识别文字 JSON
                    "final_frequency_hz": 50.0,  # 最终频率
                    "evidence_directory": "evidence/1",  # 已存证据目录
                    "needs_review": 0,  # 是否需要人工复核
                    "reviewed_at": None,  # 人工复核时间
                    "reviewed_lines": None,  # 人工修改文字 JSON
                }]
        """
        # 读取当前筛选条件下按时间与周期编号倒序排列的记录。
        rows = connection.execute(
            "SELECT record.cycle_id, record.machine_id, "
            "record.machine_name, "
            "record.finish_time, record.recognized_lines, record.backup_lines, "
            "record.final_frequency_hz, record.original_frequency_hz, record.reviewed_frequency_hz, "
            "record.frequency_reviewed, record.evidence_directory, record.needs_review, "
            "record.reviewed_at, record.reviewed_lines, "
            "record.retained_evidence_filenames, record.evidence_cleanup_pending, "
            "record.evidence_cleanup_failed_count, record.model_review_suggestion, record.model_review_error "
            "FROM cycle_records AS record "
            + where_clause
            + " ORDER BY record.finish_time DESC, record.cycle_id DESC"
            + " LIMIT ? OFFSET ?",
            (*parameters, limit, offset),
        ).fetchall()

        # 将查询结果整理为业务字段字典。
        return [dict(row) for row in rows]

    def _build_record_filters(
        self,
        review_status: str | None,
        machine_id: str | None,
        start_finish_time: str | None,
        end_finish_time: str | None,
        text_query: str | None,
        text_length: str | int | None,
        additional_text_conditions: list[tuple[str, str]] | None,
        include_backup_text: bool = False,
    ) -> tuple[str, list[str | int]]:
        """整理周期记录列表和总数共用的 SQL 条件与绑定参数。

        Args:
            review_status: None 或 normal、pending、model_reviewed、reviewed。
            machine_id: 可选机器编号。
            start_finish_time: 可选的 UTC 结束时间下界。
            end_finish_time: 可选的 UTC 结束时间排他上界。
            text_query: 已标准化的查询文字，空值表示不筛选文字。
            text_length: long、8、3、2 表示业务类别，None 表示不限类别。
            additional_text_conditions: 已标准化的附加文字条件。
            include_backup_text: 同时检索仍然有效的备用文字。

        Returns:
            返回示例：
                (
                    " WHERE record.machine_id = ?",  # 带 WHERE 的筛选条件
                    ["1"],  # 与条件占位符依次对应的绑定参数
                )
        """
        # 整理复核状态条件。
        conditions = []
        parameters = []
        if review_status == "normal":
            conditions.append("record.needs_review = 0")
        elif review_status == "pending":
            conditions.append(
                "record.needs_review = 1 AND record.reviewed_at IS NULL "
                "AND record.model_review_suggestion IS NULL"
            )
        elif review_status == "model_reviewed":
            conditions.append(
                "record.needs_review = 1 AND record.reviewed_at IS NULL "
                "AND record.model_review_suggestion IS NOT NULL"
            )
        elif review_status == "reviewed":
            conditions.append(
                "record.needs_review = 1 AND record.reviewed_at IS NOT NULL"
            )

        # 添加指定机器的筛选条件。
        if machine_id is not None:
            conditions.append("record.machine_id = ?")
            parameters.append(machine_id)

        # 添加包含起点、不包含终点的结束时间范围。
        if start_finish_time is not None:
            conditions.append("record.finish_time >= ?")
            parameters.append(start_finish_time)
        if end_finish_time is not None:
            conditions.append("record.finish_time < ?")
            parameters.append(end_finish_time)

        # 添加主文字条件，并按同一周期独立组合附加条件。
        text_conditions = [(text_query, text_length)]
        text_conditions.extend(
            (condition_text, condition_length)
            for condition_length, condition_text in additional_text_conditions or []
        )
        for condition_text, condition_length in text_conditions:
            text_condition, text_parameters = self._build_text_condition(
                condition_text,
                condition_length,
                include_backup_text,
            )
            if text_condition:
                conditions.append(text_condition)
                parameters.extend(text_parameters)

        # 合并筛选条件并返回对应参数。
        where_clause = " WHERE " + " AND ".join(conditions) if conditions else ""
        return (
            where_clause,
            parameters,
        )

    @staticmethod
    def _build_text_condition(
        text_query: str | None,
        text_length: str | int | None,
        include_backup_text: bool = False,
    ) -> tuple[str | None, list[str | int]]:
        """构造一组文字条件对应的周期级筛选 SQL。

        Args:
            text_query: 已标准化的查询文字。
            text_length: long、8、3、2 表示业务类别，None 表示不限类别。
            include_backup_text: 同时检索仍然有效的备用文字。

        Returns:
            tuple[str | None, list[str | int]]  # SQL 条件和绑定参数
        """
        source_filter = "" if include_backup_text else " AND text_index.text_source = 'formal'"
        parameters: list[str | int] = []
        if text_query:
            # 固定类别输满位数时直接使用文字等值索引。
            text_source = "cycle_text_index AS text_index"
            full_length = len(text_query) == CycleRecordRepo.FIXED_CATEGORY_MAX_LENGTHS.get(str(text_length))
            short_fragment = len(text_query) < 3 and not full_length
            if full_length:
                text_condition = "text_index.text_value = ?"
                parameters.append(text_query)
            elif short_fragment:
                text_condition = "instr(text_index.text_value, ?) > 0"
                parameters.append(text_query)
            else:
                # 三字符及以上的片段先查 FTS5，再核对字面包含。
                text_source += " JOIN cycle_text_fts ON cycle_text_fts.rowid = text_index.id"
                text_condition = "cycle_text_fts MATCH ? AND instr(text_index.text_value, ?) > 0"
                parameters.extend(['"' + text_query.replace('"', '""') + '"', text_query])

            # 将业务类别限制加入同一条文字索引条件。
            if text_length is not None:
                text_condition += " AND text_index.text_category = ?"
                parameters.append(str(text_length))

            text_condition += source_filter

            # 短关键词按周期检查是否存在符合条件的文字行。
            if short_fragment:
                return (
                    f"EXISTS (SELECT 1 FROM {text_source} WHERE text_index.cycle_id = record.cycle_id "
                    f"AND {text_condition})",
                    parameters,
                )

            # 满位查询和 FTS5 查询先从索引取出符合条件的周期编号。
            return (
                f"record.cycle_id IN (SELECT text_index.cycle_id FROM {text_source} WHERE {text_condition})",
                parameters,
            )
        if text_length is None:
            return None, parameters

        # 没有文字查询时，只按业务类别筛选文字索引。
        parameters.append(str(text_length))
        return (
            "EXISTS (SELECT 1 FROM cycle_text_index AS text_index "
            f"WHERE text_index.cycle_id = record.cycle_id AND text_index.text_category = ?{source_filter})",
            parameters,
        )

    def read_overview_records(
        self,
        machine_ids: list[str],
        start_time: str,
        end_time: str,
        previous_end: str,
        ten_minutes_ago: str,
        hour_ago: str,
        *,
        hourly: bool,
        today_start_time: str | None = None,
    ) -> tuple[list[sqlite3.Row], dict[str, dict], int]:
        """按本地时段汇总在册工位，并读取各机台最近一条已入库记录与今日待复核数。

        Args:
            machine_ids: 当前三工位中的机台编号。
            start_time, end_time: 从完整上期起至快照时刻的 UTC 半开区间。
            previous_end: 上期同期排他上界。
            ten_minutes_ago, hour_ago: 两个滚动窗口的 UTC 起点。
            hourly: 按小时分桶，否则按自然日分桶。
            today_start_time: 本地今日零点的 UTC ISO 字符串，用于统计今日待复核数。

        Returns:
            分机分桶计数行、以机台编号为键的最新记录摘要、今日待复核总数。
        """
        buckets = []
        latest_rows = {}
        today_pending_review_count = 0
        today_month = get_local_finish_date(today_start_time).isoformat()[:7] if today_start_time else None
        if not machine_ids and today_month is None:
            return buckets, {}, today_pending_review_count

        first_month = get_local_finish_date(start_time).isoformat()[:7]
        bucket_format = "%Y-%m-%dT%H" if hourly else "%Y-%m-%d"
        placeholders = ", ".join("?" for _ in machine_ids)
        for month_path in self.list_month_databases(end_time=end_time):
            in_window = bool(machine_ids) and month_path.stem >= first_month
            missing_ids = [machine_id for machine_id in machine_ids if machine_id not in latest_rows]
            need_today_pending = today_month is not None and month_path.stem == today_month
            if not in_window and not missing_ids and not need_today_pending:
                break

            # 同一月的统计、今日待复核数与末条记录共用一个 WAL 读快照。
            try:
                with self.open_month_database(month_path, read_only=True) as connection:
                    connection.row_factory = sqlite3.Row
                    connection.execute("BEGIN")
                    if in_window:
                        # 只用整秒转本地桶，避免 SQLite 将末尾微秒舍入到下一时段。
                        rows = connection.execute(
                            f"""
                            SELECT machine_id, strftime(?, substr(finish_time, 1, 19), 'localtime') AS bucket,
                                   COUNT(*) AS quantity, SUM(finish_time < ?) AS previous_total,
                                   SUM(finish_time >= ?) AS recent_ten, SUM(finish_time >= ?) AS recent_hour
                            FROM cycle_records
                            WHERE machine_id IN ({placeholders}) AND finish_time >= ? AND finish_time < ?
                            GROUP BY machine_id, bucket
                            """,
                            (bucket_format, previous_end, ten_minutes_ago, hour_ago,
                             *machine_ids, start_time, end_time),
                        )
                        buckets.extend(rows)

                    if need_today_pending:
                        count_row = connection.execute(
                            "SELECT COUNT(*) FROM cycle_records "
                            "WHERE needs_review = 1 AND reviewed_at IS NULL "
                            "AND model_review_suggestion IS NULL "
                            "AND finish_time >= ? AND finish_time < ?",
                            (today_start_time, end_time),
                        ).fetchone()
                        today_pending_review_count = int(count_row[0])

                    # 按机台时间索引取首行，较早月库只需查询仍缺记录的工位。
                    for machine_id in missing_ids:
                        row = connection.execute(
                            "SELECT cycle_id, finish_time, final_frequency_hz, recognized_lines, "
                            "reviewed_lines, needs_review, reviewed_at, "
                            "model_review_suggestion IS NOT NULL AS model_reviewed "
                            "FROM cycle_records "
                            "WHERE machine_id = ? AND finish_time < ? "
                            "ORDER BY finish_time DESC, cycle_id DESC LIMIT 1",
                            (machine_id, end_time),
                        ).fetchone()
                        if row:
                            latest_rows[machine_id] = row
            except (OSError, sqlite3.DatabaseError) as error:
                if in_window or need_today_pending:
                    raise
                if isinstance(error, sqlite3.DatabaseError):
                    # 扩展码低八位是主错误码。SQL 语法、约束等错误仍交给调用方。
                    code = getattr(error, "sqlite_errorcode", 0)
                    if (code & 0xFF) not in MONTH_READ_ERRORS and code not in WAL_READ_ERRORS:
                        raise
                logger.warning("总览回查在月库 %s 中止，原因：%s", month_path.name, error)
                break

        # 跳过不可读月库会把更早记录误当成最新，仅解码此前已经查实的记录。
        latest = {}
        for machine_id, row in latest_rows.items():
            reviewed_raw = row["reviewed_lines"]
            reviewed_items = None
            reviewed_lines = None
            if reviewed_raw is not None:
                parsed_reviewed = json.loads(reviewed_raw)
                if not parsed_reviewed or isinstance(parsed_reviewed[0], dict):
                    reviewed_items = parsed_reviewed
                    reviewed_lines = [item["text"] for item in parsed_reviewed]
                else:
                    reviewed_lines = parsed_reviewed
            latest[machine_id] = {
                "cycle_id": row["cycle_id"],
                "finish_time": row["finish_time"],
                "final_frequency_hz": row["final_frequency_hz"],
                "recognized_lines": json.loads(row["recognized_lines"]),
                "reviewed_lines": reviewed_lines,
                "reviewed_items": reviewed_items,
                "needs_review": bool(row["needs_review"]),
                "reviewed_at": row["reviewed_at"],
                "model_reviewed": bool(row["model_reviewed"]),
            }

        return buckets, latest, today_pending_review_count

    def count_daily_summary(
        self,
        start_finish_time: str,
        end_finish_time: str,
    ) -> dict[str, int]:
        """在一次查询中统计结束时间范围内的全部记录和待复核记录。

        Args:
            start_finish_time: UTC 结束时间下界，包含该时刻。
            end_finish_time: UTC 结束时间上界，不包含该时刻。

        Returns:
            返回示例：
                {
                    "recognition_count": 3,  # 时间范围内全部已入库记录数
                    "pending_review_count": 1,  # 时间范围内尚未复核的记录数
                }
        """
        # 当天只可能落在一个月库中。
        local_day = get_local_finish_date(start_finish_time)
        month_path = self.month_directory / f"{local_day.isoformat()[:7]}.sqlite3"
        if month_path not in self.list_month_entries():
            return {
                "recognition_count": 0,
                "pending_review_count": 0,
            }

        # 同一查询返回当日全部记录和待复核记录数。
        with self.open_month_database(month_path, read_only=True) as connection:
            row = connection.execute(
                """
                SELECT
                    COUNT(*) AS recognition_count,
                    COALESCE(
                        SUM(
                            CASE
                                WHEN needs_review = 1 AND reviewed_at IS NULL
                                    AND model_review_suggestion IS NULL
                                THEN 1
                                ELSE 0
                            END
                        ),
                        0
                    ) AS pending_review_count
                FROM cycle_records
                WHERE finish_time >= ? AND finish_time < ?
                """,
                (start_finish_time, end_finish_time),
            ).fetchone()

        # 整理同次查询返回的两项统计值。
        return {
            "recognition_count": int(row[0]),
            "pending_review_count": int(row[1]),
        }

    def list_record_machines(self) -> list[dict]:
        """读取所有出现过周期记录的机器。

        Args:
            无外部参数。

        Returns:
            返回示例：
                [{
                    "machine_id": "1",  # 机器编号
                    "machine_name": "皮带机 1",  # 机器名称或编号
                }]
        """
        # 按机器索引跳到每台机的最新周期，保留最近月份的快照。
        machines = {}
        month_paths = self.list_month_databases()
        unavailable_months = []
        for month_path in month_paths:
            try:
                with self.open_month_database(month_path, read_only=True) as connection:
                    rows = connection.execute("""
                        WITH RECURSIVE historical_machines(machine_id) AS (
                            SELECT MIN(machine_id) FROM cycle_records
                            UNION ALL SELECT (
                                SELECT MIN(machine_id) FROM cycle_records WHERE machine_id > history.machine_id
                            )
                            FROM historical_machines AS history WHERE history.machine_id IS NOT NULL
                        )
                        SELECT machine_id, (
                            SELECT machine_name FROM cycle_records
                            WHERE machine_id = history.machine_id AND machine_name IS NOT NULL AND machine_name <> ''
                            ORDER BY finish_time DESC, cycle_id DESC LIMIT 1
                        )
                        FROM historical_machines AS history WHERE machine_id IS NOT NULL
                    """).fetchall()
            except (OSError, sqlite3.Error) as error:
                _note_month_failure(month_path, error, unavailable_months)
                continue

            # 本月读完后才合并，优先保留较新月份中登记过的名称。
            for machine_id, machine_name in rows:
                if not machines.get(machine_id):
                    machines[machine_id] = machine_name

        if unavailable_months and len(unavailable_months) == len(month_paths):
            raise HistoryReadError(unavailable_months)

        # 合并主库现名并按名称、编号稳定排序。
        options = [{
            "machine_id": machine_id,
            "machine_name": machine_name,
        } for machine_id, machine_name in machines.items()]
        self.resolve_machine_names(options)
        return sorted(options, key=lambda option: (option["machine_name"], option["machine_id"]))

    def get_record(self, cycle_id: str, *, month_path: Path | None = None) -> dict | None:
        """按周期编号读取一条周期记录的完整查看字段。

        Args:
            cycle_id: 待查看的周期编号。
            month_path: 已定位的月库路径，省略时按编号查找。

        Returns:
            返回示例：
                {
                    "cycle_id": "session-1",  # 周期编号
                    "machine_id": "1",  # 机器编号
                    "machine_name": "皮带机 1",  # 机器名称或编号
                    "start_time": "2026-09-27T07:59:00+00:00",  # 开始时间
                    "finish_time": "2026-09-27T08:00:00+00:00",  # 结束时间
                    "recognized_lines": '["ABC"]',  # 正式识别文字 JSON
                    "final_frequency_hz": 50.0,  # 最终频率
                    "evidence_directory": "evidence/1",  # 证据目录
                    "frequency_image_path": "frequency/frequency.jpg",  # 表屏截图相对路径
                    "needs_review": 0,  # 是否需要人工复核
                    "review_reason": None,  # 复核原因
                    "reviewed_at": None,  # 人工复核时间
                    "reviewed_lines": None,  # 人工修改文字 JSON
                }
                None  # 周期编号没有对应记录
        """
        # 直接按主键读取所需字段，详情及证据图均只打开一次命中的月库。
        statement = (
            "SELECT cycle_id, machine_id, machine_name, start_time, finish_time, recognized_lines, backup_lines, "
            "final_frequency_hz, original_frequency_hz, reviewed_frequency_hz, frequency_reviewed, "
            "evidence_directory, frequency_image_path, needs_review, review_reason, reviewed_at, reviewed_lines, "
            "retained_evidence_filenames, evidence_cleanup_pending, evidence_cleanup_failed_count, "
            "model_review_suggestion, model_review_error "
            "FROM cycle_records WHERE cycle_id = ?"
        )
        with self._locate_record(cycle_id, statement, month_path=month_path) as match:
            if match is None:
                return None
            record = dict(match[2])
        self.resolve_machine_names([record])
        return record

    def complete_review(
        self,
        cycle_id: str,
        reviewed_at: str,
        reviewed_lines: str | None,
        retained_evidence_filenames: str,
        frequency: FrequencyRevision | None = None,
        *,
        expected_model_review_revision: str | None = None,
    ) -> bool:
        """只对尚未复核的周期记录写入人工结论。

        Args:
            cycle_id: 待复核的周期编号。
            reviewed_at: UTC ISO 格式的复核时间。
            reviewed_lines: 人工文字 JSON；确认原结果时为 None。
            retained_evidence_filenames: 已验证留存图片文件名 JSON。
            frequency: 人工频率修订，省略时保持原频率。
            expected_model_review_revision: 批量确认预览中取得的建议版本。

        Returns:
            返回示例：
                True  # 本次完成了人工复核
                False  # 记录已复核或不属于待复核记录
        """
        # 完成复核时写入时间和留存清单。
        assignments = (
            "reviewed_at = ?, retained_evidence_filenames = ?, "
            "model_review_suggestion = NULL, model_review_error = NULL"
        )
        parameters = (reviewed_at, retained_evidence_filenames)

        # 只写入本次提交的文字和频率。
        if reviewed_lines is not None:
            assignments += ", reviewed_lines = ?"
            parameters += (reviewed_lines,)
        if frequency is not None:
            assignments += ", frequency_reviewed = 1, final_frequency_hz = ?"
            parameters += (frequency.value_hz,)

        # 批量提交在结案的同一条 SQL 核对建议版本。
        condition = "cycle_id = ? AND needs_review = 1 AND reviewed_at IS NULL"
        parameters += (cycle_id,)
        if expected_model_review_revision is not None:
            condition += " AND json_extract(model_review_suggestion, '$.revision') = ?"
            parameters += (expected_model_review_revision,)
        return self._update_record(
            cycle_id,
            f"UPDATE cycle_records SET {assignments}, evidence_cleanup_pending = 1, evidence_cleanup_failed_count = 0 "
            f"WHERE {condition}",
            parameters,
        )

    def iter_model_review_candidates(
        self, start_time: str, end_time: str, cancel_event: Event | None,
    ) -> Iterator[tuple[str, str]]:
        """按完成时间倒序读取从未尝试预审的周期编号和复核原因。"""
        for month_path in self.list_month_databases(start_time, end_time):
            if cancel_event is not None and cancel_event.is_set():
                break
            with self.open_month_database(month_path, read_only=True) as connection:
                rows = connection.execute("""
                    SELECT cycle_id, review_reason FROM cycle_records
                    WHERE needs_review = 1 AND reviewed_at IS NULL AND review_reason IS NOT NULL
                      AND model_review_suggestion IS NULL AND model_review_error IS NULL
                      AND finish_time >= ? AND finish_time < ?
                    ORDER BY finish_time DESC, cycle_id DESC
                """, (start_time, end_time))
                for cycle_id, review_reason in rows:
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    yield cycle_id, review_reason

    def save_model_review(
        self, cycle_id: str, suggestion: str | None, error: str | None, cancel_event: Event,
    ) -> bool:
        """仅给仍未结案的周期保存建议或失败原因，取消后跳过写入。"""
        return self._update_record(
            cycle_id,
            "UPDATE cycle_records SET model_review_suggestion = ?, model_review_error = ? "
            "WHERE cycle_id = ? AND needs_review = 1 AND reviewed_at IS NULL",
            (suggestion, error, cycle_id),
            cancel_event=cancel_event,
        )

    def update_record(
        self,
        cycle_id: str,
        reviewed_lines: str | None = None,
        frequency: FrequencyRevision | None = None,
    ) -> bool:
        """更新正常或已复核周期的人工文字和频率，不改动状态和证据清单。

        Args:
            cycle_id: 周期编号。
            reviewed_lines: 人工分类文字 JSON；None 表示不修改文字。
            frequency: 已校验的人工频率或清空操作；None 表示不修改频率。

        Returns:
            是否更新了一条符合状态要求的记录。
        """
        # 仅将本次提交的字段写入更新语句。
        assignments: list[str] = []
        parameters: list[object] = []
        if reviewed_lines is not None:
            assignments.append("reviewed_lines = ?")
            parameters.append(reviewed_lines)
        if frequency is not None:
            assignments.append("frequency_reviewed = 1")
            assignments.append("final_frequency_hz = ?")
            parameters.append(frequency.value_hz)
        if not assignments:
            return False

        # 仅允许修改正常或已复核记录，待复核记录仍走复核流程。
        return self._update_record(
            cycle_id,
            f"UPDATE cycle_records SET {', '.join(assignments)} "
            "WHERE cycle_id = ? AND (needs_review = 0 OR reviewed_at IS NOT NULL)",
            (*parameters, cycle_id),
        )

    def update_frequency(self, cycle_id: str, frequency: FrequencyRevision) -> bool:
        """更新正常或已复核周期的频率。

        Args:
            cycle_id: 周期编号。
            frequency: 已校验的人工频率或清空操作。

        Returns:
            是否更新了一条符合状态要求的记录。
        """
        return self.update_record(cycle_id, frequency=frequency)

    def list_pending_evidence_cleanup(self, month_path: Path) -> list[str]:
        """列出指定月库中已复核且待清理证据的候选周期。

        Args:
            month_path: 已有月库路径。

        Returns:
            按周期完成时间倒序排列的候选周期编号。
        """
        # 复用已复核记录的局部索引，清理前再读取留存清单。
        with self.open_month_database(month_path, read_only=True) as connection:
            rows = connection.execute(
                "SELECT cycle_id FROM cycle_records "
                "WHERE needs_review = 1 AND reviewed_at IS NOT NULL AND evidence_cleanup_pending = 1 "
                "AND retained_evidence_filenames NOT IN ('', '[]') "
                "ORDER BY finish_time DESC, cycle_id DESC"
            ).fetchall()
        return [cycle_id for (cycle_id,) in rows]

    def update_evidence_cleanup_status(
        self,
        cycle_id: str,
        cleanup_pending: bool,
        failed_count: int,
        *,
        month_path: Path | None = None,
    ) -> bool:
        """保存证据图片清理状态。

        Args:
            cycle_id: 已完成复核的周期编号。
            cleanup_pending: 是否仍有图片等待清理。
            failed_count: 本次清理失败的文件数量。
            month_path: 已定位的月库路径，省略时按编号查找。

        Returns:
            True  # 已更新对应记录
            False  # 记录不存在或没有留存清单
        """
        return self._update_record(
            cycle_id,
            "UPDATE cycle_records SET evidence_cleanup_pending = ?, evidence_cleanup_failed_count = ? "
            "WHERE cycle_id = ? AND reviewed_at IS NOT NULL AND retained_evidence_filenames IS NOT NULL",
            (int(cleanup_pending), failed_count, cycle_id),
            month_path=month_path,
        )

    def _update_record(
        self,
        cycle_id: str,
        statement: str,
        parameters: tuple,
        *,
        month_path: Path | None = None,
        cancel_event: Event | None = None,
    ) -> bool:
        """执行单条周期条件更新，遇到 SQLite 写锁竞争时重新连接并重试一次。"""
        for attempt_number in range(2):
            if cancel_event is not None and cancel_event.is_set():
                return False
            try:
                # 在定位周期的同一连接内更新，写事务的异常由原有重试流程处理。
                with self._locate_record(cycle_id, month_path=month_path, write_attempt=attempt_number) as match:
                    if match is None:
                        return False
                    connection = match[1]
                    if cancel_event is not None:
                        # 预审等锁时也须尽快响应停止，人工写入沿用原有等待期限。
                        connection.execute("PRAGMA busy_timeout = 250")
                    with connection:
                        connection.execute("BEGIN IMMEDIATE")
                        if cancel_event is not None and cancel_event.is_set():
                            return False
                        return connection.execute(statement, parameters).rowcount == 1
            except sqlite3.OperationalError as error:
                if not is_sqlite_busy_error(error):
                    raise
                if cancel_event is not None and cancel_event.is_set():
                    return False
                if attempt_number == 1:
                    raise
                if cancel_event is None:
                    time.sleep(0.1)
                else:
                    cancel_event.wait(0.1)
