"""提供共享机器服务的查询及受运行保护的配置写入接口。"""

import asyncio
from functools import partial
from typing import Annotated

from fastapi import APIRouter, Path as ApiPath, Request
from pydantic import JsonValue

from src.api.models import ApiResult, FrameRateScheduleInput, MachineInput
from src.api.responses import make_response
from src.result import Result
from src.service.machine_service import MachineService
from src.exceptions import MachineDuplicateFieldError, MachineRequiredFieldError, MachineServiceError


def save_machine_configuration(
    machine_service: MachineService,
    machine_input: MachineInput,
    machine_id: int | None = None,
) -> Result:
    """在受保护的同步操作中调用机器保存服务并转换业务结果。

    Args:
        machine_service: 应用共享的机器服务。
        machine_input: 本次提交的完整机器字段。
        machine_id: 修改时的机器编号，新增时为 None。

    Returns:
        Result(
            success=True,  # 机器已保存
            data={
                "machine_id": 1,  # 保存的机器编号
            },
            message="",  # 操作提示
        )
    """
    # 将完整机器字段传给对应的保存入口。
    try:
        if machine_id is None:
            machine_data = machine_service.create_machine(
                machine_input.machine_name,
                machine_input.camera_serial,
                machine_input.frequency_meter_serial,
                machine_input.enabled,
                machine_input.remark,
            )
        else:
            machine_data = machine_service.update_machine(
                machine_id,
                machine_input.machine_name,
                machine_input.camera_serial,
                machine_input.frequency_meter_serial,
                machine_input.enabled,
                machine_input.remark,
            )
        return Result.ok(machine_data)
    except (MachineRequiredFieldError, MachineDuplicateFieldError) as error:
        return Result.error(str(error), data={"field": error.field})
    except MachineServiceError as error:
        return Result.error(str(error))


def create_machine_router() -> APIRouter:
    """创建复用应用共享服务的机器查询和配置写入接口。

    Args:
        无外部参数。

    Returns:
        APIRouter()  # 已登记机器查询和配置写入接口
    """
    router = APIRouter()

    @router.get("/machines/{machine_id}/frame-rate-schedule", response_model=ApiResult[JsonValue])
    async def get_frame_rate_schedule(machine_id: Annotated[int, ApiPath(ge=1, le=2**63 - 1)], request: Request):
        """读取单台机器的帧率时间表。

        Args:
            machine_id: 机器编号。
            request: 当前已认证请求。

        Returns:
            机器身份和时间表，未配置时 schedule 为空。
        """
        try:
            data = await asyncio.to_thread(request.app.state.machine_service.get_frame_rate_schedule, machine_id)
            return make_response(Result.ok(data))
        except MachineServiceError as error:
            return make_response(Result.error(str(error)))

    @router.put("/machines/{machine_id}/frame-rate-schedule", response_model=ApiResult[JsonValue])
    async def save_frame_rate_schedule(
        machine_id: Annotated[int, ApiPath(ge=1, le=2**63 - 1)],
        schedule_input: FrameRateScheduleInput,
        request: Request,
    ):
        """允许监测期间保存时间表，下一轮采集读取新配置。

        Args:
            machine_id: 机器编号。
            schedule_input: 完整时间表。
            request: 当前已认证请求。

        Returns:
            已保存的时间表；非法输入保留原配置。
        """
        try:
            data = await asyncio.to_thread(
                request.app.state.machine_service.save_frame_rate_schedule,
                machine_id,
                schedule_input.schedule,
            )
            return make_response(Result.ok(data))
        except MachineServiceError as error:
            return make_response(Result.error(str(error)))

    # 管理机器配置，写入统一交给运行宿主保护。
    @router.get("/machines", response_model=ApiResult[JsonValue])
    async def list_machines(request: Request):
        """列出所有未删除的机器配置。

        Args:
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data.machines 为机器配置列表
        """
        # 在线程中查询业务数据，并转换预期服务错误。
        try:
            machine_data = await asyncio.to_thread(request.app.state.machine_service.list_machines)
            return make_response(Result.ok(machine_data))
        except MachineServiceError as error:
            return make_response(Result.error(str(error)))

    @router.post("/machines", response_model=ApiResult[JsonValue])
    async def create_machine(machine_input: MachineInput, request: Request):
        """在监测完全停止时新增机器。

        Args:
            machine_input: 机器配置字段。
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data.machine_id 为新机器编号
        """
        # 将字段清理、校验和写入一并交给宿主保护。
        machine_write = partial(save_machine_configuration, request.app.state.machine_service, machine_input)
        return make_response(await request.app.state.runtime_host.run_mutation(machine_write), 409)

    @router.put("/machines/{machine_id}", response_model=ApiResult[JsonValue])
    async def update_machine(
        machine_id: Annotated[int, ApiPath(ge=1, le=2**63 - 1)],
        machine_input: MachineInput,
        request: Request,
    ):
        """在监测完全停止时修改机器。

        Args:
            machine_id: 待修改机器主键。
            machine_input: 完整机器配置字段。
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data.machine_id 为已修改机器编号
        """
        # 将字段清理、校验和写入一并交给宿主保护。
        machine_write = partial(
            save_machine_configuration,
            request.app.state.machine_service,
            machine_input,
            machine_id,
        )
        return make_response(await request.app.state.runtime_host.run_mutation(machine_write), 409)

    @router.delete("/machines/{machine_id}", response_model=ApiResult[JsonValue])
    async def delete_machine(machine_id: Annotated[int, ApiPath(ge=1, le=2**63 - 1)], request: Request):
        """在监测完全停止时软删除机器。

        Args:
            machine_id: 待删除机器主键。
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # 成功时 data=None
        """
        def delete_machine_record() -> Result:
            """在宿主保护内删除机器并转换业务错误。

            Args:
                无外部参数，使用请求中的机器编号和共享服务。

            Returns:
                Result(
                    success=True,  # 删除成功
                    data=None,  # 无附加数据
                    message="",  # 操作提示
                )
            """
            try:
                request.app.state.machine_service.delete_machine(machine_id)
                return Result.ok()
            except MachineServiceError as error:
                return Result.error(str(error))

        return make_response(await request.app.state.runtime_host.run_mutation(delete_machine_record), 409)

    return router
