"""提供模型预审启停和人工批量确认接口。"""

import asyncio

from fastapi import APIRouter, Request
from pydantic import JsonValue

from src.api.models import (
    ApiResult, ModelReviewConfirmationInput, ModelReviewCyclesInput, RuntimeConflict, RuntimeSnapshot,
    StopModelReviewInput,
)
from src.api.responses import make_response, make_runtime_response
from src.async_utils import run_blocking_operation
from src.result import Result


def create_model_review_router() -> APIRouter:
    """登记共享模型预审服务的命令接口。"""
    router = APIRouter(prefix="/model-review")

    @router.post("/start", response_model=ApiResult[RuntimeSnapshot | RuntimeConflict])
    async def start_model_review(review_input: ModelReviewCyclesInput, request: Request):
        """受理当前页模型预审，监测占用资源时返回互斥原因。"""
        result = await request.app.state.runtime_host.start_model_review(review_input.cycle_ids)
        return make_runtime_response(result, 409)

    @router.post("/stop", response_model=ApiResult[RuntimeSnapshot])
    async def stop_model_review(stop_input: StopModelReviewInput, request: Request):
        """请求停止指定任务，最终状态通过状态快照确认。"""
        result = await request.app.state.runtime_host.stop_model_review(stop_input.job_id)
        return make_runtime_response(result, 409)

    @router.post("/confirmation-preview", response_model=ApiResult[JsonValue])
    async def preview_model_review(review_input: ModelReviewCyclesInput, request: Request):
        """汇总本次人工确认的建议版本、预计留图和缺项。"""
        service = request.app.state.model_review_service
        preview = await asyncio.to_thread(service.confirmation_preview, review_input.cycle_ids)
        return make_response(Result.ok(preview))

    @router.post("/confirm", response_model=ApiResult[JsonValue])
    async def confirm_model_review(review_input: ModelReviewConfirmationInput, request: Request):
        """在同一建议版本下逐条结案，等待本次授权的清理完成。"""
        service = request.app.state.model_review_service
        host = request.app.state.runtime_host
        entries = [entry.model_dump() for entry in review_input.entries]
        loop = asyncio.get_running_loop()

        def confirm_entries() -> dict:
            """批量写入后发布变更，断连也会完成本次授权的操作。"""
            result = service.confirm(entries)
            if any(entry["status"] == "succeeded" for entry in result["entries"]):
                loop.call_soon_threadsafe(host.publish_model_review_change)
            return result

        result = await run_blocking_operation(confirm_entries)
        return make_response(Result.ok(result))

    return router
