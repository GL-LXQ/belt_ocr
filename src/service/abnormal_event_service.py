"""向异常事件页面提供结构化查询结果和处理状态。"""

import time as system_time
from collections.abc import Callable
from datetime import date, datetime, time, timedelta, timezone

from src.database import Database
from src.enums import AbnormalHandlingStatus
from src.exceptions import NotFoundError, ValidationError
from src.repo.abnormal_event_repo import AbnormalEventRepo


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

        # 未指定页码时读取全部匹配记录。
        if page is None:
            events = self.abnormal_event_repo.list_events(
                machine_id,
                cycle_id,
                start_create_time=start_create_time,
                end_create_time=end_create_time,
                handling_status=handling_status,
                system_only=system_only,
            )
            return {
                "events": events,
            }

        # 读取当前页的记录和异常提醒信息。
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
