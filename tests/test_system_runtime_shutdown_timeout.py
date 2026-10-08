"""验证正常停止的三十秒总等待期限和多机后台周期收尾。"""

import asyncio
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from ocr_workers import create_test_recognizer

from src.config_util import AppConfig, MachineConfig, load_config
from src.enums import CycleState, OCRState
from src.models import Cycle, OCRResult
from src.runtime.machine_runtime import CycleContext, MachineRuntime
from src.runtime.system_runtime import SystemRuntime
from test_machine_direct_storage import create_frame, read_abnormal_events


def test_shutdown_timeout_defaults_and_repository_yaml(tmp_path: Path) -> None:
    """确认仓库配置、AppConfig 和省略配置项时的等待期限均为三十秒。

    Args:
        tmp_path: 省略退出等待配置项的临时配置目录。

    Returns:
        返回示例：
            None  # 三个配置入口的 shutdown_timeout_ms 均为 30000
    """
    # 核对当前实际配置文件的加载结果。
    configuration_directory = Path(__file__).resolve().parents[1] / "config"
    configuration = load_config(configuration_directory)
    assert configuration.shutdown_timeout_ms == 30000

    # 核对直接创建 AppConfig 时的默认等待期限。
    default_configuration = AppConfig(
        database_path=tmp_path / "measurements.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
    )
    assert default_configuration.shutdown_timeout_ms == 30000

    # 写入省略 shutdown_timeout_ms 的最小配置并核对默认值。
    configuration_text = (
        "application:\n  database_path: data.sqlite3\n  evidence_directory: evidence\n"
        "camera:\n  mvs_development_directory: sdk\n"
    )
    (tmp_path / "config.yaml").write_text(configuration_text, encoding="utf-8")
    assert load_config(tmp_path).shutdown_timeout_ms == 30000


@pytest.mark.asyncio
@pytest.mark.parametrize("expire_grace_period", [False, True])
async def test_normal_stop_uses_one_thirty_second_budget_for_all_machines(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    expire_grace_period: bool,
) -> None:
    """推进模拟时钟，验证三台机器提前提交或到期失败并安全释放资源。

    Args:
        tmp_path: 测试数据库和证据目录。
        monkeypatch: 控制事件循环时钟和记录等待参数的 pytest 工具。
        caplog: 记录退出等待到期日志的 pytest 工具。
        expire_grace_period: True 推进到三十一秒，False 在十五秒放行全部 OCR。

    Returns:
        返回示例：
            None  # 多机共用三十秒期限，成功记录保留，失败审计和资源回收完成
    """
    # 创建使用默认等待期限的真实运行时和临时数据库。
    runtime = SystemRuntime(AppConfig(
        database_path=tmp_path / "measurements.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
    ))
    runtime.database.initialize()

    # 提供不连接设备的 SDK 和 IO 资源边界。
    runtime.camera_sdk = SimpleNamespace(close=Mock())
    runtime.modbus_client = SimpleNamespace(disconnect=AsyncMock())
    runtime.accepting_signals = True

    # 准备三台机器共用 OCR 的进入、放行和周期完成通知。
    processing_entered = [asyncio.Event() for machine_number in range(3)]
    release_processing = [asyncio.Event() for machine_number in range(3)]
    cycle_finished = [asyncio.Event() for machine_number in range(3)]
    ocr_requested = [asyncio.Event() for machine_number in range(3)]
    all_ocr_requested = asyncio.Event()
    frames_by_cycle = {}
    cycles = []

    # 记录共享 OCR 的实际排队次数。
    runtime.text_recognizer = create_test_recognizer()
    recognizer = runtime.text_recognizer
    original_acquire_ocr = recognizer.acquire_ocr_access
    requested_ocr_count = 0

    @asynccontextmanager
    async def acquire_ocr_and_record_queue():
        """记录三轮 OCR 已申请共享锁，并保留原有串行访问流程。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 进入上下文后取得原有共享 OCR 使用权
        """
        nonlocal requested_ocr_count

        # 通知测试全部周期已进入原有 OCR 排队流程。
        requested_ocr_count += 1
        ocr_requested[requested_ocr_count - 1].set()
        if requested_ocr_count == 3:
            all_ocr_requested.set()

        # 通过原有共享锁串行执行各周期识别。
        async with original_acquire_ocr() as ocr_process:
            yield ocr_process

    async def recognize_after_release(ocr_process, cycle_id, cycle_frames, qualified_frames):
        """等待所属机器放行，再返回该周期的模拟识别和证据结果。

        Args:
            ocr_process: 当前周期独占的 Worker。
            cycle_id: 当前识别周期编号。
            cycle_frames: 当前周期的全部测试帧。
            qualified_frames: 当前周期的合格证据帧。

        Returns:
            返回示例：
                OCRResult(
                    recognized_lines=("2926211C",),  # 本轮模拟识别文字
                    selected_frames=qualified_frames,  # 本轮合格证据帧
                    line_frame_ids=(("frame-1",),),  # 文字对应的帧编号
                    review_frames=(),  # 无待复核图片
                    review_reason=None,  # 无复核原因
                )
        """
        # 通知所属周期已取得共享锁并等待放行。
        machine_number = int(cycle_id.split("-")[-1])
        processing_entered[machine_number - 1].set()
        await release_processing[machine_number - 1].wait()

        # 返回所属周期的文字和证据对应关系。
        return OCRResult(
            recognized_lines=(f"292621{machine_number}C",),
            selected_frames=qualified_frames,
            line_frame_ids=((qualified_frames[0].frame_id,),),
        )

    # 模拟帧准备和模型返回，保留真实 OCR 主流程与共享锁。
    recognizer.prepare_frames_for_ocr = Mock(side_effect=lambda cycle_id, *arguments: (
        (frames_by_cycle[cycle_id],),
        (frames_by_cycle[cycle_id],),
    ))
    recognizer.acquire_ocr_access = acquire_ocr_and_record_queue
    recognizer.recognize_qualified_frames_async = AsyncMock(
        side_effect=recognize_after_release
    )

    # 为三台机器登记已 CLOSE、仍等待 OCR 的周期。
    for machine_number in range(1, 4):
        machine_id = str(machine_number)
        cycle_id = f"session-{machine_number}"
        frame = create_frame(cycle_id, f"frame-{machine_number}", b"evidence")
        frames_by_cycle[cycle_id] = frame
        cycle = Cycle(
            cycle_id=cycle_id,
            machine_id=machine_id,
            camera_serial=f"camera-{machine_number}",
            frequency_meter_serial=f"meter-{machine_number}",
            capture_id=f"capture-{machine_number}",
            start_time="2026-10-08T00:00:00+00:00",
            capture_start_time=0.0,
            capture_stop_time=1.0,
            ocr_state=OCRState.RUNNING,
        )

        # 为已停流的机器提供编码和相机资源释放边界。
        camera = SimpleNamespace(
            encode_image=lambda camera_frame: camera_frame.image_bytes,
            unfinished_delivery_tasks=set(),
            stop=AsyncMock(),
        )
        machine = MachineRuntime(
            machine_config=MachineConfig(
                machine_id,
                f"测试皮带机{machine_number}",
                cycle.camera_serial,
                cycle.frequency_meter_serial,
            ),
            config=runtime.config,
            camera=camera,
            frequency_adapter=SimpleNamespace(active_cycle_id=None),
            text_recognizer=recognizer,
            database=runtime.database,
            publish_event=runtime.publish_event,
            notify_cycle_progress=None,
            on_system_failure=runtime.handle_system_failure,
            state_changed=runtime.state_changed,
            notify_cycle_finished=lambda cycle, notification=cycle_finished[
                machine_number - 1
            ]: notification.set(),
        )

        # 登记周期上下文并启动现有机器事件监听。
        cycle_context = CycleContext(cycle)
        machine.cycle_contexts[cycle_id] = cycle_context
        runtime.machines[machine_id] = machine
        runtime.worker_tasks.append(asyncio.create_task(runtime.run_worker(
            machine.machine_config.machine_name, machine.listen_events
        )))

        cycles.append(cycle)

    # 保存原有时钟和等待函数，测试通知使用真实等待上限。
    event_loop = asyncio.get_running_loop()
    original_loop_time = event_loop.time
    original_wait_for = asyncio.wait_for
    clock_offset_seconds = 0

    # 记录正常停止进入空闲等待时使用的期限。
    drain_started = asyncio.Event()
    original_wait_until_idle = runtime.wait_until_idle

    async def record_drain_started(timeout_seconds: float) -> None:
        """通知测试已进入后台周期等待，并执行原有空闲等待流程。

        Args:
            timeout_seconds: 正常停止等待全部周期的总秒数。

        Returns:
            返回示例：
                None  # 全部周期已完成，或原有等待流程抛出超时
        """
        drain_started.set()
        await original_wait_until_idle(timeout_seconds)

    runtime.wait_until_idle = AsyncMock(side_effect=record_drain_started)
    shutdown_task = None
    try:
        # 按机器顺序启动真实 OCR 主流程并登记原有回收回调。
        for machine_number, cycle in enumerate(cycles):
            machine = runtime.machines[cycle.machine_id]
            cycle_context = machine.cycle_contexts[cycle.cycle_id]
            frame = frames_by_cycle[cycle.cycle_id]
            recognition_task = asyncio.create_task(
                machine.run_ocr_pipeline(cycle, (frame.camera_frame,))
            )
            cycle_context.recognition_task = recognition_task
            recognition_task.add_done_callback(partial(
                machine.handle_recognition_task_finished, cycle_id=cycle.cycle_id
            ))

            # 确认本轮已进入原有锁等待后再启动下一台机器的识别。
            await original_wait_for(ocr_requested[machine_number].wait(), 5)

        # 确认首轮正在识别，另外两轮已申请同一个 OCR 共享锁。
        await original_wait_for(all_ocr_requested.wait(), 5)
        await original_wait_for(processing_entered[0].wait(), 5)
        assert recognizer.recognize_qualified_frames_async.await_count == 1

        # 到期场景先完整保存一轮，再保留两轮未完成的 OCR。
        if expire_grace_period:
            release_processing[0].set()
            await original_wait_for(cycle_finished[0].wait(), 5)
            await original_wait_for(processing_entered[1].wait(), 5)
            assert cycles[0].state == CycleState.COMMITTED

        # 在真实事件循环时钟上增加可控制的时间偏移。
        monkeypatch.setattr(
            event_loop, "time", lambda: original_loop_time() + clock_offset_seconds
        )
        recorded_wait_for = Mock(wraps=original_wait_for)
        monkeypatch.setattr(asyncio, "wait_for", recorded_wait_for)

        # 启动真实正常停止流程并核对外层与内部共用三十秒期限。
        shutdown_task = asyncio.create_task(runtime.stop())
        await original_wait_for(drain_started.wait(), 5)
        assert recorded_wait_for.call_args_list[0].args[1] == 30
        runtime.wait_until_idle.assert_awaited_once_with(30)
        assert not runtime.accepting_signals
        assert not runtime.releasing_resources

        # 推进到十五秒或三十一秒并唤醒真实空闲等待循环。
        clock_offset_seconds = 31 if expire_grace_period else 15
        runtime.state_changed.set()
        checkpoint = asyncio.Event()
        event_loop.call_soon(checkpoint.set)
        await original_wait_for(checkpoint.wait(), 5)

        # 十五秒场景继续逐轮识别和保存，全部完成后立即结束停止。
        if not expire_grace_period:
            assert not shutdown_task.done()
            assert not runtime.releasing_resources
            assert all(cycle.state == CycleState.RUNNING for cycle in cycles)
            for machine_number in range(3):
                release_processing[machine_number].set()
                await original_wait_for(cycle_finished[machine_number].wait(), 5)
        await original_wait_for(shutdown_task, 5)

        # 核对提前完成没有超时日志，到期场景记录等待超时。
        assert ("退出等待到期" in caplog.text) is expire_grace_period
        expected_saved_cycles = cycles[:1] if expire_grace_period else cycles
        with sqlite3.connect(runtime.config.database_path) as connection:
            saved_cycle_ids = connection.execute(
                "SELECT cycle_id FROM cycle_records"
            ).fetchall()
        assert {record[0] for record in saved_cycle_ids} == {
            cycle.cycle_id for cycle in expected_saved_cycles
        }

        # 核对正式证据保留，已完成周期保持成功状态。
        for cycle in expected_saved_cycles:
            assert cycle.state == CycleState.COMMITTED
        assert len(list(runtime.config.evidence_directory.rglob("*.jpg"))) == len(
            expected_saved_cycles
        )

        # 核对到期后的未完成周期只保存一次原有失败审计。
        abnormal_events = read_abnormal_events(runtime.database)
        if expire_grace_period:
            assert all(cycle.state == CycleState.FAILED for cycle in cycles[1:])
            assert sorted((event[1], event[2]) for event in abnormal_events) == [
                ("session-2", "程序退出超时"),
                ("session-3", "程序退出超时"),
            ]
        else:
            assert abnormal_events == []

        # 核对等待只执行一次，所有机器和共享资源均已释放。
        runtime.wait_until_idle.assert_awaited_once_with(30)
        assert runtime.failure is None
        assert not runtime.cleanup_failed
        assert not runtime.worker_tasks
        assert all(not machine.cycle_contexts for machine in runtime.machines.values())
        runtime.modbus_client.disconnect.assert_awaited_once()
        runtime.camera_sdk.close.assert_called_once()
        assert runtime.database.anchor_connection is None
        assert not runtime.database.lock_acquired
    finally:
        # 放行全部模拟 OCR 并恢复事件循环时钟。
        for notification in release_processing:
            notification.set()
        monkeypatch.setattr(event_loop, "time", original_loop_time)

        # 等待原有停止流程回收测试中的所有后台任务。
        await original_wait_for(runtime.stop(), 5)
        if shutdown_task is not None:
            await original_wait_for(shutdown_task, 5)
