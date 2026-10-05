"""提供共享测量记录服务的查询、统计和人工复核接口。"""

import asyncio
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from pydantic import JsonValue

from src.api.models import ApiResult, ReviewInput
from src.api.responses import make_response
from src.result import Result
from src.service.measurement_record_service import (
    MeasurementRecordServiceError,
    MeasurementReviewAlreadyCompletedError,
)


def create_measurement_record_router() -> APIRouter:
    """创建复用应用共享服务的测量记录查询、统计和人工复核接口。

    Args:
        无外部参数。

    Returns:
        APIRouter()  # 已登记测量记录查询、统计和人工复核接口
    """
    router = APIRouter()

    # 查询测量记录并处理人工复核。
    @router.get("/records", response_model=ApiResult[JsonValue], name="list_records")
    async def list_measurement_records(
        request: Request,
        review_status: Literal["normal", "pending", "reviewed"] | None = None,
        machine_id: str | None = None,
        page: Annotated[int, Query(ge=1, le=1_000_000_000)] = 1,
        page_size: Annotated[int, Query(ge=1, le=200)] = 20,
        start_date: date | None = None,
        end_date: date | None = None,
        text_query: Annotated[str | None, Query(max_length=500)] = None,
        text_match_mode: Literal["contains", "exact"] = "contains",
        text_length: int | None = None,
    ):
        """按原有业务规则分页筛选历史和图片管理记录。

        Args:
            request: 当前已认证请求。
            review_status: 复核状态。
            machine_id: 机器编号。
            page: 页码。
            page_size: 每页条数，上限 200。
            start_date: 本地开始日期。
            end_date: 本地结束日期。
            text_query: 文字查询内容。
            text_match_mode: 包含或精确匹配。
            text_length: 完整行的位数限制。

        Returns:
            ApiResult(...)  # data 包含 records、page、page_size、total 和 total_pages
        """
        # 保留结束日期边界的原有错误响应。
        if end_date == date.max:
            return make_response(Result.error("结束日期不能晚于 9999-12-30。"), 422)

        # 在线程中查询记录，文字标准化继续由服务完成。
        try:
            record_page = await asyncio.to_thread(
                request.app.state.measurement_record_service.list_records,
                review_status,
                machine_id,
                page,
                page_size,
                start_date,
                end_date,
                text_query=text_query,
                text_match_mode=text_match_mode,
                text_length=text_length,
            )
            return make_response(Result.ok(record_page))
        except MeasurementRecordServiceError as error:
            return make_response(Result.error(str(error)))

    @router.get("/records/machines", response_model=ApiResult[JsonValue], name="record_machines")
    async def list_record_machines(request: Request):
        """读取历史记录中的机器选项。

        Args:
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data.machines 为历史机器列表
        """
        # 在线程中查询业务数据，并转换预期服务错误。
        try:
            machine_options = await asyncio.to_thread(request.app.state.measurement_record_service.list_record_machines)
            return make_response(Result.ok(machine_options))
        except MeasurementRecordServiceError as error:
            return make_response(Result.error(str(error)))

    @router.get("/records/summary", response_model=ApiResult[JsonValue], name="record_summary")
    async def get_today_measurement_summary(request: Request):
        """读取今天已入库记录和待复核数量。

        Args:
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data 包含 recognition_count 和 pending_review_count
        """
        # 在线程中查询业务数据，并转换预期服务错误。
        try:
            daily_summary = await asyncio.to_thread(
                request.app.state.measurement_record_service.get_daily_summary,
                date.today(),
            )
            return make_response(Result.ok(daily_summary))
        except MeasurementRecordServiceError as error:
            return make_response(Result.error(str(error)))

    @router.get("/records/{session_id}", response_model=ApiResult[JsonValue], name="record_detail")
    async def get_measurement_record(session_id: str, request: Request):
        """读取指定测量周期的详情。

        Args:
            session_id: 测量周期编号。
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data.record 为业务记录详情
        """
        # 在线程中读取详情，并保留缺失记录的 HTTP 404。
        try:
            record_details = await asyncio.to_thread(
                request.app.state.measurement_record_service.get_record_details,
                session_id,
            )
        except MeasurementRecordServiceError as error:
            return make_response(Result.error(str(error)))
        if record_details["record"] is None:
            return make_response(Result.error("未找到测量记录。"), 404)
        return make_response(Result.ok(record_details))

    @router.post("/records/{session_id}/review", response_model=ApiResult[JsonValue], name="review_record")
    async def complete_measurement_review(session_id: str, review_input: ReviewInput, request: Request):
        """使用原有审计和幂等规则完成人工复核。

        Args:
            session_id: 待复核周期编号。
            review_input: 可选人工修改文字。
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # 重复复核返回 HTTP 409 并保留原业务提示
        """
        # 在线程中保存复核，并保留重复复核的刷新标记。
        try:
            await asyncio.to_thread(
                request.app.state.measurement_record_service.complete_review,
                session_id,
                review_input.edited_text,
            )
            return make_response(Result.ok())
        except MeasurementReviewAlreadyCompletedError as error:
            return make_response(Result.error(str(error), data=True), 409)
        except MeasurementRecordServiceError as error:
            return make_response(Result.error(str(error)), 409)

    return router
