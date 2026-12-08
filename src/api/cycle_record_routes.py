"""提供共享周期记录服务的查询、统计和人工复核接口。"""

import asyncio
import json
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from pydantic import JsonValue

from src.api.models import ApiResult, FrequencyInput, RecordEditInput, RecordPageData, ReviewInput
from src.api.responses import make_response
from src.result import Result
from src.service.cycle_record_service import OverviewPeriod


async def read_frequency_text(request: Request, frequency_input: FrequencyInput) -> str:
    """读取提交的频率原文，保留 JSON 数字的小数位和指数写法。

    Args:
        request: 当前 HTTP 请求。
        frequency_input: 含有频率字段的已校验请求。

    Returns:
        待校验的十进制文本，显式空值返回空字符串。
    """
    value = frequency_input.reviewed_frequency_hz
    if value is None:
        return ""
    if isinstance(value, str):
        return value

    # 数字按原始 JSON 字面量校验，保留末尾的零。
    fields = json.loads(await request.body(), parse_int=str, parse_float=str, parse_constant=str)
    return fields["reviewed_frequency_hz"]


def create_cycle_record_router() -> APIRouter:
    """创建复用应用共享服务的周期记录查询、统计和人工复核接口。

    Args:
        无外部参数。

    Returns:
        APIRouter()  # 已登记周期记录查询、统计和人工复核接口
    """
    router = APIRouter()

    @router.get("/overview", response_model=ApiResult[JsonValue], name="get_overview")
    async def get_overview(request: Request, period: OverviewPeriod = "today"):
        """查询当前三个物理工位的检测数量、趋势和末条记录。

        Args:
            request: 当前已认证请求。
            period: today、week 或 month。

        Returns:
            同一统计时刻的分机与全线总览。
        """
        summary = await asyncio.to_thread(request.app.state.cycle_record_service.get_overview_summary, period)
        return make_response(Result.ok(summary))

    @router.get("/records", response_model=ApiResult[RecordPageData], name="list_records")
    async def list_cycle_records(
        request: Request,
        review_status: Literal["normal", "pending", "reviewed"] | None = None,
        machine_id: str | None = None,
        page: Annotated[int, Query(ge=1, le=1_000_000_000)] = 1,
        page_size: Annotated[int, Query(ge=1, le=200)] = 20,
        start_date: date | None = None,
        end_date: date | None = None,
        text_query: Annotated[str | None, Query(max_length=500)] = None,
        text_length: Literal["long", "8", "3", "2"] | None = None,
        additional_text_conditions: Annotated[str | None, Query(max_length=10_000)] = None,
        include_backup_text: bool = False,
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
            text_query: 在一行有效文字中查找的片段。
            text_length: long、8、3、2 表示业务类别。
            additional_text_conditions: JSON 格式的附加文字条件数组。
            include_backup_text: 同时匹配有效的 OCR 备用文字。

        Returns:
            可读月份的分页记录、总数和未能查询的月份。仅靠备用字满足条件时，matched_backup_lines 列出命中的备用字。
        """
        # 在线程中查询记录。
        record_page = await asyncio.to_thread(
            request.app.state.cycle_record_service.list_records,
            review_status,
            machine_id,
            page,
            page_size,
            start_date,
            end_date,
            text_query=text_query,
            text_length=text_length,
            additional_text_conditions=additional_text_conditions,
            include_backup_text=include_backup_text,
        )
        return make_response(Result.ok(record_page))

    @router.get("/records/machines", response_model=ApiResult[JsonValue], name="record_machines")
    async def list_record_machines(request: Request):
        """读取历史记录中的机器选项。

        Args:
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data.machines 为历史机器列表
        """
        machine_options = await asyncio.to_thread(request.app.state.cycle_record_service.list_record_machines)
        return make_response(Result.ok(machine_options))

    @router.get("/records/summary", response_model=ApiResult[JsonValue], name="record_summary")
    async def get_today_cycle_summary(request: Request):
        """读取今天已入库记录和待复核数量。

        Args:
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data 包含 recognition_count 和 pending_review_count
        """
        daily_summary = await asyncio.to_thread(request.app.state.cycle_record_service.get_daily_summary, date.today())
        return make_response(Result.ok(daily_summary))

    @router.get("/records/{cycle_id}", response_model=ApiResult[JsonValue], name="record_detail")
    async def get_cycle_record(cycle_id: str, request: Request):
        """读取指定周期的详情。

        Args:
            cycle_id: 周期编号。
            request: 当前已认证请求。

        Returns:
            data.record 为业务记录详情，backup_lines 按票序列出仍然有效的备用文字。
        """
        record_details = await asyncio.to_thread(request.app.state.cycle_record_service.get_record_details, cycle_id)
        return make_response(Result.ok(record_details))

    @router.post("/records/{cycle_id}/review", response_model=ApiResult[JsonValue], name="review_record")
    async def complete_cycle_review(cycle_id: str, review_input: ReviewInput, request: Request):
        """保存人工复核结果、留存清单并清理未选证据。

        Args:
            cycle_id: 待复核周期编号。
            review_input: 人工文字、可选频率修订和留存图片编号。
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data 包含清理结果，重复复核返回 HTTP 409
        """
        # 转换人工分类文字，保留未提交分类文字的状态。
        reviewed_items = None
        if review_input.reviewed_items is not None:
            reviewed_items = [item.model_dump() for item in review_input.reviewed_items]

        # 旧版请求省略频率字段时保留原始读数。
        frequency_text = None
        if "reviewed_frequency_hz" in review_input.model_fields_set:
            frequency_text = await read_frequency_text(request, review_input)

        # 在线程中保存复核。
        result = await asyncio.to_thread(
            request.app.state.cycle_record_service.complete_review,
            cycle_id,
            review_input.edited_text,
            review_input.selected_image_ids,
            reviewed_items=reviewed_items,
            frequency_text=frequency_text,
            review_baseline=review_input.review_baseline,
        )
        return make_response(Result.ok(result))

    @router.put("/records/{cycle_id}", response_model=ApiResult[JsonValue], name="update_record")
    async def update_cycle_record(cycle_id: str, edit_input: RecordEditInput, request: Request):
        """事后修改正常或已复核记录的文字和频率，不改动状态和证据图片。

        Args:
            cycle_id: 周期编号。
            edit_input: 人工分类文字或频率修订内容。
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data.record 为更新后的周期详情
        """
        # 转换人工分类文字，省略时保持原文字。
        reviewed_items = None
        if edit_input.reviewed_items is not None:
            reviewed_items = [item.model_dump() for item in edit_input.reviewed_items]

        # 省略频率字段时保留原有频率。
        frequency_text = None
        if "reviewed_frequency_hz" in edit_input.model_fields_set:
            frequency_text = await read_frequency_text(request, edit_input)

        # 在线程中执行统一写锁更新。
        result = await asyncio.to_thread(
            request.app.state.cycle_record_service.update_record,
            cycle_id,
            reviewed_items=reviewed_items,
            frequency_text=frequency_text,
        )
        return make_response(Result.ok(result))

    @router.put("/records/{cycle_id}/frequency", response_model=ApiResult[JsonValue])
    async def update_cycle_frequency(cycle_id: str, frequency_input: FrequencyInput, request: Request):
        """单独修改正常或已复核记录的频率。

        Args:
            cycle_id: 周期编号。
            frequency_input: 本次保存的频率，空值表示清空。
            request: 当前已认证请求。

        Returns:
            包含生效频率的统一响应。
        """
        frequency_text = await read_frequency_text(request, frequency_input)
        service = request.app.state.cycle_record_service
        result = await asyncio.to_thread(service.update_frequency, cycle_id, frequency_text)
        return make_response(Result.ok(result))

    @router.post("/records/{cycle_id}/review/cleanup", response_model=ApiResult[JsonValue], name="retry_review_cleanup")
    async def retry_review_cleanup(cycle_id: str, request: Request):
        """按已保存留存清单重试清理未选证据图片。

        Args:
            cycle_id: 已完成复核的周期编号。
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data 包含本次清理结果
        """
        result = await asyncio.to_thread(request.app.state.cycle_record_service.retry_evidence_cleanup, cycle_id)
        return make_response(Result.ok(result))

    return router
