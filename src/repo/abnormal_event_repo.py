"""封装 abnormal_events 表的读写操作。"""

import json
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from src.enums import AbnormalHandlingStatus, EventType
from src.repo.sqlite_config import (
    DATABASE_WRITE_LOCK,
    SQLITE_BUSY_TIMEOUT_SECONDS,
    configure_sqlite_connection,
    is_sqlite_busy_error,
)


# 列表和分页共用结构化业务字段，技术堆栈单独在详情中读取。
EVENT_LIST_COLUMNS = (
    "abnormal_event_id, create_time, update_time, machine_id, cycle_id, "
    "event_type, event_id, reason, detail, frequency_meter_serial, "
    "frequency_value_hz, capacity, occupied, handling_status, occurrence_count, last_occurred_time"
)


def format_utc_time(timestamp: float) -> str:
    """将秒时间戳写成可按时间顺序比较的 UTC 微秒文本。"""
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="microseconds")


class AbnormalEventRepo:
    """管理运行库中的异常事件记录。"""

    @staticmethod
    def initialize_schema(connection: sqlite3.Connection) -> None:
        """在初始化事务中创建结构化异常表或重建旧表。

        Args:
            connection: 初始化流程提供的数据库连接。

        Returns:
            返回示例：
                None  # 异常表已迁移，提交或回滚由调用方完成
        """
        # 开启异常表初始化事务。
        if not connection.in_transaction:
            connection.execute("BEGIN IMMEDIATE")

        # 迁移旧版载荷并保留历史记录的主键。
        AbnormalEventRepo.prepare_event_table(connection)
        columns = {row[1] for row in connection.execute("PRAGMA table_info(abnormal_events)")}

        # 为存量记录补齐次数和最近发生时间列。
        if "occurrence_count" not in columns:
            connection.execute("ALTER TABLE abnormal_events ADD COLUMN occurrence_count INTEGER NOT NULL DEFAULT 1")
        if "last_occurred_time" not in columns:
            connection.execute("ALTER TABLE abnormal_events ADD COLUMN last_occurred_time TEXT")

        # 为铃铛轮询、稳定分页与设备故障合并建立索引。
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_abnormal_status_id ON abnormal_events (handling_status, abnormal_event_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_abnormal_created "
            "ON abnormal_events (create_time DESC, abnormal_event_id DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_abnormal_status_created "
            "ON abnormal_events (handling_status, create_time DESC, abnormal_event_id DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_abnormal_pending_device "
            "ON abnormal_events (COALESCE(machine_id, ''), event_type, reason, abnormal_event_id DESC) "
            "WHERE cycle_id IS NULL AND handling_status = 'pending'"
        )

        # 全部事件和按状态筛选的事件都按最近发生时间翻页。
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_abnormal_recent "
            "ON abnormal_events (last_occurred_time DESC, abnormal_event_id DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_abnormal_status_recent "
            "ON abnormal_events (handling_status, last_occurred_time DESC, abnormal_event_id DESC)"
        )

        # 旧记录按首次发生时间参与排序，分批写入与新记录相同的 UTC 格式。
        while legacy_rows := connection.execute(
            "SELECT abnormal_event_id, create_time FROM abnormal_events WHERE last_occurred_time IS NULL LIMIT 512"
        ).fetchall():
            connection.executemany(
                "UPDATE abnormal_events SET last_occurred_time = ? WHERE abnormal_event_id = ?",
                ((format_utc_time(created), event_id) for event_id, created in legacy_rows),
            )

    @staticmethod
    def prepare_event_table(connection: sqlite3.Connection) -> None:
        """创建异常表或将旧版事件载荷迁移到结构化字段。"""
        # 检查旧表和新表的周期身份列。
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(abnormal_events)")
        }
        if columns and (("session_id" in columns) == ("cycle_id" in columns)):
            raise ValueError("异常事件周期身份列冲突，停止初始化。")

        # 已经使用新结构的异常表直接沿用。
        legacy_columns = {"created_at", "handled_at", "payload_json", "session_id"}
        if columns and not columns.intersection(legacy_columns):
            return

        # 为新库或旧库迁移创建完整字段的异常表。
        table_name = "abnormal_events_migration" if columns else "abnormal_events"
        connection.execute(f"""
            CREATE TABLE {table_name} (
                abnormal_event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                create_time REAL NOT NULL,
                update_time REAL NOT NULL,
                machine_id TEXT,
                cycle_id TEXT,
                event_type TEXT,
                event_id TEXT,
                reason TEXT NOT NULL,
                detail TEXT,
                frequency_meter_serial TEXT,
                frequency_value_hz REAL,
                capacity INTEGER,
                occupied INTEGER,
                handling_status TEXT NOT NULL,
                traceback_text TEXT
            )
        """)
        if not columns:
            return

        # 保存不依赖旧字段的历史索引定义。
        index_rows = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' "
            "AND tbl_name = 'abnormal_events' AND sql IS NOT NULL"
        ).fetchall()
        index_statements = [
            statement
            for (statement,) in index_rows
            if not any(column in statement for column in legacy_columns)
        ]

        # 分批将旧记录和已知载荷字段写入新表。
        AbnormalEventRepo.migrate_legacy_events(connection, columns)

        # 将迁移表替换为正式异常表。
        connection.execute("DROP TABLE abnormal_events")
        connection.execute(
            "ALTER TABLE abnormal_events_migration RENAME TO abnormal_events"
        )
        # 恢复不依赖旧字段的历史索引。
        for statement in index_statements:
            connection.execute(statement)

    @staticmethod
    def migrate_legacy_events(
        connection: sqlite3.Connection,
        columns: set[str],
    ) -> None:
        """分批迁移异常记录的核心字段和历史 JSON 中的已知字段。

        Args:
            connection: 已开启初始化事务的真实连接。
            columns: 旧异常表的实际列名。

        Returns:
            返回示例：
                None  # 旧编号和核心字段已写入迁移表
        """
        # 按旧表实际结构选择周期、处理时间和技术堆栈列。
        cycle_column = "cycle_id" if "cycle_id" in columns else "session_id"
        handling_column = "handled_at" if "handled_at" in columns else "NULL"
        traceback_column = "traceback_text" if "traceback_text" in columns else "NULL"
        select_statement = (
            f"SELECT abnormal_event_id, created_at, machine_id, {cycle_column}, "
            f"reason, payload_json, {handling_column}, {traceback_column} "
            "FROM abnormal_events"
        )

        # 从首条历史记录开始按主键分批读取。
        last_event_id = None
        while True:
            query = select_statement
            parameters = ()
            if last_event_id is not None:
                query += " WHERE abnormal_event_id > ?"
                parameters = (last_event_id,)
            query += " ORDER BY abnormal_event_id LIMIT 16"

            # 读完并关闭本批游标后再插入新表。
            with closing(connection.execute(query, parameters)) as cursor:
                event_batch = cursor.fetchall()
            if not event_batch:
                break

            # 保留旧记录的主键、归属、时间、原因和技术堆栈。
            for legacy_event in event_batch:
                (
                    abnormal_event_id,
                    create_time,
                    machine_id,
                    cycle_id,
                    reason,
                    payload_json,
                    handled_at,
                    traceback_text,
                ) = legacy_event
                fields = extract_legacy_event_fields(
                    payload_json, reason, abnormal_event_id
                )
                handling_status = (
                    AbnormalHandlingStatus.PENDING
                    if handled_at is None
                    else AbnormalHandlingStatus.HANDLED
                )
                update_time = create_time if handled_at is None else handled_at

                # 将已知载荷内容写入明确字段，不保留原始 JSON。
                connection.execute(
                    "INSERT INTO abnormal_events_migration "
                    "(abnormal_event_id, create_time, update_time, machine_id, "
                    "cycle_id, "
                    "event_type, event_id, reason, detail, frequency_meter_serial, "
                    "frequency_value_hz, capacity, occupied, handling_status, "
                    "traceback_text) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        abnormal_event_id,
                        create_time,
                        update_time,
                        machine_id,
                        cycle_id,
                        fields["event_type"],
                        fields["event_id"],
                        reason,
                        fields["detail"],
                        fields["frequency_meter_serial"],
                        fields["frequency_value_hz"],
                        fields["capacity"],
                        fields["occupied"],
                        handling_status.value,
                        traceback_text,
                    ),
                )

            # 下一批从本批最后一条记录之后继续。
            last_event_id = event_batch[-1][0]

    def __init__(self, database_path: Path):
        """保存运行数据库路径。

        Args:
            database_path: 运行数据库文件路径。

        Returns:
            返回示例：
                None  # 初始化异常事件表访问对象
        """
        self.database_path = database_path
        self.notify_change: Callable[[int | None], None] | None = None

    def insert(
        self,
        create_time: float,
        machine_id: str | None,
        cycle_id: str | None,
        reason: str,
        *,
        event_type: EventType | None = None,
        event_id: str | None = None,
        detail: str | None = None,
        frequency_meter_serial: str | None = None,
        frequency_value_hz: float | None = None,
        capacity: int | None = None,
        occupied: int | None = None,
        traceback_text: str | None = None,
    ) -> int:
        """将明确的异常字段作为待处理记录写入运行库。

        Args:
            create_time: 业务确认异常的时间，Unix 时间戳。
            machine_id: 所属机器编号，系统级异常可为空。
            cycle_id: 所属周期编号，没有周期时为空。
            reason: 主要异常原因。
            event_type: 原始运行事件类型，没有对应事件时为空。
            event_id: 原始运行事件编号。
            detail: 与主要原因不重复的补充信息。
            frequency_meter_serial: 异常频率读数的频率仪序列号。
            frequency_value_hz: 异常频率读数。
            capacity: 拒收时的最大后台周期容量。
            occupied: 拒收时已经占用的后台周期数量。
            traceback_text: 真实异常堆栈。

        Returns:
            返回示例：
                1  # 新增或累计的异常记录主键
        """
        # 准备本次上报的定位字段和现场数值。
        event_fields = {
            "create_time": create_time,
            "machine_id": machine_id,
            "cycle_id": cycle_id,
            "event_type": event_type.value if event_type is not None else None,
            "reason": reason,
            "last_occurred_time": format_utc_time(create_time),
            "event_id": event_id,
            "detail": detail,
            "frequency_meter_serial": frequency_meter_serial,
            "frequency_value_hz": frequency_value_hz,
            "capacity": capacity,
            "occupied": occupied,
            "traceback_text": traceback_text,
        }

        # 每次 IO 中断和恢复期可能漏采都保留独立的现场记录。
        merge_pending = cycle_id is None and event_type not in (
            EventType.IO_INTERRUPTED, EventType.IO_BASELINE_RECEIVED,
        )
        for attempt_number in range(2):
            try:
                with closing(sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)) as connection:
                    configure_sqlite_connection(connection)
                    with connection:
                        # 在同一写事务内累计可合并的无周期故障。
                        connection.execute("BEGIN IMMEDIATE")
                        merged_event_id = merge_pending_event(connection, event_fields) if merge_pending else None
                        abnormal_event_id = merged_event_id
                        if merged_event_id is None:
                            # 新故障和每条周期异常分别保留独立编号。
                            cursor = connection.execute(
                                "INSERT INTO abnormal_events (create_time, update_time, machine_id, cycle_id, "
                                "event_type, reason, last_occurred_time, event_id, detail, frequency_meter_serial, "
                                "frequency_value_hz, capacity, occupied, traceback_text, handling_status) VALUES "
                                "(:create_time, :create_time, :machine_id, :cycle_id, :event_type, :reason, "
                                ":last_occurred_time, :event_id, :detail, :frequency_meter_serial, "
                                ":frequency_value_hz, :capacity, :occupied, :traceback_text, 'pending')",
                                event_fields,
                            )
                            abnormal_event_id = cursor.lastrowid
            except sqlite3.OperationalError as error:
                # 仅对 SQLite 写锁竞争进行一次有限重试。
                if not is_sqlite_busy_error(error) or attempt_number == 1:
                    raise
                time.sleep(0.1)
                continue

            # 提交成功后通知异常变更，并携带新增记录编号。
            if self.notify_change is not None:
                self.notify_change(abnormal_event_id if merged_event_id is None else None)
            return abnormal_event_id

    def list_machine_ids(self) -> list[str]:
        """读取已有异常事件关联的机器编号。

        Args:
            无外部参数。

        Returns:
            返回示例：
                ["1", "2"]  # 有异常事件的机器编号
        """
        # 从异常事件表读取可用于筛选的机器编号。
        with closing(
            sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        ) as connection:
            configure_sqlite_connection(connection)
            rows = connection.execute(
                "SELECT DISTINCT machine_id FROM abnormal_events "
                "WHERE machine_id IS NOT NULL AND machine_id != '' "
                "ORDER BY machine_id"
            ).fetchall()
            return [machine_id for (machine_id,) in rows]

    def list_events(
        self,
        machine_id: str | None = None,
        cycle_id: str | None = None,
        start_create_time: float | None = None,
        end_create_time: float | None = None,
        *,
        handling_status: AbnormalHandlingStatus | None = None,
        system_only: bool = False,
        keyword: str | None = None,
    ) -> list[dict]:
        """按机器、完整周期编号和首次或最近发生日期查询异常事件。

        Args:
            machine_id: 指定机器编号，None 表示全部机器。
            cycle_id: 完整周期编号，None 表示全部周期。
            start_create_time: 记录时间的 Unix 时间戳下界，包含该时刻。
            end_create_time: 记录时间的 Unix 时间戳上界，不包含该时刻。
            handling_status: pending 表示待处理，handled 表示已处理，None 表示全部。
            system_only: 是否只查询没有所属机器的系统级异常。
            keyword: 匹配原因、详情或现场标识的文字。

        Returns:
            返回示例：
                [{
                    "abnormal_event_id": 5,  # 异常事件主键
                    "create_time": 1790496570.9,  # 业务确认异常的时间
                    "update_time": 1790496670.9,  # 最后修改时间
                    "machine_id": "1",  # 机器编号
                    "cycle_id": "session-1",  # 周期编号
                    "reason": "OCR 识别超时",  # 异常原因描述
                    "event_type": "OCRTimeout",  # 原始事件类型，没有时为空
                    "event_id": "source-1",  # 原始事件编号，没有时为空
                    "detail": None,  # 补充信息，没有时为空
                    "frequency_meter_serial": None,  # 频率仪序列号
                    "frequency_value_hz": None,  # 异常频率读数
                    "capacity": None,  # 最大后台周期容量
                    "occupied": None,  # 已占用后台周期数量
                    "handling_status": "handled",  # 人工处理状态
                }]
        """
        # 生成异常事件的筛选条件和查询参数。
        where_clause, parameters = build_event_filter(
            machine_id,
            cycle_id,
            start_create_time,
            end_create_time,
            handling_status,
            system_only=system_only,
            keyword=keyword,
        )

        # 最近复发的故障排在前面，同一时刻按编号倒序。
        query = (
            "SELECT "
            + EVENT_LIST_COLUMNS
            + " FROM abnormal_events"
            + where_clause
            + " ORDER BY last_occurred_time DESC, abnormal_event_id DESC"
        )

        # 执行查询并将结果转换为字段字典。
        with closing(
            sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        ) as connection:
            configure_sqlite_connection(connection)
            connection.row_factory = sqlite3.Row
            rows = connection.execute(query, parameters).fetchall()
            return [format_event_row(row) for row in rows]

    def get_event_page(
        self,
        machine_id: str | None = None,
        cycle_id: str | None = None,
        start_create_time: float | None = None,
        end_create_time: float | None = None,
        *,
        handling_status: AbnormalHandlingStatus | None = None,
        system_only: bool = False,
        keyword: str | None = None,
        limit: int = 20,
        offset: int = 0,
        after_event_id: int | None = None,
    ) -> dict:
        """在同一只读快照中读取异常总数与当前页。

        Args:
            machine_id: 可选机器编号。
            cycle_id: 可选完整周期编号。
            start_create_time: 包含的时间下界。
            end_create_time: 不包含的时间上界。
            handling_status: pending 表示待处理，handled 表示已处理，None 表示全部。
            system_only: 是否只查询没有所属机器的系统级异常。
            keyword: 匹配原因、详情或现场标识的文字。
            limit: 当前页最多读取条数。
            offset: 跳过的匹配条数。
            after_event_id: 提醒已同步的编号，指定时查询后续待处理记录是否存在。

        Returns:
            {
                "events": [],  # 当前页异常事件
                "total": 0,  # 所有匹配事件的数量
                "latest_event_id": 0,  # 指定 after_event_id 时返回全库最新编号
                "has_new_pending_events": False,  # 编号基线之后是否存在待处理记录
            }
        """
        # 生成总数统计和当前页共用的筛选条件。
        where_clause, parameters = build_event_filter(
            machine_id,
            cycle_id,
            start_create_time,
            end_create_time,
            handling_status,
            system_only=system_only,
            keyword=keyword,
        )
        # 分页与完整列表使用相同的最近发生时间和编号顺序。
        query = (
            "SELECT "
            + EVENT_LIST_COLUMNS
            + " FROM abnormal_events"
            + where_clause
            + " ORDER BY last_occurred_time DESC, abnormal_event_id DESC LIMIT ? OFFSET ?"
        )

        # 开启读事务，避免并发写入导致总数与当前页不一致。
        with closing(
            sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        ) as connection:
            configure_sqlite_connection(connection)
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN")

            # 在同一快照中读取记录总数和当前页。
            total = connection.execute(
                "SELECT COUNT(*) FROM abnormal_events" + where_clause, parameters
            ).fetchone()[0]
            events = connection.execute(query, [*parameters, limit, offset]).fetchall()
            result = {
                "events": [format_event_row(event) for event in events],
                "total": total,
            }

            # 在同一读快照中确认全库编号基线和新增待处理记录，不受分页影响。
            if after_event_id is not None:
                result["latest_event_id"] = connection.execute(
                    "SELECT COALESCE(MAX(abnormal_event_id), 0) FROM abnormal_events"
                ).fetchone()[0]
                result["has_new_pending_events"] = bool(connection.execute(
                    "SELECT EXISTS(SELECT 1 FROM abnormal_events "
                    "WHERE abnormal_event_id > ? AND handling_status = ?)",
                    (after_event_id, AbnormalHandlingStatus.PENDING.value),
                ).fetchone()[0])
            return result

    def get_event(self, abnormal_event_id: int) -> dict | None:
        """按异常事件主键读取完整记录。

        Args:
            abnormal_event_id: 异常事件主键。

        Returns:
            返回示例：
                {
                    "abnormal_event_id": 5,  # 异常事件主键
                    "create_time": 1790496570.9,  # 业务确认异常的时间
                    "update_time": 1790496670.9,  # 最后修改时间
                    "machine_id": "1",  # 机器编号
                    "cycle_id": "session-1",  # 周期编号
                    "reason": "OCR 识别超时",  # 异常原因描述
                    "event_type": "OCRTimeout",  # 原始事件类型，没有时为空
                    "event_id": "source-1",  # 原始事件编号，没有时为空
                    "detail": None,  # 补充信息，没有时为空
                    "frequency_meter_serial": None,  # 频率仪序列号
                    "frequency_value_hz": None,  # 异常频率读数
                    "capacity": None,  # 最大后台周期容量
                    "occupied": None,  # 已占用后台周期数量
                    "handling_status": "handled",  # 人工处理状态
                    "traceback_text": None,  # 真实异常堆栈，没有时为空
                }
                None  # 记录不存在
        """
        # 按主键读取一条异常记录。
        with closing(
            sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        ) as connection:
            configure_sqlite_connection(connection)
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                f"SELECT {EVENT_LIST_COLUMNS}, traceback_text FROM abnormal_events "
                "WHERE abnormal_event_id = ?",
                (abnormal_event_id,),
            ).fetchone()
            return format_event_row(row) if row is not None else None

    def set_handling_status(
        self,
        abnormal_event_id: int,
        handling_status: AbnormalHandlingStatus,
        update_time: float,
    ) -> dict | None:
        """设置人工处理状态并在同一事务中返回保存结果。

        Args:
            abnormal_event_id: 异常事件主键。
            handling_status: pending 清除标记，handled 标记为已处理。
            update_time: 本次状态修改的 Unix 时间戳。

        Returns:
            {
                "abnormal_event_id": 5,  # 异常事件主键
                "create_time": 1790496570.9,  # 业务确认异常的时间
                "update_time": 1790496670.9,  # 最后修改时间
                "machine_id": "1",  # 机器编号
                "cycle_id": "session-1",  # 周期编号
                "reason": "OCR 识别超时",  # 原始异常原因
                "event_type": "OCRTimeout",  # 原始事件类型，没有时为空
                "event_id": "source-1",  # 原始事件编号，没有时为空
                "detail": None,  # 补充信息，没有时为空
                "frequency_meter_serial": None,  # 频率仪序列号
                "frequency_value_hz": None,  # 异常频率读数
                "capacity": None,  # 最大后台周期容量
                "occupied": None,  # 已占用后台周期数量
                "handling_status": "handled",  # 人工处理状态
                "traceback_text": None,  # 真实异常堆栈，没有时为空
            }
            None  # 记录不存在
        """
        for attempt_number in range(2):
            try:
                # 每次尝试都使用新连接完成完整事务。
                with closing(
                    sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
                ) as connection:
                    configure_sqlite_connection(connection)
                    with connection:
                        connection.row_factory = sqlite3.Row
                        connection.execute(
                            "UPDATE abnormal_events SET handling_status = ?, update_time = ? "
                            "WHERE abnormal_event_id = ?",
                            (handling_status.value, update_time, abnormal_event_id),
                        )

                        # 从本次写入事务中返回事件，未找到时不创建记录。
                        row = connection.execute(
                            f"SELECT {EVENT_LIST_COLUMNS}, traceback_text FROM abnormal_events "
                            "WHERE abnormal_event_id = ?",
                            (abnormal_event_id,),
                        ).fetchone()
                        event = format_event_row(row) if row is not None else None
            except sqlite3.OperationalError as error:
                # 仅对 SQLite 写锁竞争进行一次有限重试。
                if not is_sqlite_busy_error(error) or attempt_number == 1:
                    raise
                time.sleep(0.1)
                continue

            # 提交成功后通知状态变更，不将人工处理作为新增异常。
            if event is not None and self.notify_change is not None:
                self.notify_change(None)
            return event


    def mark_pending_events_handled(self, event_ids: list[int] | None, update_time: float, filters: dict) -> int:
        """按编号或筛选条件将待处理记录一次标为已处理。

        Args:
            event_ids: 勾选的事件编号，为空值时使用筛选条件。
            update_time: 本次人工处理的时间。
            filters: 与列表共用的已解析筛选条件。

        Returns:
            实际从待处理变为已处理的记录数。
        """
        # 已处理筛选与待处理记录没有交集。
        if filters.get("handling_status") == AbnormalHandlingStatus.HANDLED:
            return 0
        pending_filters = {**filters, "handling_status": AbnormalHandlingStatus.PENDING}
        where_clause, parameters = build_event_filter(**pending_filters)
        if event_ids is not None:
            where_clause += " AND abnormal_event_id IN (SELECT value FROM json_each(?))"
            parameters.append(json.dumps(event_ids))

        # 一次提交全部状态变化，与监测共用写锁。
        with closing(sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)) as connection:
            configure_sqlite_connection(connection)
            with DATABASE_WRITE_LOCK, connection:
                updated_count = connection.execute(
                    "UPDATE abnormal_events SET handling_status = 'handled', update_time = ?" + where_clause,
                    [update_time, *parameters],
                ).rowcount

        # 只为已提交的状态变化通知铃铛刷新。
        if updated_count and self.notify_change is not None:
            self.notify_change(None)
        return updated_count


def merge_pending_event(connection: sqlite3.Connection, event_fields: dict) -> int | None:
    """在当前写事务内累计同一未处理的无周期故障。

    Args:
        connection: 已持有写锁的 SQLite 连接。
        event_fields: 本次故障的定位字段、时间和现场数值。

    Returns:
        已累计的记录编号，未找到待处理记录时返回空值。
    """
    pending_row = connection.execute(
        "SELECT abnormal_event_id, last_occurred_time, create_time FROM abnormal_events "
        "WHERE cycle_id IS NULL AND handling_status = 'pending' "
        "AND COALESCE(machine_id, '') = COALESCE(:machine_id, '') "
        "AND event_type IS :event_type AND reason = :reason ORDER BY abnormal_event_id DESC LIMIT 1",
        event_fields,
    ).fetchone()
    if pending_row is None:
        return None

    # 历史记录缺少最近时间时，以原有首次发生时间为准。
    abnormal_event_id, last_occurrence_iso, create_time = pending_row
    last_occurrence_iso = last_occurrence_iso or format_utc_time(create_time)
    if event_fields["create_time"] < datetime.fromisoformat(last_occurrence_iso).timestamp():
        # 较早的后台写入可能晚到，补全首次发生时间并保留最近一次的详情。
        connection.execute(
            "UPDATE abnormal_events SET occurrence_count = occurrence_count + 1, create_time = MIN(create_time, ?), "
            "last_occurred_time = ? WHERE abnormal_event_id = ?",
            (event_fields["create_time"], last_occurrence_iso, abnormal_event_id),
        )
        return abnormal_event_id

    # 保存最近一次故障的发生时间、原始事件和现场数值。
    connection.execute(
        "UPDATE abnormal_events SET occurrence_count = occurrence_count + 1, "
        "update_time = MAX(update_time, :create_time), last_occurred_time = :last_occurred_time, event_id = :event_id, "
        "detail = :detail, frequency_meter_serial = :frequency_meter_serial, frequency_value_hz = :frequency_value_hz, "
        "capacity = :capacity, occupied = :occupied, traceback_text = :traceback_text "
        "WHERE abnormal_event_id = :abnormal_event_id",
        {**event_fields, "abnormal_event_id": abnormal_event_id},
    )
    return abnormal_event_id


def format_event_row(row: sqlite3.Row) -> dict:
    """将结构化记录转为接口字段，并补齐历史记录的最近发生时间。"""
    event = dict(row)
    if event["last_occurred_time"] is None:
        event["last_occurred_time"] = format_utc_time(event["create_time"])
    return event


def extract_legacy_event_fields(
    payload_json: str,
    reason: str,
    abnormal_event_id: int,
) -> dict:
    """将历史载荷中的已知信息转换为结构化字段和可读补充文本。

    Args:
        payload_json: 旧库中的 JSON 或历史文本。
        reason: 旧记录的主要异常原因。
        abnormal_event_id: 旧记录编号，用于报告字段冲突。

    Returns:
        返回示例：
            {
                "event_type": "FrequencyMeasured",  # 有效原始事件类型
                "event_id": "source-1",  # 原始事件编号
                "detail": None,  # 与主要原因不同的补充信息
                "frequency_meter_serial": "FM01",  # 频率仪序列号
                "frequency_value_hz": 0.0,  # 频率读数
                "capacity": None,  # 最大周期容量
                "occupied": None,  # 已占用周期数量
            }
    """
    # 为没有已知内容的旧载荷准备空字段。
    fields = {
        "event_type": None,
        "event_id": None,
        "detail": None,
        "frequency_meter_serial": None,
        "frequency_value_hz": None,
        "capacity": None,
        "occupied": None,
    }

    # 解析旧 JSON，无法解析的内容不参与字段迁移。
    try:
        payload = json.loads(payload_json)
    except (ValueError, TypeError):
        return fields
    if isinstance(payload, str):
        fields["detail"] = payload if payload and payload != reason else None
        return fields
    if not isinstance(payload, dict):
        return fields

    # 读取原始事件内容和历史周期错误字段。
    event_payload = payload.get("payload")
    sources = [payload]
    if isinstance(event_payload, dict):
        sources.append(event_payload)

    # 保留已知周期错误字段冲突时的初始化回滚行为。
    if isinstance(payload.get("session_errors"), list) and "cycle_errors" in payload:
        raise ValueError(f"异常事件 {abnormal_event_id} 的周期字段冲突。")

    # 检查历史 RuntimeEvent 中的新旧周期身份冲突。
    event_fields = {"event_type", "machine_id", "event_id", "payload"}
    if event_fields <= payload.keys():
        if "session_id" in payload and "cycle_id" in payload:
            raise ValueError(f"异常事件 {abnormal_event_id} 的周期字段冲突。")
        frequency_fields = {"session_id", "frequency_meter_serial", "value_hz"}
        if (
            payload["event_type"] == EventType.FREQUENCY_MEASURED.value
            and isinstance(event_payload, dict)
            and frequency_fields <= event_payload.keys()
            and "cycle_id" in event_payload
        ):
            raise ValueError(f"异常事件 {abnormal_event_id} 的周期字段冲突。")

    # 只迁移当前枚举仍支持的事件类型，历史类型记入补充说明。
    detail_parts = []
    legacy_event_type = payload.get("event_type")
    if isinstance(legacy_event_type, str) and legacy_event_type:
        try:
            fields["event_type"] = EventType(legacy_event_type).value
        except ValueError:
            detail_parts.append(f"历史事件类型：{legacy_event_type}")
    legacy_event_id = payload.get("event_id")
    if isinstance(legacy_event_id, str):
        fields["event_id"] = legacy_event_id

    # 从顶层或原始事件内容中提取频率字段。
    for source in sources:
        serial = source.get("frequency_meter_serial")
        if isinstance(serial, str):
            fields["frequency_meter_serial"] = serial
        frequency_value = source.get("value_hz")
        if isinstance(frequency_value, (int, float)) and not isinstance(
            frequency_value, bool
        ):
            fields["frequency_value_hz"] = frequency_value

        # 提取最大周期容量和实际占用数量。
        for field_name in ("capacity", "occupied"):
            value = source.get(field_name)
            if isinstance(value, int) and not isinstance(value, bool):
                fields[field_name] = value

        # 将已有消息加入补充文本。
        message = source.get("message")
        if isinstance(message, str) and message:
            detail_parts.append(message)

        # 将其他周期错误加入补充文本。
        errors = source.get("cycle_errors", source.get("session_errors"))
        if isinstance(errors, list):
            detail_parts.extend(
                error for error in errors if isinstance(error, str) and error
            )

        # 将历史 OCR 阶段转换为可读补充文本。
        phase = source.get("phase")
        if isinstance(phase, str) and phase:
            detail_parts.append(f"OCR 阶段：{phase}")

    # 合并原始事件中的文本，去除重复项和主要原因。
    if isinstance(event_payload, str) and event_payload:
        detail_parts.append(event_payload)
    additional_parts = [part for part in dict.fromkeys(detail_parts) if part != reason]
    fields["detail"] = "；".join(additional_parts) or None
    return fields


def build_event_filter(
    machine_id: str | None,
    cycle_id: str | None,
    start_create_time: float | None,
    end_create_time: float | None,
    handling_status: AbnormalHandlingStatus | None = None,
    *,
    system_only: bool = False,
    keyword: str | None = None,
) -> tuple[str, list]:
    """为旧版查询与分页查询建立同一套异常筛选条件。

    Args:
        system_only: 是否只查询没有所属机器的系统级异常。
        machine_id: 可选机器编号。
        cycle_id: 可选完整周期编号。
        start_create_time: 包含的时间下界。
        end_create_time: 不包含的时间上界。
        handling_status: pending 表示待处理，handled 表示已处理，None 表示全部。
        keyword: 按原因、详情和现场标识检索的原文。

    Returns:
        (
            " WHERE machine_id = ?",  # 参数化筛选语句
            ["1"],  # 与条件对应的参数
        )
    """
    # 按系统级或指定机器筛选异常来源。
    conditions = []
    parameters = []
    if system_only:
        conditions.append("(machine_id IS NULL OR machine_id = '')")
    elif machine_id is not None:
        conditions.append("machine_id = ?")
        parameters.append(machine_id)

    # 关键词按字面内容模糊匹配，参数中的百分号和下划线不作为通配符。
    if keyword:
        escaped_keyword = keyword.replace("!", "!!").replace("%", "!%").replace("_", "!_")
        search_columns = (
            "reason", "detail", "cycle_id", "machine_id", "frequency_meter_serial", "event_type", "event_id",
        )
        conditions.append("(" + " OR ".join(f"{column} LIKE ? ESCAPE '!'" for column in search_columns) + ")")
        parameters.extend([f"%{escaped_keyword}%"] * len(search_columns))

    # 筛选完整周期编号。
    if cycle_id is not None:
        conditions.append("cycle_id = ?")
        parameters.append(cycle_id)

    # 首次或最近一次发生时间须独立落在所选日期范围内。
    bounds = [
        (operator, value)
        for operator, value in ((">=", start_create_time), ("<", end_create_time))
        if value is not None
    ]
    if bounds:
        first_range = " AND ".join(f"create_time {operator} ?" for operator, _ in bounds)
        last_range = " AND ".join(f"last_occurred_time {operator} ?" for operator, _ in bounds)
        conditions.append(f"(({first_range}) OR ({last_range}))")

        # 首次发生时间使用秒时间戳，最近发生时间使用 UTC 文本。
        parameters.extend(value for _, value in bounds)
        parameters.extend(format_utc_time(value) for _, value in bounds)

    # 使用明确状态列筛选待处理或已处理的异常。
    if handling_status is not None:
        conditions.append("handling_status = ?")
        parameters.append(handling_status.value)

    return (
        " WHERE " + " AND ".join(conditions)
        if conditions
        else "",  # 仅使用固定列名和占位符
        parameters,  # 用户输入始终作为绑定参数
    )
