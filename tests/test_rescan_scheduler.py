"""验证本地定时时刻、热更新、短窗口和回拨防重。"""

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from src.config_util import ScheduledRescanConfig
from src.runtime import rescan_scheduler
from src.runtime.rescan_scheduler import RescanScheduler


def schedule(at="02:00"):
    return ScheduledRescanConfig(enabled=True, time=at)


async def wait_for_plan(scheduler, target):
    async with asyncio.timeout(2):
        while scheduler.next_run != target:
            await asyncio.sleep(0.001)


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setattr(rescan_scheduler, "CLOCK_CHECK_SECONDS", 0.005)
    return SimpleNamespace(now=datetime(2026, 12, 8, 1))


@pytest.mark.asyncio
async def test_start_and_config_save_never_backfill_a_past_time(clock):
    clock.now = datetime(2026, 12, 8, 2, 1)
    calls = asyncio.Queue()

    async def trigger(in_window):
        assert in_window()
        calls.put_nowait(clock.now)

    scheduler = RescanScheduler(trigger, lambda: clock.now)
    scheduler.start(schedule())
    try:
        assert scheduler.next_run == datetime(2026, 12, 9, 2)
        clock.now = datetime(2026, 12, 8, 10)
        scheduler.update_config(schedule("09:59"))
        assert scheduler.next_run == datetime(2026, 12, 9, 9, 59)
        scheduler.update_config(schedule("23:30"))
        assert scheduler.next_run == datetime(2026, 12, 8, 23, 30)

        # 保存不相关项仍保留已排好的短窗口。
        clock.now = datetime(2026, 12, 8, 23, 31)
        scheduler.update_config(schedule("23:30"))
        assert await asyncio.wait_for(calls.get(), 2) == clock.now
        scheduler.update_config(ScheduledRescanConfig())
        assert scheduler.next_run is None
    finally:
        await scheduler.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("wake_minute, triggered", [(4, True), (5, False), (30, False)])
async def test_resume_considers_only_current_days_trigger_window(clock, wake_minute, triggered):
    calls = asyncio.Queue()

    async def trigger(in_window):
        assert in_window()
        calls.put_nowait(clock.now)

    scheduler = RescanScheduler(trigger, lambda: clock.now)
    scheduler.start(schedule())
    clock.now = datetime(2026, 12, 10, 2, wake_minute)
    try:
        await wait_for_plan(scheduler, datetime(2026, 12, 11, 2))
        if triggered:
            assert await asyncio.wait_for(calls.get(), 2) == clock.now
        else:
            assert calls.empty()
    finally:
        await scheduler.stop()


@pytest.mark.asyncio
async def test_same_day_new_time_can_trigger_after_previous_time_was_attempted(clock):
    calls = asyncio.Queue()

    async def trigger(in_window):
        assert in_window()
        calls.put_nowait(clock.now)

    scheduler = RescanScheduler(trigger, lambda: clock.now)
    scheduler.start(schedule())
    try:
        clock.now = datetime(2026, 12, 8, 2)
        assert await asyncio.wait_for(calls.get(), 2) == clock.now

        # 回拨到同一计划之前，再经过该窗口也只尝试一次。
        clock.now = datetime(2026, 12, 8, 1, 59)
        await wait_for_plan(scheduler, datetime(2026, 12, 8, 2))
        clock.now = datetime(2026, 12, 8, 2, 1)
        await wait_for_plan(scheduler, datetime(2026, 12, 9, 2))
        assert calls.empty()

        clock.now = datetime(2026, 12, 8, 10)
        scheduler.update_config(schedule("23:30"))
        clock.now = datetime(2026, 12, 8, 23, 30)
        assert await asyncio.wait_for(calls.get(), 2) == clock.now
    finally:
        await scheduler.stop()


@pytest.mark.asyncio
async def test_large_clock_rollback_realigns_and_keeps_earlier_attempts(clock):
    calls = asyncio.Queue()

    async def trigger(in_window):
        assert in_window()
        calls.put_nowait(clock.now)

    clock.now = datetime(2026, 12, 12, 1)
    scheduler = RescanScheduler(trigger, lambda: clock.now)
    scheduler.start(schedule())
    try:
        clock.now = datetime(2026, 12, 12, 2)
        assert await asyncio.wait_for(calls.get(), 2) == clock.now

        # 校时落在已过期时刻的容错窗口内时，从次日重新排期。
        clock.now = datetime(2026, 12, 8, 2, 1)
        await wait_for_plan(scheduler, datetime(2026, 12, 9, 2))
        clock.now = datetime(2026, 12, 9, 2)
        assert await asyncio.wait_for(calls.get(), 2) == clock.now

        clock.now = datetime(2026, 12, 12, 2, 1)
        await wait_for_plan(scheduler, datetime(2026, 12, 13, 2))
        assert calls.empty()
        clock.now = datetime(2026, 12, 13, 2)
        assert await asyncio.wait_for(calls.get(), 2) == clock.now
    finally:
        await scheduler.stop()


@pytest.mark.asyncio
async def test_clock_rollback_across_midnight_can_restore_previous_days_future_slot(clock):
    calls = asyncio.Queue()

    async def trigger(in_window):
        assert in_window()
        calls.put_nowait(clock.now)

    clock.now = datetime(2026, 12, 9, 0, 1)
    scheduler = RescanScheduler(trigger, lambda: clock.now)
    scheduler.start(schedule("23:59"))
    try:
        clock.now = datetime(2026, 12, 8, 23, 55)
        await wait_for_plan(scheduler, datetime(2026, 12, 8, 23, 59))
        clock.now = datetime(2026, 12, 8, 23, 59)
        assert await asyncio.wait_for(calls.get(), 2) == clock.now
    finally:
        await scheduler.stop()


@pytest.mark.asyncio
async def test_yesterdays_late_slot_does_not_trigger_after_midnight(clock):
    calls = asyncio.Queue()

    async def trigger(in_window):
        assert in_window()
        calls.put_nowait(clock.now)

    scheduler = RescanScheduler(trigger, lambda: clock.now)
    scheduler.start(schedule("23:59"))
    try:
        clock.now = datetime(2026, 12, 9, 0, 1)
        await wait_for_plan(scheduler, datetime(2026, 12, 9, 23, 59))
        assert calls.empty()
        clock.now = datetime(2026, 12, 9, 23, 59)
        assert await asyncio.wait_for(calls.get(), 2) == clock.now
    finally:
        await scheduler.stop()
