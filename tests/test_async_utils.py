import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from threading import Event, current_thread

import pytest

from src.async_utils import run_blocking_operation, run_in_thread_pool


@pytest.mark.asyncio
@pytest.mark.parametrize("execution_mode", ["default", "specified", "blocking"])
async def test_run_in_thread_pool_returns_result_and_context(execution_mode):
    # 设置传入线程的上下文。
    request_context = ContextVar("request_context", default="missing")
    context_token = request_context.set("request-1")
    caller_thread = current_thread()

    def collect_result(value, *, suffix):
        return (
            value + suffix,
            request_context.get(),
            current_thread(),
        )

    # 分别通过默认线程池、指定线程池和阻塞操作入口执行。
    try:
        with ThreadPoolExecutor(thread_name_prefix="specified") as executor:
            if execution_mode == "blocking":
                result = await run_blocking_operation(collect_result, "hello", suffix="!")
            else:
                selected_executor = executor if execution_mode == "specified" else None
                result = await run_in_thread_pool(
                    selected_executor, collect_result, "hello", suffix="!"
                )

            # 检查参数、返回值、上下文和执行线程。
            assert result[:2] == ("hello!", "request-1")
            assert result[2] is not caller_thread
            if execution_mode == "specified":
                assert result[2].name.startswith("specified")
    finally:
        request_context.reset(context_token)


@pytest.mark.asyncio
@pytest.mark.parametrize("execution_mode", ["default", "specified", "blocking"])
async def test_run_in_thread_pool_waits_for_thread_after_cancellation(execution_mode):
    # 准备线程启动、释放和结束信号。
    event_loop = asyncio.get_running_loop()
    operation_started = asyncio.Event()
    operation_release = Event()
    operation_finished = Event()

    def run_waiting_operation():
        event_loop.call_soon_threadsafe(operation_started.set)
        try:
            assert operation_release.wait(timeout=5)
        finally:
            operation_finished.set()

    # 启动对应入口的阻塞任务。
    with ThreadPoolExecutor() as executor:
        if execution_mode == "blocking":
            operation = run_blocking_operation(run_waiting_operation)
        else:
            selected_executor = executor if execution_mode == "specified" else None
            operation = run_in_thread_pool(selected_executor, run_waiting_operation)
        operation_task = asyncio.create_task(operation)

        # 在线程运行期间取消任务，检查任务仍在等待。
        try:
            await asyncio.wait_for(operation_started.wait(), timeout=5)
            operation_task.cancel()
            await asyncio.sleep(0)
            assert not operation_task.done()
            assert not operation_finished.is_set()
        finally:
            operation_release.set()

        # 释放线程后检查取消异常和线程结束状态。
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(operation_task, timeout=5)
        assert operation_finished.is_set()
