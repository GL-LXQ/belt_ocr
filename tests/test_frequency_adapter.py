"""验证活动周期的模拟频率读数和日志级别过滤。"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src import frequency_adapter as frequency_adapter_module
from src.config_util import AppConfig, MachineConfig
from src.enums import EventType
from src.frequency_adapter import FrequencyAdapter


@pytest.mark.asyncio
@pytest.mark.parametrize("log_level", [logging.INFO, logging.DEBUG])
async def test_active_cycle_publishes_three_readings_and_keeps_listening(
    tmp_path, monkeypatch, caplog, log_level
):
    """验证两种日志级别下连续完成三条有效读数并保持监听。"""
    # 设置真实频率适配器的日志级别和固定有效读数。
    caplog.set_level(log_level, logger=frequency_adapter_module.__name__)
    monkeypatch.setattr(
        frequency_adapter_module.random,
        "uniform",
        lambda minimum_value, maximum_value: 12.5,
    )

    # 创建活动周期和记录事件的异步入口。
    configuration = AppConfig(
        database_path=tmp_path / "runtime.db",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
    )
    machine = MachineConfig("machine-1", "测试机器", "camera-1", "meter-1")
    publish_event = AsyncMock()
    adapter = FrequencyAdapter(machine, configuration, publish_event)
    adapter.active_cycle_id = "cycle-1"

    # 前三次读取立即执行，第四次等待保留监听任务。
    interval_count = 0
    fourth_interval_started = asyncio.Event()
    allow_next_interval = asyncio.Event()

    async def wait_for_frequency_interval(delay_seconds):
        nonlocal interval_count
        interval_count += 1
        if interval_count == 4:
            fourth_interval_started.set()
            await allow_next_interval.wait()

    monkeypatch.setattr(
        frequency_adapter_module,
        "asyncio",
        SimpleNamespace(sleep=wait_for_frequency_interval),
    )

    # 同时观察监听异常和第四次等待，提前失败时直接抛出原异常。
    listener_task = asyncio.create_task(adapter.listen_measurements())
    interval_wait_task = asyncio.create_task(fourth_interval_started.wait())
    try:
        completed_tasks, pending_tasks = await asyncio.wait(
            (listener_task, interval_wait_task),
            timeout=1,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if listener_task in completed_tasks:
            listener_task.result()
        assert interval_wait_task in completed_tasks
        assert not listener_task.done()
        assert interval_count == 4

        # 三条事件均携带正确的机器、周期、频率仪和值。
        assert publish_event.await_count == 3
        for arguments in publish_event.await_args_list:
            event = arguments.args[0]
            assert event.event_type == EventType.FREQUENCY_MEASURED
            assert event.machine_id == "machine-1" and event.cycle_id == "cycle-1"
            assert event.payload.cycle_id == "cycle-1"
            assert event.payload.frequency_meter_serial == "meter-1"
            assert event.payload.value_hz == 12.5

        # DEBUG 保留三条完整读数日志，INFO 不输出逐条读数。
        reading_records = [
            record for record in caplog.records
            if record.name == frequency_adapter_module.__name__
            and record.getMessage().startswith("频率读数，第 ")
        ]
        expected_messages = []
        if log_level == logging.DEBUG:
            expected_messages = [
                f"频率读数，第 {reading_number} 条，频率 12.5 Hz"
                for reading_number in range(1, 4)
            ]
        assert [record.getMessage() for record in reading_records] == expected_messages
        for record in reading_records:
            assert record.levelno == logging.DEBUG
            assert record.machine_id == "machine-1" and record.cycle_id == "cycle-1"
    finally:
        # 取消受控等待并回收测试创建的两个任务。
        listener_task.cancel()
        interval_wait_task.cancel()
        await asyncio.gather(listener_task, interval_wait_task, return_exceptions=True)
