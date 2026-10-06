"""封装 abnormal_events 表的读写操作。"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Literal


class AbnormalEventRepo:
    """管理运行库中的异常事件记录。"""

    @staticmethod
    def initialize_schema(connection: sqlite3.Connection) -> None:
        """初始化异常事件表，迁移旧结构和载荷并补齐字段。

        Args:
            connection: 初始化流程提供的数据库连接。

        Returns:
            返回示例：
                None  # 异常事件表已就绪
        """
        # 在调用方事务中迁移周期关联和已知事件内容。
        if not connection.in_transaction:
            connection.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(abnormal_events)")}
        if columns and (("session_id" in columns) == ("cycle_id" in columns)):
            raise ValueError("异常事件周期身份列冲突，停止初始化。")
        if "session_id" in columns:
            connection.execute("ALTER TABLE abnormal_events RENAME COLUMN session_id TO cycle_id")

            # 迁移历史载荷。
            AbnormalEventRepo.migrate_event_payloads(connection)

        # 在初始化连接中创建异常事件表。
        connection.execute("""
            CREATE TABLE IF NOT EXISTS abnormal_events (
                abnormal_event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                machine_id TEXT,
                cycle_id TEXT,
                reason TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                handled_at REAL,
                traceback_text TEXT
            );
        """)

        # 为已有运行库补齐处理时间，历史记录默认为待处理。
        columns = connection.execute("PRAGMA table_info(abnormal_events)")
        existing_columns = {column[1] for column in columns}
        if "handled_at" not in existing_columns:
            connection.execute("ALTER TABLE abnormal_events ADD COLUMN handled_at REAL")

        # 为已有运行库补齐技术堆栈，历史记录保持为空。
        if "traceback_text" not in existing_columns:
            connection.execute("ALTER TABLE abnormal_events ADD COLUMN traceback_text TEXT")

    @staticmethod
    def migrate_event_payloads(connection: sqlite3.Connection) -> None:
        """分批迁移历史异常事件中的周期字段。

        Args:
            connection: 已开启迁移事务的数据库连接。

        Returns:
            返回示例：
                None  # 历史载荷已迁移，事务仍由调用方提交或回滚
        """
        # 从首条历史事件开始分页。
        last_event_id = None
        while True:
            # 按稳定事件编号读取下一批完整载荷。
            query = "SELECT abnormal_event_id, payload_json FROM abnormal_events"
            parameters = ()
            if last_event_id is not None:
                query += " WHERE abnormal_event_id > ?"
                parameters = (last_event_id,)
            query += " ORDER BY abnormal_event_id LIMIT 16"

            # 读完本批并关闭查询游标。
            with closing(connection.execute(query, parameters)) as events:
                event_batch = events.fetchall()
            if not event_batch:
                break

            # 保留非 JSON 和未知结构，只迁移本项目定义的字段。
            for abnormal_event_id, payload_json in event_batch:
                try:
                    payload = json.loads(payload_json)
                except (ValueError, TypeError):
                    continue
                if not isinstance(payload, dict):
                    continue

                # 收集本项目定义的周期字段变更。
                changes = []
                if isinstance(payload.get("session_errors"), list):
                    changes.append((payload, "session_errors", "cycle_errors"))
                event_fields = {"event_type", "machine_id", "event_id", "payload"}
                if event_fields <= payload.keys():
                    if "session_id" in payload:
                        changes.append((payload, "session_id", "cycle_id"))
                    frequency = payload["payload"]
                    if (
                        payload["event_type"] == "FrequencyMeasured"
                        and isinstance(frequency, dict)
                    ):
                        frequency_fields = {
                            "session_id",
                            "frequency_meter_serial",
                            "value_hz",
                        }
                        if frequency_fields <= frequency.keys():
                            changes.append((frequency, "session_id", "cycle_id"))

                # 拒绝新旧字段冲突，并保存已迁移的事件内容。
                for target, old_key, new_key in changes:
                    if new_key in target:
                        raise ValueError(f"异常事件 {abnormal_event_id} 的周期字段冲突。")
                    target[new_key] = target.pop(old_key)
                if changes:
                    connection.execute(
                        "UPDATE abnormal_events SET payload_json=? "
                        "WHERE abnormal_event_id=?",
                        (json.dumps(payload, ensure_ascii=False), abnormal_event_id),
                    )

            # 从本批最后一条事件之后继续读取。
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

    def insert(
        self,
        created_at: float,
        machine_id: str,
        cycle_id: str | None,
        reason: str,
        payload_json: str,
        traceback_text: str | None = None,
    ) -> int:
        """插入一条异常事件记录。

        Args:
            created_at: 事件创建时间，Unix 时间戳。
            machine_id: 所属机器编号。
            cycle_id: 所属周期编号，无周期时为空。
            reason: 异常原因描述。
            payload_json: 已序列化的事件内容。
            traceback_text: 调用方提供的真实异常堆栈，没有时为空。

        Returns:
            返回示例：
                1  # 新增异常事件的自增主键
        """
        # 在运行库事务中写入异常事件并返回主键。
        with closing(sqlite3.connect(self.database_path, timeout=1)) as connection:
            with connection:
                cursor = connection.execute(
                    "INSERT INTO abnormal_events "
                    "(created_at, machine_id, cycle_id, reason, payload_json, traceback_text) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (created_at, machine_id, cycle_id, reason, payload_json, traceback_text),
                )
                return cursor.lastrowid

    def list_machine_ids(self) -> list[str]:
        """读取已有异常事件关联的机器编号。

        Args:
            无外部参数。

        Returns:
            返回示例：
                ["1", "2"]  # 有异常事件的机器编号
        """
        # 从异常事件表读取可用于筛选的机器编号。
        with closing(sqlite3.connect(self.database_path, timeout=1)) as connection:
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
        start_created_at: float | None = None,
        end_created_at: float | None = None,
        *,
        handling_status: Literal["pending", "handled"] | None = None,
    ) -> list[dict]:
        """按机器、完整周期编号和记录时间查询异常事件。

        Args:
            machine_id: 指定机器编号，None 表示全部机器。
            cycle_id: 完整周期编号，None 表示全部周期。
            start_created_at: 记录时间的 Unix 时间戳下界，包含该时刻。
            end_created_at: 记录时间的 Unix 时间戳上界，不包含该时刻。
            handling_status: pending 表示待处理，handled 表示已处理，None 表示全部。

        Returns:
            返回示例：
                [{
                    "abnormal_event_id": 5,  # 异常事件主键
                    "created_at": 1790496570.9,  # 记录写入时间戳
                    "machine_id": "1",  # 机器编号
                    "cycle_id": "session-1",  # 周期编号
                    "reason": "OCR 识别超时",  # 异常原因描述
                    "payload_json": "{}",  # 原始事件内容
                    "handled_at": None,  # 人工处理时间，待处理时为空
                }]
        """
        # 生成异常事件的筛选条件和查询参数。
        where_clause, parameters = build_event_filter(
            machine_id, cycle_id, start_created_at, end_created_at, handling_status,
        )

        # 生成按记录时间和主键倒序排列的查询。
        query = (
            "SELECT abnormal_event_id, created_at, machine_id, cycle_id, "
            "reason, payload_json, handled_at FROM abnormal_events"
            + where_clause
            + " ORDER BY created_at DESC, abnormal_event_id DESC"
        )

        # 执行查询并将结果转换为字段字典。
        with closing(sqlite3.connect(self.database_path, timeout=1)) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(query, parameters).fetchall()
            return [dict(row) for row in rows]

    def get_event_page(
        self,
        machine_id: str | None = None,
        cycle_id: str | None = None,
        start_created_at: float | None = None,
        end_created_at: float | None = None,
        *,
        handling_status: Literal["pending", "handled"] | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> dict:
        """在同一只读快照中读取异常总数与当前页。

        Args:
            machine_id: 可选机器编号。
            cycle_id: 可选完整周期编号。
            start_created_at: 包含的时间下界。
            end_created_at: 不包含的时间上界。
            handling_status: pending 表示待处理，handled 表示已处理，None 表示全部。
            limit: 当前页最多读取条数。
            offset: 跳过的匹配条数。

        Returns:
            {
                "events": [],  # 当前页异常事件
                "total": 0,  # 所有匹配事件的数量
            }
        """
        # 生成总数统计和当前页共用的筛选条件。
        where_clause, parameters = build_event_filter(
            machine_id, cycle_id, start_created_at, end_created_at, handling_status,
        )
        # 生成按时间和主键倒序的分页查询。
        query = (
            "SELECT abnormal_event_id, created_at, machine_id, cycle_id, reason, payload_json, handled_at "
            "FROM abnormal_events" + where_clause
            + " ORDER BY created_at DESC, abnormal_event_id DESC LIMIT ? OFFSET ?"
        )

        # 开启读事务，避免并发写入导致总数与当前页不一致。
        with closing(sqlite3.connect(self.database_path, timeout=1)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN")

            # 在同一快照中读取记录总数和当前页。
            total = connection.execute("SELECT COUNT(*) FROM abnormal_events" + where_clause, parameters).fetchone()[0]
            events = connection.execute(query, [*parameters, limit, offset]).fetchall()
            return {
                "events": [dict(event) for event in events],
                "total": total,
            }

    def get_event(self, abnormal_event_id: int) -> dict | None:
        """按异常事件主键读取完整记录。

        Args:
            abnormal_event_id: 异常事件主键。

        Returns:
            返回示例：
                {
                    "abnormal_event_id": 5,  # 异常事件主键
                    "created_at": 1790496570.9,  # 记录写入时间戳
                    "machine_id": "1",  # 机器编号
                    "cycle_id": "session-1",  # 周期编号
                    "reason": "OCR 识别超时",  # 异常原因描述
                    "payload_json": "{}",  # 原始事件内容
                    "traceback_text": None,  # 真实异常堆栈，没有时为空
                    "handled_at": None,  # 人工处理时间，待处理时为空
                }
                None  # 记录不存在
        """
        # 按主键读取一条异常记录。
        with closing(sqlite3.connect(self.database_path, timeout=1)) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                "SELECT abnormal_event_id, created_at, machine_id, cycle_id, "
                "reason, payload_json, handled_at, traceback_text "
                "FROM abnormal_events WHERE abnormal_event_id = ?",
                (abnormal_event_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def set_handling_status(
        self,
        abnormal_event_id: int,
        handling_status: Literal["pending", "handled"],
        handled_at: float,
    ) -> dict | None:
        """设置人工处理状态并在同一事务中返回保存结果。

        Args:
            abnormal_event_id: 异常事件主键。
            handling_status: pending 清除标记，handled 标记为已处理。
            handled_at: 本次标记使用的 Unix 时间戳。

        Returns:
            {
                "abnormal_event_id": 5,  # 异常事件主键
                "created_at": 1790496570.9,  # 原始记录时间
                "machine_id": "1",  # 机器编号
                "cycle_id": "session-1",  # 周期编号
                "reason": "OCR 识别超时",  # 原始异常原因
                "payload_json": "{}",  # 原始事件内容
                "traceback_text": None,  # 真实异常堆栈，没有时为空
                "handled_at": 1790496670.9,  # 首次处理时间，取消标记后为空
            }
            None  # 记录不存在
        """
        # 仅写入处理时间，重复标记保留首次时间。
        with closing(sqlite3.connect(self.database_path, timeout=1)) as connection, connection:
            connection.row_factory = sqlite3.Row
            connection.execute(
                "UPDATE abnormal_events SET handled_at = "
                "CASE WHEN ? = 'handled' THEN COALESCE(handled_at, ?) ELSE NULL END "
                "WHERE abnormal_event_id = ?",
                (handling_status, handled_at, abnormal_event_id),
            )

            # 从本次写入事务中返回事件，未找到时不创建记录。
            row = connection.execute(
                "SELECT abnormal_event_id, created_at, machine_id, cycle_id, "
                "reason, payload_json, handled_at, traceback_text "
                "FROM abnormal_events WHERE abnormal_event_id = ?",
                (abnormal_event_id,),
            ).fetchone()
            return dict(row) if row is not None else None


def build_event_filter(
    machine_id: str | None,
    cycle_id: str | None,
    start_created_at: float | None,
    end_created_at: float | None,
    handling_status: Literal["pending", "handled"] | None = None,
) -> tuple[str, list]:
    """为旧版查询与分页查询建立同一套异常筛选条件。

    Args:
        machine_id: 可选机器编号。
        cycle_id: 可选完整周期编号。
        start_created_at: 包含的时间下界。
        end_created_at: 不包含的时间上界。
        handling_status: pending 表示待处理，handled 表示已处理，None 表示全部。

    Returns:
        (
            " WHERE machine_id = ?",  # 参数化筛选语句
            ["1"],  # 与条件对应的参数
        )
    """
    # 组合机器和完整周期编号的精确筛选条件。
    conditions = []
    parameters = []
    if machine_id is not None:
        conditions.append("machine_id = ?")
        parameters.append(machine_id)
    if cycle_id is not None:
        conditions.append("cycle_id = ?")
        parameters.append(cycle_id)

    # 在排序前筛选包含下界、不包含上界的记录时间范围。
    if start_created_at is not None:
        conditions.append("created_at >= ?")
        parameters.append(start_created_at)
    if end_created_at is not None:
        conditions.append("created_at < ?")
        parameters.append(end_created_at)

    # 按处理时间是否为空筛选人工处理状态。
    if handling_status == "pending":
        conditions.append("handled_at IS NULL")
    elif handling_status == "handled":
        conditions.append("handled_at IS NOT NULL")

    return (
        " WHERE " + " AND ".join(conditions) if conditions else "",  # 仅使用固定列名和占位符
        parameters,  # 用户输入始终作为绑定参数
    )
