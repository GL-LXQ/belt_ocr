"""皮带相机调试页的设备、预览和采样接口。"""

from functools import partial
import json
import logging
from typing import Annotated, Literal
from uuid import UUID

import cv2
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, StrictInt

from src.api.models import ApiResult
from src.api.responses import make_response
from src.async_utils import run_blocking_operation
from src.config_util import MACHINE_ROI_FIELDS, MOTION_BAND_FIELDS
from src.exceptions import ConflictError, HardwareOwnershipError, MvsError, ValidationError
from src.result import Result

logger = logging.getLogger(__name__)

Region = tuple[StrictInt, StrictInt, StrictInt, StrictInt]
MotionBand = tuple[StrictInt, StrictInt]
FiniteNumber = Annotated[float, Field(strict=True, allow_inf_nan=False)]
PositiveNumber = Annotated[float, Field(strict=True, allow_inf_nan=False, gt=0)]


class BeltPreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    serial: str = Field(min_length=1, max_length=200)


class BeltSampleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    roi: Region | None = None
    motion_band: MotionBand | None = None


class BeltModeInput(BeltSampleInput):
    mode: Literal["full", "roi"]
    target_fps: PositiveNumber | None = None


class BeltFpsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_fps: PositiveNumber | None


class BeltOpticsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exposure_us: PositiveNumber | None = None
    gain_db: FiniteNumber | None = None
    strobe_enabled: StrictBool | None = None
    restore: StrictBool = False


class BeltMachineRegionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    roi: Region
    motion_band: MotionBand


class BeltMachineFpsInput(BeltMachineRegionInput):
    sync_roi: StrictBool


def read_belt_machine(machine: dict | None) -> dict:
    """从主库机台记录提取设备目录和预览使用的单机参数。"""
    return {
        "machine_name": machine["machine_name"] if machine else None,
        "roi": tuple(machine[field] for field in MACHINE_ROI_FIELDS) if machine else None,
        "motion_band": tuple(machine[field] for field in MOTION_BAND_FIELDS) if machine else None,
        "capture_fps": machine["capture_fps"] if machine else None,
    }


async def run_belt_operation(operation, *arguments):
    """等待同步设备命令完成，并把硬件或采样错误转换为业务响应。"""
    try:
        return await run_blocking_operation(operation, *arguments)
    except HardwareOwnershipError as error:
        raise ConflictError(str(error)) from error
    except (MvsError, OSError, cv2.error) as error:
        raise ValidationError(str(error)) from error


async def run_preview_command(request: Request, owner: UUID, operation):
    """在宿主命令锁内执行一次预览命令。"""
    host = request.app.state.runtime_host
    async with host.command_lock:
        preview = host.belt_camera_debug.get_preview(str(owner))
        return make_response(Result.ok(await run_belt_operation(operation, preview)))


async def write_machine_capture(
    request: Request,
    owner: UUID,
    body: BeltMachineRegionInput,
    *,
    save_fps: bool,
    replace_roi: bool,
):
    """通过活动预览的设备租约写入机台参数并发布最新配置。"""
    state = request.app.state
    host = state.runtime_host
    async with host.command_lock:
        conflict = host.get_device_conflict("监测启动、运行或停止清理中，请等待完全停止后再修改配置。")
        if conflict:
            raise ConflictError(conflict)
        preview = host.belt_camera_debug.get_preview(str(owner))
        update = partial(state.machine_service.update_belt_capture_by_serial, preview.serial, replace_roi=replace_roi)
        saved = await run_belt_operation(
            preview.write_machine, update, body.roi, body.motion_band, save_fps, replace_roi,
        )
        try:
            await host.refresh_machines()
        except Exception:
            logger.exception("皮带相机设置已保存，但机器列表刷新失败")
        return make_response(Result.ok(saved))


def create_belt_camera_debug_router() -> APIRouter:
    """在现有相机调试接口下注册独立的皮带相机工作台。"""
    router = APIRouter(prefix="/belt")

    @router.get("/devices", response_model=ApiResult[JsonValue])
    async def list_devices(request: Request):
        """枚举可用的工业相机和它们当前绑定的机台。"""
        state = request.app.state
        host = state.runtime_host
        async with host.command_lock:
            # SDK 初始化和反初始化必须取得空闲设备。
            conflict = host.get_device_conflict("监测运行中，请先停止监测")
            if conflict:
                raise ConflictError(conflict)
            frequency_preview = host.camera_debug.preview
            if frequency_preview is not None:
                if not frequency_preview.stopped.is_set():
                    raise ConflictError("频率相机调试预览正在占用设备，请先关闭后再刷新皮带相机列表。")
                await run_blocking_operation(host.camera_debug.close_preview)
            devices = await run_belt_operation(host.belt_camera_debug.list_devices)
            machines = await run_blocking_operation(state.machine_service.list_machines)
            bindings = {machine["camera_serial"]: machine for machine in machines["machines"]}
            return make_response(Result.ok({
                "devices": [device | read_belt_machine(bindings.get(device["serial"])) for device in devices],
                "directory": str(host.belt_camera_debug.directory),
            }))

    @router.get("/directory", response_model=ApiResult[JsonValue])
    def get_directory(request: Request):
        """创建并返回皮带相机的样本目录。"""
        directory = request.app.state.runtime_host.belt_camera_debug.directory
        directory.mkdir(parents=True, exist_ok=True)
        return make_response(Result.ok({"directory": str(directory)}))

    @router.put("/sessions/{owner}", response_model=ApiResult[JsonValue])
    async def open_preview(request: Request, owner: UUID, body: BeltPreviewInput):
        """在全幅自由帧率下打开相机，并回显该机台的调试设置。"""
        state = request.app.state
        host = state.runtime_host
        async with host.command_lock:
            conflict = host.get_device_conflict("监测运行中，请先停止监测")
            if conflict:
                raise ConflictError(conflict)

            # 从另一类预览切过来时先释放旧设备，连拍期间禁止换相机。
            if host.camera_debug.preview is not None:
                host.camera_debug.assert_switchable()
                await run_blocking_operation(host.camera_debug.close_preview)

            machines = await run_blocking_operation(state.machine_service.list_machines)
            machine = next((item for item in machines["machines"] if item["camera_serial"] == body.serial), None)
            saved = read_belt_machine(machine)
            if host.closing:
                raise ConflictError("服务正在退出。")
            result = await run_belt_operation(
                host.belt_camera_debug.open_preview,
                str(owner),
                body.serial,
                saved["roi"],
                saved["motion_band"],
                saved["capture_fps"] if saved["capture_fps"] is not None else 80,
            )
            return make_response(Result.ok(result))

    @router.delete("/sessions/{owner}", response_model=ApiResult[JsonValue])
    async def close_preview(request: Request, owner: UUID):
        """停止指定会话，迟到的关闭请求不影响后续会话。"""
        host = request.app.state.runtime_host
        async with host.command_lock:
            await run_blocking_operation(host.belt_camera_debug.close_preview, str(owner))
        return make_response(Result.ok())

    @router.get("/sessions/{owner}/status", response_model=ApiResult[JsonValue])
    def get_status(request: Request, owner: UUID):
        """续租并读取最新预览及连拍状态。"""
        preview = request.app.state.runtime_host.belt_camera_debug.get_preview(str(owner))
        return make_response(Result.ok(preview.get_status()))

    @router.post(
        "/sessions/{owner}/frame",
        response_class=Response,
        responses={200: {"content": {"image/jpeg": {}}}},
    )
    def get_frame(request: Request, owner: UUID):
        """返回最新 JPEG，并随响应头附上与画面对应的读数。"""
        preview = request.app.state.runtime_host.belt_camera_debug.get_preview(str(owner))
        jpeg, frame_state = preview.get_frame()
        return Response(jpeg, media_type="image/jpeg", headers={
            "X-Camera-State": json.dumps(frame_state, ensure_ascii=True, separators=(",", ":")),
            "Access-Control-Expose-Headers": "X-Camera-State",
        })

    @router.put("/sessions/{owner}/mode", response_model=ApiResult[JsonValue])
    async def set_mode(request: Request, owner: UUID, body: BeltModeInput):
        """切换全幅调区或硬件 ROI 实测。"""
        return await run_preview_command(
            request, owner, lambda preview: preview.set_mode(body.mode, body.roi, body.motion_band, body.target_fps),
        )

    @router.put("/sessions/{owner}/fps", response_model=ApiResult[JsonValue])
    async def set_fps(request: Request, owner: UUID, body: BeltFpsInput):
        """测试固定帧率或在全幅模式恢复自由取流。"""
        return await run_preview_command(request, owner, lambda preview: preview.set_fps(body.target_fps))

    @router.put("/sessions/{owner}/optics", response_model=ApiResult[JsonValue])
    async def set_optics(request: Request, owner: UUID, body: BeltOpticsInput):
        """临时修改光学参数或恢复正式配置。"""
        return await run_preview_command(request, owner, lambda preview: preview.set_optics(**body.model_dump()))

    @router.post("/sessions/{owner}/snapshot", response_model=ApiResult[JsonValue])
    async def save_snapshot(request: Request, owner: UUID):
        """无损保存相机实际交付的一帧。"""
        return await run_preview_command(request, owner, lambda preview: preview.save_snapshot())

    @router.post("/sessions/{owner}/burst", response_model=ApiResult[JsonValue])
    async def start_burst(request: Request, owner: UUID, body: BeltSampleInput):
        """按当前模式开始独立的原始帧连拍。"""
        return await run_preview_command(
            request, owner, lambda preview: preview.start_burst(body.roi, body.motion_band),
        )

    @router.delete("/sessions/{owner}/burst", response_model=ApiResult[JsonValue])
    async def stop_burst(request: Request, owner: UUID):
        """停止连拍并等待已接收的图片与采集参数写完。"""
        return await run_preview_command(request, owner, lambda preview: preview.stop_burst())

    @router.put("/sessions/{owner}/machine-roi", response_model=ApiResult[JsonValue])
    async def save_machine_roi(request: Request, owner: UUID, body: BeltMachineRegionInput):
        """原子写入框选的 ROI 与绝对位移条带。"""
        return await write_machine_capture(request, owner, body, save_fps=False, replace_roi=True)

    @router.put("/sessions/{owner}/machine-fps", response_model=ApiResult[JsonValue])
    async def save_machine_fps(request: Request, owner: UUID, body: BeltMachineFpsInput):
        """写入当前硬件确认的帧率，按确认项同步保存区域。"""
        return await write_machine_capture(request, owner, body, save_fps=True, replace_roi=body.sync_roi)

    return router
