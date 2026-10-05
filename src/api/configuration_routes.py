"""提供共享配置的读取、校验和受运行保护的保存接口。"""

import asyncio
from dataclasses import fields
import math

from fastapi import APIRouter, Request
from pydantic import JsonValue
from starlette.responses import JSONResponse

from src.config_util import AppConfig
from src.api.models import ApiResult, ConfigurationInput, ConfigurationSaveInput
from src.api.responses import make_response
from src.result import Result
from src.service.configuration_service import ConfigurationServiceError
from src.service.machine_service import MachineServiceError


def make_configuration_response(result: Result, failure_status: int = 400) -> JSONResponse:
    """将可修正的非法数值保留为可见文本，并过滤敏感配置字段。

    Args:
        result: 配置读取或保存结果。
        failure_status: 业务拒绝时使用的 HTTP 状态码。

    Returns:
        JSONResponse(...)  # settings 保留可修正值，invalid_fields 列出原始错误字段
    """
    if not result.success:
        return make_response(result, failure_status)
    known_fields = {field.name for field in fields(AppConfig)}
    invalid_fields = []

    def preserve_invalid_number(value, path):
        """递归转换 JSON 无法表达的非有限数值。

        Args:
            value: 配置字段或嵌套值。
            path: 可定位的配置字段路径。

        Returns:
            object  # 正常值保持不变，非有限数值转换为可见原始文本
        """
        if isinstance(value, float) and not math.isfinite(value):
            raw_value = "NaN" if math.isnan(value) else "Infinity" if value > 0 else "-Infinity"
            invalid_fields.append({
                "field": path,
                "raw_value": raw_value,
                "message": "配置包含非有限数值，请输入有效数字。",
            })
            return raw_value
        if isinstance(value, dict):
            return {key: preserve_invalid_number(item, f"{path}.{key}") for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [preserve_invalid_number(item, f"{path}.{index}") for index, item in enumerate(value)]
        return value

    # 只返回已知的非敏感字段，并将非法数值转换为可修改的文本。
    result.data["settings"] = {
        key: preserve_invalid_number(value, key) for key, value in result.data["settings"].items()
        if key in known_fields and not any(
            secret in key.lower() for secret in ("password", "token", "secret", "credential", "api_key", "private_key")
        )
    }
    # 随配置返回需要修正的字段列表。
    result.data["invalid_fields"] = invalid_fields
    return make_response(result, failure_status)


def create_configuration_router() -> APIRouter:
    """创建复用应用共享服务的三个配置接口。

    Args:
        无外部参数。

    Returns:
        APIRouter()  # 包含配置读取、校验和保存接口
    """
    router = APIRouter()

    @router.get("/configuration", response_model=ApiResult[JsonValue], name="configuration")
    async def read_configuration(request: Request):
        """读取允许展示的配置字段和内容版本。

        Args:
            request: 当前已认证请求。

        Returns:
            JSONResponse({
                "success": True,  # 读取成功
                "data": {  # 配置快照
                    "settings": {},  # 可展示配置字段
                    "revision": "摘要",  # 原始文件版本
                    "invalid_fields": [],  # 待修正的非有限数值字段
                },
                "message": "",  # 操作提示
            })
        """
        # 在线程中读取配置快照，并转换预期配置错误。
        try:
            snapshot = await asyncio.to_thread(request.app.state.configuration_service.read_configuration)
            configuration_result = Result.ok(snapshot)
        except ConfigurationServiceError as error:
            configuration_result = Result.error(str(error), data={"field": error.field})
        return make_configuration_response(configuration_result)

    @router.post("/configuration/validate", response_model=ApiResult[JsonValue])
    async def validate_configuration(configuration_input: ConfigurationInput, request: Request):
        """复用现有配置校验，返回字段定位错误。

        Args:
            configuration_input: 待校验的可编辑配置字段。
            request: 当前已认证请求。

        Returns:
            JSONResponse({
                "success": True,  # 校验通过
                "data": None,  # 无附加数据
                "message": "",  # 操作提示
            })
        """
        # 在线程中查询机器并校验草稿，转换预期服务错误。
        try:
            await asyncio.to_thread(
                request.app.state.configuration_service.validate_configuration,
                configuration_input.settings,
                request.app.state.machine_service.list_machines,
            )
            validation_result = Result.ok()
        except ConfigurationServiceError as error:
            validation_result = Result.error(str(error), data={"field": error.field})
        except MachineServiceError as error:
            validation_result = Result.error(f"无法校验机器与 DI 绑定：{error}")
        return make_response(validation_result)

    @router.put("/configuration", response_model=ApiResult[JsonValue])
    async def save_configuration(configuration_input: ConfigurationSaveInput, request: Request):
        """在监测完全停止且版本未变化时原子保存配置。

        Args:
            configuration_input: 配置草稿和读取时的版本摘要。
            request: 当前已认证请求。

        Returns:
            JSONResponse({
                "success": True,  # 保存成功
                "data": {  # 保存后的配置快照
                    "settings": {},  # 已保存配置字段
                    "revision": "摘要",  # 保存后的文件版本
                    "invalid_fields": [],  # 待修正的非有限数值字段
                },
                "message": "配置已保存，下次开始监测时生效。",  # 生效提示
            })
        """
        def save_configuration_draft() -> Result:
            """调用配置服务保存草稿并转换预期服务错误。

            Args:
                无外部参数，使用请求草稿、版本及共享服务。

            Returns:
                Result(
                    success=True,  # 保存成功
                    data={  # 保存后的配置快照
                        "settings": {},  # 已保存配置
                        "revision": "摘要",  # 保存后的版本
                    },
                    message="配置已保存，下次开始监测时生效。",  # 生效提示
                )
            """
            # 使用共享服务查询机器、核对版本并原子保存。
            try:
                snapshot = request.app.state.configuration_service.save_configuration(
                    configuration_input.settings,
                    request.app.state.machine_service.list_machines,
                    expected_revision=configuration_input.revision,
                )
                return Result.ok(snapshot, "配置已保存，下次开始监测时生效。")
            except ConfigurationServiceError as error:
                return Result.error(str(error), data={"field": error.field})
            except MachineServiceError as error:
                return Result.error(f"无法校验机器与 DI 绑定：{error}")

        # 由宿主检查监测是否已停止，再执行配置保存和机器快照刷新。
        configuration_result = await request.app.state.runtime_host.run_mutation(save_configuration_draft)
        return make_configuration_response(configuration_result, 409)

    return router
