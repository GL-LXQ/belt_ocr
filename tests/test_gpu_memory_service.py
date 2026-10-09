"""验证 GPU 显存服务在 Mock NVML 下的读取和失败行为。"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.service import gpu_memory_service


def make_nvml_mock(memory_info=None):
    """创建带有 NVML 错误类型的 Mock 模块。

    Args:
        memory_info: Mock 显存信息，省略时返回固定的字节数。

    Returns:
        Mock(...)  # 包含初始化、读取和释放方法的 NVML 替身
    """
    nvml_error = type("FakeNvidiaError", (Exception,), {})
    module = Mock()
    module.NVMLError = nvml_error
    module.nvmlDeviceGetMemoryInfo.return_value = memory_info or SimpleNamespace(
        used=4 * 1024 ** 3 + 512 * 1024 ** 2,
        total=8 * 1024 ** 3,
    )
    return module


def test_get_gpu_memory_usage_converts_bytes_and_releases_nvml(monkeypatch):
    """验证正常读取使用 GiB 换算并释放 NVML。

    Args:
        monkeypatch: pytest 属性替换工具。

    Returns:
        None  # 正常读取、换算和释放均已验证
    """
    nvml = make_nvml_mock()
    monkeypatch.setattr(gpu_memory_service, "pynvml", nvml)

    result = gpu_memory_service.get_gpu_memory_usage()

    assert result == {"available": True, "used_gb": 4.5, "total_gb": 8.0}
    nvml.nvmlInit.assert_called_once_with()
    nvml.nvmlDeviceGetHandleByIndex.assert_called_once_with(0)
    nvml.nvmlDeviceGetMemoryInfo.assert_called_once()
    nvml.nvmlShutdown.assert_called_once_with()


def test_get_gpu_memory_usage_reads_again_for_each_request(monkeypatch):
    """验证每次调用都重新初始化并读取当前显存。

    Args:
        monkeypatch: pytest 属性替换工具。

    Returns:
        None  # 两次调用均读取了最新 Mock 数据
    """
    nvml = make_nvml_mock()
    nvml.nvmlDeviceGetMemoryInfo.side_effect = [
        SimpleNamespace(used=1 * 1024 ** 3, total=8 * 1024 ** 3),
        SimpleNamespace(used=2 * 1024 ** 3, total=8 * 1024 ** 3),
    ]
    monkeypatch.setattr(gpu_memory_service, "pynvml", nvml)

    first_result = gpu_memory_service.get_gpu_memory_usage()
    second_result = gpu_memory_service.get_gpu_memory_usage()

    assert first_result["used_gb"] == 1.0
    assert second_result["used_gb"] == 2.0
    assert nvml.nvmlInit.call_count == 2
    assert nvml.nvmlShutdown.call_count == 2


@pytest.mark.parametrize("failure_method", ["nvmlInit", "nvmlDeviceGetHandleByIndex", "nvmlDeviceGetMemoryInfo"])
def test_get_gpu_memory_usage_returns_unavailable_for_nvml_failures(monkeypatch, failure_method):
    """验证 NVML 初始化或读取失败时返回不可用状态。

    Args:
        monkeypatch: pytest 属性替换工具。
        failure_method: 触发故障的 NVML 方法名。

    Returns:
        None  # 故障均转换为固定不可用结果
    """
    nvml = make_nvml_mock()
    nvml.NVMLError = type("FakeNvidiaError", (Exception,), {})
    getattr(nvml, failure_method).side_effect = nvml.NVMLError("GPU unavailable")
    monkeypatch.setattr(gpu_memory_service, "pynvml", nvml)

    result = gpu_memory_service.get_gpu_memory_usage()

    assert result == {"available": False, "used_gb": None, "total_gb": None}
    if failure_method == "nvmlInit":
        nvml.nvmlShutdown.assert_not_called()
    else:
        nvml.nvmlShutdown.assert_called_once_with()


def test_get_gpu_memory_usage_returns_unavailable_without_nvml(monkeypatch):
    """验证没有 NVIDIA 管理库时不会抛出异常。

    Args:
        monkeypatch: pytest 属性替换工具。

    Returns:
        None  # 缺少 NVML 时返回固定不可用结果
    """
    monkeypatch.setattr(gpu_memory_service, "pynvml", None)

    assert gpu_memory_service.get_gpu_memory_usage() == {
        "available": False,
        "used_gb": None,
        "total_gb": None,
    }


def test_get_gpu_memory_usage_handles_unexpected_nvml_binding_error(monkeypatch):
    """验证 NVML 绑定抛出普通异常时仍返回不可用状态。

    Args:
        monkeypatch: pytest 属性替换工具。

    Returns:
        None  # 外部绑定异常未传播到 API
    """
    nvml = Mock()
    nvml.nvmlInit.side_effect = RuntimeError("NVML unavailable")
    monkeypatch.setattr(gpu_memory_service, "pynvml", nvml)

    assert gpu_memory_service.get_gpu_memory_usage() == {
        "available": False,
        "used_gb": None,
        "total_gb": None,
    }
