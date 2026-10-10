"""提供 GPU 显存按请求读取和监测峰值统计服务。"""

import threading
from typing import TypedDict

try:
    import pynvml
except ImportError:
    pynvml = None


GIB_BYTES = 1024 ** 3
GPU_MEMORY_SAMPLE_INTERVAL_SECONDS = 0.1


class GpuMemoryUsage(TypedDict):
    """定义 GPU 显存查询的固定返回字段。"""

    available: bool
    used_gb: float | None
    total_gb: float | None
    peak_gb: float | None


class GpuMemoryPeakMonitor:
    """在独立线程中采样 GPU 显存并保存当前监测峰值。"""

    def __init__(self, nvml_module=None, sample_interval: float = GPU_MEMORY_SAMPLE_INTERVAL_SECONDS) -> None:
        """初始化显存峰值监控对象。

        Args:
            nvml_module: 可选的 NVML 模块，测试时用于注入模拟实现。
            sample_interval: 后台采样间隔，单位为秒。

        Returns:
            None  # 监控对象已创建，尚未启动采样
        """
        self.nvml = pynvml if nvml_module is None else nvml_module
        self.sample_interval = sample_interval
        self.state_lock = threading.Lock()
        self.stop_event: threading.Event | None = None
        self.sampling_thread: threading.Thread | None = None
        self.sampling_generation = 0
        self.peak_used_bytes: int | None = None
        self.latest_used_bytes: int | None = None
        self.latest_total_bytes: int | None = None
        self.latest_sample_available: bool | None = None

    def start_sampling(self) -> bool:
        """重置峰值并启动一轮后台显存采样。

        Args:
            无外部参数。

        Returns:
            True  # 本次调用启动了新的采样线程
            False  # 已有采样线程运行，未重置峰值
        """
        with self.state_lock:
            if self.sampling_thread is not None and self.sampling_thread.is_alive():
                return False
            self.sampling_generation += 1
            generation = self.sampling_generation
            self.peak_used_bytes = None
            self.latest_used_bytes = None
            self.latest_total_bytes = None
            self.latest_sample_available = None
            stop_event = threading.Event()
            self.stop_event = stop_event
            sampling_thread = threading.Thread(
                target=self._sample_until_stopped,
                args=(generation, stop_event),
                name="beltvision-gpu-memory",
                daemon=True,
            )
            self.sampling_thread = sampling_thread
        sampling_thread.start()
        return True

    def stop_sampling(self) -> None:
        """停止当前显存采样线程并释放其 NVML 资源。

        Args:
            无外部参数。

        Returns:
            None  # 采样线程已结束，最后一次峰值仍保留
        """
        with self.state_lock:
            stop_event = self.stop_event
            sampling_thread = self.sampling_thread
            if stop_event is None or sampling_thread is None:
                return
            stop_event.set()
        if sampling_thread is not threading.current_thread():
            sampling_thread.join()
        with self.state_lock:
            if self.sampling_thread is sampling_thread:
                self.sampling_thread = None
                self.stop_event = None

    def get_memory_status(self, gpu_index: int = 0) -> GpuMemoryUsage:
        """读取当前显存并返回本轮监测峰值。

        Args:
            gpu_index: 要读取的 GPU 序号，默认读取 GPU 0。

        Returns:
            {
                "available": True,  # 当前显存是否读取成功
                "used_gb": 4.8,  # 当前已使用显存，单位为 GiB
                "total_gb": 8.0,  # GPU 总显存，单位为 GiB
                "peak_gb": 6.4,  # 本轮监测峰值，单位为 GiB
            }
            读取失败时仍保留已经统计的 peak_gb。
        """
        with self.state_lock:
            sampling_active = self.sampling_thread is not None and self.sampling_thread.is_alive()
            latest_used_bytes = self.latest_used_bytes
            latest_total_bytes = self.latest_total_bytes
            latest_sample_available = self.latest_sample_available
            peak_used_bytes = self.peak_used_bytes
        if sampling_active:
            used_bytes = latest_used_bytes if latest_sample_available else None
            total_bytes = latest_total_bytes if latest_sample_available else None
        else:
            used_bytes, total_bytes = self._read_once(gpu_index)
        return {
            "available": used_bytes is not None and total_bytes is not None,
            "used_gb": used_bytes / GIB_BYTES if used_bytes is not None else None,
            "total_gb": total_bytes / GIB_BYTES if total_bytes is not None else None,
            "peak_gb": peak_used_bytes / GIB_BYTES if peak_used_bytes is not None else None,
        }

    def _sample_until_stopped(self, generation: int, stop_event: threading.Event) -> None:
        """持续读取显存并更新指定监测轮次的峰值。

        Args:
            generation: 本次监测的递增编号。
            stop_event: 控制本次采样线程退出的事件。

        Returns:
            None  # 采样结束后 NVML 已释放
        """
        initialized = False
        try:
            if self.nvml is None:
                return
            try:
                self.nvml.nvmlInit()
                initialized = True
                device_handle = self.nvml.nvmlDeviceGetHandleByIndex(0)
            except Exception:
                return
            while not stop_event.is_set():
                used_bytes, total_bytes = self._read_handle(device_handle)
                with self.state_lock:
                    if generation != self.sampling_generation:
                        return
                    self.latest_sample_available = used_bytes is not None and total_bytes is not None
                    if used_bytes is not None and total_bytes is not None:
                        self.latest_used_bytes = used_bytes
                        self.latest_total_bytes = total_bytes
                        if self.peak_used_bytes is None or used_bytes > self.peak_used_bytes:
                            self.peak_used_bytes = used_bytes
                stop_event.wait(self.sample_interval)
        finally:
            if initialized:
                try:
                    self.nvml.nvmlShutdown()
                except Exception:
                    pass

    def _read_once(self, gpu_index: int) -> tuple[int | None, int | None]:
        """临时初始化 NVML 并读取一次显存。

        Args:
            gpu_index: 要读取的 GPU 序号。

        Returns:
            (used_bytes, total_bytes)  # 读取到的字节数，失败时对应值为 None
        """
        if self.nvml is None:
            return None, None
        initialized = False
        try:
            self.nvml.nvmlInit()
            initialized = True
            device_handle = self.nvml.nvmlDeviceGetHandleByIndex(gpu_index)
            return self._read_handle(device_handle)
        except Exception:
            return None, None
        finally:
            if initialized:
                try:
                    self.nvml.nvmlShutdown()
                except Exception:
                    pass

    def _read_handle(self, device_handle) -> tuple[int | None, int | None]:
        """读取已经取得的设备句柄的显存信息。

        Args:
            device_handle: NVML GPU 设备句柄。

        Returns:
            (used_bytes, total_bytes)  # 显存字节数，读取失败时为 None
        """
        try:
            memory_info = self.nvml.nvmlDeviceGetMemoryInfo(device_handle)
            return memory_info.used, memory_info.total
        except Exception:
            return None, None


def get_gpu_memory_usage(gpu_index: int = 0) -> GpuMemoryUsage:
    """按请求读取指定 NVIDIA GPU 的当前显存使用量。

    Args:
        gpu_index: 要读取的 GPU 序号，默认读取 GPU 0。

    Returns:
        {
            "available": True,  # 是否成功读取显存
            "used_gb": 4.8,  # 当前已使用显存，单位为 GiB
            "total_gb": 8.0,  # GPU 总显存，单位为 GiB
            "peak_gb": None,  # 未启动监测时没有峰值
        }
        读取失败时返回 available=False，峰值字段为 None。
    """
    return GpuMemoryPeakMonitor().get_memory_status(gpu_index)


def build_unavailable_usage(peak_gb: float | None = None) -> GpuMemoryUsage:
    """创建 GPU 显存不可用时的固定结果。

    Args:
        peak_gb: 已经统计的监测峰值，可选。

    Returns:
        {
            "available": False,  # 当前无法读取显存
            "used_gb": None,  # 不可用时不返回虚假数值
            "total_gb": None,  # 不可用时不返回虚假数值
            "peak_gb": None,  # 尚未统计峰值
        }
    """
    return {
        "available": False,
        "used_gb": None,
        "total_gb": None,
        "peak_gb": peak_gb,
    }
