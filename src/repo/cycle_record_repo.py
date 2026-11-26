"""管理周期结果表的字段转换、写入、历史查询和人工复核。"""

import json
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from src.exceptions import CommitIntegrityConflictError
from src.repo.sqlite_config import (
    SQLITE_BUSY_TIMEOUT_SECONDS,
    configure_sqlite_connection,
    is_sqlite_busy_error,
)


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


@dataclass(frozen=True)
class FrequencyRevision:
    """保存已确认的人工频率，空值表示明确清空。"""

    value_hz: float | None


class CycleRecordRepo:
    """管理周期结果表结构、正式记录写入、历史读取和人工复核。"""

    TEXT_INDEX_SCHEMA_VERSION = 2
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

    @staticmethod
    def initialize_schema(connection: sqlite3.Connection) -> None:
        """初始化周期结果表，迁移旧结构和载荷并补齐字段与索引。

        Args:
            connection: 业务数据库初始化连接。

        Returns:
            返回示例：
                None  # 周期结果表、人工复核字段和查询索引已就绪
        """
        # 在调用方提交前保留全部结构和数据修改。
        if not connection.in_transaction:
            connection.execute("BEGIN IMMEDIATE")

        # 识别旧表并拒绝同时存在的两套业务结构。
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        migrating = "measurement_records" in tables
        if migrating and "cycle_records" in tables:
            raise ValueError("周期记录新旧表同时存在，停止初始化。")
        table_name = "measurement_records" if migrating else "cycle_records"
        if table_name in tables:
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table_name})")}
            expected_identity = "session_id" if migrating else "cycle_id"
            conflicting_identity = "cycle_id" if migrating else "session_id"
            if expected_identity not in columns or conflicting_identity in columns:
                raise ValueError("周期记录身份列冲突，停止初始化。")

        # 将历史表和周期身份列改为最终名称。
        if migrating:
            connection.execute("ALTER TABLE measurement_records RENAME TO cycle_records")
            connection.execute("ALTER TABLE cycle_records RENAME COLUMN session_id TO cycle_id")

            # 迁移历史载荷。
            CycleRecordRepo.migrate_frequency_payloads(connection)

            # 移除旧名称索引，后续按原列顺序建立新索引。
            connection.execute("DROP INDEX IF EXISTS idx_measurement_records_finish_session")
            connection.execute("DROP INDEX IF EXISTS idx_measurement_records_machine_finish_session")

        # 创建周期记录表。
        connection.execute("""
            CREATE TABLE IF NOT EXISTS cycle_records (
                cycle_id TEXT PRIMARY KEY,
                machine_id TEXT NOT NULL,
                start_time TEXT NOT NULL,
                finish_time TEXT NOT NULL,
                recognized_lines TEXT NOT NULL,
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
                evidence_cleanup_failed_count INTEGER NOT NULL DEFAULT 0
            );
        """)

        # 为已有开发库补齐人工复核字段。
        columns = connection.execute("PRAGMA table_xinfo(cycle_records)")
        existing_columns = {column[1] for column in columns}
        if "reviewed_at" not in existing_columns:
            connection.execute(
                "ALTER TABLE cycle_records ADD COLUMN reviewed_at TEXT"
            )
        if "reviewed_lines" not in existing_columns:
            connection.execute(
                "ALTER TABLE cycle_records ADD COLUMN reviewed_lines TEXT"
            )
        if "retained_evidence_filenames" not in existing_columns:
            connection.execute(
                "ALTER TABLE cycle_records ADD COLUMN retained_evidence_filenames TEXT"
            )
        if "evidence_cleanup_pending" not in existing_columns:
            connection.execute(
                "ALTER TABLE cycle_records ADD COLUMN evidence_cleanup_pending INTEGER NOT NULL DEFAULT 0"
            )
        if "evidence_cleanup_failed_count" not in existing_columns:
            connection.execute(
                "ALTER TABLE cycle_records ADD COLUMN evidence_cleanup_failed_count INTEGER NOT NULL DEFAULT 0"
            )

        # 为历史周期保留可空的表屏截图路径。
        if "frequency_image_path" not in existing_columns:
            connection.execute("ALTER TABLE cycle_records ADD COLUMN frequency_image_path TEXT")

        # 首次升级时将旧频率保存为原始采集值。
        if "original_frequency_hz" not in existing_columns:
            connection.execute("ALTER TABLE cycle_records ADD COLUMN original_frequency_hz REAL")
            connection.execute(
                "UPDATE cycle_records SET original_frequency_hz = final_frequency_hz "
                "WHERE final_frequency_hz IS NOT NULL"
            )

        # 用独立标志区分人工清空和从未修改。
        if "frequency_reviewed" not in existing_columns:
            connection.execute("ALTER TABLE cycle_records ADD COLUMN frequency_reviewed INTEGER NOT NULL DEFAULT 0")
        if "reviewed_frequency_hz" not in existing_columns:
            connection.execute(
                "ALTER TABLE cycle_records ADD COLUMN reviewed_frequency_hz REAL "
                "GENERATED ALWAYS AS (CASE WHEN frequency_reviewed THEN final_frequency_hz END)"
            )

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

        # 创建类别索引和自动同步触发器。
        CycleRecordRepo.initialize_text_index_schema(connection)
        connection.execute(f"PRAGMA user_version = {CycleRecordRepo.TEXT_INDEX_SCHEMA_VERSION}")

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
        if columns and columns != {"id", "cycle_id", "text_category", "text_value"}:
            raise ValueError("文字索引结构已变更，请确认后使用新开发数据库；现有数据库和证据图片未删除。")
        if not columns and connection.execute("SELECT 1 FROM cycle_records LIMIT 1").fetchone():
            raise ValueError("现有周期记录没有类别索引，请确认后使用新开发数据库，不自动迁移历史索引。")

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
            ON cycle_text_index (text_value, text_category, cycle_id)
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
                CASE WHEN line.type = 'object' THEN json_extract(line.value, '$.text') ELSE line.value END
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

        # 新增周期时生成有效文字索引。
        connection.execute(f"""
            CREATE TRIGGER IF NOT EXISTS cycle_records_after_insert_text_index
            AFTER INSERT ON cycle_records
            BEGIN
                INSERT OR IGNORE INTO cycle_text_index (cycle_id, text_category, text_value)
                {select_effective_text};
            END
        """)

        # 复核文字或类别变更时重建该周期的有效索引。
        connection.execute(f"""
            CREATE TRIGGER IF NOT EXISTS cycle_records_after_update_text_index
            AFTER UPDATE OF cycle_id, recognized_lines, reviewed_lines ON cycle_records
            WHEN OLD.cycle_id IS NOT NEW.cycle_id
                OR OLD.reviewed_lines IS NOT NEW.reviewed_lines
                OR (NEW.reviewed_lines IS NULL AND OLD.recognized_lines IS NOT NEW.recognized_lines)
            BEGIN
                DELETE FROM cycle_text_index WHERE cycle_id = OLD.cycle_id;
                INSERT OR IGNORE INTO cycle_text_index (cycle_id, text_category, text_value)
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
    def migrate_frequency_payloads(connection: sqlite3.Connection) -> None:
        """分批迁移历史频率明细中的周期归属字段。

        Args:
            connection: 已开启迁移事务的数据库连接。

        Returns:
            返回示例：
                None  # 历史载荷已迁移，事务仍由调用方提交或回滚
        """
        # 从首条历史记录开始分页。
        last_record_rowid = None
        while True:
            # 按稳定行号读取下一批完整载荷。
            query = "SELECT rowid, cycle_id, measurement_frequencies FROM cycle_records"
            parameters = ()
            if last_record_rowid is not None:
                query += " WHERE rowid > ?"
                parameters = (last_record_rowid,)
            query += " ORDER BY rowid LIMIT 16"

            # 读完本批并关闭查询游标。
            with closing(connection.execute(query, parameters)) as records:
                record_batch = records.fetchall()
            if not record_batch:
                break

            # 只修改频率明细对象的周期归属字段。
            for record_rowid, cycle_id, frequency_json in record_batch:
                try:
                    measurements = json.loads(frequency_json)
                    if not isinstance(measurements, list) or any(
                        not isinstance(item, dict) for item in measurements
                    ):
                        raise ValueError("频率明细必须是对象列表")

                    # 将旧周期字段替换为正式字段。
                    changed = False
                    for measurement in measurements:
                        if "session_id" in measurement:
                            if "cycle_id" in measurement:
                                raise ValueError("频率明细身份字段冲突")
                            measurement["cycle_id"] = measurement.pop("session_id")
                            changed = True
                except (ValueError, TypeError) as error:
                    raise ValueError(f"周期 {cycle_id} 的频率明细迁移失败：{error}") from error

                # 使用正式写入的序列化格式保存已修改明细。
                if changed:
                    serialized_measurements = json.dumps(
                        measurements,
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                    connection.execute(
                        "UPDATE cycle_records SET measurement_frequencies=? "
                        "WHERE cycle_id=?",
                        (serialized_measurements, cycle_id),
                    )

            # 从本批最后一条记录之后继续读取。
            last_record_rowid = record_batch[-1][0]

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
                )
        """
        # 按周期表的原始字段顺序转换列值。
        return (
            record.machine_id,
            record.start_time,
            record.finish_time,
            json.dumps(record.recognized_lines, ensure_ascii=False),
            record.final_frequency_hz,
            str(record.evidence_directory),
            json.dumps(record.measurement_frequencies, ensure_ascii=False, sort_keys=True),
            int(record.needs_review),
            record.review_reason,
            record.frequency_image_path,
        )

    @staticmethod
    def insert_or_verify_record(
        connection: sqlite3.Connection,
        cycle_id: str,
        record_values: tuple[str | int | float | None, ...],
    ) -> bool:
        """在调用方事务中核对已有周期内容或插入新记录。

        Args:
            connection: 调用方已经开启事务的数据库连接。
            cycle_id: 本次提交的周期编号。
            record_values: 按周期字段顺序转换的数据库列值。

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
            "needs_review, review_reason, frequency_image_path "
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
            "review_reason, frequency_image_path) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (cycle_id, *record_values),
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
        text_match_mode: str = "contains",
        text_length: str | int | None = None,
        additional_text_conditions: list[tuple[str, str]] | None = None,
    ) -> list[dict]:
        """按复核状态、机器、结束时间和有效文字分页读取周期历史。

        Args:
            review_status: None 表示全部，normal、pending、reviewed 表示查询状态。
            machine_id: None 表示全部机器，否则筛选指定机器。
            limit: 本页最多读取的记录数。
            offset: 跳过的记录数。
            start_finish_time: 可选的 UTC 结束时间下界。
            end_finish_time: 可选的 UTC 结束时间排他上界。
            text_query: 已标准化的查询文字，None 表示不筛选文字。
            text_match_mode: contains 表示字面包含，exact 表示整行相等。
            text_length: long、8、3、2 表示业务类别，None 表示不限类别。
            additional_text_conditions: 已标准化的附加文字条件。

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
        # 生成列表与总数共用的筛选条件。
        where_clause, parameters = self._build_record_filters(
            review_status,
            machine_id,
            start_finish_time,
            end_finish_time,
            text_query,
            text_match_mode,
            text_length,
            additional_text_conditions,
        )

        # 读取周期结果和对应机器名称。
        with closing(
            sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        ) as connection:
            configure_sqlite_connection(connection)
            connection.row_factory = sqlite3.Row
            return self._read_record_rows(connection, where_clause, parameters, limit, offset)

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
        text_match_mode: str = "contains",
        text_length: str | int | None = None,
        additional_text_conditions: list[tuple[str, str]] | None = None,
        max_total_count: int = MAX_RECORD_TOTAL_COUNT,
    ) -> dict:
        """在同一只读快照中统计并读取当前页周期记录。

        Args:
            review_status: None 表示全部，normal、pending、reviewed 表示查询状态。
            machine_id: None 表示全部机器，否则筛选指定机器。
            limit: 本页最多读取的记录数。
            offset: 跳过的记录数。
            start_finish_time: 可选的 UTC 结束时间下界。
            end_finish_time: 可选的 UTC 结束时间排他上界。
            text_query: 已标准化的查询文字，None 表示不筛选文字。
            text_match_mode: contains 表示字面包含，exact 表示整行相等。
            text_length: long、8、3、2 表示业务类别，None 表示不限类别。
            additional_text_conditions: 已标准化的附加文字条件。
            max_total_count: 总数统计与可翻页记录上限，超过时截断并标记 total_capped。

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
                    "total": 1,  # 同一快照中统计到的记录数，超过上限时封顶为 max_total_count
                    "total_capped": False,  # 命中记录是否超过上限
                }
        """
        # 为统计和当前页生成同一组筛选条件。
        where_clause, parameters = self._build_record_filters(
            review_status,
            machine_id,
            start_finish_time,
            end_finish_time,
            text_query,
            text_match_mode,
            text_length,
            additional_text_conditions,
        )

        # 显式开启读事务，保持两次查询使用同一快照。
        with closing(
            sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        ) as connection, connection:
            configure_sqlite_connection(connection)
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN")

            # 最多统计到上限加一条，避免大范围查询扫描全部历史记录。
            counted_rows = connection.execute(
                "SELECT COUNT(*) FROM (SELECT 1 FROM cycle_records AS record"
                + where_clause
                + " LIMIT ?)",
                (*parameters, max_total_count + 1),
            ).fetchone()[0]
            total_capped = counted_rows > max_total_count
            total = max_total_count if total_capped else counted_rows

            # 仅允许读取上限以内的记录，防止深分页偏移扫描。
            if offset >= max_total_count:
                records: list[dict] = []
            else:
                effective_limit = min(limit, max_total_count - offset)
                records = self._read_record_rows(
                    connection,
                    where_clause,
                    parameters,
                    effective_limit,
                    offset,
                )
        return {
            "records": records,
            "total": total,
            "total_capped": total_capped,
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
            "COALESCE(machine.machine_name, record.machine_id) AS machine_name, "
            "record.finish_time, record.recognized_lines, "
            "record.final_frequency_hz, record.original_frequency_hz, record.reviewed_frequency_hz, "
            "record.frequency_reviewed, record.evidence_directory, record.needs_review, "
            "record.reviewed_at, record.reviewed_lines, "
            "record.retained_evidence_filenames, record.evidence_cleanup_pending, "
            "record.evidence_cleanup_failed_count "
            "FROM cycle_records AS record "
            "LEFT JOIN machine ON CAST(machine.id AS TEXT) = record.machine_id"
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
        text_match_mode: str,
        text_length: str | int | None,
        additional_text_conditions: list[tuple[str, str]] | None,
    ) -> tuple[str, list[str | int]]:
        """整理周期记录列表和总数共用的 SQL 条件与绑定参数。

        Args:
            review_status: None 或 normal、pending、reviewed。
            machine_id: 可选机器编号。
            start_finish_time: 可选的 UTC 结束时间下界。
            end_finish_time: 可选的 UTC 结束时间排他上界。
            text_query: 已标准化的查询文字，空值表示不筛选文字。
            text_match_mode: contains 表示字面包含，exact 表示整行相等。
            text_length: long、8、3、2 表示业务类别，None 表示不限类别。
            additional_text_conditions: 已标准化的附加文字条件。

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
            conditions.append("record.needs_review = 1 AND record.reviewed_at IS NULL")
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
                text_match_mode,
                condition_length,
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
        text_match_mode: str,
        text_length: str | int | None,
    ) -> tuple[str | None, list[str | int]]:
        """构造一组文字条件对应的周期级筛选 SQL。

        Args:
            text_query: 已标准化的查询文字。
            text_match_mode: contains 表示字面包含，exact 表示整行相等。
            text_length: long、8、3、2 表示业务类别，None 表示不限类别。

        Returns:
            tuple[str | None, list[str | int]]  # SQL 条件和绑定参数
        """
        parameters: list[str | int] = []
        if text_query:
            # 固定上限类别输满对应位数时，模糊包含与精确相等结果一致，直接走精确索引。
            category_max_length = (
                CycleRecordRepo.FIXED_CATEGORY_MAX_LENGTHS.get(str(text_length))
                if text_length is not None
                else None
            )
            use_exact_index = text_match_mode == "exact" or (
                text_match_mode == "contains"
                and category_max_length is not None
                and len(text_query) == category_max_length
            )
            if use_exact_index:
                text_condition = "text_index.text_value = ?"
                parameters.append(text_query)
            elif text_match_mode == "contains" and len(text_query) >= 3:
                # FTS5 先筛选三字符候选，再用字面包含确认结果。
                text_condition = (
                    "cycle_text_fts MATCH ? AND instr(text_index.text_value, ?) > 0"
                )
                parameters.extend([
                    '"' + text_query.replace('"', '""') + '"',
                    text_query,
                ])
            else:
                text_condition = "instr(text_index.text_value, ?) > 0"
                parameters.append(text_query)

            # 将业务类别限制加入同一条文字索引条件。
            if text_length is not None:
                text_condition += " AND text_index.text_category = ?"
                parameters.append(str(text_length))

            # 将文字和类别条件绑定到同一索引行，再按周期筛选。
            text_source = "cycle_text_index AS text_index"
            use_correlated_text_filter = (
                text_match_mode == "contains"
                and not use_exact_index
                and len(text_query) < 3
            )
            if (
                text_match_mode == "contains"
                and not use_exact_index
                and len(text_query) >= 3
            ):
                text_source += (
                    " JOIN cycle_text_fts AS text_search"
                    " ON text_search.rowid = text_index.id"
                )

            # 短关键词按周期检查是否存在符合条件的文字行。
            if use_correlated_text_filter:
                return (
                    "EXISTS (SELECT 1 FROM "
                    + text_source
                    + " WHERE text_index.cycle_id = record.cycle_id AND "
                    + text_condition
                    + ")",
                    parameters,
                )

            # 精确匹配和 FTS5 查询先从文字索引取得符合条件的周期编号。
            return (
                "record.cycle_id IN (SELECT text_index.cycle_id FROM "
                + text_source
                + " WHERE "
                + text_condition
                + ")",
                parameters,
            )
        if text_length is None:
            return None, parameters

        # 没有文字查询时，只按业务类别筛选文字索引。
        parameters.append(str(text_length))
        return (
            "EXISTS (SELECT 1 FROM cycle_text_index AS text_index "
            "WHERE text_index.cycle_id = record.cycle_id AND text_index.text_category = ?)",
            parameters,
        )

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
        # 使用同一连接和一条 SQL 读取两项检测统计。
        with closing(
            sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        ) as connection:
            configure_sqlite_connection(connection)
            row = connection.execute(
                """
                SELECT
                    COUNT(*) AS recognition_count,
                    COALESCE(
                        SUM(
                            CASE
                                WHEN needs_review = 1 AND reviewed_at IS NULL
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
        # 通过机器索引跳跃定位每台出现过的机器，避免扫描全部周期记录。
        with closing(
            sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        ) as connection:
            configure_sqlite_connection(connection)
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "WITH RECURSIVE historical_machines(machine_id) AS ("
                "SELECT MIN(machine_id) FROM cycle_records "
                "UNION ALL "
                "SELECT ("
                "SELECT MIN(machine_id) FROM cycle_records "
                "WHERE machine_id > historical_machines.machine_id"
                ") FROM historical_machines "
                "WHERE historical_machines.machine_id IS NOT NULL"
                ") SELECT history.machine_id, "
                "COALESCE(machine.machine_name, history.machine_id) AS machine_name "
                "FROM historical_machines AS history "
                "LEFT JOIN machine ON CAST(machine.id AS TEXT) = history.machine_id "
                "WHERE history.machine_id IS NOT NULL "
                "ORDER BY machine_name, history.machine_id"
            ).fetchall()
        return [dict(row) for row in rows]

    def get_record(self, cycle_id: str) -> dict | None:
        """按周期编号读取一条周期记录的完整查看字段。

        Args:
            cycle_id: 待查看的周期编号。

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
        # 按周期编号读取周期详情及对应机器名称。
        with closing(
            sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        ) as connection:
            configure_sqlite_connection(connection)
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                "SELECT record.cycle_id, record.machine_id, "
                "COALESCE(machine.machine_name, record.machine_id) AS machine_name, "
                "record.start_time, record.finish_time, record.recognized_lines, "
                "record.final_frequency_hz, record.original_frequency_hz, record.reviewed_frequency_hz, "
                "record.frequency_reviewed, record.evidence_directory, record.frequency_image_path, "
                "record.needs_review, record.review_reason, "
                "record.reviewed_at, record.reviewed_lines, "
                "record.retained_evidence_filenames, record.evidence_cleanup_pending, "
                "record.evidence_cleanup_failed_count "
                "FROM cycle_records AS record "
                "LEFT JOIN machine ON CAST(machine.id AS TEXT) = record.machine_id "
                "WHERE record.cycle_id = ?",
                (cycle_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def complete_review(
        self,
        cycle_id: str,
        reviewed_at: str,
        reviewed_lines: str | None,
        retained_evidence_filenames: str,
        frequency: FrequencyRevision | None = None,
    ) -> bool:
        """只对尚未复核的周期记录写入人工结论。

        Args:
            cycle_id: 待复核的周期编号。
            reviewed_at: UTC ISO 格式的复核时间。
            reviewed_lines: 人工文字 JSON；确认原结果时为 None。
            retained_evidence_filenames: 已验证留存图片文件名 JSON。
            frequency: 人工频率修订，省略时保持原频率。

        Returns:
            返回示例：
                True  # 本次完成了人工复核
                False  # 记录已复核或不属于待复核记录
        """
        # 只有本次提交了频率，才连同文字和留存清单一起更新。
        assignments = "reviewed_at = ?, reviewed_lines = ?, retained_evidence_filenames = ?"
        parameters = (reviewed_at, reviewed_lines, retained_evidence_filenames)
        if frequency is not None:
            assignments += ", frequency_reviewed = 1, final_frequency_hz = ?"
            parameters += (frequency.value_hz,)

        # 只受理首个待复核提交。
        return self._update_record(
            f"UPDATE cycle_records SET {assignments}, evidence_cleanup_pending = 1, evidence_cleanup_failed_count = 0 "
            "WHERE cycle_id = ? AND needs_review = 1 AND reviewed_at IS NULL",
            (*parameters, cycle_id),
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

    def update_evidence_cleanup_status(
        self,
        cycle_id: str,
        cleanup_pending: bool,
        failed_count: int,
    ) -> bool:
        """保存证据图片清理状态。

        Args:
            cycle_id: 已完成复核的周期编号。
            cleanup_pending: 是否仍有图片等待清理。
            failed_count: 本次清理失败的文件数量。

        Returns:
            True  # 已更新对应记录
            False  # 记录不存在或没有留存清单
        """
        return self._update_record(
            "UPDATE cycle_records SET evidence_cleanup_pending = ?, evidence_cleanup_failed_count = ? "
            "WHERE cycle_id = ? AND reviewed_at IS NOT NULL AND retained_evidence_filenames IS NOT NULL",
            (int(cleanup_pending), failed_count, cycle_id),
        )

    def _update_record(self, statement: str, parameters: tuple) -> bool:
        """执行单条周期条件更新，遇到 SQLite 写锁竞争时重新连接并重试一次。"""
        for attempt_number in range(2):
            try:
                with closing(sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)) as connection:
                    configure_sqlite_connection(connection)
                    with connection:
                        connection.execute("BEGIN IMMEDIATE")
                        return connection.execute(statement, parameters).rowcount == 1
            except sqlite3.OperationalError as error:
                if not is_sqlite_busy_error(error) or attempt_number == 1:
                    raise
                time.sleep(0.1)
