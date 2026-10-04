"""通过 FastAPI 复用现有业务服务并托管独立监测生命周期。"""

import asyncio
from contextlib import asynccontextmanager, closing
from dataclasses import fields
from datetime import date
from functools import partial
from hashlib import sha256
from threading import RLock
import json
import logging
import math
from pathlib import Path
import secrets
import sqlite3
from typing import Annotated, Literal

from pydantic import JsonValue

from fastapi import FastAPI, Path as ApiPath, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, StreamingResponse

from config_util import AppConfig, read_configuration_settings
from repo.abnormal_event_repo import AbnormalEventRepo
from repo.machine_repo import MachineRepo
from repo.measurement_record_repo import MeasurementRecordRepo
from runtime.runtime_host import RuntimeHost
from src.result import Result
from src.service.abnormal_event_service import AbnormalEventService, AbnormalEventServiceError
from src.service.machine_service import MachineDuplicateFieldError, MachineService, MachineServiceError
from src.service.configuration_service import ConfigurationService, ConfigurationServiceError
from src.service.measurement_record_service import (
    MeasurementRecordService,
    MeasurementRecordServiceError,
    MeasurementReviewAlreadyCompletedError,
)
from src.api.evidence_routes import create_evidence_router
from src.api.models import (
    AbnormalHandlingInput, ApiResult, ConfigurationInput, ConfigurationSaveInput, MachineInput, ReviewInput,
    RuntimeSnapshot,
)
from src.api.security import DEFAULT_ORIGINS, LocalSessionMiddleware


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
    """校验完整快照结构后构造运行命令响应。

    Args:
        result: 包含完整运行快照的结果。
        failure_status: 命令拒绝时使用的 HTTP 状态码。

    Returns:
        JSONResponse(...)  # data 通过 RuntimeSnapshot 的机器和周期字段校验
    """
    content = ApiResult[RuntimeSnapshot].model_validate(jsonable_encoder(result)).model_dump(mode="json")
    return JSONResponse(content, status_code=200 if result.success else failure_status)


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

    result.data["settings"] = {
        key: preserve_invalid_number(value, key) for key, value in result.data["settings"].items()
        if key in known_fields and not any(
            secret in key.lower() for secret in ("password", "token", "secret", "credential", "api_key", "private_key")
        )
    }
    result.data["invalid_fields"] = invalid_fields
    return make_response(result, failure_status)


def save_machine_configuration(
    machine_service: MachineService,
    machine_input: MachineInput,
    machine_id: int | None = None,
) -> Result:
    """在受保护的同步操作中清理、检查并写入机器字段。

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
    # 清理三个必填字段的首尾空白。
    machine_name = machine_input.machine_name.strip()
    camera_serial = machine_input.camera_serial.strip()
    frequency_meter_serial = machine_input.frequency_meter_serial.strip()

    # 按名称、相机、频率仪顺序定位第一个空字段。
    for field_name, field_value, field_title in (
        ("machine_name", machine_name, "机器名称"),
        ("camera_serial", camera_serial, "相机序列号"),
        ("frequency_meter_serial", frequency_meter_serial, "频率仪序列号"),
    ):
        if not field_value:
            return Result.error(f"请填写{field_title}。", data={"field": field_name})

    # 新增或修改完整机器记录，并保留重复字段定位。
    try:
        if machine_id is None:
            machine_data = machine_service.create_machine(
                machine_name,
                camera_serial,
                frequency_meter_serial,
                machine_input.enabled,
                machine_input.remark,
            )
        else:
            machine_data = machine_service.update_machine(
                machine_id,
                machine_name,
                camera_serial,
                frequency_meter_serial,
                machine_input.enabled,
                machine_input.remark,
            )
        return Result.ok(machine_data)
    except MachineDuplicateFieldError as error:
        return Result.error(str(error), data={"field": error.field})
    except MachineServiceError as error:
        return Result.error(str(error))


def create_app(
    configuration_directory: Path,
    token: str | None = None,
    ocr_config_path: Path | None = None,
    runtime_host: RuntimeHost | None = None,
    allowed_origins: frozenset[str] = DEFAULT_ORIGINS,
    *,
    machine_service: MachineService | None = None,
    measurement_record_service: MeasurementRecordService | None = None,
    abnormal_event_service: AbnormalEventService | None = None,
    configuration_service: ConfigurationService | None = None,
) -> FastAPI:
    """组装仅支持本机临时会话的 HTTP 和 SSE 应用。

    Args:
        configuration_directory: 公共配置目录。
        token: 宿主通过内存传入的临时令牌，省略时生成新令牌。
        ocr_config_path: 独立 OCR 配置路径。
        runtime_host: 可选的运行宿主，供隔离测试注入。
        allowed_origins: 允许访问的准确浏览器来源。
        machine_service: 可选的机器服务，供隔离测试注入。
        measurement_record_service: 可选的测量记录服务，供隔离测试注入。
        abnormal_event_service: 可选的异常事件服务，供隔离测试注入。
        configuration_service: 可选的配置服务，供隔离测试注入。

    Returns:
        FastAPI(...)  # 生命周期、认证、HTTP 命令和 SSE 已登记
    """
    session_token = token or secrets.token_urlsafe(32)
    if len(session_token) < 32:
        raise ValueError("会话令牌至少需要 32 个字符。")

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        """建立服务依赖，并在 API 生命周期结束前等待现场清理。

        Args:
            application: 当前 FastAPI 应用。

        Returns:
            None  # 上下文结束后监测资源已释放
        """
        def initialize_services() -> None:
            """初始化缺省仓储，并发布应用共享的业务服务。

            Args:
                无外部参数，使用应用创建时注入的服务和配置目录。

            Returns:
                None  # 服务与配置锁已保存到 app.state
            """
            # 仅在缺少数据库服务时读取路径配置。
            if machine_service is None or measurement_record_service is None or abnormal_event_service is None:
                settings = read_configuration_settings(configuration_directory)
                configuration = AppConfig(**settings)
                database_path = configuration.database_path
                recovery_path = configuration.recovery_path

                # 初始化缺省机器和测量记录服务使用的业务表。
                if machine_service is None or measurement_record_service is None:
                    database_path.parent.mkdir(parents=True, exist_ok=True)
                    with closing(sqlite3.connect(database_path)) as connection, connection:
                        MachineRepo.create_table(connection)
                        MeasurementRecordRepo.create_table(connection)

                # 初始化缺省异常事件服务使用的恢复表。
                if abnormal_event_service is None:
                    recovery_path.parent.mkdir(parents=True, exist_ok=True)
                    with closing(sqlite3.connect(recovery_path)) as connection, connection:
                        AbnormalEventRepo.create_table(connection)

            # 发布数据库服务，注入的服务保持原实例。
            application.state.machine_service = machine_service or MachineService(MachineRepo(database_path))
            application.state.measurement_record_service = measurement_record_service or MeasurementRecordService(
                MeasurementRecordRepo(database_path)
            )
            application.state.abnormal_event_service = abnormal_event_service or AbnormalEventService(
                AbnormalEventRepo(recovery_path)
            )

            # 为配置基线和全部配置操作建立共享实例与锁。
            application.state.configuration_service = configuration_service or ConfigurationService(
                configuration_directory,
            )
            application.state.configuration_lock = RLock()

        # 在线程中初始化文件、数据库及共享业务服务。
        await asyncio.to_thread(initialize_services)

        # 建立当前应用共用的运行宿主。
        shared_runtime_host = runtime_host or RuntimeHost(
            configuration_directory,
            application.state.machine_service.list_machines,
            ocr_config_path,
        )
        application.state.runtime_host = shared_runtime_host
        application.state.shutdown_requested = asyncio.Event()

        try:
            # 发布初始机器状态。
            await shared_runtime_host.refresh_machines()
            yield
        finally:
            # 在应用退出时等待运行资源释放。
            await shared_runtime_host.shutdown()

    application = FastAPI(title="BeltVision 本机接口", version="1.0.0", lifespan=lifespan)
    application.state.session_token = session_token
    application.add_middleware(LocalSessionMiddleware, token=session_token, allowed_origins=allowed_origins)

    @application.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error: RequestValidationError):
        """将请求参数错误转换为统一结果，不回显原始输入。

        Args:
            request: 当前请求。
            error: 请求模型校验错误。

        Returns:
            JSONResponse(...)  # HTTP 422，包含可定位的字段说明
        """
        errors = [{"field": ".".join(map(str, item["loc"])), "message": item["msg"]} for item in error.errors()]
        return make_response(Result.error("请求参数无效。", {"errors": errors}), 422)

    @application.exception_handler(HTTPException)
    async def http_error(request: Request, error: HTTPException):
        """统一路由和证据访问错误格式。

        Args:
            request: 当前请求。
            error: HTTP 层错误。

        Returns:
            JSONResponse(...)  # 原始 HTTP 状态码和统一错误结果
        """
        return make_response(Result.error(str(error.detail)), error.status_code)

    @application.exception_handler(Exception)
    async def unexpected_error(request: Request, error: Exception):
        """记录未知故障并返回不包含堆栈的业务提示。

        Args:
            request: 当前请求。
            error: 未处理异常。

        Returns:
            JSONResponse(...)  # HTTP 500，原始堆栈仅写入本机日志
        """
        logger.error("API 请求处理失败", exc_info=(type(error), error, error.__traceback__))
        response = make_response(Result.error("服务处理失败，请查看本机日志后重试。"), 500)
        response.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})
        origin = request.headers.get("origin")
        if origin in allowed_origins:
            response.headers.update({"Access-Control-Allow-Origin": origin, "Vary": "Origin"})
        return response

    @application.get("/api/v1/health", response_model=ApiResult[JsonValue])
    async def health(request: Request):
        """返回可用于桌面握手校验的版本与就绪状态。

        Args:
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data 包含 ready=True 和 protocol=1
        """
        return make_response(Result.ok({"ready": True, "protocol": 1}))

    @application.get("/api/v1/state", response_model=ApiResult[RuntimeSnapshot])
    async def state(request: Request):
        """读取当前完整运行状态。

        Args:
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data 为完整机器和周期快照
        """
        return make_runtime_response(Result.ok(request.app.state.runtime_host.snapshot()))

    @application.get("/api/v1/events")
    async def events(request: Request):
        """建立有界 SSE 订阅，连接和重连均从完整快照开始。

        Args:
            request: 当前已认证请求，Last-Event-ID 可由客户端发送。

        Returns:
            StreamingResponse(...)  # 每条 snapshot 事件均含完整 ApiResult JSON
        """
        host = request.app.state.runtime_host
        try:
            queue = host.subscribe()
        except RuntimeError as error:
            return make_response(Result.error(str(error)), 503)

        async def stream_snapshots():
            """发送完整状态和保活注释，结束时释放当前订阅。

            Args:
                无外部参数。

            Returns:
                bytes  # 包含 id、event 和 data 的 SSE 帧或保活注释
            """
            try:
                while not await request.is_disconnected():
                    try:
                        snapshot = await asyncio.wait_for(queue.get(), timeout=15)
                    except asyncio.TimeoutError:
                        yield b": keepalive\n\n"
                        continue
                    if snapshot is None:
                        break
                    content = ApiResult[RuntimeSnapshot](success=True, data=snapshot).model_dump(mode="json")
                    payload = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
                    yield f"id: {snapshot['sequence']}\nevent: snapshot\ndata: {payload}\n\n".encode()
            finally:
                host.unsubscribe(queue)
        return StreamingResponse(
            stream_snapshots(),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no"},
        )

    @application.post("/api/v1/monitoring/start", response_model=ApiResult[RuntimeSnapshot])
    async def start_monitoring(request: Request):
        """请求唯一宿主启动监测。

        Args:
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data 为启动后的完整快照
        """
        return make_runtime_response(await request.app.state.runtime_host.start(), 409)

    @application.post("/api/v1/monitoring/stop", response_model=ApiResult[RuntimeSnapshot])
    async def stop_monitoring(request: Request):
        """请求监测停止并保持清理期间的写保护。

        Args:
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data 为停止请求后的完整快照
        """
        return make_runtime_response(await request.app.state.runtime_host.stop())

    @application.post("/api/v1/shutdown", response_model=ApiResult[JsonValue])
    async def shutdown(request: Request):
        """通知桌面后端入口在完整清理后退出。

        Args:
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data.accepted=True，退出完成由进程结束确认
        """
        request.app.state.shutdown_requested.set()
        return make_response(Result.ok({"accepted": True}))

    # 管理机器配置，写入统一交给运行宿主保护。
    @application.get("/api/v1/machines", response_model=ApiResult[JsonValue])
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

    @application.post("/api/v1/machines", response_model=ApiResult[JsonValue])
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

    @application.put("/api/v1/machines/{machine_id}", response_model=ApiResult[JsonValue])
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

    @application.delete("/api/v1/machines/{machine_id}", response_model=ApiResult[JsonValue])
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

    # 查询测量记录并处理人工复核。
    @application.get("/api/v1/records", response_model=ApiResult[JsonValue], name="list_records")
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
        # 保留日期边界及日期顺序的原有错误响应。
        if end_date == date.max:
            return make_response(Result.error("结束日期不能晚于 9999-12-30。"), 422)
        if start_date is not None and end_date is not None and start_date > end_date:
            return make_response(Result.error("开始日期不能晚于结束日期。"))

        # 检查完整行的文字位数选项。
        if text_length not in (None, 20, 8, 3, 2):
            return make_response(Result.error("文字位数无效，请选择全部、20 位、8 位、3 位或 2 位。"))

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

    @application.get("/api/v1/records/machines", response_model=ApiResult[JsonValue], name="record_machines")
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

    @application.get("/api/v1/records/summary", response_model=ApiResult[JsonValue], name="record_summary")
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

    @application.get("/api/v1/records/{session_id}", response_model=ApiResult[JsonValue], name="record_detail")
    async def get_measurement_record(session_id: str, request: Request):
        """读取指定测量周期的详情。

        Args:
            session_id: 测量周期编号。
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data.record 为业务记录详情
        """
        # 清理并检查周期编号。
        session_id = session_id.strip()
        if not session_id:
            return make_response(Result.error("Session ID 不能为空。"))

        # 在线程中读取详情，并保留缺失记录的 HTTP 404。
        try:
            record_details = await asyncio.to_thread(
                request.app.state.measurement_record_service.get_record,
                session_id,
            )
        except MeasurementRecordServiceError as error:
            return make_response(Result.error(str(error)))
        if record_details["record"] is None:
            return make_response(Result.error("未找到测量记录。"), 404)
        return make_response(Result.ok(record_details))

    @application.post("/api/v1/records/{session_id}/review", response_model=ApiResult[JsonValue], name="review_record")
    async def complete_measurement_review(session_id: str, review_input: ReviewInput, request: Request):
        """使用原有审计和幂等规则完成人工复核。

        Args:
            session_id: 待复核周期编号。
            review_input: 可选人工修改文字。
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # 重复复核返回 HTTP 409 并保留原业务提示
        """
        # 清理并检查周期编号。
        session_id = session_id.strip()
        if not session_id:
            return make_response(Result.error("Session ID 不能为空。"), 409)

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

    # 查询异常事件并保存人工处理标记。
    @application.get("/api/v1/abnormal-events", response_model=ApiResult[JsonValue], name="abnormal_events")
    async def list_abnormal_events(
        request: Request,
        machine_id: str | None = None,
        session_id: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        handling_status: Literal["pending", "handled"] | None = None,
        page: Annotated[int, Query(ge=1, le=1_000_000_000)] = 1,
        page_size: Annotated[int, Query(ge=1, le=200)] = 20,
    ):
        """按机器、周期和日期筛选异常事件。

        Args:
            request: 当前已认证请求。
            machine_id: 可选机器编号。
            session_id: 可选完整周期编号。
            start_date: 本地开始日期。
            end_date: 本地结束日期。
            handling_status: pending 表示待处理，handled 表示已处理，省略时查询全部。
            page: 当前页码。
            page_size: 每页条数，上限 200。

        Returns:
            ApiResult(...)  # data.events 为异常事件列表
        """
        # 保留结束日期边界检查。
        if end_date == date.max:
            return make_response(Result.error("结束日期不能晚于 9999-12-30。"), 422)

        # 清理可选筛选字段，将空白筛选转换为未指定。
        if machine_id is not None:
            machine_id = machine_id.strip() or None
        if session_id is not None:
            session_id = session_id.strip() or None

        # 在线程中查询异常事件并转换业务错误。
        try:
            event_page = await asyncio.to_thread(
                request.app.state.abnormal_event_service.list_events,
                machine_id,
                session_id,
                start_date=start_date,
                end_date=end_date,
                handling_status=handling_status,
                page=page,
                page_size=page_size,
            )
            return make_response(Result.ok(event_page))
        except AbnormalEventServiceError as error:
            return make_response(Result.error(str(error)))

    @application.get("/api/v1/abnormal-events/machines", response_model=ApiResult[JsonValue], name="abnormal_machines")
    async def list_abnormal_event_machine_ids(request: Request):
        """读取异常事件关联的机器编号。

        Args:
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data.machine_ids 为机器编号列表
        """
        # 在线程中查询业务数据，并转换预期服务错误。
        try:
            machine_options = await asyncio.to_thread(request.app.state.abnormal_event_service.list_machine_ids)
            return make_response(Result.ok(machine_options))
        except AbnormalEventServiceError as error:
            return make_response(Result.error(str(error)))

    @application.get("/api/v1/abnormal-events/{event_id}", response_model=ApiResult[JsonValue], name="abnormal_detail")
    async def get_abnormal_event(event_id: Annotated[int, ApiPath(ge=1, le=2**63 - 1)], request: Request):
        """读取异常事件详情。

        Args:
            event_id: 异常事件主键。
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data.event 为原始异常详情
        """
        # 在线程中执行异常事件操作，并保留缺失记录的 HTTP 404。
        try:
            event_details = await asyncio.to_thread(request.app.state.abnormal_event_service.get_event, event_id)
        except AbnormalEventServiceError as error:
            return make_response(Result.error(str(error)))
        if event_details["event"] is None:
            return make_response(Result.error("未找到异常事件。"), 404)
        return make_response(Result.ok(event_details))

    @application.put(
        "/api/v1/abnormal-events/{event_id}/handling",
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
        # 在线程中执行异常事件操作，并保留缺失记录的 HTTP 404。
        try:
            updated_event = await asyncio.to_thread(
                request.app.state.abnormal_event_service.set_handling_status,
                event_id,
                handling_input.handling_status,
            )
        except AbnormalEventServiceError as error:
            return make_response(Result.error(str(error)))
        if updated_event["event"] is None:
            return make_response(Result.error("未找到异常事件。"), 404)
        return make_response(Result.ok(updated_event))

    # 读取、校验和保存共享配置基线。
    @application.get("/api/v1/configuration", response_model=ApiResult[JsonValue], name="configuration")
    async def read_configuration(request: Request):
        """读取允许展示的配置字段和内容版本。

        Args:
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data 包含 settings 和 revision
        """
        def read_configuration_snapshot() -> Result:
            """在配置锁内读取配置及对应版本。

            Args:
                无外部参数，使用应用共享的配置服务和锁。

            Returns:
                Result(
                    success=True,  # 读取成功
                    data={
                        "settings": {},  # 配置字段
                        "revision": "摘要",  # 本次读取的版本
                    },
                    message="",  # 操作提示
                )
            """
            with request.app.state.configuration_lock:
                configuration_service = request.app.state.configuration_service
                try:
                    configuration_settings = configuration_service.read_configuration()
                    return Result.ok({
                        "settings": configuration_settings,
                        "revision": sha256(configuration_service.source_bytes).hexdigest(),
                    })
                except ConfigurationServiceError as error:
                    return Result.error(str(error), data={"field": error.field})

        # 在线程内完成读取与版本生成，再转换 HTTP 响应。
        configuration_result = await asyncio.to_thread(read_configuration_snapshot)
        return make_configuration_response(configuration_result)

    @application.post("/api/v1/configuration/validate", response_model=ApiResult[JsonValue])
    async def validate_configuration(configuration_input: ConfigurationInput, request: Request):
        """复用现有配置校验，返回字段定位错误。

        Args:
            configuration_input: 待校验的可编辑配置字段。
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # 失败时 data.field 指向待修正字段
        """
        def validate_configuration_draft() -> Result:
            """在配置锁内读取机器并校验当前配置草稿。

            Args:
                无外部参数，使用请求草稿及共享服务和锁。

            Returns:
                Result(
                    success=True,  # 校验通过
                    data=None,  # 无附加数据
                    message="",  # 操作提示
                )
            """
            with request.app.state.configuration_lock:
                configuration_service = request.app.state.configuration_service
                try:
                    # 读取当前机器记录。
                    machine_records = request.app.state.machine_service.list_machines()["machines"]

                    # 使用当前配置基线校验草稿。
                    configuration_service.validate_configuration(configuration_input.settings, machine_records)
                    return Result.ok()
                except ConfigurationServiceError as error:
                    return Result.error(str(error), data={"field": error.field})
                except MachineServiceError as error:
                    return Result.error(f"无法校验机器与 DI 绑定：{error}")

        # 在线程内完成机器查询与配置校验。
        validation_result = await asyncio.to_thread(validate_configuration_draft)
        return make_response(validation_result)

    @application.put("/api/v1/configuration", response_model=ApiResult[JsonValue])
    async def save_configuration(configuration_input: ConfigurationSaveInput, request: Request):
        """在监测完全停止且版本未变化时原子保存配置。

        Args:
            configuration_input: 配置草稿和读取时的版本摘要。
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data 包含保存后的 settings 和 revision
        """
        def save_configuration_draft() -> Result:
            """在配置锁内检查机器及版本并原子保存配置。

            Args:
                无外部参数，使用请求草稿、版本及共享服务和锁。

            Returns:
                Result(
                    success=True,  # 保存成功
                    data={
                        "settings": {},  # 已保存配置
                        "revision": "摘要",  # 保存后的版本
                    },
                    message="配置已保存，下次开始监测时生效。",  # 生效提示
                )
            """
            with request.app.state.configuration_lock:
                configuration_service = request.app.state.configuration_service
                try:
                    # 读取当前机器记录。
                    machine_records = request.app.state.machine_service.list_machines()["machines"]

                    # 检查提交版本与当前文件是否一致。
                    current_configuration_bytes = configuration_service.configuration_path.read_bytes()
                    if sha256(current_configuration_bytes).hexdigest() != configuration_input.revision:
                        return Result.error("配置已被其他窗口修改，请重新读取后再保存。", {"field": "revision"})

                    # 校验草稿并原子保存配置。
                    saved_settings = configuration_service.save_configuration(
                        configuration_input.settings,
                        machine_records,
                    )

                    # 返回已保存的配置与新基线版本。
                    return Result.ok({
                        "settings": saved_settings,
                        "revision": sha256(configuration_service.source_bytes).hexdigest(),
                    }, "配置已保存，下次开始监测时生效。")
                except ConfigurationServiceError as error:
                    return Result.error(str(error), data={"field": error.field})
                except MachineServiceError as error:
                    return Result.error(f"无法校验机器与 DI 绑定：{error}")
                except OSError:
                    return Result.error("无法读取配置版本，请重新读取配置。", {"field": "revision"})

        # 先取得运行写入准入，再在线程内持有配置锁完成保存。
        configuration_result = await request.app.state.runtime_host.run_mutation(save_configuration_draft)
        return make_configuration_response(configuration_result, 409)

    # 证据路由按请求取得当前服务，复用统一认证与异常处理。
    application.include_router(create_evidence_router(), prefix="/api/v1")
    return application
