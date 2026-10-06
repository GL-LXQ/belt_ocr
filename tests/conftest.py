"""提供相机采集测试共用的线程池。"""

from concurrent.futures import ThreadPoolExecutor

import pytest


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
