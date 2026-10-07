"""验证采集线程隔离以及监测启动和停止时的线程池回收。"""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.async_utils import run_blocking_operation
from src.config_util import AppConfig
from src.runtime.system_runtime import SystemRuntime


@pytest.fixture
def capture_runtime(tmp_path, monkeypatch):
    """准备两台机器的真实运行时，并替换外部硬件和存储。

    Args:
        tmp_path: pytest 提供的临时目录。
        monkeypatch: pytest 提供的替换工具。

    Returns:
        返回示例：
            SystemRuntime(...)  # 尚未启动的双机运行时
    """
    # 配置两台机器的独立 DI 通道和临时存储目录。
    configuration = AppConfig(
        database_path=tmp_path / "measurements.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        modbus_serial_port="COM1",
        io_machine_channels={
            "1": 0,
            "2": 1,
        },
    )
    runtime = SystemRuntime(configuration, hardware_lock=Mock())
    machine_rows = [
        {
            "id": machine_number,
            "machine_name": f"机器{machine_number}",
            "camera_serial": f"camera-{machine_number}",
            "frequency_meter_serial": f"meter-{machine_number}",
        }
        for machine_number in (1, 2)
    ]
    monkeypatch.setattr(
        "src.runtime.system_runtime.MachineRepo.list_enabled",
        Mock(return_value=machine_rows),
    )

    # 替换数据库与 OCR，保留真实机器初始化和资源释放流程。
    runtime.database = Mock()
    runtime.text_recognizer = Mock(
        initialize_async=AsyncMock(),
        close_async=AsyncMock(),
        has_pending_operation=Mock(return_value=False),
    )

    # 用模拟设备替换相机 SDK 和 Modbus 串口。
    cameras = [
        SimpleNamespace(
            serial=f"camera-{machine_number}",
            closed=False,
            faulted=False,
            received_frame_count=0,
            capture_lock=threading.Lock(),
            start_grabbing=Mock(),
            read_frame=Mock(),
            stop_grabbing=Mock(),
        )
        for machine_number in (1, 2)
    ]
    camera_sdk = Mock(open_camera=Mock(side_effect=cameras))
    monkeypatch.setattr(
        "src.runtime.system_runtime.load_mvs_sdk", Mock(return_value=camera_sdk)
    )
    monkeypatch.setattr(
        "src.runtime.system_runtime.ModbusClient",
        Mock(return_value=Mock(
            read_discrete_inputs=AsyncMock(return_value=[False, False]),
            disconnect=AsyncMock(),
        )),
    )

    # 暂停自动 DI 读取，由测试提交现场状态。
    runtime.listen_io = AsyncMock(side_effect=asyncio.Event().wait)
    return runtime


@pytest.mark.asyncio
async def test_busy_default_executor_does_not_delay_parallel_capture(
    capture_runtime,
    monkeypatch,
    confirm_io_states,
):
    """默认池被保存占满时并行开始双机采集，并等待停流后释放采集线程。

    Args:
        capture_runtime: 使用模拟硬件的双机运行时。
        monkeypatch: pytest 提供的替换工具。
        confirm_io_states: 回放稳定 DI 变化的测试工具。

    Returns:
        返回示例：
            None  # 保存与采集使用不同线程，双机并行且停止后无采集线程存活
    """
    # 记录运行时创建线程池的容量，并启动两台机器。
    executor_factory = Mock(wraps=ThreadPoolExecutor)
    monkeypatch.setattr(
        "src.runtime.system_runtime.ThreadPoolExecutor", executor_factory
    )
    runtime = capture_runtime
    await runtime.start()
    executor_factory.assert_called_once_with(
        max_workers=2, thread_name_prefix="camera-capture"
    )
    executor = runtime.capture_executor
    assert all(
        machine.camera.capture_executor is executor
        for machine in runtime.machines.values()
    )

    # 准备保存、读帧与停流的独立放行信号。
    loop = asyncio.get_running_loop()
    save_release = threading.Event()
    capture_release = threading.Event()
    stream_release = threading.Event()
    save_entered = [asyncio.Event(), asyncio.Event()]
    capture_entered = {machine_id: asyncio.Event() for machine_id in runtime.machines}
    stream_entered = asyncio.Event()
    save_threads = []
    capture_threads = []

    def save_record(record_number):
        """阻塞模拟记录保存并报告所在工作线程。

        Args:
            record_number: 本次保存对应的同步信号编号。

        Returns:
            返回示例：
                None  # 保存已放行
        """
        save_threads.append(threading.current_thread())
        loop.call_soon_threadsafe(save_entered[record_number].set)
        assert save_release.wait(10)

    def read_frame(machine_id, stop_requested, timeout_ms):
        """报告各机已进入读帧，并保持采集线程占用到测试放行。

        Args:
            machine_id: 采集所属机器编号。
            stop_requested: 本轮采集停止通知。
            timeout_ms: 本轮单帧超时毫秒数。

        Returns:
            返回示例：
                None  # 本轮没有采集帧
        """
        capture_threads.append(threading.current_thread())
        loop.call_soon_threadsafe(capture_entered[machine_id].set)
        assert capture_release.wait(10)
        stop_requested.set()
        return None

    def stop_stream():
        """保持底层停流未完成，直到测试放行。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 停流已结束
        """
        loop.call_soon_threadsafe(stream_entered.set)
        assert stream_release.wait(10)

    # 将阻塞保存提交到容量为二的默认线程池。
    default_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="slow-save")
    loop.set_default_executor(default_executor)
    runtime.database.save_abnormal_event.side_effect = save_record
    save_tasks = [
        asyncio.create_task(
            run_blocking_operation(runtime.database.save_abnormal_event, record_number)
        )
        for record_number in range(2)
    ]
    shutdown_task = None
    try:
        await asyncio.wait_for(
            asyncio.gather(*(entered.wait() for entered in save_entered)), 2
        )
        for machine_id, machine in runtime.machines.items():
            machine.camera.sdk_camera.read_frame.side_effect = partial(
                read_frame, machine_id
            )
            machine.camera.sdk_camera.stop_grabbing.side_effect = stop_stream

        # 先建立关闭基线，再让两个 DI 同时 START。
        await confirm_io_states(runtime, [False, False])
        await confirm_io_states(runtime, [True, True])
        await asyncio.wait_for(
            asyncio.gather(*(entered.wait() for entered in capture_entered.values())), 2
        )
        assert all(
            machine.active_cycle is not None for machine in runtime.machines.values()
        )
        assert len(set(capture_threads)) == 2
        assert set(capture_threads).isdisjoint(save_threads)
        assert all(thread.name.startswith("slow-save") for thread in save_threads)
        assert all(
            thread.name.startswith("camera-capture") for thread in capture_threads
        )
        assert not any(task.done() for task in save_tasks)

        # 放行旧保存，并确认停止监测仍等待正在执行的底层停流。
        runtime.database.save_abnormal_event.side_effect = None
        save_release.set()
        await asyncio.gather(*save_tasks)
        shutdown_task = asyncio.create_task(runtime.stop())
        capture_release.set()
        await asyncio.wait_for(stream_entered.wait(), 2)
        assert not shutdown_task.done()
        runtime.camera_sdk.close.assert_not_called()
        assert all(thread.is_alive() for thread in capture_threads)

        # 停流结束后核对线程已经退出，线程池不再接收新任务。
        stream_release.set()
        await asyncio.wait_for(shutdown_task, 3)
        assert runtime.capture_executor is None
        assert all(not thread.is_alive() for thread in capture_threads)
        with pytest.raises(RuntimeError, match="shutdown"):
            executor.submit(lambda: None)
        runtime.camera_sdk.close.assert_called_once()
        assert runtime.failure is None
    finally:
        # 放行所有测试线程，并完成运行时与默认线程池清理。
        runtime.database.save_abnormal_event.side_effect = None
        save_release.set()
        capture_release.set()
        stream_release.set()
        await asyncio.gather(*save_tasks, return_exceptions=True)
        await runtime.stop()
        if shutdown_task is not None:
            await asyncio.gather(shutdown_task, return_exceptions=True)
        default_executor.shutdown(wait=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["machine", "sdk", "ocr", "cancel"])
async def test_startup_failure_releases_capture_executor(
    capture_runtime,
    monkeypatch,
    failure_stage,
):
    """在不同初始化阶段失败或取消后释放已创建的采集线程池。

    Args:
        capture_runtime: 使用模拟硬件的双机运行时。
        monkeypatch: pytest 提供的替换工具。
        failure_stage: 机器创建、SDK 加载、OCR 初始化或启动取消阶段。

    Returns:
        返回示例：
            None  # 启动未开放信号入口，采集线程已退出且线程池已关闭
    """
    runtime = capture_runtime
    created_executors = []
    capture_threads = []
    error_type = asyncio.CancelledError if failure_stage == "cancel" else RuntimeError

    def fail_initialization(*arguments, **keyword_arguments):
        """启动一个采集池工作线程后触发初始化失败。

        Args:
            arguments: 被替换初始化函数的位置参数。
            keyword_arguments: 被替换初始化函数的关键字参数。

        Returns:
            返回示例：
                None  # 本函数始终抛出指定初始化异常
        """
        executor = runtime.capture_executor
        created_executors.append(executor)
        capture_threads.append(executor.submit(threading.current_thread).result())
        raise error_type("测试初始化失败")

    # 保留真实线程池创建，在指定初始化阶段注入失败。
    if failure_stage in {"machine", "sdk"}:
        attribute = "MachineRuntime" if failure_stage == "machine" else "load_mvs_sdk"
        monkeypatch.setattr(
            f"src.runtime.system_runtime.{attribute}",
            Mock(side_effect=fail_initialization),
        )
    else:
        runtime.text_recognizer.initialize_async.side_effect = fail_initialization

    # 启动失败必须完成清理，再向调用方传播原始异常。
    with pytest.raises(error_type, match="测试初始化失败"):
        await runtime.start()
    assert not runtime.accepting_signals
    assert runtime.capture_executor is None
    assert len(created_executors) == 1
    assert all(not thread.is_alive() for thread in capture_threads)
    with pytest.raises(RuntimeError, match="shutdown"):
        created_executors[0].submit(lambda: None)
    await runtime.stop()
    runtime.hardware_lock.release.assert_called_once()
