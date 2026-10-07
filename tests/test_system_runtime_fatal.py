"""验证运行时故障登记和退出资源释放。"""

import asyncio
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.config_util import AppConfig
from src.enums import OCRState, ProgressStage, ProgressStatus, CycleState
from src.runtime.machine_runtime import CycleContext
from src.runtime.system_runtime import SystemRuntime
from src.ocr.process import OcrProcessError


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stop_mode", "expected_reason", "expected_wait"),
    [
        ("normal", "正常停止", True),
        ("exit", "应用退出", False),
        ("failure", "系统故障", False),
        ("startup", "正常停止", False),
    ],
)
async def test_shutdown_log_describes_pending_cycles(
    tmp_path,
    caplog,
    stop_mode,
    expected_reason,
    expected_wait,
):
    """验证停止日志说明停止原因、剩余周期和实际等待策略。

    Args:
        tmp_path: pytest 临时目录。
        caplog: pytest 日志捕获工具。
        stop_mode: 正常停止、应用退出、系统故障或启动未完成。
        expected_reason: 预期中文停止原因。
        expected_wait: 是否应等待后台周期完成。

    Returns:
        返回示例：
            None  # 停止摘要与实际收尾调用一致，重复停止不重复记录
    """
    # 建立有两个待释放周期的运行时和资源边界替身。
    runtime = SystemRuntime(AppConfig(
        database_path=tmp_path / "measurements.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
    ))
    runtime.machines = {"1": SimpleNamespace(
        cycle_contexts={"first": object(), "second": object()},
        discard_pending_events=Mock(),
        release_resources=AsyncMock(),
    )}
    runtime.text_recognizer.close_async = AsyncMock()
    runtime.database.close = Mock()
    runtime._drain_pending_work = AsyncMock()

    # 设置停止入口已有的工作任务和退出状态。
    if stop_mode != "startup":
        runtime.worker_tasks.append(asyncio.create_task(asyncio.Event().wait()))
    if stop_mode == "exit":
        runtime.application_exit_requested.set()
    elif stop_mode == "failure":
        runtime.failure = RuntimeError("测试故障")
        runtime.application_exit_requested.set()

    # 执行两次停止并核对只输出一份停止上下文。
    caplog.set_level(logging.INFO)
    await runtime.stop()
    await runtime.stop()
    stop_records = [
        record for record in caplog.records if "监测系统开始停止" in record.getMessage()
    ]
    assert len(stop_records) == 1
    assert stop_records[0].getMessage() == (
        f"监测系统开始停止，停止原因：{expected_reason}，"
        f"剩余周期 2 个，等待后台周期完成：{expected_wait}"
    )

    # 核对日志中的等待策略与实际调用一致。
    assert runtime._drain_pending_work.await_count == int(expected_wait)
    runtime.machines["1"].release_resources.assert_awaited_once()


@pytest.mark.asyncio
async def test_system_failure_stops_signals_and_schedules_shutdown_once(
    tmp_path: Path,
) -> None:
    """确认系统故障关闭信号入口并只安排一次退出任务。

    Args:
        tmp_path: pytest 提供的临时目录。

    Returns:
        返回示例：
            None  # 原始故障已保存，信号入口关闭且退出任务只执行一次
    """
    # 建立仅包含退出任务替身的运行时。
    config = AppConfig(
        database_path=tmp_path / "measurements.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
    )
    runtime = SystemRuntime(config)
    runtime.accepting_signals = True
    runtime._shutdown_system_and_release_resources = AsyncMock()
    runtime.database.save_abnormal_event = Mock()
    storage_error = OSError("证据图片写入失败")
    notifications = []
    runtime.notify_system_failure = lambda: notifications.append(
        (runtime.failure, runtime.accepting_signals, runtime.shutdown_task)
    )

    # 报告同一轮中的两次故障并等待既有退出任务。
    runtime.handle_system_failure(storage_error)
    assert notifications == [(storage_error, False, None)]
    shutdown_task = runtime.shutdown_task
    runtime.handle_system_failure(RuntimeError("后续故障"))
    assert notifications[-1][0] is storage_error
    assert len(notifications) == 2
    await shutdown_task
    await runtime.system_failure_audit_task

    # 核对首次故障和信号入口状态。
    assert runtime.failure is storage_error
    assert runtime.failure_event.is_set()
    assert not runtime.accepting_signals
    assert runtime.shutdown_task is shutdown_task
    runtime._shutdown_system_and_release_resources.assert_awaited_once()

    # 新的周期信号不再进入运行时。
    with pytest.raises(RuntimeError, match="当前未接收信号"):
        await runtime.handle_start("1")


@pytest.mark.asyncio
async def test_failure_notification_error_does_not_interrupt_shutdown(tmp_path, caplog):
    """故障通知抛异常后继续中止 OCR 并执行清理任务。

    Args:
        tmp_path: pytest 临时目录。
        caplog: pytest 日志捕获器。

    Returns:
        None  # 首因、入口关闭、事件通知及清理任务均不受通知异常影响
    """
    config = AppConfig(
        database_path=tmp_path / "measurements.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
    )
    runtime = SystemRuntime(config)
    runtime.accepting_signals = True

    # 仅让状态通知抛错，记录中止和清理调用。
    root = OSError("证据图片写入失败")
    runtime.notify_system_failure = Mock(side_effect=RuntimeError("通知投递失败"))
    runtime.text_recognizer.request_abort = Mock()
    runtime._shutdown_system_and_release_resources = AsyncMock()
    runtime.database.save_abnormal_event = Mock()
    runtime.handle_system_failure(root)

    # 核对通知异常没有覆盖首次故障，停止流程仍正常执行。
    assert runtime.failure is root
    assert not runtime.accepting_signals
    assert runtime.failure_event.is_set()
    assert runtime.state_changed.is_set()
    runtime.text_recognizer.request_abort.assert_called_once()
    assert runtime.shutdown_task is not None
    await runtime.shutdown_task
    await runtime.system_failure_audit_task
    runtime._shutdown_system_and_release_resources.assert_awaited_once()
    runtime.notify_system_failure.assert_called_once()
    assert runtime.cleanup_diagnostics == []
    assert "发布系统故障状态失败" in caplog.text
    assert "通知投递失败" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("disconnect_error", "previous_error"),
    [
        (RuntimeError("Modbus 关闭失败"), None),
        (RuntimeError("Modbus 关闭失败"), OSError("已有测量故障")),
        (None, None),
    ],
)
async def test_shutdown_releases_resources_after_modbus_disconnect(
    tmp_path: Path,
    disconnect_error: RuntimeError | None,
    previous_error: Exception | None,
) -> None:
    """确认 Modbus 关闭结果不阻断相机和数据库资源释放。

    Args:
        tmp_path: pytest 提供的临时目录。
        disconnect_error: 本次 Modbus 关闭时抛出的异常。
        previous_error: 退出前已经登记的故障。

    Returns:
        返回示例：
            None  # 后续资源已释放且首次故障保持不变
    """
    # 初始化持有运行库实例锁的 Runtime 和退出资源。
    config = AppConfig(
        database_path=tmp_path / "measurements.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
    )
    runtime = SystemRuntime(config)
    runtime.database.initialize()
    runtime.modbus_client = SimpleNamespace(
        disconnect=AsyncMock(side_effect=disconnect_error),
    )
    runtime.camera_sdk = SimpleNamespace(close=Mock())

    # 按是否已有故障启动退出流程。
    if previous_error is not None:
        runtime.handle_system_failure(previous_error)
    await runtime.stop()

    # 核对 Modbus、相机、数据库和实例锁的清理结果。
    runtime.modbus_client.disconnect.assert_awaited_once()
    runtime.camera_sdk.close.assert_called_once()
    assert runtime.database.anchor_connection is None
    assert runtime.database.lock_file is None
    assert runtime.database.lock_acquired is False
    assert runtime.state_changed.is_set()

    # 核对首次故障身份和故障通知状态。
    expected_error = previous_error if previous_error is not None else disconnect_error
    assert runtime.failure is expected_error
    assert runtime.failure_event.is_set() == (expected_error is not None)


@pytest.mark.asyncio
async def test_io_read_error_precedes_close_error(tmp_path: Path) -> None:
    """确认 IO 读取故障先于退出时的 Modbus 关闭故障保存。

    Args:
        tmp_path: pytest 提供的临时目录。

    Returns:
        返回示例：
            None  # 读取故障已保留，退出资源已释放
    """
    # 建立会在首次 IO 读取时报错的运行时。
    config = AppConfig(
        database_path=tmp_path / "measurements.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        io_machine_channels={"1": 0},
    )
    runtime = SystemRuntime(config)
    runtime.database.initialize()
    machine = SimpleNamespace(
        cycle_contexts={},
        audited_system_error=None,
        discard_pending_events=Mock(),
        release_resources=AsyncMock(),
    )
    runtime.machines = {"1": machine}
    read_error = TypeError("IO 读取程序错误")
    disconnect_error = RuntimeError("Modbus 关闭失败")
    runtime.modbus_client = SimpleNamespace(
        read_discrete_inputs=AsyncMock(side_effect=read_error),
        disconnect=AsyncMock(side_effect=disconnect_error),
    )
    runtime.camera_sdk = SimpleNamespace(close=Mock())

    # 运行 IO 监听并等待已安排的退出流程完成。
    worker_task = asyncio.create_task(
        runtime.run_worker("Modbus IO", runtime.listen_io)
    )
    runtime.worker_tasks.append(worker_task)
    await worker_task
    await runtime.stop()

    # 核对读取故障优先保留且后续资源全部释放。
    assert runtime.failure is read_error
    runtime.modbus_client.disconnect.assert_awaited_once()
    runtime.camera_sdk.close.assert_called_once()
    assert runtime.database.anchor_connection is None
    assert runtime.database.lock_file is None
    assert runtime.database.lock_acquired is False


@pytest.mark.asyncio
@pytest.mark.parametrize("timed_out", [False, True])
@pytest.mark.parametrize("background_source", [False, True])
async def test_ocr_failure_synchronously_binds_original_cycle(tmp_path, timed_out, background_source):
    """验证系统先保存故障及其原周期，再异步处理周期失败。

    Args:
        tmp_path: pytest 提供的临时数据库目录。
        timed_out: OCR 故障是否属于硬超时。
        background_source: 源周期是否已经转入后台且系统已有其他首因。

    Returns:
        返回示例：
            None  # 原异常和原周期同步绑定，审计沿原入口保存
    """
    from test_machine_direct_storage import create_storage_runtime

    # 保留已完成 OCR 的源周期和原始结果，记录单机进度通知。
    runtime, machine, cycle = create_storage_runtime(tmp_path)
    cycle_context = machine.cycle_contexts[cycle.cycle_id]
    original_result = cycle.ocr_result
    machine.notify_cycle_progress = Mock()
    original_system_error = RuntimeError("此前系统故障")
    error = OcrProcessError(
        "OCR 源周期故障",
        machine_id="1",
        cycle_id=cycle.cycle_id,
        phase="idle" if background_source else "execution",
        timed_out=timed_out,
        traceback_text=None if timed_out else "Traceback: OCR 原始故障",
    )
    try:
        # 模拟旧周期仍在后台处理、新周期已启动，且系统先发生其他故障。
        if background_source:
            cycle.capture_stop_time = 1.0
            current_cycle = replace(cycle, cycle_id="current-session", capture_stop_time=None, errors=[])
            machine.cycle_contexts[current_cycle.cycle_id] = CycleContext(current_cycle)
            machine.active_cycle_id = current_cycle.cycle_id
            runtime.handle_system_failure(original_system_error)

        # 调用后立即检查绑定，在断言前不让出事件循环。
        assert not machine.initialized
        runtime.handle_system_failure(error)
        assert runtime.ocr_failure_cycle is cycle
        assert runtime.ocr_failure is error
        assert cycle_context.ocr_failure is error
        assert cycle.ocr_state == (OCRState.TIMED_OUT if timed_out else OCRState.FAILED)
        assert runtime.failure is (original_system_error if background_source else error)

        # 核对同步调用尚未结束周期、清理结果或保存异常记录。
        assert cycle.state == CycleState.RUNNING
        assert cycle.errors == []
        assert cycle.finish_time is None
        assert cycle.ocr_result is original_result
        assert cycle_context.failure_audit_task is None
        assert not runtime.ocr_failure_settled
        machine.notify_cycle_progress.assert_called_once_with(
            "1",
            cycle.cycle_id,
            ProgressStage.CHARACTER_RECOGNITION,
            ProgressStatus.FAILED,
        )

        # 旧后台故障只绑定所属周期，当前现场周期在同步阶段保持原状态。
        if background_source:
            assert machine.active_cycle is current_cycle
            assert current_cycle.state == CycleState.RUNNING
            assert current_cycle.ocr_state == OCRState.COMPLETED
            assert machine.cycle_contexts[current_cycle.cycle_id].ocr_failure is None

        # 等待失败处理完成，核对原周期的故障原因和堆栈。
        await runtime.stop()
        events = runtime.database.abnormal_event_repo.list_events()
        source_events = [event for event in events if event["cycle_id"] == cycle.cycle_id]
        assert len(source_events) == 1
        event = runtime.database.abnormal_event_repo.get_event(source_events[0]["abnormal_event_id"])
        assert event["reason"] == str(error)
        assert event["traceback_text"] == error.traceback_text
        assert cycle.state == CycleState.FAILED
    finally:
        await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("reclaimed", [False, True])
async def test_bound_ocr_failure_keeps_cycle_entry_after_early_settlement(tmp_path, reclaimed):
    """验证已失败或已回收的原周期仍能处理 OCR 故障且不重复保存异常。

    Args:
        tmp_path: pytest 提供的临时数据库目录。
        reclaimed: 系统结算前是否已回收源周期。

    Returns:
        返回示例：
            None  # 系统使用原 Session，数据库仅有一条源周期异常
    """
    from test_machine_direct_storage import create_storage_runtime, read_abnormal_events, wait_for_failure_audit

    # 暂缓系统退出和 OCR 故障处理，保留真实的单机失败处理及异常写入。
    runtime, machine, cycle = create_storage_runtime(tmp_path)
    original_shutdown = runtime._shutdown_system_and_release_resources
    runtime._shutdown_system_and_release_resources = AsyncMock()
    original_settle = runtime.settle_ocr_failure
    settlement_allowed = asyncio.Event()
    error = OcrProcessError("OCR 首因", machine_id="1", cycle_id=cycle.cycle_id)

    async def settle_after_release() -> None:
        """等待测试放行后执行系统的 OCR 故障处理。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 系统已完成原有一次性结算
        """
        await settlement_allowed.wait()
        await original_settle()

    runtime.settle_ocr_failure = settle_after_release
    try:
        # 同步绑定后，先由单机处理同一周期的失败。
        runtime.handle_system_failure(error)
        assert runtime.ocr_failure_cycle is cycle
        if reclaimed:
            machine.active_cycle_id = None
            cycle.capture_stop_time = 1.0
        await machine.handle_cycle_failure(cycle, "后续周期错误")
        await wait_for_failure_audit(machine)
        assert cycle.state == CycleState.FAILED
        assert (cycle.cycle_id not in machine.cycle_contexts) is reclaimed

        # 恢复系统故障处理，核对使用的仍是最初保存的周期。
        machine.handle_cycle_failure = AsyncMock(wraps=machine.handle_cycle_failure)
        settlement_allowed.set()
        await runtime.ocr_failure_task
        machine.handle_cycle_failure.assert_awaited_once_with(cycle, str(error))
        await runtime.settle_ocr_failure()
        machine.handle_cycle_failure.assert_awaited_once()
        assert runtime.ocr_failure_settled
        assert [event[2] for event in read_abnormal_events(runtime.database)] == [str(error)]
    finally:
        # 结束暂停的故障处理任务，再恢复退出流程以释放测试资源。
        settlement_allowed.set()
        await runtime.ocr_failure_task
        await runtime.shutdown_task
        runtime.shutdown_task = None
        runtime._shutdown_system_and_release_resources = original_shutdown
        await runtime.stop()


@pytest.mark.asyncio
async def test_ocr_root_survives_audit_and_cleanup_errors(tmp_path):
    """确认异常写入或进程关闭失败不会覆盖最初的 OCR 故障。

    Args:
        tmp_path: 临时数据库目录。

    Returns:
        None  # 首因保留，清理诊断记录且重复通知不重复结算
    """
    from test_machine_direct_storage import create_storage_runtime

    runtime, machine, cycle = create_storage_runtime(tmp_path)
    root = OcrProcessError(
        "模型执行失败",
        phase="execution",
        machine_id="1",
        cycle_id=cycle.cycle_id,
        traceback_text="Traceback: OCR 原始故障\nRuntimeError: 模型执行失败\n",
    )
    # 模拟异常记录写入失败和识别进程关闭失败。
    runtime.database.save_abnormal_event = Mock(side_effect=OSError("审计写入失败"))
    runtime.text_recognizer.close_async = AsyncMock(side_effect=RuntimeError("子进程回收失败"))
    # 重复上报同一故障，等待系统退出。
    runtime.handle_system_failure(root)
    shutdown_task = runtime.shutdown_task
    runtime.handle_system_failure(root)
    await runtime.stop()
    # 核对首次 OCR 故障和堆栈未变，清理错误单独保存。
    assert runtime.failure is root
    assert runtime.ocr_failure is root
    assert runtime.shutdown_task is shutdown_task
    assert runtime.cleanup_failed
    assert any("子进程回收失败" in item for item in runtime.cleanup_diagnostics)
    runtime.database.save_abnormal_event.assert_called_once()
    audit_call = runtime.database.save_abnormal_event.call_args
    assert audit_call.args[0] == str(root)
    assert audit_call.kwargs["traceback_text"] == root.traceback_text
    assert runtime.ocr_failure.traceback_text == root.traceback_text
    runtime.text_recognizer.close_async.assert_awaited_once()


@pytest.mark.asyncio
async def test_idle_ocr_failure_is_audited_without_source_cycle(tmp_path, monkeypatch):
    """空闲 OCR 故障保存一次无源周期的系统异常。

    Args:
        tmp_path: 临时数据库目录。
        monkeypatch: 替换业务时钟和后台保存入口。

    Returns:
        None  # 空闲故障停止入口且复用既有异常表
    """
    from test_machine_direct_storage import create_storage_runtime, read_abnormal_events

    runtime, machine, cycle = create_storage_runtime(tmp_path)
    machine.cycle_contexts.clear()
    machine.active_cycle_id = None

    # 在业务判定后、实际后台保存前推进时钟。
    decision_time = 123.25
    current_time = [decision_time]
    monkeypatch.setattr("src.database.time.time", lambda: current_time[0])
    original_save = runtime.database.save_abnormal_event

    def save_after_queue_delay(*arguments, **keyword_arguments) -> int:
        """在后台开始保存时推进时钟，并透传已固定的业务时间。

        Args:
            arguments: 原始异常原因等位置参数。
            keyword_arguments: 业务入口传入的异常字段。

        Returns:
            1  # 实际异常表返回的新增编号
        """
        current_time[0] = 456.75
        return original_save(*arguments, **keyword_arguments)

    monkeypatch.setattr(runtime.database, "save_abnormal_event", save_after_queue_delay)

    # 经系统故障入口完成无源周期审计和停止收尾。
    error = OcrProcessError("空闲进程退出", phase="idle")
    runtime.handle_system_failure(error)
    await runtime.stop()
    events = read_abnormal_events(runtime.database)
    assert len(events) == 1
    assert events[0][0:3] == ("", None, "空闲进程退出")
    saved_event = runtime.database.abnormal_event_repo.get_event(1)
    assert saved_event["create_time"] == saved_event["update_time"] == decision_time
    assert not runtime.accepting_signals


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["initialization", "idle", "failed_cycle", "running_cycle"])
async def test_blocked_ocr_audit_allows_device_stop_before_database_close(tmp_path, phase):
    """确认异常写入阻塞时仍先停止设备，写入完成后才关闭数据库。

    Args:
        tmp_path: 临时数据库目录。
        phase: 无源周期、已失败周期或运行中周期。

    Returns:
        None  # 审计阻塞期间设备已停止，数据库仍可用
    """
    from test_machine_direct_storage import create_storage_runtime

    # 将线程池限制为一个线程，验证异常写入占用它时仍能关闭 OCR。
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
    runtime, machine, cycle = create_storage_runtime(tmp_path)
    if phase == "failed_cycle":
        await machine.handle_cycle_failure(cycle, "此前周期失败")
        await machine.cycle_contexts[cycle.cycle_id].failure_audit_task
    elif phase in {"initialization", "idle"}:
        machine.cycle_contexts.clear()
        machine.active_cycle_id = None

    # 暂停异常写入，保留真实数据库写入及关闭流程。
    entered = threading.Event()
    release = threading.Event()
    original_save = runtime.database.save_abnormal_event

    def save_after_release(*arguments, **keyword_arguments):
        """在测试放行后执行真实异常写入。

        Args:
            arguments: 异常写入位置参数。
            keyword_arguments: 周期身份及审计载荷。

        Returns:
            None  # 异常已保存
        """
        entered.set()
        assert release.wait(5)
        original_save(*arguments, **keyword_arguments)

    runtime.database.save_abnormal_event = Mock(side_effect=save_after_release)
    runtime.database.close = Mock(wraps=runtime.database.close)
    runtime.modbus_client = SimpleNamespace(disconnect=AsyncMock())
    source_id = cycle.cycle_id if phase.endswith("cycle") else None
    failure = OcrProcessError("OCR 故障", phase=phase, machine_id="1" if source_id else None, cycle_id=source_id)
    try:
        runtime.handle_system_failure(failure)
        async with asyncio.timeout(2):
            while not entered.is_set() or not machine.camera.stop.called:
                await asyncio.sleep(0.005)
        runtime.modbus_client.disconnect.assert_awaited_once()
        runtime.database.close.assert_not_called()
        assert not runtime.shutdown_task.done()
        assert runtime.failure is failure

        # 放行异常写入，核对数据库已关闭且同一故障只保存一次。
        runtime.handle_system_failure(failure)
        release.set()
        await asyncio.wait_for(runtime.stop(), 2)
        runtime.database.save_abnormal_event.assert_called_once()
        runtime.database.close.assert_called_once()
    finally:
        release.set()
        await runtime.stop()


@pytest.mark.asyncio
async def test_blocked_late_frequency_audit_does_not_delay_device_stop(tmp_path):
    """确认迟到频率后台审计未结束时先停设备，写完后才关闭 SDK 和数据库。

    Args:
        tmp_path: 临时数据库和证据目录。

    Returns:
        None  # worker 已退出，资源关闭仍等待后台审计实际写入
    """
    from src.enums import EventType, OCRState
    from src.models import FrequencyMeasurement, RuntimeEvent
    from test_machine_direct_storage import create_storage_runtime, read_abnormal_events

    # 保留 CLOSE 后尚未完成 OCR 的周期和真实事件 worker。
    runtime, machine, cycle = create_storage_runtime(tmp_path)
    cycle.ocr_state = OCRState.RUNNING
    cycle.ocr_result = None
    worker = runtime.worker_tasks[0]
    runtime.modbus_client = SimpleNamespace(disconnect=AsyncMock())
    device_stopped = asyncio.Event()
    machine.camera.stop = AsyncMock(side_effect=device_stopped.set)
    runtime.database.close = Mock(wraps=runtime.database.close)

    # 只暂停迟到频率的异常写入，其他故障正常保存到数据库。
    event_loop = asyncio.get_running_loop()
    audit_started = asyncio.Event()
    audit_release = threading.Event()
    original_save = runtime.database.save_abnormal_event

    def save_after_release(reason, *arguments, **keyword_arguments):
        """等待测试放行后保存迟到频率的异常记录。

        Args:
            reason: 异常原因。
            arguments: 异常事件参数。
            keyword_arguments: 周期身份及审计载荷。

        Returns:
            None  # 实际审计写入已完成
        """
        if reason == "迟到的频率读数":
            event_loop.call_soon_threadsafe(audit_started.set)
            assert audit_release.wait(5)
        original_save(reason, *arguments, **keyword_arguments)

    runtime.database.save_abnormal_event = Mock(side_effect=save_after_release)
    root = OcrProcessError("OCR 硬超时", machine_id="1", cycle_id=cycle.cycle_id, timed_out=True)
    try:
        # 按真实队列顺序处理 CLOSE，再发送停止后收到的频率读数。
        await runtime.handle_close("1")
        await runtime.publish_event(RuntimeEvent(
            EventType.FREQUENCY_MEASURED,
            "1",
            cycle.cycle_id,
            FrequencyMeasurement(cycle.cycle_id, "meter-1", 99.0),
        ))
        await asyncio.wait_for(audit_started.wait(), 2)
        audit_tasks = tuple(machine.background_audit_tasks)
        assert len(audit_tasks) == 1

        # 保持异常写入阻塞，核对取消事件任务后相机和 Modbus 仍能停止。
        runtime.handle_system_failure(root)
        await asyncio.wait_for(device_stopped.wait(), 1)
        await asyncio.wait_for(asyncio.gather(worker, return_exceptions=True), 1)
        assert worker.cancelled()
        assert not audit_tasks[0].done()
        assert machine.has_pending_work()
        assert not audit_release.is_set()
        assert not runtime.shutdown_task.done()
        machine.camera.stop.assert_awaited_once()
        runtime.modbus_client.disconnect.assert_awaited_once()
        runtime.camera_sdk.close.assert_not_called()
        runtime.database.close.assert_not_called()

        # 放行实际写入后，审计任务、SDK 和数据库依次完成收尾。
        audit_release.set()
        await asyncio.wait_for(runtime.stop(), 2)
        assert worker.done()
        assert not runtime.worker_tasks
        assert not machine.background_audit_tasks
        assert not machine.has_pending_work()
        assert runtime.failure is root
        runtime.camera_sdk.close.assert_called_once()
        runtime.database.close.assert_called_once()
        reasons = [event[2] for event in read_abnormal_events(runtime.database)]
        assert reasons.count("迟到的频率读数") == 1
        assert reasons.count("OCR 硬超时") == 1
    finally:
        audit_release.set()
        await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["initialization", "execution", "detached"])
async def test_worker_traceback_reaches_original_abnormal_event(tmp_path, phase):
    """将真实子进程异常的简短原因和完整堆栈保存到异常详情。

    Args:
        tmp_path: 临时运行库和 worker 配置目录。
        phase: 初始化、有源周期执行或源周期已失效的故障路径。

    Returns:
        None  # 数据库保留 worker 首因，列表不返回堆栈
    """
    from src.async_utils import run_blocking_operation
    from test_machine_direct_storage import create_storage_runtime
    from test_ocr_process import create_manager

    # 使用真实 spawn worker 产生初始化或推理异常。
    runtime, machine, cycle = create_storage_runtime(tmp_path)
    manager = create_manager(tmp_path, "init_error" if phase == "initialization" else "engine_error")
    try:
        with pytest.raises(OcrProcessError) as caught:
            await run_blocking_operation(manager.initialize)
            with manager.request("1", cycle.cycle_id, 2):
                await run_blocking_operation(manager.recognize_images, [("frame", 1, 1, b"a")])
        original_error = caught.value
        assert "Traceback (most recent call last):" in original_error.traceback_text
        assert "fake_ocr_worker" in original_error.traceback_text
        assert "Traceback" not in str(original_error)

        # 将原始异常交给系统故障处理流程。
        if phase != "execution":
            machine.cycle_contexts.clear()
            machine.active_cycle_id = None
        runtime.handle_system_failure(original_error)
        await runtime.stop()

        # 从详情读取原始堆栈并核对列表接口的字段边界。
        events = runtime.database.abnormal_event_repo.list_events()
        assert len(events) == 1
        assert "traceback_text" not in events[0]
        event = runtime.database.abnormal_event_repo.get_event(events[0]["abnormal_event_id"])
        assert event["reason"] == str(original_error)
        assert event["traceback_text"] == original_error.traceback_text
        assert "Traceback" not in event["reason"]
        assert runtime.ocr_failure is original_error
    finally:
        manager.close()
        await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("traceback_text", [None, "Traceback: OCR 原始堆栈"])
async def test_ocr_root_reason_and_traceback_override_later_failure(tmp_path, traceback_text):
    """确认周期失败处理始终使用最初 OCR 故障的原因和堆栈。

    Args:
        tmp_path: 临时数据库目录。
        traceback_text: 首因提供的堆栈，硬超时等主动故障为空。

    Returns:
        None  # 后续错误的原因和堆栈都没有写入首因事件
    """
    from test_machine_direct_storage import create_storage_runtime, wait_for_failure_audit

    # 为当前周期绑定原始 OCR 故障。
    runtime, machine, cycle = create_storage_runtime(tmp_path)
    original_error = OcrProcessError("OCR 首因", traceback_text=traceback_text)
    machine.cycle_contexts[cycle.cycle_id].ocr_failure = original_error
    try:
        await machine.handle_cycle_failure(
            cycle,
            "后续清理失败",
            traceback_text="Traceback: 后续清理堆栈",
        )
        await wait_for_failure_audit(machine)

        # 核对后续错误没有覆盖原始堆栈，包括原始堆栈为空的情况。
        event = runtime.database.abnormal_event_repo.get_event(1)
        assert event["reason"] == str(original_error)
        assert event["traceback_text"] == traceback_text
    finally:
        await runtime.stop()
