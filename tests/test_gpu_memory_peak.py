"""验证 GPU 显存峰值采样服务。"""

from collections import deque
from types import SimpleNamespace
import time

import pytest

from src.service.gpu_memory_service import GIB_BYTES, GpuMemoryPeakMonitor


class FakeNvml:
    """提供可控的 NVML 模拟实现。"""

    def __init__(self, used_gib: list[float]) -> None:
        self.samples = deque(used_gib)
        self.shutdown_count = 0

    def nvmlInit(self) -> None:
        """模拟初始化 NVML。"""

    def nvmlShutdown(self) -> None:
        """记录 NVML 释放次数。"""
        self.shutdown_count += 1

    def nvmlDeviceGetHandleByIndex(self, gpu_index: int):
        """返回固定的模拟设备句柄。"""
        return gpu_index

    def nvmlDeviceGetMemoryInfo(self, device_handle):
        """按顺序返回模拟显存采样。"""
        used_gib = self.samples[0] if len(self.samples) == 1 else self.samples.popleft()
        return SimpleNamespace(used=int(used_gib * GIB_BYTES), total=8 * GIB_BYTES)


def wait_for_peak(monitor: GpuMemoryPeakMonitor, expected_gib: float) -> None:
    """等待采样线程记录指定峰值。

    Args:
        monitor: 正在采样的显存监控对象。
        expected_gib: 需要等待的峰值，单位为 GiB。

    Returns:
        None  # 峰值已记录或超时失败
    """
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline:
        status = monitor.get_memory_status()
        if status["peak_gb"] is not None and abs(status["peak_gb"] - expected_gib) < 0.001:
            return
        time.sleep(0.01)
    raise AssertionError(f"未记录预期峰值：{expected_gib}")


def test_sampling_records_peak_and_preserves_it_after_stop() -> None:
    """验证连续采样取最大值并在停止后保留。"""
    fake_nvml = FakeNvml([4.0, 6.4, 5.1])
    monitor = GpuMemoryPeakMonitor(fake_nvml, sample_interval=0.001)

    assert monitor.start_sampling() is True
    wait_for_peak(monitor, 6.4)
    monitor.stop_sampling()

    status = monitor.get_memory_status()
    assert status["peak_gb"] == pytest.approx(6.4)
    assert fake_nvml.shutdown_count == 2


def test_start_sampling_again_resets_previous_peak() -> None:
    """验证新一轮采样会清除上一轮峰值。"""
    fake_nvml = FakeNvml([4.0, 6.4, 5.1, 2.0])
    monitor = GpuMemoryPeakMonitor(fake_nvml, sample_interval=0.001)

    monitor.start_sampling()
    wait_for_peak(monitor, 6.4)
    monitor.stop_sampling()
    assert monitor.get_memory_status()["peak_gb"] == pytest.approx(6.4)

    monitor.start_sampling()
    wait_for_peak(monitor, 2.0)
    assert monitor.get_memory_status()["peak_gb"] == pytest.approx(2.0)
    monitor.stop_sampling()


def test_unavailable_nvml_returns_null_peak() -> None:
    """验证 NVML 不可用时不阻止查询并返回空峰值。"""
    monitor = GpuMemoryPeakMonitor(object(), sample_interval=0.001)

    monitor.start_sampling()
    time.sleep(0.01)
    monitor.stop_sampling()

    assert monitor.get_memory_status() == {
        "available": False,
        "used_gb": None,
        "total_gb": None,
        "peak_gb": None,
    }
