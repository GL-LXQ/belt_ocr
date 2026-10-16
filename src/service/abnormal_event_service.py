"""向异常事件页面提供结构化查询结果和处理状态。"""

import logging
import sqlite3
import time as system_time
from datetime import date, datetime, time, timedelta, timezone
from collections.abc import Callable
from src.enums import AbnormalHandlingStatus

from src.logging_config import summarize_log_reason
from src.repo.abnormal_event_repo import AbnormalEventRepo
from src.database import Database
from src.exceptions import AbnormalEventServiceError


logger = logging.getLogger(__name__)


class AbnormalEventService:
    """向异常事件页面提供原始记录和人工处理标记。"""

    def __init__(
        self,
        abnormal_event_repo: AbnormalEventRepo,
        database_provider: Callable[[], Database | None] | None = None,
    ) -> None:
        """保存异常事件表访问对象。

        Args:
            abnormal_event_repo: 读取异常事件表的 Repo。
            database_provider: 返回当前运行数据库对象的可选函数。

        Returns:
            返回示例：
                None  # 异常事件服务已初始化
        """
        self.abnormal_event_repo = abnormal_event_repo
        self.database_provider = database_provider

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
        # 读取机器选项并转换数据库读取错误。
        try:
            return {
                "machine_ids": self.abnormal_event_repo.list_machine_ids(),
            }
        except sqlite3.Error as error:
            # 记录数据库读取故障。
            logger.exception("异常机器读取失败，原因：%s", summarize_log_reason(error))

            # 抛出可直接展示的业务提示。
            raise AbnormalEventServiceError("异常机器读取失败。") from error

    def list_events(
        self,
        machine_id: str | None = None,
        cycle_id: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        *,
        handling_status: AbnormalHandlingStatus | None = None,
        system_only: bool = False,
        page: int | None = None,
        page_size: int = 20,
        after_event_id: int | None = None,
    ) -> dict:
        """按机器、周期和本地日期查询结构化异常列表。

        Args:
            machine_id: 指定机器编号，None 表示全部机器。
            cycle_id: 完整周期编号，None 表示全部周期。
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
        # 清理可选机器筛选，将空白转换为未指定。
        if machine_id is not None:
            machine_id = machine_id.strip() or None

        # 清理可选周期筛选，将空白转换为未指定。
        if cycle_id is not None:
            cycle_id = cycle_id.strip() or None

        # 将本地开始日零点转换为 UTC 时间戳下界。
        start_create_time = None
        if start_date is not None:
            start_create_time = (
                datetime.combine(start_date, time.min)
                .astimezone(timezone.utc)
                .timestamp()
            )

        # 将本地结束日的次日零点转换为 UTC 时间戳上界。
        end_create_time = None
        if end_date is not None:
            end_create_time = (
                datetime.combine(end_date + timedelta(days=1), time.min)
                .astimezone(timezone.utc)
                .timestamp()
            )

        # 读取符合机器、周期和记录时间条件的异常事件。
        try:
            if page is None:
                events = self.abnormal_event_repo.list_events(
                    machine_id,
                    cycle_id,
                    start_create_time=start_create_time,
                    end_create_time=end_create_time,
                    handling_status=handling_status,
                    system_only=system_only,
                )
                result = {
                    "events": events,
                }
            else:
                result = self.abnormal_event_repo.get_event_page(
                    machine_id,
                    cycle_id,
                    start_create_time=start_create_time,
                    end_create_time=end_create_time,
                    handling_status=handling_status,
                    system_only=system_only,
                    limit=page_size,
                    offset=(page - 1) * page_size,
                    after_event_id=after_event_id,
                )

                # 补齐分页信息。
                result.update(
                    page=page,
                    page_size=page_size,
                    total_pages=max(1, (result["total"] + page_size - 1) // page_size),
                )
        except sqlite3.Error as error:
            # 记录数据库读取故障。
            logger.exception(
                "异常事件读取失败 machine_id=%s cycle_id=%s，原因：%s",
                machine_id,
                cycle_id,
                summarize_log_reason(error),
            )

            # 抛出可直接展示的业务提示。
            raise AbnormalEventServiceError("异常事件读取失败。") from error

        return result

    def get_event(self, abnormal_event_id: int) -> dict[str, dict | None]:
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
                {
                    "event": None,  # 主键没有对应事件
                }
        """
        # 按主键读取记录并转换数据库读取错误。
        try:
            event = self.abnormal_event_repo.get_event(abnormal_event_id)
        except sqlite3.Error as error:
            # 记录数据库读取故障。
            logger.exception(
                "异常详情读取失败 abnormal_event_id=%s，原因：%s",
                abnormal_event_id,
                summarize_log_reason(error),
            )

            # 抛出可直接展示的业务提示。
            raise AbnormalEventServiceError("异常详情读取失败。") from error

        return {
            "event": event,
        }

    def set_handling_status(
        self,
        abnormal_event_id: int,
        handling_status: AbnormalHandlingStatus,
    ) -> dict[str, dict | None]:
        """保存异常事件的人工处理标记并返回完整事件。

        Args:
            abnormal_event_id: 异常事件主键。
            handling_status: pending 取消标记，handled 标记为已处理。

        Returns:
            {
                "event": {  # 更新后的异常事件，不存在时为空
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
        # 使用服务端时间保存人工处理标记。
        try:
            database = self.database_provider() if self.database_provider is not None else None
            if database is None:
                event = self.abnormal_event_repo.set_handling_status(
                    abnormal_event_id,
                    handling_status,
                    system_time.time(),
                )
            else:
                event = database.set_abnormal_event_handling(
                    abnormal_event_id,
                    handling_status,
                    system_time.time(),
                )
        except sqlite3.Error as error:
            logger.exception(
                "异常处理状态保存失败 abnormal_event_id=%s，原因：%s",
                abnormal_event_id,
                summarize_log_reason(error),
            )
            raise AbnormalEventServiceError("异常处理状态保存失败。") from error

        return {
            "event": event,
        }
