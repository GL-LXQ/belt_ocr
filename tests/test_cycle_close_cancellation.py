"""验证现场关闭取消时的采集占用、回执和周期回收。"""

import asyncio
import logging
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from src.config_util import AppConfig
from src.enums import EventType, FrequencyState, ProgressStage, ProgressStatus
from src.models import FrequencyMeasurement, RuntimeEvent
from src.runtime.system_runtime import SystemRuntime


@pytest.mark.asyncio
@pytest.mark.parametrize("close_type", [EventType.MACHINE_CLOSED, EventType.CYCLE_TIMEOUT])
async def test_cancelled_close_retains_capture_until_actual_stop_then_reclaims(
    tmp_path,
    close_type,
    caplog,
):
    """确认关闭任务取消后仍等待真正停流，并恰好回收一次周期。

    Args:
        tmp_path: 隔离测试目录。
        close_type: 正常关闭或周期超时事件。
        caplog: pytest 日志捕获工具。

    Returns:
        None  # 真实采集停止前保留占用，停止后周期完整回收
    """
    caplog.set_level(logging.INFO)

    # 建立隔离配置，并使用固定机器资料替代数据库读取。
    runtime = SystemRuntime(AppConfig(
        database_path=tmp_path / "test.sqlite",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        io_machine_channels={"1": 0},
        capture_window_ms=1000,
    ))
    machine_rows = [{
        "id": 1,
        "machine_name": "test",
        "camera_serial": "fake",
        "frequency_meter_serial": "meter",
    }]
    with patch("src.runtime.system_runtime.MachineRepo.list_enabled", return_value=machine_rows):
        runtime.initialize_machines()
    runtime.database.save_abnormal_event = Mock()
    runtime.accepting_signals = True

    # 记录周期通知，并建立真实采集线程的同步通知。
    machine = runtime.machines["1"]
    machine.notify_cycle_finished = Mock()
    machine.notify_cycle_progress = Mock()
    machine.notify_onsite_phase_closed = Mock()
    read_entered = asyncio.Event()
    stop_entered = asyncio.Event()
    stop_release = threading.Event()
    loop = asyncio.get_running_loop()

    def read_until_close(stop_requested, timeout_ms):
        """等候本轮停止通知后结束读帧。

        Args:
            stop_requested: 本轮停止标志。
            timeout_ms: 单帧超时设置。

        Returns:
            None  # 本轮没有图像
        """
        loop.call_soon_threadsafe(read_entered.set)
        assert stop_requested.wait(3)
        return None

    def stop_after_release():
        """等候测试放行后完成实际停流。

        Args:
            无外部参数。

        Returns:
            None  # 相机已完成停流
        """
        loop.call_soon_threadsafe(stop_entered.set)
        assert stop_release.wait(3)

    # 只替代 SDK 设备边界，保留真实相机采集和结果发送流程。
    machine.camera.sdk_camera = SimpleNamespace(
        serial="fake",
        closed=False,
        faulted=False,
        capture_lock=threading.Lock(),
        received_frame_count=0,
        start_grabbing=Mock(),
        stop_grabbing=Mock(side_effect=stop_after_release),
        read_frame=read_until_close,
    )
    listener = asyncio.create_task(machine.listen_events())
    close_caller = None
    release_task = None
    try:
        # 通过真实队列开始周期，并保存一条关闭前的有效频率。
        await runtime.handle_start("1")
        await asyncio.wait_for(read_entered.wait(), 1)
        cycle = machine.active_cycle
        await runtime.publish_event(RuntimeEvent(
            EventType.FREQUENCY_MEASURED,
            "1",
            cycle.cycle_id,
            FrequencyMeasurement(cycle.cycle_id, "meter", 10.0),
        ))
        await machine.queue.join()

        # 正常 CLOSE 带处理回执，周期超时按后台事件发送。
        if close_type == EventType.MACHINE_CLOSED:
            close_caller = asyncio.create_task(runtime.handle_close("1"))
        else:
            await runtime.publish_event(RuntimeEvent(close_type, "1", cycle.cycle_id))
        await asyncio.wait_for(stop_entered.wait(), 1)
        frozen_frequency = cycle.final_frequency
        original_stop_time = cycle.capture_stop_time

        # 停流尚未完成时已经冻结频率，但保留现场和采集锁。
        assert cycle.frequency_state != FrequencyState.RUNNING
        assert machine.frequency_adapter.active_cycle_id is None
        assert machine.camera.is_capturing
        assert machine.active_cycle_id == cycle.cycle_id

        # 停流阻塞期间只记录关闭受理，不宣告现场或资源已结束。
        assert caplog.text.count("现场关闭已受理") == 1
        assert "现场采集已结束" not in caplog.text
        assert "周期处理结束，资源已释放" not in caplog.text

        # 取消正在处理关闭的事件任务，并进入实际资源释放流程。
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)
        runtime.releasing_resources = True
        release_task = asyncio.create_task(machine.release_resources("测试退出"))
        await asyncio.sleep(0.02)

        # 资源释放仍须等待 SDK 停流，不能提前腾出当前周期。
        assert not release_task.done()
        assert machine.camera.is_capturing
        assert machine.active_cycle_id == cycle.cycle_id
        assert cycle.cycle_id in machine.cycle_contexts
        machine.notify_cycle_finished.assert_not_called()

        # 放行真实停流后，等待剩余任务和完成回调结束。
        stop_release.set()
        await asyncio.wait_for(release_task, 1)
        await asyncio.sleep(0)
        assert not machine.camera.is_capturing
        assert machine.active_cycle_id is None
        assert not machine.cycle_contexts

        # 实际停流后仅记录一次现场结束和周期释放。
        assert caplog.text.count("现场关闭已受理") == 1
        assert caplog.text.count("现场采集已结束") == 1
        assert caplog.text.count("周期处理结束，资源已释放") == 1
        assert f"剩余占用 0/{machine.config.max_inflight_cycles}" in caplog.text
        assert caplog.text.index("现场采集已结束") < caplog.text.index("资源已释放")

        # 重入关闭不会覆盖停止时间或已经冻结的频率。
        assert cycle.capture_stop_time == original_stop_time
        assert cycle.final_frequency is frozen_frequency
        machine.notify_cycle_finished.assert_called_once_with(cycle)
        machine.notify_onsite_phase_closed.assert_called_once_with("1", cycle.cycle_id)

        # 频率结算通知和失败审计只发生一次，原 CLOSE 等待方已经结束。
        frequency_finished = [
            call for call in machine.notify_cycle_progress.call_args_list
            if call.args[2] == ProgressStage.FREQUENCY_COLLECTION and call.args[3] != ProgressStatus.RUNNING
        ]
        assert len(frequency_finished) == 1
        assert runtime.database.save_abnormal_event.call_count == 1
        if close_caller is not None:
            assert close_caller.cancelled()
        await asyncio.wait_for(machine.queue.join(), 1)
    finally:
        # 放行所有测试等待，并回收失败断言可能留下的任务和采集。
        stop_release.set()
        if not listener.done():
            listener.cancel()
        if close_caller is not None and not close_caller.done():
            close_caller.cancel()
        await asyncio.gather(*(
            task for task in (listener, close_caller, release_task) if task is not None
        ), return_exceptions=True)
        await machine.camera.stop()
