"""提供共享配置的读取和受运行保护的保存接口。"""

import asyncio
from dataclasses import fields
import math

from fastapi import APIRouter, Request
from pydantic import JsonValue
from starlette.responses import JSONResponse

from src.config_util import AppConfig, read_configuration_settings
from src.debug.cycle_debug_report import ensure_debug_report_index, resolve_debug_report_settings
from src.api.models import ApiResult, ConfigurationSaveInput
from src.api.responses import make_response
from src.result import Result
from src.service.configuration_service import EDITABLE_SECTIONS


def make_configuration_response(result: Result) -> JSONResponse:
    """将可修正的非法数值保留为可见文本，并过滤敏感配置字段。

    Args:
        result: 配置读取或保存结果。

    Returns:
        JSONResponse(...)  # settings 保留可修正值，invalid_fields 列出原始错误字段
    """
    if not result.success:
        return make_response(result)
    known_fields = {field.name for field in fields(AppConfig)}
    known_fields.update(EDITABLE_SECTIONS)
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
    return make_response(result)


def create_configuration_router() -> APIRouter:
    """创建复用应用共享服务的两个配置接口。

    Args:
        无外部参数。

    Returns:
        APIRouter()  # 包含配置读取和保存接口
    """
    router = APIRouter()

    @router.get("/configuration/frequency-range", response_model=ApiResult[JsonValue])
    async def read_frequency_range(request: Request):
        """读取人工频率校验使用的当前范围。

        Args:
            request: 当前已认证请求。

        Returns:
            十进制文本表示的频率下限和上限。
        """
        minimum, maximum = await asyncio.to_thread(request.app.state.cycle_record_service.get_frequency_range)
        return make_response(Result.ok({
            "minimum_frequency_hz": str(minimum),
            "maximum_frequency_hz": str(maximum),
        }))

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
        # 在线程中读取配置快照。
        snapshot = await asyncio.to_thread(request.app.state.configuration_service.read_configuration)
        return make_configuration_response(Result.ok(snapshot))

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
            """调用配置服务保存草稿并生成成功提示。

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
            # 将配置草稿和版本交给共享服务保存。
            service = request.app.state.configuration_service
            previous_settings = service.settings
            snapshot = service.save_configuration(
                configuration_input.settings,
                request.app.state.machine_service.list_machines,
                expected_revision=configuration_input.revision,
            )

            # 对比保存前后的实际值，找出发生变化的配置分组。
            changed_sections = {
                section for key, section in EDITABLE_SECTIONS.items()
                if previous_settings.get(key) != snapshot["settings"].get(key)
            }

            # 优先提示重启，单独修改归档时提示下次归档检查。
            if snapshot["restart_required"]:
                message = "SDK 路径已保存，请完全退出并重新打开软件后再启动监测。"
            elif changed_sections == {"archive"}:
                message = "归档设置已保存，下次归档检查时生效。"
            else:
                message = "配置已保存，下次启动监测时生效。"
            return Result.ok(snapshot, message)

        # 将配置保存交给运行宿主保护。
        configuration_result = await request.app.state.runtime_host.run_mutation(save_configuration_draft)
        return make_configuration_response(configuration_result)

    @router.get("/configuration/debug-report-path", response_model=ApiResult[JsonValue])
    async def read_debug_report_path(request: Request):
        """解析并确保周期调试报告总入口存在，返回可供桌面端打开的绝对路径。

        Args:
            request: 当前已认证请求。

        Returns:
            JSONResponse({
                "success": True,  # 总入口已就绪
                "data": {
                    "report_path": "/project/debug_cycles/index.html",  # 总入口文件绝对路径
                    "directory": "/project/debug_cycles",  # 调试报告根目录
                },
                "message": "",
            })
        """
        configuration_directory = request.app.state.configuration_service.configuration_directory

        def prepare_report_index() -> Result:
            """解析调试目录并确保总入口文件存在。"""
            try:
                _, output_directory, _ = resolve_debug_report_settings(configuration_directory)
                report_path = ensure_debug_report_index(output_directory)
                return Result.ok({
                    "report_path": str(report_path),
                    "directory": str(output_directory),
                })
            except Exception as error:
                return Result.error(f"无法准备周期调试报告：{error}")

        result = await asyncio.to_thread(prepare_report_index)
        return make_response(result, 400)

    @router.get("/configuration/archive-directory", response_model=ApiResult[JsonValue])
    async def read_archive_directory(request: Request):
        """解析并确保归档根目录存在，返回可供桌面端打开的绝对路径。

        Args:
            request: 当前已认证请求。

        Returns:
            JSONResponse({
                "success": True,  # 归档目录已就绪
                "data": {
                    "directory": "/project/archive",  # 归档根目录绝对路径
                },
                "message": "",
            })
        """
        configuration_directory = request.app.state.configuration_service.configuration_directory

        def prepare_archive_directory() -> Result:
            """核对归档配置并确保归档根目录存在。"""
            try:
                settings = read_configuration_settings(configuration_directory)
                configuration = AppConfig(**settings)
                configuration.validate_archive()
                archive_root = configuration.archive_directory.resolve()
                archive_root.mkdir(parents=True, exist_ok=True)
                return Result.ok({
                    "directory": str(archive_root),
                })
            except Exception as error:
                return Result.error(f"无法准备归档目录：{error}")

        result = await asyncio.to_thread(prepare_archive_directory)
        return make_response(result, 400)

    return router
