"""接收调试页查相机、看预览和保存图片的请求。"""

import json
import logging
from typing import Annotated
from uuid import UUID

import cv2
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field, JsonValue, StrictInt

from src.api.belt_camera_debug_routes import create_belt_camera_debug_router
from src.api.models import ApiResult
from src.api.responses import make_response
from src.async_utils import run_blocking_operation
from src.camera.uvc import FrequencyCameraError, discover_uvc_devices
from src.debug.frequency_camera import DebugPreview
from src.exceptions import ConflictError, ValidationError
from src.result import Result

logger = logging.getLogger(__name__)


# 曝光框只接受相机接口能表示的 32 位有符号整数。
Exposure = Annotated[int, Field(strict=True, ge=-(2**31), lt=2**31)]


class ExposureInput(BaseModel):
    """页面想要设置的曝光值。"""

    exposure: Exposure


class MachineExposureInput(ExposureInput):
    """机台目标档位，以及页面确认时看到的回读版本。"""

    exposure_version: Annotated[int, Field(strict=True, ge=0)] | None = None


class PreviewInput(ExposureInput):
    """开始预览时选中的相机、分辨率和曝光。"""

    binding: str = Field(min_length=1, max_length=200)
    size: tuple[StrictInt, StrictInt]


class SampleInput(BaseModel):
    """图片的选框，依次填写左、上、宽、高，留空表示整张图。"""

    roi: tuple[StrictInt, StrictInt, StrictInt, StrictInt] | None = None


class MachineRoiInput(BaseModel):
    """写入绑定机台的频率 ROI，依次为左、上、宽、高，必须显式提供。"""

    roi: tuple[StrictInt, StrictInt, StrictInt, StrictInt]


async def run_preview_command(request: Request, owner: UUID, operation, *arguments):
    """让当前预览执行页面选中的操作。

    Args:
        request: 页面发来的请求。
        owner: 页面打开预览时拿着的编号。
        operation: 要执行的函数，例如截图。
        arguments: 这个函数需要的值，例如截图选框。

    Returns:
        操作结果，放在 JSON 的 data 字段中。
    """
    # 与启动监测共用一把锁，一次只处理一个相机操作。
    host = request.app.state.runtime_host
    async with host.command_lock:
        preview = host.camera_debug.get_preview(str(owner))

        # 把可能要等待相机或硬盘的操作交给后台线程。
        try:
            result = await run_blocking_operation(operation, preview, *arguments)
        except (cv2.error, OSError) as error:
            raise ValidationError(f"相机采图失败：{error}") from error

        return make_response(Result.ok(result))


def create_camera_debug_router() -> APIRouter:
    """把调试页使用的接口放到 /camera-debug 下。

    Args:
        无。

    Returns:
        可挂到本机 API 上的这一组接口。
    """
    router = APIRouter(prefix="/camera-debug")
    router.include_router(create_belt_camera_debug_router())

    @router.get("/devices", response_model=ApiResult[JsonValue])
    def list_devices(request: Request):
        """列出调试页可以选择的摄像头。

        Args:
            request: 页面发来的请求。

        Returns:
            每台相机的标识和机台名，以及配置中的分辨率、默认曝光和样本目录。
        """
        state = request.app.state
        host = state.runtime_host

        # 按相机固定标识查出对应的机台名称与已保存频率 ROI。
        machines = state.machine_service.list_machines()["machines"]
        bindings = {machine["frequency_meter_serial"]: machine for machine in machines}

        # 读取调试页首次打开时要显示的默认值。
        size, _, exposure = state.machine_service.read_frequency_camera_defaults()

        # 向系统查询现在接着哪些摄像头。
        try:
            devices = discover_uvc_devices()
        except FrequencyCameraError as error:
            raise ValidationError(str(error)) from error

        # 把每台相机和对应的机台绑定信息放在同一条结果里。
        catalog_devices = []
        for device in devices:
            machine = bindings.get(device.binding)
            catalog_devices.append({
                "binding": device.binding,
                "name": device.name,
                "machine_name": machine["machine_name"] if machine else None,
                "frequency_roi": (
                    [
                        machine["frequency_roi_x"],
                        machine["frequency_roi_y"],
                        machine["frequency_roi_width"],
                        machine["frequency_roi_height"],
                    ]
                    if machine
                    else None
                ),
                "frequency_exposure": int(machine["frequency_exposure"]) if machine else None,
            })
        return make_response(Result.ok({
            "devices": catalog_devices,
            "configured_size": size,
            "default_exposure": int(exposure),
            "directory": str(host.camera_debug.directory),
        }))

    @router.get("/directory", response_model=ApiResult[JsonValue])
    def get_directory(request: Request):
        """给桌面端提供频率相机样本目录。

        Args:
            request: 桌面端发来的请求。

        Returns:
            directory 是可以用文件管理器打开的完整路径。
        """
        directory = request.app.state.runtime_host.camera_debug.directory
        directory.mkdir(parents=True, exist_ok=True)
        return make_response(Result.ok({"directory": str(directory)}))

    @router.put("/sessions/{owner}", response_model=ApiResult[JsonValue])
    async def open_preview(request: Request, owner: UUID, body: PreviewInput):
        """打开页面选中的相机预览。

        Args:
            request: 页面发来的请求。
            owner: 本次页面预览的唯一编号。
            body: 选中的相机标识、画面尺寸和曝光值。

        Returns:
            首帧的实际宽高与设备标识。
        """
        host = request.app.state.runtime_host
        async with host.command_lock:
            # 设备被其他任务占用时拒绝打开预览。
            conflict = host.get_device_conflict("监测运行中，请先停止监测")
            if conflict:
                raise ConflictError(conflict)

            # 直接切换设备前归还皮带相机及其进程级 SDK。
            host.belt_camera_debug.assert_switchable()
            if host.belt_camera_debug.preview is not None:
                await run_blocking_operation(host.belt_camera_debug.close_preview)
                host.belt_camera_debug.check_cleanup()
                if host.closing:
                    raise ConflictError("服务正在退出。")

            # 等读图线程拿到第一张图。
            result = await run_blocking_operation(
                host.camera_debug.open_preview,
                str(owner),
                body.binding,
                body.size,
                body.exposure,
            )
            return make_response(Result.ok(result))

    @router.delete("/sessions/{owner}", response_model=ApiResult[JsonValue])
    async def close_preview(request: Request, owner: UUID):
        """关闭这个页面打开的预览。

        Args:
            request: 页面发来的请求。
            owner: 要关闭的预览编号。

        Returns:
            请求处理成功，不附带数据。
        """
        host = request.app.state.runtime_host
        async with host.command_lock:
            await run_blocking_operation(host.camera_debug.close_preview, str(owner))
        return make_response(Result.ok())

    @router.get("/sessions/{owner}/status", response_model=ApiResult[JsonValue])
    def get_preview_status(request: Request, owner: UUID):
        """让页面单独查询连拍进度。

        Args:
            request: 页面发来的请求。
            owner: 本次预览的编号。

        Returns:
            本批是否还在拍、已写好的张数和目录。还没有连拍时为 null。
        """
        preview = request.app.state.runtime_host.camera_debug.get_preview(str(owner))
        with preview.lock:
            # 即使暂时没取图片，这次请求也算页面仍在使用相机。
            preview.touch()

            burst = preview.burst.get_status() if preview.burst else None
        return make_response(Result.ok(burst))

    @router.post(
        "/sessions/{owner}/frame",
        response_class=Response,
        responses={200: {"content": {"image/jpeg": {}}}},
    )
    def get_frame(request: Request, owner: UUID):
        """把最新预览图发给页面。

        Args:
            request: 页面发来的请求。
            owner: 本次预览的编号。

        Returns:
            正文是整张图的 JPEG，X-Camera-State 响应头里是这张图的读数。
        """
        preview = request.app.state.runtime_host.camera_debug.get_preview(str(owner))
        jpeg, state = preview.get_frame()

        # 允许浏览器从响应头读取这张图的读数。
        return Response(jpeg, media_type="image/jpeg", headers={
            "X-Camera-State": json.dumps(state, ensure_ascii=True, separators=(",", ":")),
            "Access-Control-Expose-Headers": "X-Camera-State",
        })

    @router.put("/sessions/{owner}/exposure", response_model=ApiResult[JsonValue])
    async def set_exposure(request: Request, owner: UUID, body: ExposureInput):
        """把页面输入的曝光值交给读图线程。

        Args:
            request: 页面发来的请求。
            owner: 本次预览的编号。
            body: 要设置的整数曝光值。

        Returns:
            返回本次目标版本号。驱动回读与已应用的版本号随预览图返回。
        """
        return await run_preview_command(request, owner, DebugPreview.set_exposure, body.exposure)

    @router.post("/sessions/{owner}/snapshot", response_model=ApiResult[JsonValue])
    async def save_snapshot(request: Request, owner: UUID, body: SampleInput):
        """把当前画面保存为一张无损 PNG。

        Args:
            request: 页面发来的请求。
            owner: 本次预览的编号。
            body: 要保存的选框，留空时保存整张图。

        Returns:
            已写完 PNG 的绝对路径。
        """
        return await run_preview_command(request, owner, DebugPreview.save_snapshot, body.roi)

    @router.post("/sessions/{owner}/burst", response_model=ApiResult[JsonValue])
    async def start_burst(request: Request, owner: UUID, body: SampleInput):
        """开始在后台每秒约存 20 张图片。

        Args:
            request: 页面发来的请求。
            owner: 本次预览的编号。
            body: 这批图片共用的选框。

        Returns:
            这批图片的保存目录和当前进度。
        """
        return await run_preview_command(request, owner, DebugPreview.start_burst, body.roi)

    @router.delete("/sessions/{owner}/burst", response_model=ApiResult[JsonValue])
    async def stop_burst(request: Request, owner: UUID):
        """结束这次连拍。

        Args:
            request: 页面发来的请求。
            owner: 本次预览的编号。

        Returns:
            写完后的张数、目录和错误提示。还没有连拍时为 null。
        """
        return await run_preview_command(request, owner, DebugPreview.stop_burst)

    @router.put("/sessions/{owner}/machine-roi", response_model=ApiResult[JsonValue])
    async def save_machine_roi(request: Request, owner: UUID, body: MachineRoiInput):
        """将当前调试预览画布上框选的 ROI 写入该摄像头已绑定的机台配置。

        Args:
            request: 页面发来的请求。
            owner: 本次预览的编号。
            body: 必须显式提供的频率 ROI 四元组。

        Returns:
            写入后的 machine_id、machine_name 与 roi，同时保持调试预览不中断。
        """
        state = request.app.state
        host = state.runtime_host
        async with host.command_lock:
            conflict = host.get_device_conflict("监测启动、运行或停止清理中，请等待完全停止后再修改配置。")
            if conflict:
                raise ConflictError(conflict)

            preview = host.camera_debug.get_preview(str(owner))

            # 持 preview.lock 校验预览仍在运行（即本进程仍持有跨进程设备锁）再落库，避免中断画面。
            def write_roi() -> dict:
                with preview.lock:
                    if preview.stopped.is_set() or preview.latest is None:
                        raise ConflictError("调试预览已结束。")
                    if preview.burst and preview.burst.worker.is_alive():
                        raise ConflictError("连拍期间不能修改机台配置。")
                    _, _, frame = preview.latest
                    frame_size = (int(frame.shape[1]), int(frame.shape[0]))
                    configured_size, *_ = state.machine_service.read_frequency_camera_defaults()
                    if frame_size != configured_size:
                        raise ValidationError(
                            f"当前预览分辨率 {frame_size[0]}×{frame_size[1]} 与系统配置 "
                            f"{configured_size[0]}×{configured_size[1]} 不一致，请切回系统配置分辨率后再写入。",
                            field="roi",
                        )
                    preview.touch()
                    return state.machine_service.update_frequency_roi_by_binding(preview.binding, body.roi)

            saved = await run_blocking_operation(write_roi)
            try:
                await host.refresh_machines()
            except Exception:
                logger.exception("频率 ROI 已保存，但机器列表刷新失败")
            return make_response(Result.ok(saved))

    @router.put("/sessions/{owner}/machine-exposure", response_model=ApiResult[JsonValue])
    async def save_machine_exposure(request: Request, owner: UUID, body: MachineExposureInput):
        """将当前调试页选定的手动曝光写入该摄像头已绑定的机台配置。

        Args:
            request: 页面发来的请求。
            owner: 本次预览的编号。
            body: 目标整数曝光档位。

        Returns:
            写入后的 machine_id、machine_name 与 exposure，同时保持调试预览不中断。
        """
        state = request.app.state
        host = state.runtime_host
        async with host.command_lock:
            conflict = host.get_device_conflict("监测启动、运行或停止清理中，请等待完全停止后再修改配置。")
            if conflict:
                raise ConflictError(conflict)

            preview = host.camera_debug.get_preview(str(owner))

            # 持 preview.lock 校验预览仍在运行（即本进程仍持有跨进程设备锁）再落库，避免中断画面。
            def write_exposure() -> dict:
                with preview.lock:
                    if preview.stopped.is_set() or preview.latest is None:
                        raise ConflictError("调试预览已结束。")
                    if preview.burst and preview.burst.worker.is_alive():
                        raise ConflictError("连拍期间不能修改机台配置。")
                    if (
                        preview.applied_version != preview.exposure_version
                        or body.exposure != preview.applied_exposure
                        or (body.exposure_version is not None and body.exposure_version != preview.applied_version)
                    ):
                        raise ConflictError("曝光设置尚未确认，请等待回读更新后再写入。")
                    preview.touch()
                    return state.machine_service.update_frequency_exposure_by_binding(
                        preview.binding,
                        body.exposure,
                    )

            saved = await run_blocking_operation(write_exposure)
            try:
                await host.refresh_machines()
            except Exception:
                logger.exception("频率手动曝光已保存，但机器列表刷新失败")
            return make_response(Result.ok(saved))

    return router
