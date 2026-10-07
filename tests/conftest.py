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
def confirm_io_states(io_clock):
    """为现有业务回归测试提供稳定达到去抖期限的 DI 读数。

    Args:
        io_clock: 可控制的 IO 单调时钟。

    Returns:
        返回示例：
            confirm_states(...)  # 回放同一电平的两次有效读取
    """
    async def confirm_states(runtime, states):
        """记录候选并在稳定期限后再次读取同一电平。

        Args:
            runtime: 接收 DI 状态的运行时。
            states: 覆盖启用通道的有效 DI 状态。

        Returns:
            返回示例：
                None  # 基线已建立或稳定变化已送入原机器入口
        """
        # 首次读取建立基线或候选状态。
        await runtime.handle_io_states(states)

        # 推进超过配置期限后确认同一电平。
        io_clock.monotonic.return_value += runtime.config.di_debounce_ms / 1000 + 0.001
        await runtime.handle_io_states(states)

    return confirm_states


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
