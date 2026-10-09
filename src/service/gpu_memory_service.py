"""提供按请求读取 NVIDIA GPU 显存的服务。"""

from typing import TypedDict

try:
    import pynvml
except ImportError:
    pynvml = None


GIB_BYTES = 1024 ** 3


class GpuMemoryUsage(TypedDict):
    """定义 GPU 显存查询的固定返回字段。"""

    available: bool
    used_gb: float | None
    total_gb: float | None


def get_gpu_memory_usage(gpu_index: int = 0) -> GpuMemoryUsage:
    """读取指定 NVIDIA GPU 的当前显存使用量。

    Args:
        gpu_index: 要读取的 GPU 序号，默认读取 GPU 0。

    Returns:
        {
            "available": True,  # 是否成功读取显存
            "used_gb": 4.8,  # 当前已使用显存，单位为 GiB
            "total_gb": 8.0,  # GPU 可报告的总显存，单位为 GiB
        }
        读取失败时返回：
        {
            "available": False,  # 当前无法读取显存
            "used_gb": None,  # 不可用时不返回虚假数值
            "total_gb": None,  # 不可用时不返回虚假数值
        }
    """
    if pynvml is None:
        return build_unavailable_usage()

    initialized = False
    try:
        # 初始化 NVML 并取得指定 GPU 的句柄。
        try:
            pynvml.nvmlInit()
        except Exception:
            return build_unavailable_usage()
        initialized = True

        # 读取指定 GPU 的句柄和整卡显存信息。
        try:
            device_handle = pynvml.nvmlDeviceGetHandleByIndex(gpu_index)
            memory_info = pynvml.nvmlDeviceGetMemoryInfo(device_handle)
        except Exception:
            return build_unavailable_usage()

        # 读取整张 GPU 的显存字节数并转换为 GiB。
        return {
            "available": True,
            "used_gb": memory_info.used / GIB_BYTES,
            "total_gb": memory_info.total / GIB_BYTES,
        }
    finally:
        if initialized:
            try:
                # 释放本次请求使用的 NVML 资源。
                pynvml.nvmlShutdown()
            except Exception:
                pass


def build_unavailable_usage() -> GpuMemoryUsage:
    """创建 GPU 显存不可用时的固定结果。

    Args:
        无外部参数。

    Returns:
        {
            "available": False,  # 当前无法读取显存
            "used_gb": None,  # 不可用时不返回虚假数值
            "total_gb": None,  # 不可用时不返回虚假数值
        }
    """
    return {
        "available": False,
        "used_gb": None,
        "total_gb": None,
    }
