"""登记磁盘状态查询接口。"""

from pathlib import Path

from fastapi import APIRouter

from src.api.models import ApiResult, DiskStatus
from src.api.responses import make_response
from src.result import Result
from src.service.disk_status_service import DiskStatusService


def create_disk_status_router(configuration_directory: Path) -> APIRouter:
    """创建证据目录所在磁盘的查询路由。"""
    router = APIRouter()
    service = DiskStatusService(configuration_directory)

    @router.get("/system/disk-status", response_model=ApiResult[DiskStatus], name="disk_status")
    def get_disk_status():
        """读取证据存储磁盘的容量状态。"""
        return make_response(Result.ok(service.get_disk_status()))

    return router
