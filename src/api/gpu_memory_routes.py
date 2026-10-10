"""登记 GPU 显存查询接口。"""

from fastapi import APIRouter

from src.api.models import ApiResult, GpuMemoryStatus
from src.api.responses import make_response
from src.result import Result
from src.service.gpu_memory_service import GpuMemoryPeakMonitor


def create_gpu_memory_router(gpu_memory_monitor: GpuMemoryPeakMonitor | None = None) -> APIRouter:
    """创建 GPU 显存查询路由。

    Args:
        gpu_memory_monitor: 应用实例共享的 GPU 显存监控对象。

    Returns:
        APIRouter(...)  # 包含当前 GPU 显存查询接口
    """
    router = APIRouter()
    monitor = gpu_memory_monitor or GpuMemoryPeakMonitor()

    @router.get("/system/gpu-memory", response_model=ApiResult[GpuMemoryStatus], name="gpu_memory")
    def get_gpu_memory():
        """读取 GPU 0 的当前整卡显存。

        Args:
            无外部参数，认证由现有本机会话中间件完成。

        Returns:
            ApiResult(
                success=True,  # 查询是否成功
                data={
                    "available": True,  # 是否成功读取显存
                    "used_gb": 4.8,  # 当前已使用显存，单位为 GiB
                    "total_gb": 8.0,  # GPU 可报告的总显存，单位为 GiB
                    "peak_gb": 6.4,  # 本次监测峰值，单位为 GiB
                },
                message="",  # 返回提示
            )
        """
        usage = monitor.get_memory_status()
        return make_response(Result.ok(usage))

    return router
