"""验证本地定时时刻、热更新、短窗口和回拨防重。"""

import asyncio
from datetime import datetime, time
from types import SimpleNamespace

import pytest

from src.config_util import DEFAULT_SCHEDULED_RESCAN_CONFIG, ScheduledRescanConfig
from src.runtime import rescan_scheduler
from src.runtime.rescan_scheduler import RescanScheduler, plan_stop_time


def schedule(start="02:00", end="06:00"):
    return ScheduledRescanConfig(enabled=True, start_time=start, end_time=end)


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

    async def trigger(in_window, stop_at):
        assert in_window()
        assert stop_at == datetime(2026, 12, 9, 6)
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
        scheduler.update_config(DEFAULT_SCHEDULED_RESCAN_CONFIG)
        assert scheduler.next_run is None
    finally:
        await scheduler.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "end_time, wake_minute, triggered",
    [("06:00", 4, True), ("06:00", 5, False), ("06:00", 30, False), ("02:02", 1, True), ("02:02", 2, False)],
)
async def test_resume_considers_only_current_days_trigger_window(clock, end_time, wake_minute, triggered):
    calls = asyncio.Queue()

    async def trigger(in_window, stop_at):
        assert in_window()
        assert stop_at == datetime.combine(clock.now.date(), time.fromisoformat(end_time))
        calls.put_nowait(clock.now)

    scheduler = RescanScheduler(trigger, lambda: clock.now)
    scheduler.start(schedule(end=end_time))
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

    async def trigger(in_window, _stop_at):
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

    async def trigger(in_window, _stop_at):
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

    async def trigger(in_window, _stop_at):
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

    async def trigger(in_window, _stop_at):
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


@pytest.mark.parametrize(
    "target, expected",
    [
        (datetime(2026, 12, 8, 2), datetime(2026, 12, 8, 6)),
        (datetime(2026, 12, 31, 23), datetime(2027, 1, 1, 6)),
    ],
)
def test_cutoff_uses_planned_trigger_date(target, expected):
    assert plan_stop_time(target, time(6)) == expected


@pytest.mark.asyncio
async def test_start_window_rechecks_short_cutoff_after_waiting_for_resources(clock):
    calls = asyncio.Queue()

    async def trigger(in_window, stop_at):
        assert in_window()
        clock.now = stop_at
        assert not in_window()
        calls.put_nowait(stop_at)

    scheduler = RescanScheduler(trigger, lambda: clock.now)
    scheduler.start(schedule(end="02:02"))
    try:
        clock.now = datetime(2026, 12, 8, 2, 1)
        assert await asyncio.wait_for(calls.get(), 2) == datetime(2026, 12, 8, 2, 2)
    finally:
        await scheduler.stop()
