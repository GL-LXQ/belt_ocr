"""提供授权证据列表、延迟图片读取及桌面文件夹解析接口。"""

from io import BytesIO
from threading import BoundedSemaphore
from typing import Literal
from urllib.parse import quote
import warnings

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, Field

from src.api.responses import ResourceStreamingResponse, make_response
from src.async_utils import run_blocking_operation
from src.exceptions import NotFoundError
from src.result import Result
from src.service.cycle_record_service import CycleRecordService
from src.service.evidence_service import EvidenceFile, EvidenceService


THUMBNAIL_SLOTS = BoundedSemaphore(2)


class EvidenceImageData(BaseModel):
    """说明一张无需立即加载的证据图片。"""

    image_id: str
    filename: str
    url: str
    thumbnail_url: str


class EvidencePageData(BaseModel):
    """说明一个证据目录的当前分页结果。"""

    images: list[EvidenceImageData]
    frequency_image: EvidenceImageData | None
    state: Literal[
        "available", "no_images", "missing_directory", "access_denied", "read_error"
    ]
    relative_directory: str | None
    count: int | None
    page: int
    page_size: int
    total_pages: int
    recommended_image_ids: list[str] = Field(default_factory=list)
    suggestion_revision: str | None = None


class EvidencePageResponse(BaseModel):
    """统一封装证据列表响应。"""

    success: bool = True
    data: EvidencePageData
    message: str = ""


class EvidenceDirectoryData(BaseModel):
    """说明记录授权且当前可访问的目录。"""

    directory: str


class EvidenceDirectoryResponse(BaseModel):
    """统一封装桌面文件夹解析响应。"""

    success: bool = True
    data: EvidenceDirectoryData
    message: str = ""


def create_evidence_router(service: CycleRecordService | None = None) -> APIRouter:
    """为既有周期服务创建证据路由，认证由主路由统一执行。

    Args:
        service: 测试使用的周期服务，生产请求从应用生命周期取得。

    Returns:
        APIRouter()  # 包含三个证据端点的路由
    """
    router = APIRouter()

    def resolve_service(request: Request) -> EvidenceService:
        """从应用生命周期或测试注入取得证据服务。

        Args:
            request: 当前 HTTP 请求。

        Returns:
            EvidenceService(...)  # 复用本次应用的周期服务
        """
        cycle_record_service = (
            service if service is not None else request.app.state.cycle_record_service
        )
        return EvidenceService(cycle_record_service)

    @router.get("/records/{cycle_id}/evidence", response_model=EvidencePageResponse)
    def read_evidence_page(
        cycle_id: str,
        request: Request,
        page: int = Query(1, ge=1),
        page_size: int = Query(24, ge=1, le=100),
        suggestion_revision: str | None = Query(None, max_length=64),
    ):
        """读取证据目录，并返回当前页的图片编号、文件名和访问地址。

        Args:
            cycle_id: 周期编号。
            request: 当前 HTTP 请求。
            page: 从一开始的页码。
            page_size: 当前页最大图片数。
            suggestion_revision: 详情正在使用的建议版本，匹配后推荐图优先。

        Returns:
            EvidencePageResponse(...)  # 图片身份、状态、数量与分页字段
        """
        # 读取当前周期的皮带图列表。
        evidence_service = resolve_service(request)
        record = evidence_service.cycle_record_service.get_record(cycle_id)["record"]
        if record is None:
            raise NotFoundError("周期记录不存在。")
        files, state = evidence_service.list_files(cycle_id, record)

        # 只应用详情正在展示的建议，避免重跑时把新图与旧文字绑定。
        recommendation_ids = []
        applied_revision = None
        suggestion = record.get("model_review_suggestion")
        if suggestion is not None and suggestion["revision"] == suggestion_revision:
            recommended_names = set(suggestion["retained_filenames"])
            files.sort(key=lambda image: image.path.name not in recommended_names)
            recommendation_ids = [image.image_id for image in files if image.path.name in recommended_names]
            applied_revision = suggestion_revision

        # 单独查找该周期的表屏截图。
        frequency_file = evidence_service.find_frequency_image(cycle_id, record)

        # 缺图时返回可与离线照片对照的相对目录。
        relative_directory = None
        if state == "missing_directory":
            relative_directory = evidence_service.get_relative_directory(cycle_id, record)

        # 目录异常时不伪造图片数量，成功枚举后才显示现存数量。
        count = len(files) if state in ("available", "no_images") else None
        total_pages = max(1, (len(files) + page_size - 1) // page_size)

        def build_image_data(image: EvidenceFile) -> EvidenceImageData:
            """生成一张证据图的原图和缩略图地址。"""
            url = f"/api/v1/records/{quote(cycle_id, safe='')}/images/{image.image_id}"
            return EvidenceImageData(
                image_id=image.image_id,
                filename=image.path.name,
                url=url,
                thumbnail_url=f"{url}?thumbnail=true",
            )

        # 输出当前页皮带图和独立表屏图。
        return EvidencePageResponse(data=EvidencePageData(
            images=[build_image_data(image) for image in files[(page - 1) * page_size:page * page_size]],
            frequency_image=build_image_data(frequency_file) if frequency_file is not None else None,
            state=state,
            relative_directory=relative_directory,
            count=count,
            page=page,
            page_size=page_size,
            total_pages=total_pages,
            recommended_image_ids=recommendation_ids,
            suggestion_revision=applied_revision,
        ))

    @router.get("/records/{cycle_id}/evidence-directory", response_model=EvidenceDirectoryResponse)
    def read_evidence_directory(cycle_id: str, request: Request):
        """为桌面壳解析真实记录的证据文件夹。

        Args:
            cycle_id: 周期编号。
            request: 当前 HTTP 请求。

        Returns:
            EvidenceDirectoryResponse(data=EvidenceDirectoryData(directory="D:/evidence"))  # 已授权目录
        """
        directory = resolve_service(request).resolve_directory(cycle_id)
        return EvidenceDirectoryResponse(data=EvidenceDirectoryData(directory=str(directory)))

    @router.get("/records/{cycle_id}/images/{image_id}")
    def read_evidence_image(cycle_id: str, image_id: str, request: Request, thumbnail: bool = False):
        """按服务生成的图片编号返回缩略图或分块读取的原图。

        Args:
            cycle_id: 周期编号。
            image_id: 列表接口提供的图片编号。
            request: 当前 HTTP 请求。
            thumbnail: 是否生成有限尺寸的缩略图。

        Returns:
            Response(...)  # 原图、JPEG 缩略图或统一中文错误响应
        """
        # 设置原图和缩略图共用的响应头。
        headers = {
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        }

        # 先取得缩略图名额，避免等待解码时占用文件句柄。
        evidence_service = resolve_service(request)
        if thumbnail:
            with THUMBNAIL_SLOTS:
                image_file, _, _ = evidence_service.open_image(cycle_id, image_id)
                try:
                    # 限制解压大小，生成最大边长为 640 像素的 JPEG 缩略图。
                    with image_file, warnings.catch_warnings():
                        warnings.simplefilter("error", Image.DecompressionBombWarning)
                        with Image.open(image_file) as source:
                            if source.format not in ("JPEG", "BMP"):
                                raise UnidentifiedImageError("证据不是 JPEG 或 BMP 图片。")
                            source.thumbnail((640, 640))
                            thumbnail_image = source.convert("RGB")
                except (OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
                    return make_response(Result.error("图片无法解码，原始文件仍保留。"), 422)

            # 使用已解码的缩略图编码响应，文件句柄和解码名额均已释放。
            try:
                with thumbnail_image, BytesIO() as buffer:
                    thumbnail_image.save(buffer, format="JPEG", quality=82)
                    return Response(buffer.getvalue(), media_type="image/jpeg", headers=headers)
            except (OSError, ValueError):
                return make_response(Result.error("图片无法解码，原始文件仍保留。"), 422)

        # 根据原图文件头确定响应格式。
        image_file, filename, size = evidence_service.open_image(cycle_id, image_id)
        try:
            image_signature = image_file.read(2)
            image_file.seek(0)
            media_type = {b"\xff\xd8": "image/jpeg", b"BM": "image/bmp"}.get(
                image_signature
            )
            if media_type is None:
                raise UnidentifiedImageError("证据不是 JPEG 或 BMP 图片。")
        except (OSError, ValueError):
            image_file.close()
            return make_response(Result.error("图片无法识别，原始文件仍保留。"), 422)

        # 原图分块读取，不在服务端缓存完整图片。
        def iterate_image():
            """从已打开的文件逐块读取图片。

            Args:
                无。

            Returns:
                bytes  # 每块最多 65536 字节的原图内容
            """
            while image_chunk := image_file.read(65536):
                yield image_chunk

        headers["Content-Length"] = str(size)
        headers["Content-Disposition"] = f"inline; filename*=UTF-8''{quote(filename, safe='')}"
        return ResourceStreamingResponse(
            iterate_image(),
            media_type=media_type,
            headers=headers,
            release=lambda: run_blocking_operation(image_file.close),
        )

    return router
