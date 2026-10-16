"""提供共享异常事件服务的查询和人工处理接口。"""

import asyncio
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Path as ApiPath, Query, Request
from pydantic import JsonValue

from src.enums import AbnormalHandlingStatus
from src.api.models import AbnormalHandlingInput, ApiResult
from src.api.responses import make_response
from src.result import Result
from src.exceptions import AbnormalEventServiceError


def create_abnormal_event_router() -> APIRouter:
    """创建复用应用共享服务的异常事件查询和人工处理接口。

    Args:
        无外部参数。

    Returns:
        APIRouter()  # 已登记异常事件查询和人工处理接口
    """
    router = APIRouter()

    @router.get(
        "/abnormal-events", response_model=ApiResult[JsonValue], name="abnormal_events"
    )
    async def list_abnormal_events(
        request: Request,
        machine_id: str | None = None,
        system_only: bool = False,
        cycle_id: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        handling_status: AbnormalHandlingStatus | None = None,
        page: Annotated[int, Query(ge=1, le=1_000_000_000)] = 1,
        page_size: Annotated[int, Query(ge=1, le=200)] = 20,
        after_event_id: Annotated[int | None, Query(ge=0, le=2**63 - 1)] = None,
    ):
        """按机器、周期和日期筛选异常事件。

        Args:
            request: 当前已认证请求。
            machine_id: 可选机器编号。
            system_only: 是否只查询系统级异常，不能同时指定有效机器编号。
            cycle_id: 可选完整周期编号。
            start_date: 本地开始日期。
            end_date: 本地结束日期。
            handling_status: pending 表示待处理，handled 表示已处理，省略时查询全部。
            page: 当前页码。
            page_size: 每页条数，上限 200。
            after_event_id: 提醒已同步的编号，返回全库最新编号及后续待处理记录存在性。

        Returns:
            ApiResult(...)  # data.events 为异常事件列表
        """
        # 拒绝同时指定系统级异常和有效机器编号。
        if system_only and machine_id and machine_id.strip():
            return make_response(Result.error("系统级异常不能同时指定机器编号。"), 422)

        # 拒绝无法再增加一天作为查询上界的结束日期。
        if end_date == date.max:
            return make_response(Result.error("结束日期不能晚于 9999-12-30。"), 422)

        # 在线程中查询异常事件并转换业务错误。
        try:
            event_page = await asyncio.to_thread(
                request.app.state.abnormal_event_service.list_events,
                machine_id,
                cycle_id,
                start_date=start_date,
                end_date=end_date,
                handling_status=handling_status,
                system_only=system_only,
                page=page,
                page_size=page_size,
                after_event_id=after_event_id,
            )
            return make_response(Result.ok(event_page))
        except AbnormalEventServiceError as error:
            return make_response(Result.error(str(error)))

    @router.get(
        "/abnormal-events/machines",
        response_model=ApiResult[JsonValue],
        name="abnormal_machines",
    )
    async def list_abnormal_event_machine_ids(request: Request):
        """读取异常事件关联的机器编号。

        Args:
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data.machine_ids 为机器编号列表
        """
        # 在线程中查询业务数据，并转换预期服务错误。
        try:
            machine_options = await asyncio.to_thread(
                request.app.state.abnormal_event_service.list_machine_ids
            )
            return make_response(Result.ok(machine_options))
        except AbnormalEventServiceError as error:
            return make_response(Result.error(str(error)))

    @router.get(
        "/abnormal-events/{event_id}",
        response_model=ApiResult[JsonValue],
        name="abnormal_detail",
    )
    async def get_abnormal_event(
        event_id: Annotated[int, ApiPath(ge=1, le=2**63 - 1)], request: Request
    ):
        """读取异常事件详情。

        Args:
            event_id: 异常事件主键。
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data.event 为原始异常详情
        """
        # 在线程中读取异常详情。
        try:
            event_details = await asyncio.to_thread(
                request.app.state.abnormal_event_service.get_event, event_id
            )
        except AbnormalEventServiceError as error:
            return make_response(Result.error(str(error)))
        # 查询不到记录时返回 HTTP 404。
        if event_details["event"] is None:
            return make_response(Result.error("未找到异常事件。"), 404)
        return make_response(Result.ok(event_details))

    @router.put(
        "/abnormal-events/{event_id}/handling",
        response_model=ApiResult[JsonValue],
        name="set_abnormal_handling",
    )
    async def set_abnormal_event_handling(
        event_id: Annotated[int, ApiPath(ge=1, le=2**63 - 1)],
        handling_input: AbnormalHandlingInput,
        request: Request,
    ):
        """保存人工处理标记，不改变监测运行状态。

        Args:
            event_id: 异常事件主键。
            handling_input: 待处理或已处理的明确目标状态。
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data.event 为保存后的异常事件，不存在时返回 HTTP 404
        """
        # 在线程中保存异常的人工处理标记。
        try:
            updated_event = await asyncio.to_thread(
                request.app.state.abnormal_event_service.set_handling_status,
                event_id,
                handling_input.handling_status,
            )
        except AbnormalEventServiceError as error:
            return make_response(Result.error(str(error)))
        # 保存时记录已不存在则返回 HTTP 404。
        if updated_event["event"] is None:
            return make_response(Result.error("未找到异常事件。"), 404)
        return make_response(Result.ok(updated_event))

    return router
