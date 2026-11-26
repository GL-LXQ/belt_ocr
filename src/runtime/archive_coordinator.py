"""协调每日归档、监测前提示和后台归档任务。"""

import asyncio
from datetime import datetime, time
import logging

from src.async_utils import run_blocking_operation
from src.config_util import AppConfig, read_configuration_settings
from src.database import Database
from src.logging_config import format_exception_traceback
from src.exceptions import ConfigurationValidationError, ConflictError, HardwareOwnershipError, ValidationError
from src.runtime.hardware_lock import HardwareOwnershipLock
from src.service.archive_service import ArchiveService, get_retention_start


logger = logging.getLogger(__name__)


class ArchiveCoordinator:
    """在宿主的同一把命令锁内受理归档和监测。"""

    def __init__(self, host, service: ArchiveService, last_run: dict | None) -> None:
        self.host = host
        self.service = service
        self.last_run = last_run

        # 首次检查从后端启动时刻算起。
        self.previous_check = datetime.now()
        self.checked_times: set[datetime] = set()
        self.task: asyncio.Task | None = None
        self.scheduler: asyncio.Task | None = None

    def load_configuration(self) -> AppConfig:
        """读取本次检查使用的已保存配置，并定位归档字段错误。"""
        try:
            config = AppConfig(**read_configuration_settings(self.host.configuration_directory))
            config.validate_archive()
            return config
        except ConfigurationValidationError as error:
            raise ValidationError(str(error), field=error.field) from error
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            raise ValidationError(f"读取归档配置失败：{error}") from error

    async def should_prompt(self, now: datetime) -> bool:
        """检查启动监测前是否需要提示待归档月份。

        Args:
            now: 本机当前时间。

        Returns:
            已过首个设定时间且仍有到期周期时返回 True。
        """
        config = await asyncio.to_thread(self.load_configuration)
        if not config.auto_archive_enabled:
            return False

        # 一号定时点之前仅提示更早就已到期的月份。
        months = config.archive_retention_months
        if now.day == 1 and now.time() < time.fromisoformat(config.archive_time):
            months += 1
        cutoff = get_retention_start(now.date(), months)
        return await asyncio.to_thread(self.service.repository.has_expired_records, cutoff)

    async def start_archive(self, trigger: str, now: datetime, scheduled_time: str | None = None) -> None:
        """检查互斥条件并启动独立工作线程。

        Args:
            trigger: auto 为每日定时，manual 为操作员请求。
            now: 本次任务判断月份的本地时间。
            scheduled_time: 定时检查已到达的时间点。

        Returns:
            任务受理后立即返回，定时空检查静默结束。
        """
        async with self.host.command_lock:
            if self.host.closing or self.host.is_active:
                raise ConflictError("请先完全停止监测后再归档。")
            if self.task is not None:
                raise ConflictError("正在归档，请稍候。")
            config = await asyncio.to_thread(self.load_configuration)

            # 定时检查只为确有到期数据的月份启动工作线程。
            if trigger == "auto":
                cutoff = get_retention_start(now.date(), config.archive_retention_months)
                if not config.auto_archive_enabled or config.archive_time != scheduled_time:
                    return
                if not await asyncio.to_thread(self.service.repository.has_expired_records, cutoff):
                    return

            # 跨进程共用设备锁，其他后端也不能在归档时启动监测。
            ownership = HardwareOwnershipLock()
            try:
                ownership.acquire()
            except HardwareOwnershipError as error:
                raise ConflictError(str(error)) from error

            # 发布运行状态后交给工作线程。
            self.task = asyncio.create_task(self.run_archive(config, now, trigger, ownership))
            self.host.publish_snapshot()

    async def run_archive(
        self,
        config: AppConfig,
        now: datetime,
        trigger: str,
        ownership: HardwareOwnershipLock,
    ) -> None:
        """等待工作线程完成，再发布摘要并释放互斥。

        Args:
            config: 已受理任务的配置。
            now: 判断到期月份的本地时间。
            trigger: 本次触发方式。
            ownership: 当前任务持有的跨进程锁。

        Returns:
            更新运行快照后结束任务。
        """
        traceback_text = None
        try:
            try:
                summary = await run_blocking_operation(self.service.archive_expired_months, config, now, trigger)
            except Exception as error:
                # 数据库本身不可写时仍向当前页面报告错误。
                logger.exception("归档任务失败")
                traceback_text = format_exception_traceback(error)
                summary = {
                    "executed_at": now.astimezone().isoformat(),
                    "trigger": trigger,
                    "archived_count": 0,
                    "moved_count": 0,
                    "skipped_count": 0,
                    "status": "failed",
                    "message": f"归档失败：{error}",
                }

            # 自动任务返回失败或部分失败时，登记一条系统异常。
            if summary is not None:
                self.last_run = summary
                if trigger == "auto" and summary["status"] in {"failed", "partial"}:
                    await self.record_auto_archive_failure(config, now, summary["message"], traceback_text)
        finally:
            async with self.host.command_lock:
                ownership.release()
                self.task = None
                self.host.publish_snapshot()

    async def record_auto_archive_failure(
        self,
        config: AppConfig,
        now: datetime,
        detail: str,
        traceback_text: str | None = None,
    ) -> None:
        """把自动归档失败写入异常事件并通知铃铛。

        Args:
            config: 本次归档配置。
            now: 任务发生时间。
            detail: 失败原因和执行结果。
            traceback_text: 有现场堆栈时一并保存。

        Returns:
            写入完成，主库无法写入时将故障记入详细日志。
        """
        database = Database(config)
        database.abnormal_event_repo.notify_change = self.host.post_abnormal_events_change
        try:
            await run_blocking_operation(
                database.save_abnormal_event,
                "定时自动归档失败",
                create_time=now.timestamp(),
                detail=f"归档目录：{config.archive_directory}；{detail}",
                traceback_text=traceback_text,
            )
        except Exception:
            logger.exception("写入自动归档异常失败：%s", detail)

    async def check_schedule(self, now: datetime) -> None:
        """只处理后端在线期间跨过的当日定时点。

        Args:
            now: 本次检查的本地时间。

        Returns:
            受理到点的任务或跳过本次检查。
        """
        previous = self.previous_check
        self.previous_check = now
        self.checked_times = {moment for moment in self.checked_times if moment.date() == now.date()}
        config = await asyncio.to_thread(self.load_configuration)
        if not config.auto_archive_enabled:
            return

        # 同一天改回已检查的时间也不重复触发。
        daily_time = config.archive_time
        scheduled = datetime.combine(now.date(), time.fromisoformat(daily_time))
        if not previous <= scheduled <= now or scheduled in self.checked_times:
            return
        self.checked_times.add(scheduled)

        # 监测运行或已有归档任务时记录本次跳过。
        try:
            await self.start_archive("auto", now, daily_time)
        except ConflictError as error:
            logger.info("跳过定时归档：%s", error)
        except Exception as error:
            await self.record_auto_archive_failure(config, now, str(error), format_exception_traceback(error))

    async def run_daily_checks(self) -> None:
        """在每个本地分钟边界检查当前配置。"""
        while True:
            now = datetime.now()
            await asyncio.sleep(60 - now.second - now.microsecond / 1_000_000)
            try:
                await self.check_schedule(datetime.now())
            except Exception:
                logger.exception("定时归档检查失败")

    async def shutdown(self) -> None:
        """停止调度并等待已受理的归档完成。"""
        if self.scheduler is not None:
            self.scheduler.cancel()
            await asyncio.gather(self.scheduler, return_exceptions=True)
        if self.task is not None:
            await asyncio.shield(self.task)
