"""验证真实多进程 OCR 分配、排队、取消及全池回收。"""

import asyncio
import multiprocessing
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from src.ocr.config import OCRConfig, ROIConfig, load_config
from src.ocr.process import OcrAbortedError, OcrProcessError
from src.ocr.worker_pool import OcrWorkerPool
from src.text_recognizer import TextRecognizer
from src.camera.hikrobot_sdk import CameraFrame, PIXEL_TYPE_MONO8
from src.enums import EventType, OCRState
from src.runtime.machine_runtime import CycleContext
from test_machine_direct_storage import create_frame, create_machine
from test_ocr_process import create_manager


def create_pool(tmp_path, monkeypatch, modes):
    """用独立临时目录创建真实假 Worker 进程池。

    Args:
        tmp_path: 同步文件和配置所在目录。
        monkeypatch: 替换 Worker 构造入口的工具。
        modes: 各 Worker 的受控行为。

    Returns:
        OcrWorkerPool(...)  # 尚未初始化的真实进程池
    """
    workers = []
    for worker_number, mode in enumerate(modes):
        directory = tmp_path / str(worker_number)
        directory.mkdir()
        workers.append(create_manager(directory, mode))

    # 保留真实池构造数量和各管理器的通信、超时与回收流程。
    factory = Mock(side_effect=workers)
    monkeypatch.setattr("src.ocr.worker_pool.OcrProcess", factory)
    pool = OcrWorkerPool(tmp_path / "unused.yaml", worker_count=len(modes))
    assert factory.call_count == len(modes)
    assert pool.workers == workers
    return pool


async def wait_for_entries(pool):
    """等待各子进程都进入尚未放行的识别操作。

    Args:
        pool: 使用 gate 模式的真实 Worker 池。

    Returns:
        None  # 所有进程已同时停在识别门控内
    """
    async with asyncio.timeout(5):
        while not all((Path(worker.config_path).parent / "entered").exists() for worker in pool.workers):
            await asyncio.sleep(0.01)


async def run_cycle(pool, cycle_id, assignments):
    """取得 Worker 后提交当前周期的两张有序图片。

    Args:
        pool: 待测试的进程池。
        cycle_id: 当前周期编号。
        assignments: 保存周期实际取得的 Worker。

    Returns:
        [
            {
                "blocks": [],  # 假 Worker 未识别文字
                "frame_id": "cycle-1-first",  # 当前图片编号
                "width": 1,  # 图片宽度
                "height": 1,  # 图片高度
                "pixel_count": 1,  # 原始像素长度
                "pid": 123,  # 执行本轮的进程编号
            },
        ]
    """
    async with pool.acquire() as worker:
        assignments[cycle_id] = worker
        with worker.request("machine-1", cycle_id, 5):
            images = [(f"{cycle_id}-first", 1, 1, b"a"), (f"{cycle_id}-second", 2, 1, b"bc")]
            return await worker.run_operation(worker.recognize_images, images)


def assert_pool_closed(pool):
    """确认测试池没有遗留子进程和实际调用线程。

    Args:
        pool: 已执行关闭的进程池。

    Returns:
        None  # 所有已启动的子进程和操作线程都已退出
    """
    active_pids = {process.pid for process in multiprocessing.active_children()}
    for worker in pool.workers:
        assert worker.process_id not in active_pids
        if worker.operation is not None:
            assert worker.operation.finished.is_set()
            assert not worker.operation.thread.is_alive()


def test_worker_count_configuration():
    """验证旧配置默认值、合法数量和零值拒绝。

    Args:
        无外部参数。

    Returns:
        None  # 数量校验和仓库设备、批大小均保持预期
    """
    assert OCRConfig().worker_count == 1
    for worker_count in (1, 3):
        assert OCRConfig(worker_count=worker_count).worker_count == worker_count
    with pytest.raises(ValidationError):
        OCRConfig(worker_count=0)

    # 使用正式配置构造管理器，但不加载模型。
    recognizer = TextRecognizer()
    config = load_config(recognizer.ocr_config_path)
    assert len(recognizer.ocr_pool.workers) == config.ocr.worker_count == 3
    assert config.ocr.device == "gpu:0"
    assert config.ocr.recognition_batch_size == 8
    recognizer.close()


@pytest.mark.asyncio
async def test_three_processes_overlap_and_fourth_waits(tmp_path, monkeypatch, caplog):
    """验证三个实际进程同时执行，第四轮等待并保持帧结果身份。

    Args:
        tmp_path: 假 Worker 的临时目录。
        monkeypatch: Worker 构造替换工具。
        caplog: 捕获就绪数量和 PID 日志。

    Returns:
        None  # 三轮重叠、第四轮排队且结果顺序正确
    """
    pool = create_pool(tmp_path, monkeypatch, ["gate"] * 3)
    assignments = {}
    tasks = []
    try:
        with caplog.at_level("INFO"):
            await pool.initialize_async()
        pids = {worker.process_id for worker in pool.workers}
        assert len(pids) == 3
        assert all(str(process_id) in caplog.text for process_id in pids)

        # 三个子进程均未放行时已进入推理，证明实际执行重叠。
        tasks = [asyncio.create_task(run_cycle(pool, f"cycle-{number}", assignments)) for number in range(3)]
        await wait_for_entries(pool)
        assert len(set(assignments.values())) == 3
        assert all(not task.done() for task in tasks)

        # 第四轮尚未登记请求编号和期限，取消另一个排队者不影响在途操作。
        requests = [(worker._request_id, worker._deadline) for worker in pool.workers]
        fourth = asyncio.create_task(run_cycle(pool, "cycle-3", assignments))
        cancelled = asyncio.create_task(run_cycle(pool, "cancelled", assignments))
        tasks.extend([fourth, cancelled])
        await asyncio.sleep(0.03)
        assert "cycle-3" not in assignments
        assert requests == [(worker._request_id, worker._deadline) for worker in pool.workers]
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert all(not task.done() for task in tasks[:3])

        # 仅放行一个 Worker，第四轮立即复用它，另外两轮仍执行中。
        released = assignments["cycle-1"]
        (Path(released.config_path).parent / "release").touch()
        await asyncio.wait_for(fourth, 5)
        assert assignments["cycle-3"] is released
        assert not tasks[0].done() and not tasks[2].done()
        for worker in pool.workers:
            (Path(worker.config_path).parent / "release").touch()
        results = await asyncio.gather(*tasks[:4])

        # 各周期完整绑定同一 PID，帧次序和原始载荷长度保持一致。
        for cycle_number, result in enumerate(results):
            cycle_id = f"cycle-{cycle_number}"
            assert [image["frame_id"] for image in result] == [f"{cycle_id}-first", f"{cycle_id}-second"]
            assert [image["pixel_count"] for image in result] == [1, 2]
            assert {image["pid"] for image in result} == {assignments[cycle_id].process_id}
    finally:
        await pool.close_async()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert_pool_closed(pool)


@pytest.mark.asyncio
async def test_running_cancellation_keeps_single_worker_until_actual_completion(tmp_path, monkeypatch):
    """验证单 Worker 串行且重复取消不会提前归还实际操作。

    Args:
        tmp_path: 假 Worker 临时目录。
        monkeypatch: Worker 构造替换工具。

    Returns:
        None  # 原始操作结束前第二轮始终排队
    """
    pool = create_pool(tmp_path, monkeypatch, ["gate"])
    assignments = {}
    tasks = []
    try:
        await pool.initialize_async()
        first = asyncio.create_task(run_cycle(pool, "first", assignments))
        tasks.append(first)
        await wait_for_entries(pool)
        second = asyncio.create_task(run_cycle(pool, "second", assignments))
        tasks.append(second)

        # 连续取消正在执行的周期，实际线程仍保留使用权。
        for attempt in range(2):
            first.cancel()
            await asyncio.sleep(0.03)
            assert not first.done()
            assert "second" not in assignments
            assert pool.has_pending_operation("machine-1", "first")
        (tmp_path / "0" / "release").touch()
        with pytest.raises(asyncio.CancelledError):
            await first
        await asyncio.wait_for(second, 5)
        assert assignments["first"] is assignments["second"]
    finally:
        await pool.close_async()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert_pool_closed(pool)


@pytest.mark.asyncio
async def test_initialization_failure_aborts_all_and_preserves_original_error(tmp_path, monkeypatch):
    """验证中途初始化失败时停止后续启动并回收已启动进程。

    Args:
        tmp_path: 假 Worker 临时目录。
        monkeypatch: Worker 构造替换工具。

    Returns:
        None  # 原始堆栈保留，第三个 Worker 未启动，所有资源已回收
    """
    pool = create_pool(tmp_path, monkeypatch, ["echo", "init_error", "echo"])
    reported = Mock()
    pool.set_failure_handler(reported)
    try:
        with pytest.raises(OcrProcessError) as caught:
            await pool.initialize_async()
        assert caught.value is pool.failure is pool.workers[1].failure
        assert "RuntimeError: 模型初始化失败" in caught.value.traceback_text
        reported.assert_called_once_with(caught.value)
        assert pool.workers[2].process_id is None
        assert all(worker._abort.is_set() for worker in pool.workers)
        with pytest.raises(OcrAbortedError):
            async with pool.acquire():
                pytest.fail("故障后不可再分配")
    finally:
        await pool.close_async()
    assert_pool_closed(pool)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_reason", ["abort", "failure"])
async def test_thread_stop_wakes_waiters_and_aborts_all_workers(tmp_path, monkeypatch, stop_reason):
    """验证跨线程停止或真实运行故障会唤醒排队者并中止全池。

    Args:
        tmp_path: 假 Worker 临时目录。
        monkeypatch: Worker 构造替换工具。
        stop_reason: 主动停止或实际进程硬超时。

    Returns:
        None  # 首因只上报一次，等待者结束且所有进程退出
    """
    pool = create_pool(tmp_path, monkeypatch, ["gate"] * 3)
    reported = Mock()
    pool.set_failure_handler(reported)
    assignments = {}
    tasks = []
    try:
        await pool.initialize_async()
        tasks = [asyncio.create_task(run_cycle(pool, f"cycle-{number}", assignments)) for number in range(4)]
        await wait_for_entries(pool)
        assert "cycle-3" not in assignments

        # 使用线程安全中止入口或真实监督线程的超时上报。
        if stop_reason == "abort":
            await asyncio.to_thread(pool.request_abort)
        else:
            failed = assignments["cycle-1"]
            with failed._lock:
                failed._deadline = 0
            failed._wake.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 5)
        assert isinstance(results[3], OcrAbortedError)
        assert all(worker._abort.is_set() for worker in pool.workers)

        # 运行故障保留真实源机器和周期，随后中止不覆盖它。
        if stop_reason == "failure":
            reported.assert_called_once_with(pool.failure)
            assert pool.failure is failed.failure
            assert pool.failure.machine_id == "machine-1"
            assert pool.failure.cycle_id == "cycle-1"
            assert pool.failure.timed_out
        else:
            reported.assert_not_called()
    finally:
        await pool.close_async()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert_pool_closed(pool)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_cleanup_attempts_every_worker_and_reports_all_errors(tmp_path, monkeypatch, asynchronous):
    """验证单个清理失败不跳过其余 Worker，所有错误都被保留。

    Args:
        tmp_path: Worker 临时配置目录。
        monkeypatch: Worker 构造和关闭替换工具。
        asynchronous: 是否使用异步关闭入口。

    Returns:
        None  # 三个关闭入口均执行且错误组包含两个原始异常
    """
    pool = create_pool(tmp_path, monkeypatch, ["echo"] * 3)
    errors = [RuntimeError("第一个清理失败"), RuntimeError("第三个清理失败")]
    method = "close_async" if asynchronous else "close"
    mock_type = AsyncMock if asynchronous else Mock
    for worker, error in zip(pool.workers, [errors[0], None, errors[1]]):
        monkeypatch.setattr(worker, method, mock_type(side_effect=error))

    # 全部关闭完成后统一上报，保留原始异常对象。
    with pytest.raises(ExceptionGroup) as caught:
        if asynchronous:
            await pool.close_async()
        else:
            pool.close()
    assert list(caught.value.exceptions) == errors
    for worker in pool.workers:
        getattr(worker, method).assert_called_once()
    pool.detach_failed_operation(errors[0])
    assert all(worker._detached.is_set() for worker in pool.workers)


@pytest.mark.asyncio
async def test_machine_pipelines_keep_cycle_and_evidence_identity(tmp_path, monkeypatch):
    """通过真实机器识别调用链验证多周期并行和证据归属。

    Args:
        tmp_path: 进程和业务数据库临时目录。
        monkeypatch: Worker 构造替换工具。

    Returns:
        None  # 四个机器周期完成且证据帧均属于原周期
    """
    pool = create_pool(tmp_path, monkeypatch, ["gate"] * 3)
    recognizer = TextRecognizer(ocr_pool=pool)
    recognizer.roi_config = ROIConfig(enabled=False)
    machines = []
    tasks = []
    try:
        await recognizer.initialize_async()
        for number in range(4):
            cycle_id = f"cycle-{number}"
            frame = create_frame(cycle_id, f"frame-{number}", b"ab")
            machine, database, cycle, _, _ = create_machine(tmp_path / f"machine-{number}", (frame,))

            # 每台机器使用同一进程池和独立的周期、原始帧及事件出口。
            cycle.machine_id = str(number)
            cycle.cycle_id = cycle_id
            cycle.capture_id = f"capture-{number}"
            cycle.ocr_state = OCRState.RUNNING
            cycle.ocr_result = None
            machine.cycle_contexts = {cycle_id: CycleContext(cycle)}
            machine.text_recognizer = recognizer
            machine.publish_event = AsyncMock()
            machines.append((machine, database, cycle))

            # 保留真实图片准备、整轮识别和结果整理路径。
            camera_frame = CameraFrame(
                camera_serial=cycle.camera_serial,
                frame_number=number,
                device_timestamp=1,
                host_timestamp=1,
                received_monotonic=0,
                width=2,
                height=1,
                pixel_type=PIXEL_TYPE_MONO8,
                lost_packet_count=0,
                image_bytes=b"ab",
            )
            tasks.append(asyncio.create_task(machine.run_ocr_pipeline(cycle, (camera_frame,))))

        # 三个机器周期进入不同实际进程，第四轮仍等待。
        await wait_for_entries(pool)
        assert {worker.operation.cycle_id for worker in pool.workers} == {f"cycle-{number}" for number in range(3)}
        assert all(not task.done() for task in tasks)
        for worker in pool.workers:
            (Path(worker.config_path).parent / "release").touch()
        await asyncio.wait_for(asyncio.gather(*tasks), 5)

        # 无识别文字的结果沿用原人工复核规则，帧证据不跨周期。
        for number, (machine, database, cycle) in enumerate(machines):
            machine.publish_event.assert_awaited_once()
            event = machine.publish_event.call_args.args[0]
            assert event.event_type == EventType.OCR_COMPLETED
            assert event.cycle_id == cycle.cycle_id
            assert event.machine_id == cycle.machine_id
            assert [frame.cycle_id for frame in event.payload.review_frames] == [cycle.cycle_id]
            assert [frame.frame_id for frame in event.payload.review_frames] == [f"capture-{number}-{number}"]
    finally:
        await recognizer.close_async()
        await asyncio.gather(*tasks, return_exceptions=True)
        for machine, database, cycle in machines:
            database.close()
    assert_pool_closed(pool)


@pytest.mark.asyncio
async def test_cancelled_cleanup_still_collects_all_worker_failures(tmp_path, monkeypatch):
    """验证关闭期间重复取消仍等待所有 Worker 并保留清理错误。

    Args:
        tmp_path: 测试配置目录。
        monkeypatch: Worker 关闭替换工具。

    Returns:
        None  # 全部关闭结束后上报原始清理失败
    """
    pool = create_pool(tmp_path, monkeypatch, ["echo"] * 3)
    release = asyncio.Event()
    entered = []
    finished = []
    error = RuntimeError("清理失败")

    async def close_worker(worker):
        """记录实际关闭完成状态并等待测试放行。

        Args:
            worker: 当前被关闭的 Worker。

        Returns:
            None  # 当前 Worker 已结束关闭
        """
        entered.append(worker)
        await release.wait()
        finished.append(worker)
        if worker is pool.workers[0]:
            raise error

    for worker in pool.workers:
        monkeypatch.setattr(worker, "close_async", lambda worker=worker: close_worker(worker))
    task = asyncio.create_task(pool.close_async())
    try:
        async with asyncio.timeout(5):
            while len(entered) != 3:
                await asyncio.sleep(0)
        for attempt in range(2):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        release.set()
        with pytest.raises(ExceptionGroup) as caught:
            await task
        assert caught.value.exceptions == (error,)
        assert len(finished) == 3
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
