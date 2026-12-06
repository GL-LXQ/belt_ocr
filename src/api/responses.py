"""将业务结果转换为统一 HTTP 响应。"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from inspect import isawaitable
import logging

from anyio import CancelScope
from fastapi.encoders import jsonable_encoder
from pydantic import JsonValue
from starlette.responses import ContentStream, JSONResponse, StreamingResponse
from starlette.types import Receive, Scope, Send

from src.api.models import ApiResult, RuntimeConflict, RuntimeSnapshot
from src.result import Result


logger = logging.getLogger(__name__)


def make_response(result: Result, failure_status: int = 400) -> JSONResponse:
    """把业务结果严格转换为 JSON 响应。

    Args:
        result: 业务操作返回的纯数据结果。
        failure_status: 业务失败时使用的 HTTP 状态码。

    Returns:
        JSONResponse(...)  # 包含 success、data 和 message 的统一响应
    """
    content = ApiResult[JsonValue].model_validate(jsonable_encoder(result)).model_dump(mode="json")
    return JSONResponse(content, status_code=200 if result.success else failure_status)


def make_runtime_response(result: Result, failure_status: int = 400) -> JSONResponse:
    """按成功快照或结构化互斥冲突序列化运行命令结果。"""
    content = ApiResult[RuntimeSnapshot | RuntimeConflict].model_validate(
        jsonable_encoder(result),
    ).model_dump(mode="json")
    return JSONResponse(content, status_code=200 if result.success else failure_status)


class ResourceStreamingResponse(StreamingResponse):
    """在响应退出时释放预先取得的文件或订阅资源。"""

    def __init__(
        self,
        content: ContentStream,
        release: Callable[[], None | Awaitable[None]],
        media_type: str,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        """保存流式响应及资源释放入口。

        Args:
            content: 按块提供的响应内容。
            release: 可重复调用、返回 None 或可等待结果的资源释放函数。
            media_type: 响应媒体类型。
            headers: 响应附加头字段。

        Returns:
            None  # 响应已建立，尚未开始发送
        """
        super().__init__(content, media_type=media_type, headers=headers)
        self.release = release

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """发送响应，并在完成、断连或取消后等待资源释放。

        Args:
            scope: 当前 ASGI 连接信息。
            receive: 当前连接的消息接收函数。
            send: 当前连接的消息发送函数。

        Returns:
            None  # 响应退出时资源已释放
        """
        # 记录响应首因，清理失败时保留原异常。
        response_error = None
        try:
            await super().__call__(scope, receive, send)
        except BaseException as error:
            response_error = error
            raise
        finally:
            # 同步回调原地执行，可等待回调完成后再退出。
            try:
                release_result = self.release()
                if isawaitable(release_result):
                    with CancelScope(shield=True):
                        await release_result
            except asyncio.CancelledError:
                if response_error is None:
                    raise
            except Exception:
                if response_error is None:
                    raise
                logger.exception("流式响应资源释放失败")
