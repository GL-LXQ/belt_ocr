"""验证运行时故障登记和退出资源释放。"""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.config_util import AppConfig
from src.enums import OCRState, ProgressStage, ProgressStatus, SessionState
from src.runtime.machine_runtime import CycleContext
from src.runtime.system_runtime import SystemRuntime
from src.ocr.process import OcrProcessError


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

    # 核对首次故障和信号入口状态。
    assert runtime.failure is storage_error
    assert runtime.failure_event.is_set()
    assert not runtime.accepting_signals
    assert runtime.shutdown_task is shutdown_task
    runtime._shutdown_system_and_release_resources.assert_awaited_once()

    # 新的测量信号不再进入运行时。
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
    runtime.handle_system_failure(root)

    # 核对通知异常没有覆盖首次故障，停止流程仍正常执行。
    assert runtime.failure is root
    assert not runtime.accepting_signals
    assert runtime.failure_event.is_set()
    assert runtime.state_changed.is_set()
    runtime.text_recognizer.request_abort.assert_called_once()
    assert runtime.shutdown_task is not None
    await runtime.shutdown_task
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
async def test_ocr_failure_synchronously_binds_original_session(tmp_path, timed_out, background_source):
    """验证系统先保存故障及其原测量周期，再异步处理周期失败。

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
    runtime, machine, session = create_storage_runtime(tmp_path)
    cycle = machine.cycles[session.session_id]
    original_result = session.ocr_result
    machine.notify_measurement_progress = Mock()
    original_system_error = RuntimeError("此前系统故障")
    error = OcrProcessError(
        "OCR 源周期故障",
        machine_id="1",
        session_id=session.session_id,
        phase="idle" if background_source else "execution",
        timed_out=timed_out,
        traceback_text=None if timed_out else "Traceback: OCR 原始故障",
    )
    try:
        # 模拟旧周期仍在后台处理、新周期已启动，且系统先发生其他故障。
        if background_source:
            session.capture_stop_time = 1.0
            current_session = replace(session, session_id="current-session", capture_stop_time=None, errors=[])
            machine.cycles[current_session.session_id] = CycleContext(current_session)
            machine.active_session_id = current_session.session_id
            runtime.handle_system_failure(original_system_error)

        # 调用后立即检查绑定，在断言前不让出事件循环。
        assert not machine.initialized
        runtime.handle_system_failure(error)
        assert runtime.ocr_failure_session is session
        assert runtime.ocr_failure is error
        assert cycle.ocr_failure is error
        assert session.ocr_state == (OCRState.TIMED_OUT if timed_out else OCRState.FAILED)
        assert runtime.failure is (original_system_error if background_source else error)

        # 核对同步调用尚未结束周期、清理结果或保存异常记录。
        assert session.state == SessionState.RUNNING
        assert session.errors == []
        assert session.finish_time is None
        assert session.ocr_result is original_result
        assert cycle.failure_audit_task is None
        assert not runtime.ocr_failure_settled
        machine.notify_measurement_progress.assert_called_once_with(
            "1",
            session.session_id,
            ProgressStage.CHARACTER_RECOGNITION,
            ProgressStatus.FAILED,
        )

        # 旧后台故障只绑定所属周期，当前现场周期在同步阶段保持原状态。
        if background_source:
            assert machine.active_session is current_session
            assert current_session.state == SessionState.RUNNING
            assert current_session.ocr_state == OCRState.COMPLETED
            assert machine.cycles[current_session.session_id].ocr_failure is None

        # 等待失败处理完成，核对原周期的故障原因和堆栈。
        await runtime.stop()
        events = runtime.database.abnormal_event_repo.list_events()
        source_events = [event for event in events if event["session_id"] == session.session_id]
        assert len(source_events) == 1
        event = runtime.database.abnormal_event_repo.get_event(source_events[0]["abnormal_event_id"])
        assert event["reason"] == str(error)
        assert event["traceback_text"] == error.traceback_text
        assert session.state == SessionState.FAILED
    finally:
        await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("reclaimed", [False, True])
async def test_bound_ocr_failure_keeps_session_entry_after_early_settlement(tmp_path, reclaimed):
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
    runtime, machine, session = create_storage_runtime(tmp_path)
    original_shutdown = runtime._shutdown_system_and_release_resources
    runtime._shutdown_system_and_release_resources = AsyncMock()
    original_settle = runtime.settle_ocr_failure
    settlement_allowed = asyncio.Event()
    error = OcrProcessError("OCR 首因", machine_id="1", session_id=session.session_id)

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
        assert runtime.ocr_failure_session is session
        if reclaimed:
            machine.active_session_id = None
            session.capture_stop_time = 1.0
        await machine.handle_session_failure(session, "后续周期错误")
        await wait_for_failure_audit(machine)
        assert session.state == SessionState.FAILED
        assert (session.session_id not in machine.cycles) is reclaimed

        # 恢复系统故障处理，核对使用的仍是最初保存的测量周期。
        machine.handle_session_failure = AsyncMock(wraps=machine.handle_session_failure)
        settlement_allowed.set()
        await runtime.ocr_failure_task
        machine.handle_session_failure.assert_awaited_once_with(session, str(error))
        await runtime.settle_ocr_failure()
        machine.handle_session_failure.assert_awaited_once()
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

    runtime, machine, session = create_storage_runtime(tmp_path)
    root = OcrProcessError(
        "模型执行失败",
        phase="execution",
        machine_id="1",
        session_id=session.session_id,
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
async def test_idle_ocr_failure_is_audited_without_source_cycle(tmp_path):
    """空闲 OCR 故障保存一次无源周期的系统异常。

    Args:
        tmp_path: 临时数据库目录。

    Returns:
        None  # 空闲故障停止入口且复用既有异常表
    """
    from test_machine_direct_storage import create_storage_runtime, read_abnormal_events

    runtime, machine, session = create_storage_runtime(tmp_path)
    machine.cycles.clear()
    machine.active_session_id = None
    error = OcrProcessError("空闲进程退出", phase="idle")
    runtime.handle_system_failure(error)
    await runtime.stop()
    events = read_abnormal_events(runtime.database)
    assert len(events) == 1
    assert events[0][0:3] == ("", None, "空闲进程退出")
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
    runtime, machine, session = create_storage_runtime(tmp_path)
    if phase == "failed_cycle":
        await machine.handle_session_failure(session, "此前周期失败")
        await machine.cycles[session.session_id].failure_audit_task
    elif phase in {"initialization", "idle"}:
        machine.cycles.clear()
        machine.active_session_id = None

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
    source_id = session.session_id if phase.endswith("cycle") else None
    failure = OcrProcessError("OCR 故障", phase=phase, machine_id="1" if source_id else None, session_id=source_id)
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
    """确认事件任务等待异常写入时仍先停设备，写完后才关闭 SDK 和数据库。

    Args:
        tmp_path: 临时数据库和证据目录。

    Returns:
        None  # 设备停止不等待 worker 审计，资源关闭仍等待实际写入
    """
    from src.enums import EventType, OCRState
    from src.models import FrequencyMeasurement, RuntimeEvent
    from test_machine_direct_storage import create_storage_runtime, read_abnormal_events

    # 保留 CLOSE 后尚未完成 OCR 的周期和真实事件 worker。
    runtime, machine, session = create_storage_runtime(tmp_path)
    session.ocr_state = OCRState.RUNNING
    session.ocr_result = None
    worker = runtime.worker_tasks[0]
    runtime.modbus_client = SimpleNamespace(disconnect=AsyncMock())
    runtime.database.close = Mock(wraps=runtime.database.close)

    # 只暂停迟到频率的异常写入，其他故障正常保存到数据库。
    audit_started = threading.Event()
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
            audit_started.set()
            assert audit_release.wait(5)
        original_save(reason, *arguments, **keyword_arguments)

    runtime.database.save_abnormal_event = Mock(side_effect=save_after_release)
    root = OcrProcessError("OCR 硬超时", machine_id="1", session_id=session.session_id, timed_out=True)
    try:
        # 按真实队列顺序处理 CLOSE，再发送停止后收到的频率读数。
        await runtime.handle_close("1")
        await runtime.publish_event(RuntimeEvent(
            EventType.FREQUENCY_MEASURED,
            "1",
            session.session_id,
            FrequencyMeasurement(session.session_id, "meter-1", 99.0),
        ))
        async with asyncio.timeout(2):
            while not audit_started.is_set():
                await asyncio.sleep(0.005)

        # 保持异常写入阻塞，核对取消事件任务后相机和 Modbus 仍能停止。
        runtime.handle_system_failure(root)
        async with asyncio.timeout(1):
            while not machine.camera.stop.await_count or not runtime.modbus_client.disconnect.await_count:
                await asyncio.sleep(0.005)
        assert worker.cancelling()
        assert not worker.done()
        assert not audit_release.is_set()
        assert not runtime.shutdown_task.done()
        machine.camera.stop.assert_awaited_once()
        runtime.modbus_client.disconnect.assert_awaited_once()
        runtime.camera_sdk.close.assert_not_called()
        runtime.database.close.assert_not_called()

        # 放行实际写入后，worker、SDK 和数据库依次完成收尾。
        audit_release.set()
        await asyncio.wait_for(runtime.stop(), 2)
        assert worker.done()
        assert not runtime.worker_tasks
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
    runtime, machine, session = create_storage_runtime(tmp_path)
    manager = create_manager(tmp_path, "init_error" if phase == "initialization" else "engine_error")
    try:
        with pytest.raises(OcrProcessError) as caught:
            await run_blocking_operation(manager.initialize)
            with manager.request("1", session.session_id, 2):
                await run_blocking_operation(manager.recognize_images, [("frame", 1, 1, b"a")])
        original_error = caught.value
        assert "Traceback (most recent call last):" in original_error.traceback_text
        assert "fake_ocr_worker" in original_error.traceback_text
        assert "Traceback" not in str(original_error)

        # 将原始异常交给系统故障处理流程。
        if phase != "execution":
            machine.cycles.clear()
            machine.active_session_id = None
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
    runtime, machine, session = create_storage_runtime(tmp_path)
    original_error = OcrProcessError("OCR 首因", traceback_text=traceback_text)
    machine.cycles[session.session_id].ocr_failure = original_error
    try:
        await machine.handle_session_failure(
            session,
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
