"""验证阻塞图片读取后的关闭归属及流式响应首因保留。"""

import asyncio
from io import BufferedReader, FileIO
import os
from threading import Event, Thread, get_ident
from unittest.mock import Mock

import anyio
import pytest
from starlette.requests import Request

from src.api.app import create_app
from src.api.evidence_routes import create_evidence_router
from src.api.responses import ResourceStreamingResponse
from src.async_utils import run_blocking_operation
from src.runtime.runtime_host import RuntimeHost
from src.service.evidence_service import EvidenceService


class PipeReadState:
    """保存原生管道读取和独立释放线程的观察结果。"""

    def __init__(self, close_error=None):
        """建立一次测试使用的管道及关闭状态。

        Args:
            close_error: 原始文件首次关闭后抛出的异常，可为空。

        Returns:
            None  # 管道和独立释放线程已建立
        """
        self.read_entered = Event()
        self.read_returned = Event()
        self.close_entered = Event()
        self.raw_close_entered = Event()
        self.allow_read = Event()
        self.forced_release = False
        self.read_thread = None
        self.close_thread = None
        self.close_error = close_error
        self.read_active = False

        # 写入端只由独立线程写入并关闭。
        reader_fd, self.writer_fd = os.pipe()
        self.image_file = ObservedPipeBuffer(ObservedPipeFile(reader_fd, self))
        self.releaser = Thread(target=self.release_read, name="stream-test-pipe-releaser")
        self.releaser.start()

    def release_read(self):
        """等待事件循环许可，超时后独立释放管道读取。

        Args:
            无。

        Returns:
            None  # 写入端已写入一个字节并关闭
        """
        self.forced_release = not self.allow_read.wait(timeout=5)
        try:
            os.write(self.writer_fd, b"x")
        except BrokenPipeError:
            # 提前失败时读取端可能已由测试清理。
            pass
        finally:
            os.close(self.writer_fd)

    def finish(self):
        """回收测试自身持有的线程和管道。

        Args:
            无。

        Returns:
            None  # 测试持有的管道和线程均已回收
        """
        self.allow_read.set()
        self.releaser.join(timeout=2)
        assert not self.releaser.is_alive()
        try:
            self.image_file.close()
        except RuntimeError as error:
            if error is not self.close_error:
                raise


class ObservedPipeFile(FileIO):
    """保留系统管道读取并记录原始文件关闭。"""

    def __init__(self, descriptor, state):
        """接管管道读取端。

        Args:
            descriptor: 管道读取端文件描述符。
            state: 本次测试的共享状态。

        Returns:
            None  # 可读取的原始文件已建立
        """
        super().__init__(descriptor, mode="rb", closefd=True)
        self.state = state

    def readinto(self, buffer):
        """在系统读取前后记录真实工作线程。

        Args:
            buffer: 缓冲层提供的目标内存。

        Returns:
            1  # 管道释放后先读到一个字节，下一次返回零
        """
        self.state.read_active = True
        self.state.read_thread = get_ident()
        self.state.read_entered.set()
        try:
            return super().readinto(buffer)
        finally:
            self.state.read_active = False
            self.state.read_returned.set()

    def close(self):
        """关闭真实读取端并按需报告清理异常。

        Args:
            无。

        Returns:
            None  # 读取端已关闭，指定的清理异常会继续抛出
        """
        was_closed = self.closed
        self.state.raw_close_entered.set()
        super().close()
        if not was_closed and self.state.close_error is not None:
            raise self.state.close_error


class ObservedPipeBuffer(BufferedReader):
    """使用真实缓冲锁并记录进入关闭的线程。"""

    def close(self):
        """记录首次关闭入口并调用原生缓冲关闭。

        Args:
            无。

        Returns:
            None  # 原生缓冲流已关闭
        """
        if not self.closed:
            self.raw.state.close_thread = get_ident()
            self.raw.state.close_entered.set()
        super().close()


async def wait_thread_event(event):
    """让事件循环继续运行并等待线程事件。

    Args:
        event: 需要观察的线程事件。

    Returns:
        None  # 线程事件已到达，等待超过八秒时抛出异常
    """
    async with asyncio.timeout(8):
        while not event.is_set():
            await asyncio.sleep(0.001)


@pytest.mark.parametrize("fail_close", [False, True])
@pytest.mark.parametrize("repeat_cancel", [False, True])
def test_image_cancel_during_pipe_read_keeps_loop_alive(monkeypatch, fail_close, repeat_cancel):
    """验证原生读取中取消后由工作线程关闭且保留最初取消。

    Args:
        monkeypatch: pytest 属性替换工具。
        fail_close: 是否在实际关闭后报告关闭错误。
        repeat_cancel: 是否在关闭等待中再次取消两次。

    Returns:
        None  # 缓冲锁未阻塞事件循环，退出前文件已关闭且取消首因不变
    """
    close_error = RuntimeError("close failed") if fail_close else None
    state = PipeReadState(close_error)
    monkeypatch.setattr(EvidenceService, "open_image", Mock(return_value=(state.image_file, "image.jpg", 1)))
    router = create_evidence_router(Mock())
    endpoint = next(route.endpoint for route in router.routes if route.name == "read_evidence_image")

    async def run():
        """在真正持有缓冲锁时取消响应并验证关闭等待。

        Args:
            无。

        Returns:
            None  # 主动心跳先于独立兜底释放，全部响应任务已回收
        """
        scope = {
            "type": "http",
            "asgi": {"spec_version": "2.4"},
            "headers": [],
        }

        async def receive():
            """等待测试结束，不主动返回断连。

            Args:
                无。

            Returns:
                None  # 等待结束于测试取消
            """
            await asyncio.Event().wait()

        async def send(message):
            """接受测试响应消息。

            Args:
                message: 当前 ASGI 消息。

            Returns:
                None  # 消息发送已完成
            """
            return None

        response = endpoint("cycle", "image", Request(scope, receive))
        task = asyncio.create_task(response(scope, receive, send))
        retained_iterator = None
        try:
            # readinto 的入口位于 BufferedReader 原生锁保护内。
            await wait_thread_event(state.read_entered)
            retained_iterator = response.body_iterator.ag_frame.f_locals["as_iterator"]
            assert state.read_active
            assert state.read_thread != get_ident()
            task.cancel("first cancellation")

            # 关闭线程到达后，读取端仍未被独立线程释放。
            await wait_thread_event(state.close_entered)
            assert not state.forced_release, "关闭不能阻塞事件循环直到独立兜底释放"
            assert state.close_thread != get_ident(), "文件关闭必须离开事件循环线程"
            assert state.read_active
            assert not state.raw_close_entered.is_set(), "原生缓冲锁应阻止底层提前关闭"
            assert not task.done(), "实际关闭结束前响应必须继续持有清理任务"

            # 真实循环心跳完成后，才允许独立线程解除原始读取。
            for index in range(2):
                await asyncio.sleep(0)
                if repeat_cancel:
                    task.cancel(f"later cancellation {index}")
                await asyncio.sleep(0)
                assert not task.done()
            state.allow_read.set()
            with pytest.raises(asyncio.CancelledError) as caught:
                await task
            assert caught.value.args == ("first cancellation",)
            assert task.cancelled()
            assert task.cancelling() >= (3 if repeat_cancel else 1)
            assert state.image_file.closed
            assert state.read_returned.is_set()
            assert not state.forced_release
        finally:
            # 任一断言失败也解除管道并取走响应任务异常。
            state.allow_read.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if retained_iterator is not None:
                retained_iterator.close()
            await response.body_iterator.aclose()

    try:
        asyncio.run(run())
    finally:
        state.finish()


@pytest.mark.parametrize("failure_at", ["http.response.start", "http.response.body"])
@pytest.mark.parametrize("primary_type", [RuntimeError, asyncio.CancelledError])
@pytest.mark.parametrize("async_release", [False, True])
def test_response_failure_survives_cleanup_failure(failure_at, primary_type, async_release):
    """验证同步和异步清理异常均不替换响应首因。

    Args:
        failure_at: 首次失败的 ASGI 消息类型。
        primary_type: 响应首先抛出的异常类型。
        async_release: 是否通过返回可等待对象释放资源。

    Returns:
        None  # 相同的最初异常对象继续抛出，清理入口仅调用一次
    """
    primary = primary_type("response failed")
    secondary = RuntimeError("cleanup failed")
    release_calls = []

    def release():
        """记录同步清理并报告次要故障。

        Args:
            无。

        Returns:
            None  # 清理故障会继续抛出
        """
        release_calls.append(get_ident())
        raise secondary

    async def run():
        """直接执行响应并检查首个异常对象。

        Args:
            无。

        Returns:
            None  # 同步或异步清理已执行一次且首因未替换
        """
        async def content():
            """提供单块内存响应内容。

            Args:
                无。

            Returns:
                b"image"  # 唯一响应数据块
            """
            yield b"image"

        async def receive():
            """为直接调用提供断连消息。

            Args:
                无。

            Returns:
                dict(type="http.disconnect")  # 断连消息
            """
            return {"type": "http.disconnect"}

        async def send(message):
            """在指定消息处抛出最初异常。

            Args:
                message: 当前 ASGI 消息。

            Returns:
                None  # 非目标消息发送成功
            """
            if message["type"] == failure_at:
                raise primary

        release_callback = (lambda: run_blocking_operation(release)) if async_release else release
        response = ResourceStreamingResponse(content(), release=release_callback, media_type="image/jpeg")
        try:
            with pytest.raises(primary_type) as caught:
                await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
            assert caught.value is primary
            assert len(release_calls) == 1
            assert (release_calls[0] != get_ident()) is async_release
        finally:
            await response.body_iterator.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("async_release", [False, True])
@pytest.mark.parametrize("fail_close", [False, True])
def test_natural_completion_awaits_release_and_exposes_close_failure(async_release, fail_close):
    """验证正常完成等待清理并暴露独立的关闭失败。

    Args:
        async_release: 是否在线程中执行清理。
        fail_close: 清理是否报告异常。

    Returns:
        None  # 清理完成后响应才结束，独立关闭错误未被吞掉
    """
    secondary = RuntimeError("cleanup failed")
    released = []

    def release():
        """记录清理执行并按需报告错误。

        Args:
            无。

        Returns:
            None  # 清理成功或抛出指定关闭错误
        """
        released.append(get_ident())
        if fail_close:
            raise secondary

    async def run():
        """执行自然结束的单块响应。

        Args:
            无。

        Returns:
            None  # 响应正文和清理均已核对
        """
        async def content():
            """提供自然结束的内存数据块。

            Args:
                无。

            Returns:
                b"image"  # 唯一响应数据块
            """
            yield b"image"

        async def receive():
            """提供直接调用所需的断连消息。

            Args:
                无。

            Returns:
                dict(type="http.disconnect")  # 断连消息
            """
            return {"type": "http.disconnect"}

        messages = []
        async def send(message):
            """保存实际发送的消息。

            Args:
                message: 当前 ASGI 消息。

            Returns:
                None  # 消息已保存
            """
            messages.append(message)

        release_callback = (lambda: run_blocking_operation(release)) if async_release else release
        response = ResourceStreamingResponse(content(), release=release_callback, media_type="image/jpeg")
        scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
        if fail_close:
            with pytest.raises(RuntimeError) as caught:
                await response(scope, receive, send)
            assert caught.value is secondary
        else:
            await response(scope, receive, send)
        assert len(released) == 1
        assert (released[0] != get_ident()) is async_release
        assert messages[-1] == {"type": "http.response.body", "body": b"", "more_body": False}

    asyncio.run(run())


def test_sse_release_remains_on_event_loop(tmp_path, monkeypatch):
    """验证真实 SSE 路由仍在事件循环线程移除订阅。

    Args:
        tmp_path: pytest 临时目录。
        monkeypatch: pytest 属性替换工具。

    Returns:
        None  # SSE 订阅已释放，宿主变更未迁移到工作线程
    """
    host = RuntimeHost(tmp_path, lambda: {"machines": []})
    application = create_app(tmp_path, runtime_host=host)
    application.state.runtime_host = host
    endpoint = next(route.endpoint for route in application.routes if getattr(route, "name", None) == "events")
    original_unsubscribe = host.unsubscribe
    release_threads = []

    def unsubscribe(queue):
        """记录实际订阅释放线程。

        Args:
            queue: 需要移除的订阅队列。

        Returns:
            None  # 订阅已移除
        """
        release_threads.append(get_ident())
        original_unsubscribe(queue)

    monkeypatch.setattr(host, "unsubscribe", unsubscribe)

    async def run():
        """在响应头失败时检查同步 SSE 资源释放。

        Args:
            无。

        Returns:
            None  # 首因保留且订阅已在循环线程移除
        """
        scope = {
            "type": "http",
            "app": application,
            "asgi": {"spec_version": "2.4"},
            "headers": [],
        }
        primary = RuntimeError("header failed")

        async def receive():
            """等待接收取消，不报告主动断连。

            Args:
                无。

            Returns:
                None  # 等待结束于取消
            """
            await asyncio.Event().wait()

        async def send(message):
            """使响应头发送失败。

            Args:
                message: 当前 ASGI 消息。

            Returns:
                None  # 始终抛出响应首因
            """
            raise primary

        response = await endpoint(Request(scope, receive))
        assert len(host.clients) == 1
        with pytest.raises(RuntimeError) as caught:
            await response(scope, receive, send)
        assert caught.value is primary
        assert not host.clients
        assert release_threads == [get_ident()]
        await response.body_iterator.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("secondary_type", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("async_release", [False, True])
def test_process_exit_during_release_is_not_suppressed(secondary_type, async_release):
    """验证清理中的进程退出信号不会被响应首因吞掉。

    Args:
        secondary_type: 清理抛出的进程退出异常类型。
        async_release: 是否通过工作线程报告清理异常。

    Returns:
        None  # 进程退出异常对象原样继续抛出
    """
    primary = RuntimeError("response failed")
    secondary = secondary_type("stop process")

    def release():
        """报告需要继续传播的进程退出信号。

        Args:
            无。

        Returns:
            None  # 始终抛出进程退出信号
        """
        raise secondary

    async def run():
        """在响应头失败后检查清理信号的传播。

        Args:
            无。

        Returns:
            None  # 次要进程退出信号未被普通错误处理吞掉
        """
        async def receive():
            """提供直接调用所需的断连消息。

            Args:
                无。

            Returns:
                dict(type="http.disconnect")  # 断连消息
            """
            return {"type": "http.disconnect"}

        async def send(message):
            """报告响应头首因。

            Args:
                message: 当前 ASGI 消息。

            Returns:
                None  # 始终抛出响应首因
            """
            raise primary

        release_callback = (lambda: run_blocking_operation(release)) if async_release else release
        response = ResourceStreamingResponse(iter(()), release=release_callback, media_type="image/jpeg")
        with pytest.raises(secondary_type) as caught:
            await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
        assert caught.value is secondary
        await response.body_iterator.aclose()

    asyncio.run(run())


def test_anyio_cancellation_during_release_keeps_scope_semantics():
    """验证外层 AnyIO 取消在清理期间不变成逸出的裸取消。

    Args:
        无。

    Returns:
        None  # 释放已等待完成，事件循环继续推进，外层取消作用域正常退出
    """
    close_entered = Event()
    release_allowed = Event()
    close_completed = Event()
    forced_release = []

    def release():
        """在工作线程等待测试允许关闭。

        Args:
            无。

        Returns:
            None  # 关闭工作已完成
        """
        close_entered.set()
        forced_release.append(not release_allowed.wait(timeout=5))
        close_completed.set()

    async def run():
        """在关闭期间取消外层作用域并完成循环心跳。

        Args:
            无。

        Returns:
            None  # 清理未提前退出，取消作用域已收束
        """
        async def receive():
            """提供直接调用所需的断连消息。

            Args:
                无。

            Returns:
                dict(type="http.disconnect")  # 断连消息
            """
            return {"type": "http.disconnect"}

        async def send(message):
            """接受自然结束的响应消息。

            Args:
                message: 当前 ASGI 消息。

            Returns:
                None  # 消息已发送
            """
            return None

        scope = anyio.CancelScope()
        heartbeat = []
        async def cancel_during_release():
            """取消关闭中的外层作用域，并在心跳后解除门闩。

            Args:
                无。

            Returns:
                None  # 心跳已完成且关闭门闩已解除
            """
            await wait_thread_event(close_entered)
            scope.cancel()
            for _ in range(3):
                await asyncio.sleep(0)
                heartbeat.append(True)
                assert not close_completed.is_set()
            release_allowed.set()

        controller = asyncio.create_task(cancel_during_release())
        response = ResourceStreamingResponse(
            iter(()),
            release=lambda: run_blocking_operation(release),
            media_type="image/jpeg",
        )
        try:
            with scope:
                await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
            await controller
            assert heartbeat == [True, True, True]
            assert close_completed.is_set()
            assert forced_release == [False]
        finally:
            release_allowed.set()
            await asyncio.gather(controller, return_exceptions=True)
            await response.body_iterator.aclose()

    try:
        asyncio.run(run())
    finally:
        release_allowed.set()
