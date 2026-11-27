"""验证 OCR Worker 故障入库、通知和整体停止，不加载模型或连接硬件。"""

import asyncio
import sqlite3
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from src.api.abnormal_event_routes import create_abnormal_event_router
from src.config_util import AppConfig
from src.database import initialize_database_schema
from src.enums import CycleState, OCRState
from src.exceptions import HardwareOwnershipError, OcrProcessError
from src.models import Cycle
from src.ocr_pipeline.ocr_worker_pool import OcrWorkerPool
from src.repo.machine_repo import MachineRepo
from src.result import Result
from src.runtime import runtime_host as host_module
from src.runtime import system_runtime as runtime_module
from src.runtime.hardware_lock import HardwareOwnershipLock
from src.runtime.machine_runtime import CycleContext
from src.runtime.runtime_host import RuntimeHost
from src.service.abnormal_event_service import AbnormalEventService


@pytest.fixture
def ocr_environment(tmp_path, monkeypatch, idle_frequency_camera):
    """使用三个真实 Worker 管理器和临时数据库，仅替换模型初始化与外部设备。"""
    configuration = AppConfig(
        database_path=tmp_path / "runtime.db",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        modbus_serial_port="COM3",
        io_machine_channels={str(number): number - 1 for number in range(1, 4)},
    )
    initialize_database_schema(configuration.database_path)
    repository = MachineRepo(configuration.database_path)
    for number in range(1, 4):
        repository.insert(f"测试机器{number}", f"CAM{number}", f"FREQ{number}", capture_fps=100)

    # 为宿主线程准备同目录的相机识别区域配置。
    (tmp_path / "config.yaml").write_text("roi:\n  x: 0\n  y: 0\n  w: 1280\n  h: 1024\n", encoding="utf-8")

    # 每次启动创建新进程池，跳过模型和原生进程启动。
    def create_recognizer(configuration_directory):
        pool = OcrWorkerPool(configuration_directory / "config.yaml", 3)
        for worker in pool.workers:
            worker._ready = True
            worker._phase = "idle"
        pool.initialize_async = AsyncMock()
        return pool

    # 相机和串口提供正常启动响应，保留真实监测与清理流程。
    camera_sdk = SimpleNamespace(
        open_camera=Mock(side_effect=lambda *args, **kwargs: SimpleNamespace(
            closed=False, faulted=False, prepare_capture_fps=Mock(return_value=100.0),
        )),
        close=Mock(),
    )
    modbus = SimpleNamespace(
        read_discrete_inputs=AsyncMock(return_value=[False] * 3),
        disconnect=AsyncMock(),
    )
    monkeypatch.setattr(runtime_module, "TextRecognizer", create_recognizer)
    monkeypatch.setattr(runtime_module, "load_mvs_sdk", lambda *args: camera_sdk)
    monkeypatch.setattr(runtime_module, "ModbusClient", lambda **kwargs: modbus)
    return configuration, camera_sdk, modbus


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_kind", ["inference", "timeout", "idle", "initialization"])
async def test_worker_failure_saves_once_and_releases_system(ocr_environment, failure_kind):
    """覆盖源周期和无周期故障、重复回调、异常详情及入库通知。"""
    configuration, camera_sdk, modbus = ocr_environment
    runtime = runtime_module.SystemRuntime(configuration, Mock())
    host = RuntimeHost(configuration.database_path.parent, lambda: {"machines": []})
    host.loop = asyncio.get_running_loop()
    worker = runtime.text_recognizer.workers[0]
    cycle = None

    # 初始化失败由同一个 Worker 回调和启动异常共同上报。
    if failure_kind == "initialization":
        async def fail_initialization():
            worker._phase = "initialization"
            worker._report_failure(OcrProcessError("模型初始化失败"))
            raise worker.failure

        runtime.text_recognizer.initialize_async.side_effect = fail_initialization
        with pytest.raises(OcrProcessError, match="模型初始化失败"):
            await runtime.start(notify_runtime_ready=host.publish_runtime)
    else:
        await runtime.start(notify_runtime_ready=host.publish_runtime)
        if failure_kind != "idle":
            # 构造已停止采集、正在 OCR 的真实源周期。
            cycle = Cycle(
                cycle_id="cycle-source",
                machine_id="2",
                camera_serial="CAM2",
                frequency_meter_serial="FREQ2",
                capture_id="capture-source",
                start_time="2026-10-26T00:00:00+00:00",
                capture_start_time=time.monotonic(),
                capture_stop_time=time.monotonic(),
                ocr_state=OCRState.RUNNING,
            )
            runtime.machines["2"].cycle_contexts[cycle.cycle_id] = CycleContext(cycle)
            with worker.request("2", cycle.cycle_id, 10):
                if failure_kind == "timeout":
                    worker._deadline = time.monotonic() - 1
                    with pytest.raises(OcrProcessError, match="硬执行期限"):
                        worker._check_deadline()
                else:
                    worker._report_failure(OcrProcessError(
                        "REC 推理失败",
                        traceback_text="Traceback\nRuntimeError: REC 推理失败\n",
                    ))
        else:
            worker._report_failure(OcrProcessError("OCR 子进程异常退出，exitcode=1"))

        # 模拟周期回调和已排队的进程回调上报同一个故障。
        if cycle is not None:
            async def fail_recognition():
                raise worker.failure

            recognition_task = asyncio.create_task(fail_recognition())
            runtime.machines["2"].cycle_contexts[cycle.cycle_id].recognition_task = recognition_task
            with pytest.raises(OcrProcessError):
                await recognition_task
            runtime.machines["2"].handle_recognition_task_finished(recognition_task, cycle.cycle_id)
        else:
            runtime.handle_system_failure(worker.failure)
        shutdown_task = runtime.shutdown_task
        runtime.handle_system_failure(worker.failure)
        worker._report_failure(worker.failure)
        await asyncio.wait_for(shutdown_task, 5)
        assert runtime.shutdown_task is shutdown_task

    # 所有 Worker 停止，故障周期只保存一条带实际身份的异常。
    await asyncio.sleep(0)
    events = runtime.database.abnormal_event_repo.list_events()
    assert len(events) == 1
    event = events[0]
    assert event["reason"] == str(worker.failure)
    assert event["machine_id"] == ("2" if cycle else "")
    assert event["cycle_id"] == (cycle.cycle_id if cycle else None)
    assert event["handling_status"] == "pending"
    if cycle:
        assert cycle.state == CycleState.FAILED
        assert cycle.ocr_state == (OCRState.TIMED_OUT if failure_kind == "timeout" else OCRState.FAILED)
    else:
        assert event["detail"] == f"OCR 阶段：{failure_kind}"
    if failure_kind == "inference":
        detail = runtime.database.abnormal_event_repo.get_event(event["abnormal_event_id"])
        assert detail["traceback_text"] == worker.failure.traceback_text

    # 入库成功推进现有提醒版本，资源释放成功且不再接收周期。
    assert host.snapshot()["abnormal_events_revision"] == 1
    assert host.snapshot()["abnormal_events_latest_id"] == event["abnormal_event_id"]
    assert runtime.failure is worker.failure
    assert runtime.cleanup_diagnostics == []
    assert not runtime.accepting_signals and not runtime.cleanup_failed
    assert runtime.worker_tasks == [] and runtime.capture_executor is None
    assert runtime.database.anchor_connection is None
    assert all(manager._abort.is_set() for manager in runtime.text_recognizer.workers)
    assert all(not machine.cycle_contexts for machine in runtime.machines.values())
    camera_sdk.close.assert_called_once()
    runtime.hardware_lock.release.assert_called_once()

    # 提醒查询和原有详情接口均能读取本次故障。
    application = FastAPI()
    application.state.abnormal_event_service = AbnormalEventService(runtime.database.abnormal_event_repo)
    application.include_router(create_abnormal_event_router())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://test") as client:
        response = await client.get("/abnormal-events?handling_status=pending&after_event_id=0")
        pending = response.json()["data"]
        assert pending["total"] == 1 and pending["has_new_pending_events"]
        response = await client.get(f'/abnormal-events/{event["abnormal_event_id"]}')
        assert response.json()["data"]["event"]["reason"] == str(worker.failure)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_cycle", [False, True])
async def test_worker_fault_audit_failure_is_logged_without_retries(ocr_environment, monkeypatch, caplog, with_cycle):
    """保存失败保留明确日志，重复回调不触发循环写入。"""
    configuration, camera_sdk, modbus = ocr_environment
    runtime = runtime_module.SystemRuntime(configuration, Mock())
    await runtime.start()
    error = OcrProcessError("DET 推理失败", phase="execution" if with_cycle else "idle")

    # 为周期审计分支设置仍在 OCR 的源周期。
    if with_cycle:
        cycle = Cycle("cycle-source", "2", "CAM2", "FREQ2", "capture-source", "2026-10-26", time.monotonic())
        cycle.capture_stop_time = time.monotonic()
        runtime.machines["2"].cycle_contexts[cycle.cycle_id] = CycleContext(cycle)
        error.machine_id = "2"
        error.cycle_id = cycle.cycle_id

    # 模拟数据库拒绝写入，等待真实整体清理结束。
    save_event = Mock(side_effect=sqlite3.OperationalError("数据库不可写"))
    monkeypatch.setattr(runtime.database, "save_abnormal_event", save_event)
    runtime.handle_system_failure(error)
    runtime.handle_system_failure(error)
    await asyncio.wait_for(runtime.shutdown_task, 5)
    save_event.assert_called_once()
    assert "数据库不可写" in caplog.text
    assert runtime.failure is error
    assert runtime.cleanup_diagnostics == ["数据库不可写"]
    assert not runtime.cleanup_failed
    assert runtime.database.abnormal_event_repo.list_events() == []
    camera_sdk.close.assert_called_once()
    runtime.hardware_lock.release.assert_called_once()


@pytest.mark.asyncio
async def test_second_worker_failure_during_release_keeps_diagnostic_and_unlocks(ocr_environment, monkeypatch):
    """两个 Worker 均已遇到故障，第二个识别任务在停机释放时才上报。"""
    configuration, camera_sdk, _ = ocr_environment
    ownership = HardwareOwnershipLock()
    ownership.path = configuration.database_path.with_suffix(".hardware.lock")
    runtime = runtime_module.SystemRuntime(configuration, ownership)
    await runtime.start()

    # 让第二个 Worker 先固定原始故障，延迟其识别任务返回。
    first_worker, second_worker, _ = runtime.text_recognizer.workers
    worker_failure_callback = second_worker.on_failure
    queued_failures = []
    monkeypatch.setattr(second_worker, "on_failure", queued_failures.append)
    with second_worker.request("2", "cycle-late", 10):
        second_worker._report_failure(OcrProcessError("第二个 Worker 推理失败"))

    # 在关闭 OCR 时恢复迟到故障交付，沿用实际周期识别完成回调。
    close_pool = runtime.text_recognizer.close_async
    machine = runtime.machines["2"]
    allow_late_result = asyncio.Event()

    async def fail_late_recognition():
        await allow_late_result.wait()
        second_worker._raise_if_unavailable()

    recognition = asyncio.create_task(fail_late_recognition())
    recognition.add_done_callback(
        lambda task: machine.handle_recognition_task_finished(task, "cycle-late")
    )

    async def close_after_late_failure():
        assert runtime.releasing_resources
        worker_failure_callback(queued_failures[0])
        allow_late_result.set()
        await asyncio.gather(recognition, return_exceptions=True)
        runtime.handle_system_failure(first_worker.failure)
        await close_pool()

    monkeypatch.setattr(runtime.text_recognizer, "close_async", close_after_late_failure)
    first_worker._report_failure(OcrProcessError("第一个 Worker 推理失败"))
    await asyncio.wait_for(runtime.stop(), 5)

    # 保留首因和附加诊断，设备锁可被另一实例重新获取。
    assert runtime.failure is first_worker.failure
    assert runtime.cleanup_diagnostics == [str(second_worker.failure)]
    assert not runtime.cleanup_failed and ownership.file is None
    assert [event["reason"] for event in runtime.database.abnormal_event_repo.list_events()] == [
        str(first_worker.failure)
    ]
    camera_sdk.close.assert_called_once()
    contender = HardwareOwnershipLock()
    contender.path = ownership.path
    with contender:
        assert contender.file is not None


@pytest.mark.asyncio
async def test_drain_timeout_aborts_workers_before_resource_release(ocr_environment, monkeypatch):
    """排空到期后先发出主动中止，再进入资源释放。"""
    configuration, _, _ = ocr_environment
    runtime = runtime_module.SystemRuntime(replace(configuration, shutdown_timeout_ms=1), Mock())
    await runtime.start()

    # 让排空一直等待到期限，记录中止信号发出时的释放状态。
    drain_finished = asyncio.Event()
    abort_phases = []
    request_abort = runtime.text_recognizer.request_abort

    async def wait_until_drain_timeout():
        try:
            await asyncio.Future()
        finally:
            drain_finished.set()

    def record_abort():
        abort_phases.append((drain_finished.is_set(), runtime.releasing_resources))
        request_abort()

    monkeypatch.setattr(runtime, "_drain_pending_work", wait_until_drain_timeout)
    monkeypatch.setattr(runtime.text_recognizer, "request_abort", record_abort)
    await asyncio.wait_for(runtime.stop(), 5)

    assert abort_phases[0] == (True, False)
    assert all(worker._abort.is_set() for worker in runtime.text_recognizer.workers)
    assert runtime.failure is None and not runtime.cleanup_failed


@pytest.mark.asyncio
async def test_unexpected_background_exit_still_stops_healthy_system(ocr_environment):
    """没有已知故障时，后台任务自行结束仍触发原有系统故障处理。"""
    configuration, camera_sdk, modbus = ocr_environment
    runtime = runtime_module.SystemRuntime(configuration, Mock())
    await runtime.start()

    # 正常监测中的后台任务意外返回，保存一次系统异常并清理。
    await runtime.run_worker("意外结束的后台任务", AsyncMock())
    await asyncio.wait_for(runtime.shutdown_task, 5)
    assert "后台任务意外结束" in str(runtime.failure)
    events = runtime.database.abnormal_event_repo.list_events()
    assert len(events) == 1 and events[0]["reason"] == str(runtime.failure)
    assert not runtime.cleanup_failed
    camera_sdk.close.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_failure", [None, "ocr", "modbus", "database"])
async def test_host_keeps_failure_state_and_allows_restart_only_after_cleanup(
    ocr_environment, monkeypatch, cleanup_failure
):
    """真实宿主线程完成故障停止，成功释放后允许人工再次启动。"""
    configuration, _, modbus = ocr_environment
    ownership = HardwareOwnershipLock()
    ownership.path = configuration.database_path.with_suffix(".hardware.lock")
    monkeypatch.setattr(host_module, "HardwareOwnershipLock", lambda: ownership)
    host = RuntimeHost(
        configuration.database_path.parent,
        lambda: {"machines": MachineRepo(configuration.database_path).list_all()},
        configuration_loader=lambda directory: configuration,
        gpu_memory_monitor=SimpleNamespace(start_sampling=Mock(), stop_sampling=Mock()),
    )
    receive_failure = Mock(wraps=host.receive_system_failure)
    monkeypatch.setattr(host, "receive_system_failure", receive_failure)

    # 等待后台运行线程完成启动，不触发真实采集。
    async def wait_for_running():
        while host.status == "starting":
            await asyncio.sleep(0.01)
        assert host.status == "running"

    close_database = None
    try:
        assert (await host.start()).success
        await asyncio.wait_for(wait_for_running(), 5)
        runtime = host.runtime
        worker = runtime.text_recognizer.workers[0]
        if cleanup_failure == "ocr":
            worker.cleanup_error = RuntimeError("模拟 OCR 资源回收失败")
        elif cleanup_failure == "modbus":
            modbus.disconnect.side_effect = RuntimeError("模拟串口关闭失败")
        elif cleanup_failure == "database":
            close_database = runtime.database.close
            monkeypatch.setattr(
                runtime.database, "close", Mock(side_effect=RuntimeError("模拟数据库关闭失败"))
            )

        # Worker 故障触发后台停止，前端连接和历史异常版本继续保留。
        worker._report_failure(OcrProcessError("OCR 子进程异常退出，exitcode=1"))
        await asyncio.wait_for(asyncio.shield(host.task), 5)
        cleanup_failed = cleanup_failure is not None
        assert host.status == "failed" and host.task is None
        assert runtime.cleanup_failed is host.cleanup_failed is cleanup_failed
        assert any(call.args[2] for call in receive_failure.call_args_list) is cleanup_failed
        assert host.snapshot()["abnormal_events_revision"] == 1
        assert not host.closing

        # 清理结果决定设备锁、配置写入和重启权限。
        contender = HardwareOwnershipLock()
        contender.path = ownership.path
        mutation = Mock(return_value=Result.ok())
        assert (await host.run_mutation(mutation)).success is not cleanup_failed
        if cleanup_failed:
            assert host.retained_lock is ownership
            with pytest.raises(HardwareOwnershipError):
                contender.acquire()
            mutation.assert_not_called()
        else:
            assert ownership.file is None
            with contender:
                mutation.assert_called_once()

        restarted = await host.start()
        assert restarted.success is not cleanup_failed
        if not cleanup_failed:
            await asyncio.wait_for(wait_for_running(), 5)
            assert host.runtime is not runtime
            assert host.failure == "" and host.abnormal_events_revision == 1
    finally:
        await host.stop()
        if host.task is not None:
            await asyncio.wait_for(asyncio.shield(host.task), 5)
        if close_database is not None:
            close_database()
        ownership.release()


@pytest.mark.asyncio
async def test_manual_stop_does_not_report_worker_failure(ocr_environment):
    """主动停止后的通信关闭不产生 OCR 故障事件。"""
    configuration, camera_sdk, modbus = ocr_environment
    runtime = runtime_module.SystemRuntime(configuration, Mock())
    await runtime.start()
    await runtime.stop()

    # 停止后到达的通信错误继续由主动中止标志过滤。
    for worker in runtime.text_recognizer.workers:
        worker._report_failure(EOFError())
    assert runtime.failure is None
    assert runtime.text_recognizer.failure is None
    assert runtime.database.abnormal_event_repo.list_events() == []
