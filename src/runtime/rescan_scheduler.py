"""按本地时钟触发每日离线重扫。"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, time, timedelta

from src.config_util import DEFAULT_SCHEDULED_RESCAN_CONFIG, ScheduledRescanConfig


CLOCK_CHECK_SECONDS = 30
TRIGGER_WINDOW = timedelta(minutes=5)
DAILY_INTERVAL = timedelta(days=1)


def plan_next_run(now: datetime, scheduled_time: time) -> datetime:
    """从当前时刻排下一次重扫，跳过已过去的时刻。"""
    target = datetime.combine(now.date(), scheduled_time)
    return target if target >= now else target + DAILY_INTERVAL


def plan_stop_time(target: datetime, end_time: time) -> datetime:
    """按触发日计算本轮截止时刻，跨午夜时顺延一天。"""
    stop_at = datetime.combine(target.date(), end_time)
    return stop_at if stop_at > target else stop_at + DAILY_INTERVAL


class RescanScheduler:
    """在应用事件循环中等待计划，按本地日期和时刻去重。"""

    def __init__(
        self,
        trigger: Callable[[Callable[[], bool], datetime], Awaitable[None]],
        clock: Callable[[], datetime] = datetime.now,
    ) -> None:
        self.trigger = trigger
        self.clock = clock
        self.config = DEFAULT_SCHEDULED_RESCAN_CONFIG
        self.changed = asyncio.Event()
        self.next_run: datetime | None = None
        self.attempted_runs: set[datetime] = set()
        self.revision = 0
        self.task: asyncio.Task | None = None

    def update_config(self, config: ScheduledRescanConfig) -> None:
        """从更新时刻起重新排期，保留相同计划的等待进度。"""
        if config == self.config:
            return
        self.config = config
        self.revision += 1
        self.next_run = None
        if config.enabled:
            self.next_run = plan_next_run(self.clock(), time.fromisoformat(config.start_time))
        self.changed.set()

    def start(self, config: ScheduledRescanConfig) -> None:
        """载入启动配置并开始等待。"""
        self.update_config(config)
        self.task = asyncio.create_task(self.run(), name="beltvision-rescan-scheduler")

    async def stop(self) -> None:
        """停止调度入口，已受理的重扫交给运行宿主关闭。"""
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    @staticmethod
    def in_window(target: datetime, stop_at: datetime, now: datetime) -> bool:
        """判断实际启动时刻是否仍在目标日的容错窗口内。"""
        return target.date() == now.date() and target <= now < min(target + TRIGGER_WINDOW, stop_at)

    async def run(self) -> None:
        """只在到点时登记尝试并通知宿主，等待期间只比较时钟。"""
        while True:
            self.changed.clear()
            target = self.next_run
            if target is None:
                await self.changed.wait()
                continue

            # 唤醒时只考虑当日窗口，回拨超出正常周期时按当前日期重排。
            now = self.clock()
            if target.date() < now.date():
                self.next_run = target = datetime.combine(now.date(), target.time())
            elif target - now > DAILY_INTERVAL:
                self.next_run = target = plan_next_run(now, target.time())
            delay = (target - now).total_seconds()
            if delay > 0:
                try:
                    await asyncio.wait_for(self.changed.wait(), timeout=min(delay, CLOCK_CHECK_SECONDS))
                except TimeoutError:
                    pass
                continue

            # 占用跳过也计为一次尝试，改到不同的时刻会形成新的计划。
            self.next_run = target + DAILY_INTERVAL
            stop_at = plan_stop_time(target, time.fromisoformat(self.config.end_time))
            if target in self.attempted_runs or not self.in_window(target, stop_at, now):
                continue
            self.attempted_runs.add(target)
            revision = self.revision
            await self.trigger(
                lambda: self.revision == revision and self.in_window(target, stop_at, self.clock()), stop_at,
            )
