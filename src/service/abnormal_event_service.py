"""记录系统异常并提供异常查询与处理状态。"""

import logging
import time as system_time
from collections.abc import Callable
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from src.database import Database
from src.enums import AbnormalHandlingStatus
from src.exceptions import NotFoundError, OcrProcessError, ValidationError
from src.logging_config import format_exception_traceback, get_runtime_log_directory
from src.repo.abnormal_event_repo import AbnormalEventRepo
from src.repo.sqlite_config import DATABASE_WRITE_LOCK
from src.service.event_log_context import read_event_log_context


logger = logging.getLogger(__name__)


class AbnormalEventService:
    """写入系统异常并提供原始记录和人工处理标记。"""

    def __init__(
        self,
        abnormal_event_repo: AbnormalEventRepo,
        database_provider: Callable[[], Database | None] | None = None,
        log_directory: Path | None = None,
    ) -> None:
        """保存异常事件表访问对象。

        Args:
            abnormal_event_repo: 读取异常事件表的 Repo。
            database_provider: 返回当前运行数据库对象的可选函数。
            log_directory: 日志根目录，省略时使用桌面后端的运行日志目录。

        Returns:
            返回示例：
                None  # 异常事件服务已初始化
        """
        self.abnormal_event_repo = abnormal_event_repo
        self.database_provider = database_provider
        self.log_directory = log_directory or get_runtime_log_directory()

    def record_system_failure(self, reason: str, error: Exception) -> int:
        """记录无所属机台和周期的异常，交由仓储合并同原因的待处理记录。

        Args:
            reason: 可用于合并重复异常的固定原因。
            error: 批次中止时捕获的异常。

        Returns:
            已写入或合并的异常事件编号。
        """
        occurred_at = system_time.time()
        detail = str(error) or type(error).__name__
        traceback_text = error.traceback_text if isinstance(error, OcrProcessError) else None
        if traceback_text is None:
            traceback_text = format_exception_traceback(error)
        with DATABASE_WRITE_LOCK:
            event_id = self.abnormal_event_repo.insert(
                occurred_at, None, None, reason, detail=detail, traceback_text=traceback_text,
            )
        logger.info("系统异常已记录 abnormal_event_id=%s，原因：%s", event_id, reason)
        return event_id

    def list_machine_ids(self) -> dict[str, list[str]]:
        """读取异常事件关联的机器编号。

        Args:
            无外部参数。

        Returns:
            返回示例：
                {
                    "machine_ids": ["1", "2"],  # 有异常事件的机器编号
                }
        """
        return {
            "machine_ids": self.abnormal_event_repo.list_machine_ids(),
        }

    def list_events(
        self,
        machine_id: str | None = None,
        cycle_id: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        *,
        handling_status: AbnormalHandlingStatus | None = None,
        system_only: bool = False,
        keyword: str | None = None,
        page: int | None = None,
        page_size: int = 20,
        after_event_id: int | None = None,
    ) -> dict:
        """按机器、周期和首次或最近发生的本地日期查询异常列表。

        Args:
            machine_id: 指定机器编号，None 表示全部机器。
            cycle_id: 完整周期编号，None 表示全部周期。
            keyword: 原因、详情和现场编号的模糊检索词。
            start_date: 可选的本地记录开始日期。
            end_date: 可选的本地记录结束日期，包含整天。
            handling_status: pending 表示待处理，handled 表示已处理，None 表示全部。
            system_only: 是否只查询没有所属机器的系统级异常。
            page: 可选的一起始页码，None 沿用原始完整查询。
            page_size: 每页条数。
            after_event_id: 提醒已同步的编号，分页查询同时确认后续待处理记录。

        Returns:
            返回示例：
                {
                    "events": [{  # 异常事件列表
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
                    }],
                }
        """
        filters = prepare_event_filters(
            machine_id,
            cycle_id,
            start_date,
            end_date,
            handling_status,
            system_only,
            keyword,
        )

        # 未指定页码时读取全部匹配记录。
        if page is None:
            events = self.abnormal_event_repo.list_events(**filters)
            return {
                "events": events,
            }

        # 读取当前页的记录和异常提醒信息。
        result = self.abnormal_event_repo.get_event_page(
            **filters,
            limit=page_size,
            offset=(page - 1) * page_size,
            after_event_id=after_event_id,
        )

        # 补齐当前页的分页信息。
        result.update(
            page=page,
            page_size=page_size,
            total_pages=max(1, (result["total"] + page_size - 1) // page_size),
        )
        return result

    def get_event(self, abnormal_event_id: int) -> dict[str, dict]:
        """按主键读取一条完整异常事件。

        Args:
            abnormal_event_id: 异常事件主键。

        Returns:
            返回示例：
                {
                    "event": {  # 异常事件详情；不存在时为 None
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
                    },
                }
        """
        event = self.abnormal_event_repo.get_event(abnormal_event_id)
        if event is None:
            raise NotFoundError("未找到异常事件。")

        return {
            "event": event,
        }

    def set_handling_status(
        self,
        abnormal_event_id: int,
        handling_status: AbnormalHandlingStatus,
    ) -> dict[str, dict]:
        """保存异常事件的人工处理标记并返回完整事件。

        Args:
            abnormal_event_id: 异常事件主键。
            handling_status: pending 取消标记，handled 标记为已处理。

        Returns:
            {
                "event": {  # 更新后的异常事件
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
                },
            }
        """
        # 监测运行时通过运行数据库保存人工处理标记。
        database = self.database_provider() if self.database_provider is not None else None
        update_time = system_time.time()
        if database is None:
            event = self.abnormal_event_repo.set_handling_status(abnormal_event_id, handling_status, update_time)
        else:
            event = database.set_abnormal_event_handling(abnormal_event_id, handling_status, update_time)

        # 确认待修改的记录存在。
        if event is None:
            raise NotFoundError("未找到异常事件。")

        return {
            "event": event,
        }

    def get_log_context(self, abnormal_event_id: int) -> dict:
        """读取异常最近发生当天的上下文日志。

        Args:
            abnormal_event_id: 异常记录主键。

        Returns:
            片段状态、来源、定位方式、片段内行号和日志原文。
        """
        event = self.get_event(abnormal_event_id)["event"]
        return read_event_log_context(self.log_directory, event)

    def mark_pending_events_handled(self, event_ids: list[int] | None, filters: dict) -> dict:
        """按选定范围批量处理异常。

        Args:
            event_ids: 当前页勾选的编号，按筛选处理时为空值。
            filters: 用户确认的列表筛选条件。

        Returns:
            updated_count 为实际处理的记录数。
        """
        query_filters = prepare_event_filters(**filters)
        updated_count = self.abnormal_event_repo.mark_pending_events_handled(
            event_ids,
            system_time.time(),
            query_filters,
        )
        return {
            "updated_count": updated_count,
        }


def prepare_event_filters(
    machine_id: str | None = None,
    cycle_id: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    handling_status: AbnormalHandlingStatus | None = None,
    system_only: bool = False,
    keyword: str | None = None,
) -> dict:
    """统一解析列表和批量处理的查询范围。

    Args:
        machine_id, cycle_id, system_only, handling_status: 来源、周期和状态筛选。
        start_date, end_date: 包含首尾两天的本地日期范围。
        keyword: 需要匹配的原始文字。

    Returns:
        仓储查询使用的筛选字段和时间戳范围。
    """
    # 清理可选机器筛选，将空白转换为未指定。
    if machine_id is not None:
        machine_id = machine_id.strip() or None

    # 清理可选周期筛选，将空白转换为未指定。
    if cycle_id is not None:
        cycle_id = cycle_id.strip() or None

    # 拒绝同时筛选系统级异常和指定机器。
    if system_only and machine_id:
        raise ValidationError("系统级异常不能同时指定机器编号。")

    # 检查结束日期能否计算次日上界。
    if end_date == date.max:
        raise ValidationError("结束日期不能晚于 9999-12-30。")

    try:
        # 将本地开始日零点转换为 UTC 时间戳下界。
        start_create_time = None
        if start_date is not None:
            start_create_time = datetime.combine(start_date, time.min).astimezone(timezone.utc).timestamp()

        # 将本地结束日的次日零点转换为 UTC 时间戳上界。
        end_create_time = None
        if end_date is not None:
            end_boundary = datetime.combine(end_date + timedelta(days=1), time.min)
            end_create_time = end_boundary.astimezone(timezone.utc).timestamp()
    except (OverflowError, ValueError) as error:
        raise ValidationError("查询日期超出可用范围。") from error

    return {
        "machine_id": machine_id,
        "cycle_id": cycle_id,
        "start_create_time": start_create_time,
        "end_create_time": end_create_time,
        "handling_status": handling_status,
        "system_only": system_only,
        "keyword": keyword.strip() if keyword else None,
    }
