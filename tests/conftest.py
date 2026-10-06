"""提供相机采集线程池和 IO 通信测试时钟。"""

from concurrent.futures import ThreadPoolExecutor
import time
from unittest.mock import Mock

import pytest


@pytest.fixture
def io_clock(monkeypatch):
    """为 IO 运行流程提供可控制的单调时钟。

    Args:
        monkeypatch: pytest 属性替换工具。

    Returns:
        返回示例：
            Mock(...)  # monotonic.return_value 为本轮读取对应的单调时间
    """
    # 仅替换 SystemRuntime 使用的时钟，保留事件循环的真实时间。
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 0.0
    monkeypatch.setattr("src.runtime.system_runtime.time", clock)
    return clock


@pytest.fixture
def capture_executor():
    """创建采集线程池，并在测试结束后等待线程退出。

    Args:
        无外部参数。

    Returns:
        返回示例：
            ThreadPoolExecutor(...)  # 测试期间使用的采集线程池
    """
    with ThreadPoolExecutor(
        max_workers=2,
        thread_name_prefix="test-capture",
    ) as executor:
        yield executor
