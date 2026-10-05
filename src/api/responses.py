"""将业务结果转换为统一 HTTP 响应。"""

from fastapi.encoders import jsonable_encoder
from pydantic import JsonValue
from starlette.responses import JSONResponse

from src.api.models import ApiResult
from src.result import Result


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
