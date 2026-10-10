"""验证显存采样与监测宿主生命周期的协作。"""

import asyncio
from pathlib import Path
import threading
import time

from src.runtime.runtime_host import RuntimeHost


class RecordingMonitor:
    """记录采样启动和停止，并可模拟停止阻塞。"""

    def __init__(self, events: list[str], stop_delay: float = 0, start_error: Exception | None = None) -> None:
        """保存测试事件并配置停止行为。

        Args:
            events: 接收生命周期事件名称的列表。
            stop_delay: 模拟停止阻塞的秒数。
            start_error: 模拟采样启动失败的异常。

        Returns:
            None  # 测试监控对象已初始化
        """
        self.events = events
        self.stop_delay = stop_delay
        self.start_error = start_error
        self.stop_finished = threading.Event()

    def start_sampling(self) -> bool:
        """记录采样启动或抛出预设异常。

        Args:
            无外部参数。

        Returns:
            True  # 测试采样已启动
        """
        if self.start_error is not None:
            raise self.start_error
        self.events.append("sampling_started")
        return True

    def stop_sampling(self) -> None:
        """模拟阻塞式采样停止并记录完成事件。

        Args:
            无外部参数。

        Returns:
            None  # 测试采样已停止
        """
        self.events.append("sampling_stop_started")
        time.sleep(self.stop_delay)
        self.stop_finished.set()
        self.events.append("sampling_stopped")


def make_host(monitor: RecordingMonitor) -> RuntimeHost:
    """创建不连接现场设备的 RuntimeHost。

    Args:
        monitor: 注入 RuntimeHost 的模拟显存监控对象。

    Returns:
        RuntimeHost  # 使用空机器列表的测试宿主
    """
    return RuntimeHost(
        configuration_directory=Path("."),
        machine_reader=lambda: {"machines": []},
        gpu_memory_monitor=monitor,
    )


async def wait_for_event(event: threading.Event) -> None:
    """等待后台线程进入指定阶段。

    Args:
        event: 后台线程完成阶段切换后设置的事件。

    Returns:
        None  # 指定阶段已到达
    """
    for _ in range(100):
        if event.is_set():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("后台运行线程未在预期时间内进入指定阶段")


async def wait_for_event_name(events: list[str], event_name: str) -> None:
    """等待后台清理记录指定事件。

    Args:
        events: 生命周期事件名称列表。
        event_name: 需要等待的事件名称。

    Returns:
        None  # 指定事件已记录
    """
    for _ in range(100):
        if event_name in events:
            return
        await asyncio.sleep(0.005)
    raise AssertionError(f"未记录预期事件：{event_name}")


def test_sampling_starts_before_runtime_thread_and_stops_after_cleanup() -> None:
    """验证采样先于运行线程启动，且停止等待运行线程和采样线程完成。"""

    async def scenario() -> None:
        events: list[str] = []
        monitor = RecordingMonitor(events, stop_delay=0.25)
        host = make_host(monitor)
        runtime_started = threading.Event()
        release_runtime = threading.Event()

        def run_runtime_thread() -> None:
            events.append("runtime_started")
            runtime_started.set()
            release_runtime.wait(1)

        host.run_runtime_thread = run_runtime_thread
        host.status = "running"
        task = asyncio.create_task(host.run_monitoring())

        await wait_for_event(runtime_started)
        assert events[:2] == ["sampling_started", "runtime_started"]
        release_runtime.set()
        await asyncio.sleep(0.05)
        assert not monitor.stop_finished.is_set()
        assert host.status == "running"

        ticks = 0
        deadline = asyncio.get_running_loop().time() + 0.15
        while asyncio.get_running_loop().time() < deadline:
            ticks += 1
            await asyncio.sleep(0.01)
        assert ticks >= 5
        assert host.status == "running"

        await wait_for_event_name(events, "sampling_stop_started")
        task.cancel()
        await task
        assert monitor.stop_finished.is_set()
        assert host.status == "stopped"
        assert events[-1] == "sampling_stopped"

    asyncio.run(scenario())


def test_cancel_before_monitoring_entry_does_not_start_sampling() -> None:
    """验证首次执行前取消不会创建显存采样线程。"""

    async def scenario() -> None:
        events: list[str] = []
        monitor = RecordingMonitor(events)
        host = make_host(monitor)
        await host.start()
        task = host.task
        assert task is not None
        task.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        assert events == []
        assert host.task is None
        assert host.status == "stopped"

    asyncio.run(scenario())


def test_sampling_failure_does_not_hide_runtime_failure() -> None:
    """验证采样启动失败不影响主监测，并保留运行线程原始故障。"""

    async def scenario() -> None:
        monitor = RecordingMonitor([], start_error=RuntimeError("NVML unavailable"))
        host = make_host(monitor)

        def run_runtime_thread() -> None:
            raise ValueError("runtime failed")

        host.run_runtime_thread = run_runtime_thread
        await host.start()
        task = host.task
        assert task is not None
        await task

        assert host.status == "failed"
        assert host.failure == "runtime failed"

    asyncio.run(scenario())
