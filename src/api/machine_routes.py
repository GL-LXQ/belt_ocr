"""提供共享机器服务的查询及受运行保护的配置写入接口。"""

import asyncio
from functools import partial
from typing import Annotated

from fastapi import APIRouter, Path as ApiPath, Request
from pydantic import JsonValue

from src.api.models import ApiResult, MachineInput, MachineUpdateInput
from src.api.responses import make_response
from src.result import Result
from src.service.machine_service import MachineService
from src.config_util import FREQUENCY_MACHINE_FIELDS, MACHINE_ROI_FIELDS, MOTION_BAND_FIELDS


def save_machine_configuration(
    machine_service: MachineService,
    machine_input: MachineInput,
    machine_id: int | None = None,
) -> Result:
    """在受保护的同步操作中调用机器保存服务。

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
    # 保留未提交与显式空值的区别。
    roi_settings = {
        name: getattr(machine_input, name) for name in MACHINE_ROI_FIELDS if name in machine_input.model_fields_set
    }

    # 单独传递本次提交的位移条带行号。
    motion_settings = machine_input.model_dump(include=set(MOTION_BAND_FIELDS), exclude_unset=True)

    # 仅传递已提交的冷启动字段，修改机台时保留省略的原值。
    cold_start_settings = machine_input.model_dump(
        include={"cold_start_duration_ms", "cold_start_interval_ms"}, exclude_unset=True,
    )

    # 保留每个频率相机字段的提交状态。
    frequency_settings = {
        name: getattr(machine_input, name)
        for name in FREQUENCY_MACHINE_FIELDS
        if name in machine_input.model_fields_set
    }

    # 将机器身份和相机设置交给服务校验。
    if machine_id is None:
        machine_data = machine_service.create_machine(
            machine_input.machine_name,
            machine_input.camera_serial,
            machine_input.frequency_meter_serial,
            machine_input.enabled,
            machine_input.remark,
            di_channel=machine_input.di_channel,
            roi_settings=roi_settings or None,
            motion_settings=motion_settings,
            capture_fps=machine_input.capture_fps,
            frequency_settings=frequency_settings,
            **cold_start_settings,
        )
    else:
        machine_data = machine_service.update_machine(
            machine_id,
            machine_input.machine_name,
            machine_input.camera_serial,
            machine_input.frequency_meter_serial,
            machine_input.enabled,
            machine_input.remark,
            di_channel=machine_input.di_channel,
            roi_settings=roi_settings or None,
            motion_settings=motion_settings,
            capture_fps=machine_input.capture_fps,
            frequency_settings=frequency_settings,
            **cold_start_settings,
        )

    return Result.ok(machine_data)


def create_machine_router() -> APIRouter:
    """创建复用应用共享服务的机器查询和配置写入接口。

    Args:
        无外部参数。

    Returns:
        APIRouter()  # 已登记机器查询和配置写入接口
    """
    router = APIRouter()

    @router.get("/machines/defaults", response_model=ApiResult[JsonValue])
    async def get_machine_defaults(request: Request):
        """读取新建机器的默认相机设置。

        Args:
            request: 当前已认证请求。

        Returns:
            默认区域、位移条带、冷启动参数和频率相机手动曝光。
        """
        defaults = await asyncio.to_thread(request.app.state.machine_service.get_machine_defaults)
        return make_response(Result.ok(defaults))

    # 管理机器配置，写入统一交给运行宿主保护。
    @router.get("/machines", response_model=ApiResult[JsonValue])
    async def list_machines(request: Request):
        """列出所有未删除的机器配置。

        Args:
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data.machines 为机器配置列表
        """
        # 在线程中读取机器列表。
        machine_data = await asyncio.to_thread(request.app.state.machine_service.list_machines)
        return make_response(Result.ok(machine_data))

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
        machine_input: MachineUpdateInput,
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
            """在宿主保护内删除机器。

            Args:
                无外部参数，使用请求中的机器编号和共享服务。

            Returns:
                Result(
                    success=True,  # 删除成功
                    data=None,  # 无附加数据
                    message="",  # 操作提示
                )
            """
            request.app.state.machine_service.delete_machine(machine_id)
            return Result.ok()

        return make_response(await request.app.state.runtime_host.run_mutation(delete_machine_record), 409)

    return router
