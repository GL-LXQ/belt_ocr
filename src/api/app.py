"""创建 FastAPI 接口，并管理共享业务服务和后台监测。"""

import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime
import json
import logging
from pathlib import Path
import secrets
from threading import Event

from pydantic import JsonValue

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from src.async_utils import run_blocking_operation
from src.config_util import (
    AppConfig,
    DEFAULT_FREQUENCY_EXPOSURE,
    DEFAULT_FREQUENCY_REGION,
    ScheduledRescanConfig,
    load_default_motion_band,
    load_frequency_camera_defaults,
    load_scheduled_rescan_config,
    read_configuration_settings,
)
from src.database import initialize_database_schema
from src.exceptions import AppError, ConfigurationValidationError
from src.repo.abnormal_event_repo import AbnormalEventRepo
from src.repo.machine_repo import MachineRepo
from src.repo.cycle_record_repo import CycleRecordRepo
from src.runtime.rescan_scheduler import RescanScheduler
from src.runtime.runtime_host import RuntimeHost
from src.service.gpu_memory_service import GpuMemoryPeakMonitor
from src.result import Result
from src.service.abnormal_event_service import AbnormalEventService
from src.service.machine_service import MachineService
from src.service.configuration_service import ConfigurationService
from src.service.cycle_record_service import CycleRecordService
from src.service.cycle_rescan_service import CycleRescanService
from src.api.abnormal_event_routes import create_abnormal_event_router
from src.api.machine_routes import create_machine_router
from src.api.cycle_record_routes import create_cycle_record_router
from src.api.camera_debug_routes import create_camera_debug_router
from src.api.configuration_routes import create_configuration_router
from src.api.evidence_routes import create_evidence_router
from src.api.gpu_memory_routes import create_gpu_memory_router
from src.api.disk_status_routes import create_disk_status_router
from src.api.responses import ResourceStreamingResponse, make_response
from src.api.models import ApiResult, RuntimeSnapshot
from src.api.security import DEFAULT_ORIGINS, LocalSessionMiddleware


logger = logging.getLogger(__name__)
EVIDENCE_CLEANUP_INTERVAL_SECONDS = 60 * 60


def request_runtime_shutdown(application: FastAPI) -> None:
    """先登记关窗，再通知桌面入口开始清理。"""
    application.state.runtime_host.prepare_rescan_shutdown()
    application.state.shutdown_requested.set()


async def shutdown_runtime(application: FastAPI) -> None:
    """关闭定时入口，再停止在途任务与 SSE。"""
    host = application.state.runtime_host
    host.prepare_rescan_shutdown()
    await application.state.rescan_scheduler.stop()
    await host.shutdown()


async def run_evidence_cleanup(service: CycleRecordService, stop_requested: Event) -> None:
    """启动即清理待处理证据，此后每小时再次检查。

    Args:
        service: 当前应用共用的周期记录服务。
        stop_requested: 退出时通知工作线程完成当前记录后停止。

    Returns:
        无返回值，应用退出时取消等待。
    """
    while not stop_requested.is_set():
        # 单次扫描失败只记录原因，下一次仍可重试。
        try:
            await run_blocking_operation(service.cleanup_pending_evidence, stop_requested)
        except Exception:
            logger.exception("后台证据清理扫描失败")
        await asyncio.sleep(EVIDENCE_CLEANUP_INTERVAL_SECONDS)


async def handle_app_error(request: Request, error: AppError) -> JSONResponse:
    """将业务异常转换为统一错误响应。

    Args:
        request: 当前请求。
        error: 可返回给页面的业务错误。

    Returns:
        带有业务状态码和错误数据的 JSON 响应。
    """
    data = error.data
    if data is None and error.field is not None:
        data = {"field": error.field}
    return make_response(Result.error(str(error), data=data), error.status_code)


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


def create_app(
    configuration_directory: Path,
    token: str | None = None,
    runtime_host: RuntimeHost | None = None,
    allowed_origins: frozenset[str] = DEFAULT_ORIGINS,
    *,
    machine_service: MachineService | None = None,
    cycle_record_service: CycleRecordService | None = None,
    abnormal_event_service: AbnormalEventService | None = None,
    configuration_service: ConfigurationService | None = None,
) -> FastAPI:
    """组装仅支持本机临时会话的 HTTP 和 SSE 应用。

    Args:
        configuration_directory: 公共配置目录。
        token: 宿主通过内存传入的临时令牌，省略时生成新令牌。
        runtime_host: 可选的运行宿主，供隔离测试注入。
        allowed_origins: 允许访问的准确浏览器来源。
        machine_service: 可选的机器服务，供隔离测试注入。
        cycle_record_service: 可选的周期记录服务，供隔离测试注入。定时清理使用默认服务。
        abnormal_event_service: 可选的异常事件服务，供隔离测试注入。
        configuration_service: 可选的配置服务，供隔离测试注入。

    Returns:
        FastAPI(...)  # 生命周期、认证、HTTP 命令和 SSE 已登记
    """
    session_token = token or secrets.token_urlsafe(32)
    if len(session_token) < 32:
        raise ValueError("会话令牌至少需要 32 个字符。")
    shared_gpu_memory_monitor = runtime_host.gpu_memory_monitor if runtime_host else GpuMemoryPeakMonitor()

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        """初始化共享服务，并在 API 退出前等待证据清理和设备资源释放。

        Args:
            application: 当前 FastAPI 应用。

        Returns:
            None  # 上下文结束后清理任务已结束、监测资源已释放
        """
        def initialize_services() -> ScheduledRescanConfig:
            """初始化缺省仓储，并发布应用共享的业务服务。

            Args:
                无外部参数，使用应用创建时注入的服务和配置目录。

            Returns:
                定时重扫启动配置，共享服务已写入应用状态。
            """
            # 默认服务读取配置，注入服务沿用其业务库。
            needs_database = machine_service is None or cycle_record_service is None or abnormal_event_service is None
            if needs_database:
                settings = read_configuration_settings(configuration_directory)
                database_path = AppConfig(**settings).database_path
            else:
                database_path = machine_service.machine_repo.database_path

            # 初始化统一数据库，配置不合法时仍可启动配置页面。
            if needs_database or (configuration_directory / "config.yaml").is_file():
                try:
                    _, frequency_region, frequency_exposure = load_frequency_camera_defaults(configuration_directory)
                except ConfigurationValidationError as error:
                    logger.warning("频率相机默认配置 %s 无效，旧库补列使用程序默认值。%s", error.field, error)
                    frequency_region = DEFAULT_FREQUENCY_REGION
                    frequency_exposure = DEFAULT_FREQUENCY_EXPOSURE

                # 读取旧机台补列用的位移条带。
                try:
                    motion_band = load_default_motion_band(configuration_directory)
                except ValueError as error:
                    logger.warning("默认位移条带无效，旧库补列使用各机完整 ROI。%s", error)
                    motion_band = None

                initialize_database_schema(
                    database_path,
                    default_motion_band=motion_band,
                    default_frequency_region=frequency_region,
                    default_frequency_exposure=frequency_exposure,
                )

            # 发布数据库服务，注入的服务保持原实例。
            application.state.machine_service = machine_service or MachineService(
                MachineRepo(database_path),
                configuration_directory,
            )
            application.state.cycle_record_service = cycle_record_service or CycleRecordService(
                CycleRecordRepo(database_path),
                configuration_directory=configuration_directory,
            )
            application.state.cycle_rescan_service = CycleRescanService(
                configuration_directory, application.state.cycle_record_service,
            )
            application.state.abnormal_event_service = abnormal_event_service or AbnormalEventService(
                AbnormalEventRepo(database_path)
            )

            # 为全部配置操作建立共享服务实例。
            application.state.configuration_service = configuration_service or ConfigurationService(
                configuration_directory,
            )
            return load_scheduled_rescan_config(configuration_directory)

        # 在线程中初始化文件、数据库及共享业务服务。
        rescan_config = await asyncio.to_thread(initialize_services)

        # 建立当前应用共用的运行宿主。
        shared_runtime_host = runtime_host or RuntimeHost(
            configuration_directory,
            application.state.machine_service.list_machines,
            gpu_memory_monitor=shared_gpu_memory_monitor,
        )
        # 未启动监测时也通过同一事件循环发布异常处理状态。
        shared_runtime_host.loop = asyncio.get_running_loop()
        application.state.abnormal_event_service.abnormal_event_repo.notify_change = (
            shared_runtime_host.post_abnormal_events_change
        )
        if cycle_record_service is None:
            application.state.cycle_record_service.database_provider = (
                shared_runtime_host.get_runtime_database
            )
        if abnormal_event_service is None:
            application.state.abnormal_event_service.database_provider = (
                shared_runtime_host.get_runtime_database
            )
        application.state.runtime_host = shared_runtime_host
        application.state.shutdown_requested = asyncio.Event()

        async def trigger_rescan(in_window: Callable[[], bool], stop_at: datetime) -> None:
            # 与手动重扫共用宿主，拒绝时只记录跳过原因。
            result = await shared_runtime_host.start_rescan(
                application.state.cycle_rescan_service,
                scheduled_window=in_window,
                scheduled_stop_at=stop_at,
                clock=scheduler.clock,
                report_failure=application.state.abnormal_event_service.record_system_failure,
            )
            if not result.success:
                logger.info("跳过本次定时重扫：%s", result.message)

        scheduler = RescanScheduler(trigger_rescan)
        application.state.rescan_scheduler = scheduler
        cleanup_task = None
        stop_evidence_cleanup = Event()
        try:
            # 发布初始机器状态。
            await shared_runtime_host.refresh_machines()
            scheduler.start(rescan_config)

            # 仅为应用自行创建的服务启动定时清理，保持测试注入隔离。
            if cycle_record_service is None:
                cleanup_task = asyncio.create_task(
                    run_evidence_cleanup(application.state.cycle_record_service, stop_evidence_cleanup),
                    name="beltvision-evidence-cleanup",
                )
            yield
        finally:
            shared_runtime_host.prepare_rescan_shutdown()
            try:
                await scheduler.stop()
                # 打断间隔等待；有正在清理的记录时等工作线程结束。
                if cleanup_task is not None:
                    stop_evidence_cleanup.set()
                    cleanup_task.cancel()
                    await asyncio.gather(cleanup_task, return_exceptions=True)
            finally:
                # 在应用退出时等待运行资源释放。
                await shared_runtime_host.shutdown()

    # 创建 API 应用并接入本机会话认证。
    application = FastAPI(title="BeltVision 本机接口", version="1.0.0", lifespan=lifespan)
    application.state.session_token = session_token
    application.add_middleware(LocalSessionMiddleware, token=session_token, allowed_origins=allowed_origins)

    # 统一转换接口业务异常。
    application.add_exception_handler(AppError, handle_app_error)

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

        # 为可信来源保留跨域响应头，使页面可以读取错误提示。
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
            ApiResult(...)  # data 包含 ready=True 和 protocol=2
        """
        return make_response(Result.ok({"ready": True, "protocol": 2}))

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
        """订阅实时状态，连接和重连时先发送完整快照。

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
            """发送完整状态和保活注释。

            Args:
                无外部参数。

            Returns:
                bytes  # 包含 id、event 和 data 的 SSE 帧或保活注释
            """
            while not await request.is_disconnected():
                # 等待状态变化，长时间无变化时发送保活消息。
                try:
                    snapshot = await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield b": keepalive\n\n"
                    continue
                if snapshot is None:
                    break

                # 将完整快照编码为 SSE 事件。
                content = ApiResult[RuntimeSnapshot](
                    success=True,
                    data=snapshot,
                ).model_dump(mode="json")
                payload = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
                yield (
                    f"id: {snapshot['sequence']}\nevent: snapshot\ndata: {payload}\n\n"
                ).encode()

        # 由响应结束流程释放当前订阅。
        return ResourceStreamingResponse(
            stream_snapshots(),
            release=lambda: host.unsubscribe(queue),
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

    @application.post("/api/v1/rescan/start", response_model=ApiResult[RuntimeSnapshot])
    async def start_rescan(request: Request):
        """请求重扫近期仍需 OCR 复核的记录，返回完整快照。"""
        state = request.app.state
        return make_runtime_response(await state.runtime_host.start_rescan(state.cycle_rescan_service), 409)

    @application.post("/api/v1/rescan/stop", response_model=ApiResult[RuntimeSnapshot])
    async def stop_rescan(request: Request):
        """请求停止重扫，返回资源释放前的完整快照。"""
        return make_runtime_response(await request.app.state.runtime_host.stop_rescan())

    @application.post("/api/v1/shutdown", response_model=ApiResult[JsonValue])
    async def shutdown(request: Request):
        """通知桌面后端入口在完整清理后退出。

        Args:
            request: 当前已认证请求。

        Returns:
            ApiResult(...)  # data.accepted=True，退出完成由进程结束确认
        """
        request_runtime_shutdown(request.app)
        return make_response(Result.ok({"accepted": True}))

    # 让桌面调试页能从 /api/v1 访问相机接口。
    application.include_router(create_camera_debug_router(), prefix="/api/v1")

    # 注册机台、周期记录和异常事件接口。
    application.include_router(create_machine_router(), prefix="/api/v1")
    application.include_router(create_cycle_record_router(), prefix="/api/v1")
    application.include_router(create_abnormal_event_router(), prefix="/api/v1")

    # 登记配置接口，保存请求仍需检查监测是否已停止。
    application.include_router(create_configuration_router(), prefix="/api/v1")

    # 证据路由按请求取得当前服务，复用统一认证与异常处理。
    application.include_router(create_evidence_router(), prefix="/api/v1")

    # GPU 显存查询使用同步路由，由 FastAPI 在线程池中执行 NVML 调用。
    application.include_router(create_gpu_memory_router(shared_gpu_memory_monitor), prefix="/api/v1")
    application.include_router(create_disk_status_router(configuration_directory), prefix="/api/v1")
    return application
