"""直接验证 ASGI 发送失败时释放文件和 SSE 名额。"""

import asyncio
from io import BytesIO
from unittest.mock import Mock

import pytest
from starlette.requests import ClientDisconnect, Request

from src.api.app import create_app
from src.api.evidence_routes import create_evidence_router
from src.runtime.runtime_host import RuntimeHost
from src.service.evidence_service import EvidenceService


@pytest.mark.parametrize("failure_at", [None, 0, 1, 2])
@pytest.mark.parametrize("failure_type", [OSError, asyncio.CancelledError])
def test_image_file_closes_once_on_response_exit(monkeypatch, failure_at, failure_type):
    """验证响应正常结束或发送失败时只关闭一次原图。

    Args:
        monkeypatch: pytest 提供的属性替换工具。
        failure_at: None 表示正常结束，零为响应头，一和二为前两块正文。
        failure_type: 本次发送抛出的异常类型。

    Returns:
        None  # 发送失败返回前文件已关闭
    """
    # 使用超过两个分块的内存图片替换实际文件读取。
    image_file = BytesIO(b"image" * 30000)
    close_image = Mock(wraps=image_file.close)
    monkeypatch.setattr(image_file, "close", close_image)
    monkeypatch.setattr(EvidenceService, "open_image", Mock(return_value=(image_file, "image.jpg", 150000)))
    router = create_evidence_router(Mock())
    endpoint = next(route.endpoint for route in router.routes if route.name == "read_evidence_image")
    retained = {}

    async def run():
        """在事件循环退出前检查发送失败后的图片句柄。

        Args:
            无外部参数。

        Returns:
            None  # 响应仍被引用时文件已关闭
        """
        # 建立直接调用响应所需的 ASGI 连接。
        scope = {
            "type": "http",
            "asgi": {
                "spec_version": "2.4",
            },
            "headers": [],
        }

        async def receive():
            """提供不含正文的测试请求消息。

            Args:
                无外部参数。

            Returns:
                {
                    "type": "http.request",  # 接收请求消息
                    "body": b"",  # 空请求正文
                }
            """
            return {
                "type": "http.request",
                "body": b"",
            }

        sent_messages = []

        async def send(message):
            """记录发送顺序并在指定消息处抛出异常。

            Args:
                message: 当前待发送的 ASGI 响应消息。

            Returns:
                None  # 非故障消息已记录，故障消息抛出指定异常
            """
            sent_messages.append(message)
            if len(sent_messages) - 1 == failure_at:
                raise failure_type()

        # 保留路由返回的响应，并触发指定发送故障。
        response = endpoint("cycle", "image", Request(scope, receive))
        retained["response"] = response
        expected = ClientDisconnect if failure_type is OSError else asyncio.CancelledError
        if failure_at is None:
            await response(scope, receive, send)
        else:
            with pytest.raises(expected):
                await response(scope, receive, send)

        # 在响应仍被引用且事件循环仍运行时检查关闭结果。
        assert image_file.closed, "原图文件必须在响应失败返回前关闭，不能等待垃圾回收"

    try:
        asyncio.run(run())
        close_image.assert_called_once_with()
    finally:
        # 断言失败时也释放测试自身持有的文件。
        image_file.close()


@pytest.mark.parametrize("failure_at", [None, 0, 1, 2])
@pytest.mark.parametrize("failure_type", [OSError, asyncio.CancelledError])
def test_sse_subscription_released_once_on_response_exit(
    tmp_path,
    failure_at,
    failure_type,
):
    """验证响应正常结束或发送失败时只释放一次 SSE 名额。

    Args:
        tmp_path: pytest 临时目录。
        failure_at: None 表示正常结束，零为响应头，一和二为前两块正文。
        failure_type: 本次发送抛出的异常类型。

    Returns:
        None  # 发送失败返回前订阅已移除
    """
    # 创建未启动设备的宿主，并直接取得 SSE 路由。
    host = RuntimeHost(tmp_path, lambda: {
        "machines": [],
    })
    host.unsubscribe = Mock(wraps=host.unsubscribe)
    application = create_app(tmp_path, runtime_host=host)
    application.state.runtime_host = host
    endpoint = next(route.endpoint for route in application.routes if getattr(route, "name", None) == "events")
    retained = {}

    async def run():
        """在事件循环退出前检查发送失败后的 SSE 订阅。

        Args:
            无外部参数。

        Returns:
            None  # 响应仍被引用时订阅已移除
        """
        # 建立包含测试应用的 ASGI 连接。
        scope = {
            "type": "http",
            "app": application,
            "asgi": {
                "spec_version": "2.4",
            },
            "headers": [],
        }

        async def receive():
            """提供尚未断开的空请求消息。

            Args:
                无外部参数。

            Returns:
                {
                    "type": "http.request",  # 接收请求消息
                    "body": b"",  # 空请求正文
                }
            """
            return {
                "type": "http.request",
                "body": b"",
            }

        sent_messages = []

        async def send(message):
            """记录 SSE 响应发送顺序并触发指定故障。

            Args:
                message: 当前待发送的 ASGI 响应消息。

            Returns:
                None  # 非故障消息已记录，故障消息抛出指定异常
            """
            sent_messages.append(message)
            if len(sent_messages) - 1 == failure_at:
                raise failure_type()

        # 保留响应，并准备初始快照之外的第二帧。
        response = await endpoint(Request(scope, receive))
        retained["response"] = response
        assert len(host.clients) == 1
        host.publish_snapshot()
        if failure_at is None:
            for subscriber_queue in host.clients:
                subscriber_queue.put_nowait(None)

        # 触发发送故障，并在事件循环退出前检查订阅名额。
        expected = ClientDisconnect if failure_type is OSError else asyncio.CancelledError
        if failure_at is None:
            await response(scope, receive, send)
        else:
            with pytest.raises(expected):
                await response(scope, receive, send)
        assert not host.clients, "SSE 名额必须在响应失败返回前释放，不能等待垃圾回收"

    asyncio.run(run())
    host.unsubscribe.assert_called_once()


def test_failed_sse_requests_do_not_exhaust_client_limit(tmp_path):
    """验证连续失败的响应不会耗尽十六个订阅名额。

    Args:
        tmp_path: pytest 临时目录。

    Returns:
        None  # 第十七次连接仍被接受，全部失败订阅均已释放
    """
    # 创建默认最多十六个客户端的隔离宿主。
    host = RuntimeHost(tmp_path, lambda: {
        "machines": [],
    })
    application = create_app(tmp_path, runtime_host=host)
    application.state.runtime_host = host
    endpoint = next(route.endpoint for route in application.routes if getattr(route, "name", None) == "events")
    retained = []

    async def run():
        """保留全部失败响应并连续请求超过订阅上限的连接。

        Args:
            无外部参数。

        Returns:
            None  # 全部十七次请求均未遗留订阅
        """
        # 建立每次重连共用的测试连接信息。
        scope = {
            "type": "http",
            "app": application,
            "asgi": {
                "spec_version": "2.4",
            },
            "headers": [],
        }

        async def receive():
            """提供不含正文的测试请求消息。

            Args:
                无外部参数。

            Returns:
                {
                    "type": "http.request",  # 接收请求消息
                    "body": b"",  # 空请求正文
                }
            """
            return {
                "type": "http.request",
                "body": b"",
            }

        async def send(message):
            """在首条响应消息处模拟客户端断连。

            Args:
                message: 当前待发送的 ASGI 响应消息。

            Returns:
                None  # 不会正常返回，始终抛出断连错误
            """
            raise OSError("disconnected")

        # 每次都保留响应，连续触发十七次发送失败。
        for _ in range(17):
            response = await endpoint(Request(scope, receive))
            retained.append(response)
            assert response.status_code == 200, "失败请求不能占用下一次重连所需的名额"
            with pytest.raises(ClientDisconnect):
                await response(scope, receive, send)

        # 检查全部响应仍被引用时没有残留订阅。
        assert not host.clients

    asyncio.run(run())


@pytest.mark.parametrize("resource", ["image", "sse"])
@pytest.mark.parametrize("failure_message", ["http.response.start", "http.response.body"])
@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
def test_external_task_cancellation_releases_resource(tmp_path, monkeypatch, resource, failure_message, spec_version):
    """验证真实任务取消在新旧 ASGI 路径都同步释放资源。

    Args:
        tmp_path: pytest 临时目录。
        monkeypatch: pytest 提供的属性替换工具。
        resource: 需要核对释放结果的文件或 SSE 订阅。
        failure_message: 暂停发送并执行取消的 ASGI 消息类型。
        spec_version: 本次模拟的 ASGI HTTP 规范版本。

    Returns:
        None  # 被取消的响应退出前已关闭文件或移除订阅
    """
    # 为原图路径提供独立的内存文件。
    image_file = BytesIO(b"test image")
    monkeypatch.setattr(EvidenceService, "open_image", Mock(return_value=(image_file, "image.jpg", 10)))

    # 为 SSE 路径创建未启动设备的宿主。
    host = RuntimeHost(tmp_path, lambda: {
        "machines": [],
    })
    application = create_app(tmp_path, runtime_host=host)
    application.state.runtime_host = host
    retained = {}

    async def run():
        """在发送暂停时取消响应任务，并立即检查资源释放。

        Args:
            无外部参数。

        Returns:
            None  # 任务已报告取消，响应资源已释放
        """
        # 使用指定 ASGI 规范版本，并记录发送暂停时点。
        scope = {
            "type": "http",
            "app": application,
            "asgi": {
                "spec_version": spec_version,
            },
            "headers": [],
        }
        blocked = asyncio.Event()

        async def receive():
            """等待接收任务被取消，不主动报告客户端断连。

            Args:
                无外部参数。

            Returns:
                None  # 接收等待结束于任务取消
            """
            await asyncio.Event().wait()

        async def send(message):
            """在指定响应消息处通知测试并暂停发送。

            Args:
                message: 当前待发送的 ASGI 响应消息。

            Returns:
                None  # 非目标消息完成发送，目标消息等待任务取消
            """
            if message["type"] == failure_message:
                blocked.set()
                await asyncio.Event().wait()

        # 调用实际路由取得预先持有文件或订阅的响应。
        request = Request(scope, receive)
        if resource == "sse":
            endpoint = next(route.endpoint for route in application.routes if getattr(route, "name", None) == "events")
            response = await endpoint(request)
        else:
            router = create_evidence_router(Mock())
            endpoint = next(route.endpoint for route in router.routes if route.name == "read_evidence_image")
            response = endpoint("cycle", "image", request)

        # 保留响应，并在指定消息开始发送后取消任务。
        retained["response"] = response
        task = asyncio.create_task(response(scope, receive, send))
        await asyncio.wait_for(blocked.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # 在事件循环退出前检查对应资源的释放结果。
        if resource == "image":
            assert image_file.closed
        else:
            assert not host.clients

    try:
        asyncio.run(run())
    finally:
        # 断言失败时也释放测试自身持有的文件。
        image_file.close()
