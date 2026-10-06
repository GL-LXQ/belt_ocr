"""管理本地数据库、机器表、实例锁、异常事件和周期结果写入。"""

import dataclasses
import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

from src.logging_config import summarize_log_reason
from src.config_util import AppConfig
from src.repo.machine_repo import MachineRepo
from src.repo.cycle_record_repo import CycleRecord, CycleRecordRepo
from src.repo.abnormal_event_repo import AbnormalEventRepo


logger = logging.getLogger(__name__)


def serialize_value(value):
    """将事件和运行状态转换为可写入 JSON 的数据。

    Args:
        value: 待转换的数据，支持数据类、集合、字典和路径。

    Returns:
        返回示例：
            {
                "machine_id": "M01",  # 机器编号
                "cycle_id": "session-1",  # 周期编号
            }
    """
    # 数据类逐字段转换，跳过处理回执和独立保存的技术堆栈。
    if dataclasses.is_dataclass(value):
        return {
            attribute.name: serialize_value(getattr(value, attribute.name))
            for attribute in dataclasses.fields(value)
            if attribute.name not in {"acknowledgement", "traceback_text"}
        }

    # 字典按键转字符串后逐项转换。
    if isinstance(value, dict):
        return {str(key): serialize_value(item) for key, item in value.items()}

    # 集合逐项转换为列表。
    if isinstance(value, (tuple, list, set)):
        return [serialize_value(item) for item in value]

    # 路径转换为字符串。
    if isinstance(value, Path):
        return str(value)

    # 其余标量原样返回。
    return value


class Database:
    def __init__(self, config: AppConfig) -> None:
        """初始化各表访问对象和连接状态。

        Args:
            config: 数据库路径配置。

        Returns:
            返回示例：
                None  # 数据库管理对象已初始化，尚未打开数据库
        """
        # 保存数据库配置。
        self.config = config

        # 创建机器与异常事件表的访问对象。
        self.machine_repo = MachineRepo(config.database_path)
        self.abnormal_event_repo = AbnormalEventRepo(config.recovery_path)

        # 创建周期记录写入锁。
        self._cycle_record_write_lock = threading.Lock()

        # 初始化实例锁文件与运行库连接状态。
        self.lock_file = None
        self.anchor_connection = None
        self.lock_acquired = False

    def initialize(self) -> None:
        """初始化运行库、实例锁和最终结果库。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 本次运行需要的数据库和实例锁已就绪
        """
        try:
            # 首次初始化时创建运行库并抢占实例锁。
            if not self.lock_acquired:
                self.initialize_runtime_database()

            # 每次调用都检查最终结果库结构。
            self.initialize_result_database()
        except Exception:
            # 初始化失败时释放连接和锁，下次调用重新检查双库。
            self.close()
            raise

        # 记录双库初始化完成及所在路径。
        logger.info("数据库初始化完成，业务库：%s，运行库：%s", self.config.database_path, self.config.recovery_path)

    def initialize_runtime_database(self) -> None:
        """锁定本地实例并创建本地运行表。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 本地运行库和异常事件表已就绪
        """
        # 取出运行库路径并创建所在目录。
        runtime_database_path = self.config.recovery_path
        runtime_database_path.parent.mkdir(parents=True, exist_ok=True)

        # 打开实例锁文件。
        lock_path = runtime_database_path.with_suffix(".lock")
        self.lock_file = lock_path.open("a+b")

        # 锁文件为空时写入一个占位字节。
        if lock_path.stat().st_size == 0:
            self.lock_file.write(b"0")
            self.lock_file.flush()
        self.lock_file.seek(0)

        # 对同一个运行库建立进程级独占锁。
        try:
            # Windows 使用 msvcrt 加锁。
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            # 其他平台使用 fcntl 加锁。
            else:
                import fcntl
                fcntl.flock(self.lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)

            # 标记本次运行已持有实例锁。
            self.lock_acquired = True
        except OSError:
            # 加锁失败时关闭锁文件并按已有实例退出。
            self.lock_file.close()
            self.lock_file = None
            raise RuntimeError("该监测系统已经在运行。") from None

        # 创建异常事件表。
        with closing(sqlite3.connect(runtime_database_path, timeout=1)) as connection:
            # 开启 WAL 日志与同步写入。
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=FULL")
            with connection:
                self.abnormal_event_repo.initialize_schema(connection)

        # 保持本次运行的运行库连接。
        self.anchor_connection = sqlite3.connect(runtime_database_path, check_same_thread=False)

    def initialize_result_database(self) -> None:
        """创建业务数据库中的机器表和周期结果表。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 机器表和周期结果表已就绪
        """
        # 创建业务数据库目录并打开连接。
        self.config.database_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.config.database_path)) as connection, connection:
            # 在业务库初始化时开启 WAL 日志模式。
            connection.execute("PRAGMA journal_mode=WAL")

            # 将建表和历史数据迁移放入同一事务。
            connection.execute("BEGIN IMMEDIATE")

            # 创建机器身份、绑定和维护信息表。
            self.machine_repo.create_table(connection)

            # 创建周期结果表并补齐复核字段和查询索引。
            CycleRecordRepo.initialize_schema(connection)

    def write_cycle_record(self, record: CycleRecord) -> None:
        """在事务中幂等写入本轮周期记录，并重试一次写锁竞争。

        Args:
            record: 本轮周期的业务字段和证据图片目录。

        Returns:
            返回示例：
                None  # 记录已写入或已存在相同内容，冲突时抛出异常
        """
        # 将业务字段整理为周期表对应的列值。
        record_values = CycleRecordRepo.serialize_record_values(record)

        # 串行执行周期记录的数据库事务。
        with self._cycle_record_write_lock:
            for attempt_number in range(2):
                try:
                    # 每次尝试都重新连接并执行完整事务。
                    with closing(
                        sqlite3.connect(self.config.database_path, timeout=3)
                    ) as connection:
                        with connection:
                            connection.execute("BEGIN IMMEDIATE")

                            # 在当前事务中核对已有内容或插入记录。
                            inserted = CycleRecordRepo.insert_or_verify_record(
                                connection,
                                record.cycle_id,
                                record_values,
                            )

                            # 记录本轮内容一致，跳过重复写入。
                            if not inserted:
                                logger.debug("周期记录已存在且内容一致，跳过重复写入 cycle_id=%s", record.cycle_id)
                                return
                    return
                except sqlite3.OperationalError as error:
                    # 识别当前 Python 版本提供的 SQLite 写锁错误信息。
                    error_name = getattr(error, "sqlite_errorname", None)
                    write_lock_busy = (
                        error_name.startswith("SQLITE_BUSY")
                        if error_name is not None
                        else str(error).lower() == "database is locked"
                    )
                    if not write_lock_busy or attempt_number == 1:
                        raise

                    # 关闭本次连接后等待下一次写入尝试。
                    logger.debug("周期记录写锁竞争，准备重试 cycle_id=%s", record.cycle_id)
                    time.sleep(0.1)

    def close(self) -> None:
        """关闭运行库连接并释放进程锁。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 运行库连接和实例锁已释放，关闭失败时抛出首次异常
        """
        first_error: Exception | None = None

        # 关闭本次运行保持的数据库连接。
        if self.anchor_connection is not None:
            try:
                self.anchor_connection.close()
            except Exception as error:
                first_error = error
            else:
                self.anchor_connection = None

        # 释放进程锁。
        if self.lock_file is not None:
            try:
                if self.lock_acquired and os.name == "nt":
                    import msvcrt
                    self.lock_file.seek(0)
                    msvcrt.locking(self.lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                    self.lock_acquired = False
                elif self.lock_acquired:
                    import fcntl
                    fcntl.flock(self.lock_file, fcntl.LOCK_UN)
                    self.lock_acquired = False
            except Exception as error:
                if first_error is None:
                    first_error = error

            # 关闭锁文件并复位持锁状态。
            try:
                self.lock_file.close()
            except Exception as error:
                if first_error is None:
                    first_error = error
            else:
                self.lock_file = None
                self.lock_acquired = False

        # 所有资源处理后抛出最先发生的关闭异常。
        if first_error is not None:
            raise first_error

    def save_abnormal_event(
        self,
        reason: str,
        event=None,
        machine_id: str = "",
        cycle_id: str | None = None,
        payload: dict | None = None,
        traceback_text: str | None = None,
    ) -> int:
        """保存业务事件或周期失败的异常记录。

        Args:
            reason: 异常原因描述。
            event: 对应的业务事件，未提供时使用独立字段。
            machine_id: 未提供业务事件时使用的机器编号。
            cycle_id: 未提供业务事件时使用的周期编号。
            payload: 未提供业务事件时保存的附加内容。
            traceback_text: 调用方提供的真实异常堆栈，没有时为空。

        Returns:
            返回示例：
                123  # 已写入本地运行库的异常事件主键
        """
        # 从事件或传入字段提取异常内容和周期编号。
        event_payload = serialize_value(event) if event is not None else payload or {}
        event_machine_id = event.machine_id if event is not None else machine_id
        event_cycle_id = event.cycle_id if event is not None else cycle_id

        # 写入异常事件记录。
        created_at = time.time()
        abnormal_event_id = self.abnormal_event_repo.insert(
            created_at,
            event_machine_id,
            event_cycle_id,
            reason,
            json.dumps(event_payload, ensure_ascii=False),
            traceback_text=traceback_text,
        )

        # 使用入库时间生成可搜索的异常定位日志。
        if logger.isEnabledFor(logging.INFO):
            record = logger.makeRecord(
                logger.name,
                logging.INFO,
                __file__,
                0,
                "异常事件已记录 abnormal_event_id=%s machine_id=%s cycle_id=%s，原因：%s",
                (abnormal_event_id, event_machine_id, event_cycle_id, summarize_log_reason(reason)),
                None,
                func="save_abnormal_event",
            )
            record.created = created_at
            record.msecs = (created_at - int(created_at)) * 1000
            logger.handle(record)
        return abnormal_event_id
