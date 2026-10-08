"""验证真实 spawn 隔离、硬期限、线程回收及 Windows 所有权。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import ctypes
import json
import multiprocessing
import os
from pathlib import Path
import signal
import threading
import time

import pytest

from ocr_workers import create_test_recognizer

from src.async_utils import run_blocking_operation
from src.ocr import process as process_module
from src.ocr.process import OcrAbortedError, OcrProcess, OcrProcessError
from ocr_workers import fake_ocr_worker, run_owned_test_parent
from unittest.mock import Mock


def create_manager(tmp_path, mode="echo", **options):
    """创建只访问临时目录的真实进程管理器。

    Args:
        tmp_path: pytest 临时目录。
        mode: 假 worker 行为。
        options: 假 worker 附加参数。

    Returns:
        OcrProcess(...)  # 尚未初始化的真实进程管理器
    """
    config_path = tmp_path / "worker.json"
    config_path.write_text(json.dumps(dict(mode=mode, **options)), encoding="utf-8")
    return OcrProcess(config_path, worker=fake_ocr_worker)


def recognize(manager, timeout=2, size=4):
    """执行带有整轮期限的同步测试请求。

    Args:
        manager: 已初始化的管理器。
        timeout: 整轮期限秒数。
        size: 原始图片字节数。

    Returns:
        [{"blocks": []}]  # 假 worker 返回的结果及测试元数据
    """
    with manager.request("machine-1", "session-1", timeout):
        return manager.recognize_images([("frame-1", size, 1, b"a" * size)])


def wait_for_file(path, timeout=5):
    """在有限期限内等待子进程写入同步文件。

    Args:
        path: 同步文件路径。
        timeout: 最长等待秒数。

    Returns:
        None  # 同步文件已生成
    """
    deadline = time.monotonic() + timeout
    while not path.exists():
        assert time.monotonic() < deadline, f"未收到子进程通知：{path}"
        time.sleep(0.005)


def assert_closed(manager):
    """确认进程通信和监督线程均已结束。

    Args:
        manager: 已请求关闭的管理器。

    Returns:
        None  # 清理完成且没有等待线程残留
    """
    manager.close()
    assert manager.cleanup_error is None
    assert manager._closed.is_set()
    assert manager._communication_finished.is_set()
    assert not manager._supervisor.is_alive()


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="验证 Windows Pipe 端点仍被持有的初始化等待")
async def test_initialization_timeout_finishes_without_waiting_for_pipe_eof(tmp_path, monkeypatch):
    """另一端句柄仍被持有时，初始化超时也能结束真实通信线程。

    Args:
        tmp_path: 假 worker 临时目录。
        monkeypatch: 缩短测试期限并保留一个通信端点副本。

    Returns:
        None  # 原始超时保留，初始化线程及监督线程完整退出
    """
    from multiprocessing.reduction import duplicate

    context = multiprocessing.get_context("spawn")
    retained_connections = []

    def create_pipe_with_retained_child():
        """创建真实 Pipe，并在父进程保留子端副本。

        Args:
            无外部参数。

        Returns:
            (
                parent_connection,  # 父端通信连接
                child_connection,  # 传给真实 spawn worker 的子端
            )
        """
        parent_connection, child_connection = context.Pipe()
        retained_connections.append(type(child_connection)(duplicate(child_connection.fileno())))
        return parent_connection, child_connection

    # 保留子端句柄副本，并缩短初始化和清理期限。
    replacement_context = Mock(wraps=context)
    replacement_context.Pipe.side_effect = create_pipe_with_retained_child
    monkeypatch.setattr(process_module.multiprocessing, "get_context", lambda method: replacement_context)
    monkeypatch.setattr(process_module, "INITIALIZATION_TIMEOUT_SECONDS", 1)
    monkeypatch.setattr(process_module, "CLEANUP_TIMEOUT_SECONDS", 0.2)
    manager = create_manager(tmp_path, "init_hang")
    try:
        # 等待初始化超时，核对原始错误分类和堆栈。
        with pytest.raises(OcrProcessError) as caught:
            await manager.run_operation(manager.initialize)
        assert caught.value.timed_out
        assert caught.value.traceback_text is None
        assert caught.value.phase == "initialization"
        assert retained_connections

        # 子端句柄尚未关闭时，通信线程和监督线程也应正常退出。
        await manager.close_async()
        assert manager.cleanup_error is None
        assert manager.operation.finished.is_set()
        assert not manager.operation.thread.is_alive()
        assert not manager._supervisor.is_alive()
    finally:
        # 即使回归失败也放开真实句柄，回收全部测试线程。
        for connection in retained_connections:
            connection.close()
        manager.request_abort()
        if manager.operation is not None:
            manager.operation.thread.join(2)
        if manager._supervisor is not None:
            manager._supervisor.join(2)


def test_initialization_progress_precedes_ready_and_preserves_reuse(tmp_path, caplog):
    """初始化进度不当作就绪或识别结果，模型就绪后继续复用。

    Args:
        tmp_path: 假 worker 临时目录。
        caplog: pytest 提供的日志捕获对象。

    Returns:
        None  # 初始化阶段按顺序记录，后续识别仍返回完整结果
    """
    caplog.set_level("DEBUG", logger="src.ocr.process")
    manager = create_manager(tmp_path, initialization_progress=True)
    try:
        manager.initialize()
        process_id = manager.process_id
        manager.initialize()
        assert recognize(manager)[0]["pid"] == process_id
        assert caplog.text.index("导入推理依赖") < caplog.text.index("初始化推理模型")
        assert f"process_id={process_id}" in caplog.text
        assert manager.failure is None
    finally:
        assert_closed(manager)


def test_failed_cleanup_retains_real_communication_until_late_completion(tmp_path, monkeypatch):
    """回收失败后退出 asyncio.run，迟到通信仍由原监督线程关闭。

    Args:
        tmp_path: 假 worker 的临时目录。
        monkeypatch: 缩短测试内部清理等待。

    Returns:
        None  # 阻塞解除前业务循环已退出，解除后通信和线程全部回收
    """
    manager = create_manager(tmp_path)
    entered = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(process_module, "CLEANUP_TIMEOUT_SECONDS", 0.05)

    async def run_blocked_round():
        """初始化真实子进程，并阻塞父进程结果读取。

        Args:
            无外部参数。

        Returns:
            None  # 已确认清理失败，业务等待结束
        """
        await manager.run_operation(manager.initialize)
        connection = manager._connection

        def receive_after_release():
            """测试放行后才读取真实通信端点。

            Args:
                无外部参数。

            Returns:
                tuple()  # 真实消息或端点关闭异常
            """
            entered.set()
            assert release.wait(5)
            return connection.recv()

        manager._connection = Mock(wraps=connection)
        manager._connection.recv.side_effect = receive_after_release
        with manager.request("1", "blocked-round", 0.1):
            with pytest.raises(OcrAbortedError, match="回收失败"):
                await manager.run_operation(manager.recognize_images, [("frame", 1, 1, b"a")])
        assert entered.is_set()
        assert manager.cleanup_error is not None
        assert manager.has_pending_operation("1", "blocked-round")
        manager._connection.close.assert_not_called()

    try:
        # asyncio.run 返回时真实通信仍被阻塞，没有默认执行器残留等待。
        asyncio.run(run_blocked_round())
        assert not release.is_set()
        assert manager.operation.thread.daemon
        assert manager.operation.thread.is_alive()
        assert manager._supervisor.is_alive()
        with pytest.raises(RuntimeError, match="通信线程"):
            manager.close()

        # 放行后由同一个监督线程关闭端点，不再投递业务结果。
        release.set()
        manager.operation.thread.join(2)
        manager._supervisor.join(2)
        assert not manager.operation.thread.is_alive()
        assert not manager._supervisor.is_alive()
        assert manager._closed.is_set()
        assert manager.operation.arguments == ()
        assert manager.operation.result is None
        manager._connection.close.assert_called_once()
        assert manager.cleanup_error is not None
    finally:
        release.set()
        manager.request_abort()
        if manager.operation is not None:
            manager.operation.thread.join(2)
        if manager._supervisor is not None:
            manager._supervisor.join(2)


def test_initialize_once_reuse_and_frame_order(tmp_path):
    """重复初始化复用同一进程并保持帧顺序。

    Args:
        tmp_path: 临时目录。

    Returns:
        None  # 进程身份、结果顺序和完整字节数正确
    """
    manager = create_manager(tmp_path)
    try:
        manager.initialize()
        original_pid = manager.process_id
        manager.initialize()
        with manager.request("1", "first", 3):
            results = manager.recognize_images([("second", 2, 1, b"bc"), ("first", 1, 1, b"a")])
        assert [result["frame_id"] for result in results] == ["second", "first"]
        assert all(result["pid"] == original_pid for result in results)
        assert recognize(manager)[0]["pid"] == original_pid
        assert original_pid != os.getpid()
    finally:
        assert_closed(manager)


@pytest.mark.parametrize(
    "mode",
    ["crash", "disconnect", "engine_error", "wrong_request", "wrong_error_request", "complete_error"],
)
def test_process_fault_is_sticky_and_has_request_identity(tmp_path, mode):
    """进程和通信异常只通知一次并固定请求身份。

    Args:
        tmp_path: 临时目录。
        mode: 故障模式。

    Returns:
        None  # 首因保留且后续请求不能复用失效进程
    """
    manager = create_manager(tmp_path, mode)
    failures = []
    manager.on_failure = failures.append
    try:
        manager.initialize()
        with pytest.raises(OcrProcessError) as caught:
            recognize(manager)
        assert caught.value.cycle_id == "session-1"
        assert caught.value.machine_id == "machine-1"
        assert caught.value.phase == "execution"
        assert "Traceback" not in str(caught.value)
        if mode in {"engine_error", "complete_error"}:
            assert str(caught.value) == "OCR execution 故障：RuntimeError: 推理失败"
            assert "fake_ocr_worker" in caught.value.traceback_text
            assert "RuntimeError: 推理失败" in caught.value.traceback_text
        else:
            assert caught.value.traceback_text is None
        with pytest.raises(OcrProcessError) as repeated:
            recognize(manager)
        assert repeated.value is caught.value
        assert failures == [caught.value]
    finally:
        assert_closed(manager)


@pytest.mark.parametrize("mode", ["busy", "no_read", "incomplete"])
def test_hard_deadline_covers_inference_and_blocked_large_send(tmp_path, mode):
    """持续推理或大图发送阻塞都能在整轮期限后回收。

    Args:
        tmp_path: 临时目录。
        mode: 推理阻塞或不读取图像。

    Returns:
        None  # 硬期限有效且真实通信线程已退出
    """
    manager = create_manager(tmp_path, mode)
    try:
        manager.initialize()
        started = time.monotonic()
        with pytest.raises(OcrProcessError) as caught:
            recognize(manager, timeout=0.2, size=40 * 1024 * 1024 if mode == "no_read" else 4)
        assert caught.value.timed_out
        assert caught.value.traceback_text is None
        assert caught.value.cycle_id == "session-1"
        assert time.monotonic() - started < 3
    finally:
        assert_closed(manager)


def test_large_image_round_trip_is_complete(tmp_path):
    """超过常见小消息尺寸的图像保持完整传输。

    Args:
        tmp_path: 临时目录。

    Returns:
        None  # 返回字节数与输入一致
    """
    manager = create_manager(tmp_path)
    try:
        manager.initialize()
        assert recognize(manager, timeout=5, size=40 * 1024 * 1024)[0]["pixel_count"] == 40 * 1024 * 1024
    finally:
        assert_closed(manager)


@pytest.mark.parametrize("mode", ["init_error", "init_hang"])
def test_initialization_failure_has_finite_wait(tmp_path, monkeypatch, mode):
    """初始化错误和阻塞都使用独立初始化期限。

    Args:
        tmp_path: 临时目录。
        monkeypatch: 测试期限替换工具。
        mode: 初始化故障模式。

    Returns:
        None  # 初始化结束后进程已回收
    """
    monkeypatch.setattr(process_module, "INITIALIZATION_TIMEOUT_SECONDS", 1)
    manager = create_manager(tmp_path, mode)
    try:
        with pytest.raises(OcrProcessError) as caught:
            manager.initialize()
        assert caught.value.phase == "initialization"
        assert caught.value.timed_out == (mode == "init_hang")
        assert "Traceback" not in str(caught.value)
        if mode == "init_error":
            assert str(caught.value) == "OCR initialization 故障：RuntimeError: 模型初始化失败"
            assert "fake_ocr_worker" in caught.value.traceback_text
        else:
            assert caught.value.traceback_text is None
    finally:
        assert_closed(manager)


@pytest.mark.parametrize("initializing", [True, False])
def test_abort_reaps_initialization_and_inference(tmp_path, initializing):
    """退出请求直接打断初始化或正在持有 GIL 的子进程。

    Args:
        tmp_path: 临时目录。
        initializing: 是否在模型初始化期间退出。

    Returns:
        None  # 子进程与调用线程均已结束且不登记系统故障
    """
    manager = create_manager(tmp_path, "init_hang" if initializing else "busy")
    with ThreadPoolExecutor(max_workers=1) as executor:
        if not initializing:
            manager.initialize()
        operation = (
            executor.submit(manager.initialize) if initializing
            else executor.submit(recognize, manager)
        )
        try:
            wait_for_file(tmp_path / ("initialized" if initializing else "entered"))
            manager.request_abort()
            with pytest.raises(OcrAbortedError):
                operation.result(timeout=3)
            assert manager.failure is None
        finally:
            assert_closed(manager)


def test_abort_before_initialization_never_starts_child(tmp_path):
    """提前到达的退出意图不会在随后初始化时丢失。

    Args:
        tmp_path: 临时目录。

    Returns:
        None  # 未创建子进程
    """
    manager = create_manager(tmp_path)
    manager.request_abort()
    with pytest.raises(OcrAbortedError):
        manager.initialize()
    manager.close()
    assert manager.process_id is None


def test_idle_crash_reports_without_next_request(tmp_path):
    """空闲期崩溃不等待下一轮请求才通知故障。

    Args:
        tmp_path: 临时目录。

    Returns:
        None  # 空闲故障没有源周期并主动通知
    """
    manager = create_manager(tmp_path)
    notified = threading.Event()
    manager.on_failure = lambda error: notified.set()
    try:
        manager.initialize()
        os.kill(manager.process_id, signal.SIGTERM)
        assert notified.wait(3)
        assert manager.failure.phase == "idle"
        assert manager.failure.cycle_id is None
    finally:
        assert_closed(manager)


@pytest.mark.asyncio
async def test_waiting_cycle_cannot_abort_real_owner(tmp_path):
    """排队周期的取消不能中止真实在途推理。

    Args:
        tmp_path: 临时目录。

    Returns:
        None  # A 保持在途并正常完成，B 未进入进程请求
    """
    recognizer = create_test_recognizer()
    manager = create_manager(tmp_path, "gate")
    recognizer.ocr_pool = create_test_recognizer(manager).ocr_pool
    await run_blocking_operation(recognizer.initialize)

    async def perform_cycle(cycle_id):
        """通过现有共享锁执行一次真实请求。

        Args:
            cycle_id: 本轮编号。

        Returns:
            list  # 本轮图像结果
        """
        async with recognizer.acquire_ocr_access():
            with recognizer.request_ocr(manager, "1", cycle_id, 3):
                return await run_blocking_operation(manager.recognize_images, [("frame", 1, 1, b"a")])

    owner = asyncio.create_task(perform_cycle("A"))
    waiter = None
    try:
        await asyncio.to_thread(wait_for_file, tmp_path / "entered")
        waiter = asyncio.create_task(perform_cycle("B"))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert not owner.done()
        assert manager.failure is None
        assert manager._cycle_id == "A"
        (tmp_path / "release").touch()
        assert (await owner)[0]["pid"] == manager.process_id
    finally:
        (tmp_path / "release").touch()
        await asyncio.gather(owner, *([waiter] if waiter is not None else []), return_exceptions=True)
        await asyncio.to_thread(assert_closed, manager)


def test_deadline_registered_before_executor_submission(tmp_path):
    """尚未开始图像发送也受已登记的整轮期限约束。

    Args:
        tmp_path: 临时目录。

    Returns:
        None  # 超时保留登记的周期身份
    """
    manager = create_manager(tmp_path)
    notified = threading.Event()
    manager.on_failure = lambda error: notified.set()
    try:
        manager.initialize()
        with manager.request("1", "executor-wait", 0.05):
            assert notified.wait(2)
            with pytest.raises(OcrProcessError):
                manager.recognize_images([("frame", 1, 1, b"a")])
        assert manager.failure.cycle_id == "executor-wait"
        assert manager.failure.timed_out
    finally:
        assert_closed(manager)


def test_multiple_images_share_one_deadline(tmp_path):
    """多张图片不能逐图重置整轮硬期限。

    Args:
        tmp_path: 临时目录。

    Returns:
        None  # 单图未超时但整轮累计超时
    """
    manager = create_manager(tmp_path, "busy", busy_seconds=0.15)
    try:
        manager.initialize()
        with pytest.raises(OcrProcessError) as caught:
            with manager.request("1", "whole-round", 0.25):
                manager.recognize_images([("first", 1, 1, b"a"), ("second", 1, 1, b"b")])
        assert caught.value.timed_out
        assert caught.value.traceback_text is None
        assert caught.value.cycle_id == "whole-round"
    finally:
        assert_closed(manager)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job 所有权验收")
def test_windows_ownership_failure_never_loads_model(tmp_path, monkeypatch):
    """Job 归属失败必须终止启动，不能无保护加载模型。

    Args:
        tmp_path: 临时目录。
        monkeypatch: Windows 所有权错误注入工具。

    Returns:
        None  # 子进程已回收且模型入口未放行
    """
    def fail_ownership(process_handle):
        """模拟 Windows 拒绝建立进程所有权。

        Args:
            process_handle: 待保护的进程句柄。

        Returns:
            None  # 抛出操作系统错误
        """
        raise OSError("测试 Job 归属失败")

    monkeypatch.setattr(process_module, "create_windows_job", fail_ownership)
    manager = create_manager(tmp_path)
    try:
        with pytest.raises(OcrProcessError, match="Job 归属失败"):
            manager.initialize()
        assert not (tmp_path / "initialized").exists()
    finally:
        assert_closed(manager)


@pytest.mark.asyncio
@pytest.mark.parametrize("application_exit", [False, True])
async def test_monitor_stop_drains_real_ocr_and_app_exit_aborts(tmp_path, application_exit, capture_executor):
    """正常停止允许已关闭周期提交，应用退出立即放弃未完成 OCR。

    Args:
        capture_executor: 测试用独立采集线程池。
        tmp_path: 临时数据库及假 worker 配置目录。
        application_exit: 是否退出整个应用。

    Returns:
        None  # 两种停止均安全收尾且主动中止不误报模型故障
    """
    from dataclasses import replace
    from src.enums import CycleState
    from src.models import FrequencyMeasurement
    from test_machine_direct_storage import create_background_runtime, read_abnormal_events

    # 将真实 OCR 子进程接入测试运行时，并初始化识别器。
    runtime, machine = create_background_runtime(tmp_path / "runtime", capture_executor)
    manager = create_manager(tmp_path, "gate")
    recognizer = machine.text_recognizer
    recognizer.ocr_pool = create_test_recognizer(manager).ocr_pool
    runtime.text_recognizer = recognizer
    runtime.runtime_loop = asyncio.get_running_loop()
    runtime.has_started = True
    runtime.config = replace(runtime.config, shutdown_timeout_ms=3000)
    recognizer.set_failure_handler(runtime.post_ocr_failure)
    await run_blocking_operation(recognizer.initialize)
    original_recognize = recognizer.recognize_qualified_frames.side_effect

    def recognize_before_business_result(ocr_process, cycle_id, cycle_frames, qualified_frames):
        """先通过真实 IPC 完成推理，再使用既有测试业务结果。

        Args:
            ocr_process: 当前周期独占的 Worker。
            cycle_id: 本轮编号。
            cycle_frames: 本轮全部证据帧。
            qualified_frames: 本轮合格帧。

        Returns:
            OCRResult(...)  # 继续经过真实保存流程的结果
        """
        manager.recognize_images([("frame", 1, 1, b"a")])
        return original_recognize(ocr_process, cycle_id, cycle_frames, qualified_frames)

    recognizer.recognize_qualified_frames.side_effect = recognize_before_business_result
    try:
        # 启动一轮周期，等待实际推理开始后正常关闭周期。
        await runtime.handle_start("1")
        cycle = machine.active_cycle
        await asyncio.to_thread(wait_for_file, tmp_path / "entered")
        cycle.measurement_frequencies = [FrequencyMeasurement(cycle.cycle_id, "meter-1", 50.0)]
        await runtime.handle_close("1")
        assert not manager._abort.is_set()

        # 进入停止流程后检查是否仍允许 OCR 完成。
        runtime.request_stop(application_exit)
        stopping = asyncio.create_task(runtime.stop())
        if not application_exit:
            await asyncio.sleep(0.05)
            assert not stopping.done()
            assert not manager._abort.is_set()
            (tmp_path / "release").touch()
        await asyncio.wait_for(stopping, 5)

        # 核对停止监测可保存结果，退出应用则中止 OCR，且均完成资源清理。
        assert runtime.failure is None
        assert not runtime.cleanup_failed
        assert cycle.state == (CycleState.FAILED if application_exit else CycleState.COMMITTED)
        events = read_abnormal_events(runtime.database)
        assert len(events) == (1 if application_exit else 0)
        if application_exit:
            assert events[0][2] == "应用退出，OCR 已中止"
        assert not machine.cycle_contexts
        assert not manager._supervisor.is_alive()
    finally:
        (tmp_path / "release").touch()
        runtime.request_stop(True)
        await runtime.stop()


@pytest.mark.asyncio
async def test_real_spawn_keeps_parent_heartbeat_and_capture_schedule(tmp_path, capture_executor):
    """真实子进程持续占用 GIL 时父进程仍可调度下一轮采集。

    Args:
        capture_executor: 测试用独立采集线程池。
        tmp_path: 临时目录。

    Returns:
        None  # 心跳、实际周期采集和停止清理均可推进
    """
    from test_machine_direct_storage import create_background_runtime

    manager = create_manager(tmp_path, "busy")
    await run_blocking_operation(manager.initialize)
    runtime, machine = create_background_runtime(tmp_path / "runtime", capture_executor)
    recognition = asyncio.create_task(run_blocking_operation(recognize, manager, 5))
    try:
        await asyncio.to_thread(wait_for_file, tmp_path / "entered")
        await runtime.handle_start("1")
        capture = machine.cycle_contexts[machine.active_cycle_id].capture_task
        async with asyncio.timeout(2):
            # 心跳持续推进后再核对采集，避免依赖采集完成的瞬间。
            for heartbeat_index in range(10):
                await asyncio.sleep(0.005)
            await capture.capture_finished.wait()
        assert not recognition.done()
    finally:
        manager.request_abort()
        await asyncio.gather(recognition, return_exceptions=True)
        await asyncio.to_thread(assert_closed, manager)
        await runtime.stop()


@pytest.mark.skipif(os.name != "nt", reason="Windows Job 所有权验收")
@pytest.mark.parametrize("mode", ["before_job", "init_hang", "echo", "busy"])
def test_parent_crash_leaves_no_windows_ocr_orphan(tmp_path, mode):
    """强制结束测试父进程后 Windows 自动回收空闲或推理中的 OCR。

    Args:
        tmp_path: 临时目录。
        mode: 空闲或持续推理模式。

    Returns:
        None  # 持有的真实 OCR 进程句柄已进入退出状态
    """
    manager = create_manager(tmp_path, mode)
    ready_path = tmp_path / "parent-ready"
    parent = multiprocessing.get_context("spawn").Process(
        target=run_owned_test_parent, args=(manager.config_path, str(ready_path)),
    )
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = None
    parent.start()
    try:
        wait_for_file(ready_path)
        child_pid = int(ready_path.read_text(encoding="utf-8"))
        handle = kernel.OpenProcess(0x100000, False, child_pid)
        assert handle
        if mode == "busy":
            wait_for_file(tmp_path / "entered")
        parent.terminate()
        parent.join(3)
        assert not parent.is_alive()
        assert kernel.WaitForSingleObject(handle, 3000) == 0
    finally:
        if parent.is_alive():
            parent.kill()
            parent.join(3)
        parent.close()
        if handle:
            kernel.CloseHandle(handle)


def test_production_worker_initialization_reports_real_traceback(tmp_path, monkeypatch):
    """生产 worker 初始化失败时返回空请求编号和真实异常堆栈。

    Args:
        tmp_path: 不存在配置文件所在的临时目录。
        monkeypatch: 放行 worker 并恢复其标准输出设置。

    Returns:
        None  # 初始化错误保留原始现场，通信端点已关闭
    """
    from src.ocr import worker

    # 放行真实初始化流程并使用不存在的配置触发读取异常。
    connection = Mock()
    with monkeypatch.context() as context:
        context.setattr(worker, "wait_for_parent_release", lambda connection: True)
        context.setattr(worker.sys, "stdout", worker.sys.stdout)
        worker.run_ocr_worker(connection, tmp_path / "missing-config.yaml")

    # 初始化错误使用空请求编号，堆栈包含原始文件读取异常。
    message = connection.send.call_args.args[0]
    assert message[:2] == ("error", None)
    assert "Traceback (most recent call last):" in message[2]
    assert "FileNotFoundError" in message[2]
    assert "run_ocr_worker" in message[2]
    assert "UnboundLocalError" not in message[2]
    connection.close.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ending", ["normal_stop", "application_exit", "process_failure"]
)
async def test_system_stop_reclaims_cycles_waiting_for_shared_ocr(tmp_path, ending, capture_executor):
    """验证执行中止或进程故障时，共享 OCR 排队任务随系统退出。

    Args:
        capture_executor: 测试用独立采集线程池。
        tmp_path: 假 OCR 子进程配置和测试数据库目录。
        ending: 正常停止到期、应用退出或真实子进程崩溃。

    Returns:
        返回示例：
            None  # 排队周期与执行周期均已结束，没有残留识别任务
    """
    from src.enums import CycleState
    from src.models import FrequencyMeasurement
    from test_machine_direct_storage import create_background_runtime

    # 接入真实受控 OCR 子进程，保留机器主流程和系统停止流程。
    runtime, machine = create_background_runtime(tmp_path / "runtime", capture_executor)
    recognizer = machine.text_recognizer
    manager = create_manager(tmp_path, "gate")
    recognizer.ocr_pool = create_test_recognizer(manager).ocr_pool
    runtime.text_recognizer = recognizer
    runtime.runtime_loop = asyncio.get_running_loop()
    runtime.has_started = True
    recognizer.set_failure_handler(runtime.post_ocr_failure)
    await recognizer.initialize_async()
    original_recognize = recognizer.recognize_qualified_frames.side_effect
    recognizer.acquire_ocr_access = Mock(wraps=recognizer.acquire_ocr_access)

    def recognize_after_worker(ocr_process, cycle_id, cycle_frames, qualified_frames):
        """等待实际子进程返回后生成测试周期结果。

        Args:
            ocr_process: 当前周期独占的 Worker。
            cycle_id: 本轮周期编号。
            cycle_frames: 本轮全部帧。
            qualified_frames: 本轮合格帧。

        Returns:
            返回示例：
                OCRResult(
                    recognized_lines=("2926211C",),  # 本轮正式文字
                    selected_frames=(CycleFrame(...),),  # 本轮证据
                    line_frame_ids=(("frame-1",),),  # 文字对应的图片编号
                    review_frames=(),  # 无待复核图片
                    review_reason=None,  # 无待复核原因
                )
        """
        manager.recognize_images([("frame", 1, 1, b"a")])
        return original_recognize(ocr_process, cycle_id, cycle_frames, qualified_frames)

    recognizer.recognize_qualified_frames.side_effect = recognize_after_worker
    recognition_tasks = []
    cycles = []
    try:
        # 首轮真实推理被阻塞，第二轮完成采集后排队等待同一实例。
        for cycle_number in range(2):
            await runtime.handle_start("1")
            cycle = machine.active_cycle
            cycles.append(cycle)
            cycle_context = machine.cycle_contexts[cycle.cycle_id]
            await asyncio.wait_for(
                cycle_context.capture_task.capture_finished.wait(), 1
            )
            if cycle_number == 0:
                await asyncio.to_thread(wait_for_file, tmp_path / "entered")
            async with asyncio.timeout(2):
                while recognizer.acquire_ocr_access.call_count <= cycle_number:
                    await asyncio.sleep(0.001)
            recognition_tasks.append(cycle_context.recognition_task)
            cycle.measurement_frequencies = [
                FrequencyMeasurement(cycle.cycle_id, "meter-1", 50.0)
            ]
            await runtime.handle_close("1")
        assert all(not task.done() for task in recognition_tasks)
        assert manager._cycle_id == cycles[0].cycle_id

        # 让停止或实际进程故障结束执行与排队，不放行测试识别。
        if ending == "process_failure":
            os.kill(manager.process_id, signal.SIGTERM)
            await asyncio.wait_for(runtime.failure_event.wait(), 3)
        else:
            runtime.request_stop(ending == "application_exit")
        await asyncio.wait_for(runtime.stop(), 5)

        # 核对排队任务、周期、共享锁与 OCR 子进程都已释放。
        assert all(task.done() for task in recognition_tasks)
        assert all(cycle.state == CycleState.FAILED for cycle in cycles)
        assert not machine.cycle_contexts
        assert not runtime.worker_tasks
        assert not runtime.cleanup_failed
        assert recognizer.ocr_pool._stopping
        assert not manager._supervisor.is_alive()
        if ending == "process_failure":
            assert isinstance(runtime.failure, OcrProcessError)
            assert runtime.failure.cycle_id == cycles[0].cycle_id
        else:
            assert runtime.failure is None
    finally:
        # 失败断言也沿原有应用退出流程回收资源。
        runtime.request_stop(True)
        await runtime.stop()
