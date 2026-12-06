"""管理本地数据库、机器表、实例锁、异常事件和周期结果写入。"""

import logging
import os
import sqlite3
import time
from contextlib import closing
from datetime import date
from pathlib import Path

from src.enums import AbnormalHandlingStatus, EventType
from src.logging_config import summarize_log_reason
from src.config_util import AppConfig, DEFAULT_FREQUENCY_EXPOSURE, DEFAULT_FREQUENCY_REGION, DEFAULT_MOTION_BAND
from src.repo.machine_repo import MachineRepo
from src.repo.cycle_record_repo import CycleRecord, CycleRecordRepo, FrequencyRevision
from src.repo.abnormal_event_repo import AbnormalEventRepo
from src.repo.sqlite_config import (
    DATABASE_WRITE_LOCK,
    SQLITE_BUSY_TIMEOUT_SECONDS,
    configure_sqlite_connection,
    is_sqlite_busy_error,
)


logger = logging.getLogger(__name__)


def check_main_database(database_path: Path) -> None:
    """只读检查已有主库中的旧版周期表，保留原库及未合并的 WAL。"""
    if not database_path.is_file():
        return

    # 通过只读连接查询已提交到主库或 WAL 的表结构。
    uri = database_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)) as connection:
        legacy_table = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('cycle_records', 'measurement_records') LIMIT 1"
        ).fetchone()
    if legacy_table:
        raise ValueError(f"检测到旧版周期表 {legacy_table[0]}，请备份并移开旧主库后重建新库：{database_path}")


def initialize_database_schema(
    database_path: Path,
    machine_repo=None,
    *,
    default_motion_band: tuple[int, int] | None = DEFAULT_MOTION_BAND,
    default_frequency_region: tuple[int, int, int, int] = DEFAULT_FREQUENCY_REGION,
    default_frequency_exposure: float = DEFAULT_FREQUENCY_EXPOSURE,
) -> None:
    """在主库中检查旧周期表并初始化全局表。

    Args:
        database_path: 统一 SQLite 数据库路径。
        machine_repo: 可选机器仓储实例。
        default_motion_band: 旧库补列时使用的默认条带，值无效时传 None 并采用各机完整 ROI。
        default_frequency_region: 旧库补列使用的频率相机 ROI 默认值。
        default_frequency_exposure: 旧库补列使用的频率相机手动曝光默认值。

    Returns:
        None  # 数据库结构初始化完成
    """
    database_path.parent.mkdir(parents=True, exist_ok=True)
    machine_repository = machine_repo or MachineRepo(database_path)
    abnormal_event_repository = AbnormalEventRepo(database_path)
    # 首次并发切换 WAL 时，仅在三秒内重试真实锁冲突。
    retry_deadline = time.monotonic() + 3
    while True:
        try:
            check_main_database(database_path)
            with closing(
                sqlite3.connect(database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
            ) as connection:
                connection.execute("PRAGMA journal_mode=WAL")
                configure_sqlite_connection(connection)
                with connection:
                    connection.execute("BEGIN IMMEDIATE")
                    # 在当前事务中创建或幂等升级机器配置表。
                    machine_repository.create_table(
                        connection,
                        default_motion_band=default_motion_band,
                        default_frequency_region=default_frequency_region,
                        default_frequency_exposure=default_frequency_exposure,
                    )

                    # 初始化主库的异常事件表。
                    abnormal_event_repository.initialize_schema(connection)
            return
        except sqlite3.OperationalError as error:
            if not is_sqlite_busy_error(error) or time.monotonic() >= retry_deadline:
                raise

            # 关闭本次连接后等待另一初始化事务完成。
            time.sleep(0.05)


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

        # 创建机器、周期记录与异常事件表的访问对象。
        self.machine_repo = MachineRepo(config.database_path)
        self.cycle_record_repo = CycleRecordRepo(config.database_path)
        self.abnormal_event_repo = AbnormalEventRepo(config.database_path)

        # 串行执行所有数据库写入事务。
        self._database_write_lock = DATABASE_WRITE_LOCK

        # 初始化实例锁文件与运行库连接状态。
        self.lock_file = None
        self.anchor_connection = None
        self.lock_acquired = False

    def initialize(self, *, check_current_month: bool = False) -> None:
        """初始化运行库、实例锁和最终结果库。

        Args:
            check_current_month: 正式监测启动时检查已有当月库。

        Returns:
            返回示例：
                None  # 本次运行需要的数据库和实例锁已就绪
        """
        try:
            # 首次初始化时创建统一数据库并抢占实例锁。
            if not self.lock_acquired:
                self.initialize_runtime_database()

            initialize_database_schema(
                self.config.database_path,
                self.machine_repo,
                default_motion_band=self.config.displacement_filter.motion_band,
                default_frequency_region=self.config.default_roi,
                default_frequency_exposure=self.config.default_exposure,
            )

            if check_current_month:
                self.cycle_record_repo.check_month_database(date.today())
        except Exception:
            # 初始化失败时释放连接和锁。
            self.close()
            raise

        logger.info("主数据库初始化完成：%s", self.config.database_path)

    def initialize_runtime_database(self) -> None:
        """锁定本地实例并创建本地运行表。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 本地运行库和异常事件表已就绪
        """
        # 取出统一数据库路径并创建所在目录。
        runtime_database_path = self.config.database_path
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

        # 保持本次运行的主库连接。
        check_main_database(runtime_database_path)
        self.anchor_connection = sqlite3.connect(
            runtime_database_path,
            timeout=SQLITE_BUSY_TIMEOUT_SECONDS,
            check_same_thread=False,
        )
        self.anchor_connection.execute("PRAGMA journal_mode=WAL")
        configure_sqlite_connection(self.anchor_connection)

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

        # 串行执行数据库写入事务。
        with self._database_write_lock:
            for attempt_number in range(2):
                try:
                    # 按本地完成时间准备月库。
                    month_path = self.cycle_record_repo.ensure_month_database(record.finish_time)

                    # 补齐模拟或手工写入周期的机台快照。
                    machine_name = record.machine_name
                    if machine_name is None:
                        with closing(sqlite3.connect(self.config.database_path)) as main:
                            machine_row = main.execute(
                                "SELECT machine_name FROM machine WHERE id = ?",
                                (record.machine_id,),
                            ).fetchone()
                        machine_name = machine_row[0] if machine_row else None

                    # 每次尝试都重新连接并执行完整事务。
                    with closing(
                        sqlite3.connect(month_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
                    ) as connection:
                        configure_sqlite_connection(connection)
                        with connection:
                            connection.execute("BEGIN IMMEDIATE")

                            # 在当前事务中核对已有内容或插入记录。
                            inserted = CycleRecordRepo.insert_or_verify_record(
                                connection,
                                record.cycle_id,
                                record_values,
                                machine_name,
                            )

                            # 周期表触发器在当前事务中同步文字索引和 FTS5 数据。

                            # 记录本轮内容一致，跳过重复写入。
                            if not inserted:
                                logger.debug(
                                    '周期记录已存在且内容一致，跳过重复写入',
                                    extra={'cycle_id': record.cycle_id},
                                )
                                return
                    return
                except sqlite3.OperationalError as error:
                    # 仅对 SQLite 写锁竞争进行一次有限重试。
                    if not is_sqlite_busy_error(error) or attempt_number == 1:
                        raise

                    # 关闭本次连接后等待下一次写入尝试。
                    logger.debug(
                        '周期记录写锁竞争，准备重试',
                        extra={'cycle_id': record.cycle_id},
                    )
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
        *,
        create_time: float | None = None,
        machine_id: str = "",
        cycle_id: str | None = None,
        event_type: EventType | None = None,
        event_id: str | None = None,
        detail: str | None = None,
        frequency_meter_serial: str | None = None,
        frequency_value_hz: float | None = None,
        capacity: int | None = None,
        occupied: int | None = None,
        traceback_text: str | None = None,
    ) -> int:
        """串行保存结构化异常记录并输出异常定位日志。

        Args:
            reason: 主要异常原因。
            create_time: 业务确认异常的 Unix 时间戳，省略时在等待写锁前取当前时间。
            machine_id: 所属机器编号，没有机器时使用空字符串。
            cycle_id: 所属周期编号，没有周期时为空。
            event_type: 原始运行事件类型，没有对应事件时为空。
            event_id: 原始运行事件编号。
            detail: 与主要原因不重复的补充信息。
            frequency_meter_serial: 异常频率读数的频率仪序列号。
            frequency_value_hz: 异常频率读数。
            capacity: 拒收时的最大后台周期容量。
            occupied: 拒收时已经占用的后台周期数量。
            traceback_text: 真实异常堆栈，没有时为空。

        Returns:
            返回示例：
                123  # 已写入本地运行库的异常记录主键
        """
        # 未提供业务时间时，在等待写锁前固定当前时间。
        if create_time is None:
            create_time = time.time()

        # 在统一数据库写锁内完成一次数据库写入。
        with self._database_write_lock:
            abnormal_event_id = self.abnormal_event_repo.insert(
                create_time,
                machine_id,
                cycle_id,
                reason,
                event_type=event_type,
                event_id=event_id,
                detail=detail,
                frequency_meter_serial=frequency_meter_serial,
                frequency_value_hz=frequency_value_hz,
                capacity=capacity,
                occupied=occupied,
                traceback_text=traceback_text,
            )

        # 使用业务确认异常的时间生成可搜索的定位日志。
        log_record = logger.makeRecord(
            logger.name,
            logging.INFO,
            __file__,
            0,
            "异常事件已记录 abnormal_event_id=%s，原因：%s",
            (abnormal_event_id, summarize_log_reason(reason)),
            None,
            func="save_abnormal_event",
            extra={
                "abnormal_event_id": abnormal_event_id,
                "machine_id": machine_id or None,
                "cycle_id": cycle_id,
                "event_detail": detail,
                "traceback_text": traceback_text,
            },
        )
        log_record.created = create_time
        log_record.msecs = (create_time - int(create_time)) * 1000
        logger.handle(log_record)
        return abnormal_event_id

    def set_abnormal_event_handling(
        self,
        abnormal_event_id: int,
        handling_status: AbnormalHandlingStatus,
        update_time: float,
    ) -> dict | None:
        """在统一数据库写锁内更新异常事件处理状态。

        Args:
            abnormal_event_id: 异常事件主键。
            handling_status: 要保存的人工处理状态。
            update_time: 本次状态修改的 Unix 时间戳。

        Returns:
            {
                "abnormal_event_id": 5,  # 异常事件主键
                "handling_status": "handled",  # 更新后的处理状态
            }
            None  # 记录不存在
        """
        # 在统一数据库写锁内完成状态更新事务。
        with self._database_write_lock:
            return self.abnormal_event_repo.set_handling_status(
                abnormal_event_id,
                handling_status,
                update_time,
            )

    def complete_cycle_review(
        self,
        cycle_id: str,
        reviewed_at: str,
        reviewed_lines: str | None,
        retained_evidence_filenames: str,
        frequency: FrequencyRevision | None = None,
        *,
        expected_model_review_revision: str | None = None,
    ) -> bool:
        """在统一数据库写锁内保存周期记录的人工复核结论。

        Args:
            cycle_id: 待复核的周期编号。
            reviewed_at: UTC ISO 格式的复核时间。
            reviewed_lines: 人工文字 JSON；确认原结果时为 None。
            retained_evidence_filenames: 已验证留存图片文件名 JSON。
            frequency: 随本次复核提交的频率修订。
            expected_model_review_revision: 批量确认预览中取得的建议版本。

        Returns:
            True  # 本次完成了人工复核
            False  # 记录已复核或不属于待复核记录
        """
        # 在统一数据库写锁内完成人工复核写入，避免与产线落库争锁。
        with self._database_write_lock:
            return self.cycle_record_repo.complete_review(
                cycle_id,
                reviewed_at,
                reviewed_lines,
                retained_evidence_filenames,
                frequency,
                expected_model_review_revision=expected_model_review_revision,
            )

    def update_cycle_record(
        self,
        cycle_id: str,
        reviewed_lines: str | None = None,
        frequency: FrequencyRevision | None = None,
    ) -> bool:
        """在监测写锁内更新正常或已复核周期的文字和频率。

        Args:
            cycle_id: 正常或已复核的周期编号。
            reviewed_lines: 人工分类文字 JSON；None 表示不修改文字。
            frequency: 已校验的人工频率或清空操作；None 表示不修改频率。

        Returns:
            是否更新了对应记录。
        """
        with self._database_write_lock:
            return self.cycle_record_repo.update_record(cycle_id, reviewed_lines, frequency)

    def update_cycle_frequency(self, cycle_id: str, frequency: FrequencyRevision) -> bool:
        """在监测写锁内单独更新周期频率。

        Args:
            cycle_id: 正常或已复核的周期编号。
            frequency: 已校验的人工频率或清空操作。

        Returns:
            是否更新了对应记录。
        """
        with self._database_write_lock:
            return self.cycle_record_repo.update_frequency(cycle_id, frequency)

    def update_evidence_cleanup_status(
        self,
        cycle_id: str,
        cleanup_pending: bool,
        failed_count: int,
    ) -> bool:
        """在统一数据库写锁内回写证据图片清理状态。

        Args:
            cycle_id: 已完成复核的周期编号。
            cleanup_pending: 是否仍有图片等待清理。
            failed_count: 本次清理失败的文件数量。

        Returns:
            True  # 已更新对应记录
            False  # 记录不存在或没有留存清单
        """
        # 在统一数据库写锁内完成清理状态回写。
        with self._database_write_lock:
            return self.cycle_record_repo.update_evidence_cleanup_status(
                cycle_id,
                cleanup_pending,
                failed_count,
            )
