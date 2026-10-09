"""验证 GPU 显存查询接口的响应结构和本机会话认证。"""

import inspect
from pathlib import Path
from unittest.mock import Mock

from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.service import gpu_memory_service


TOKEN = "test-only-ephemeral-token-0000000000000000"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def create_configuration_directory(directory: Path) -> Path:
    """创建 GPU 接口测试所需的最小配置目录。

    Args:
        directory: pytest 提供的临时目录。

    Returns:
        Path(...)  # 包含最小 config.yaml 的配置目录
    """
    (directory / "config.yaml").write_text(
        "application:\n  database_path: data.sqlite3\n  evidence_directory: evidence\n"
        "camera:\n  mvs_development_directory: sdk\n  camera_gain: 1.0\n"
        "ocr: {}\nfrequency: {}\nmachine: {}\n"
        "io:\n  modbus_serial_port: COM8\n  io_machine_channels: {}\n",
        encoding="utf-8",
    )
    return directory


def test_gpu_memory_endpoint_returns_contract_and_reads_each_request(tmp_path, monkeypatch):
    """验证接口使用统一响应格式且每次请求读取最新显存。

    Args:
        tmp_path: pytest 提供的临时目录。
        monkeypatch: pytest 属性替换工具。

    Returns:
        None  # 两次请求均返回约定字段且使用了不同显存值
    """
    configuration_directory = create_configuration_directory(tmp_path)
    usage_reader = Mock(side_effect=[
        {"available": True, "used_gb": 1.25, "total_gb": 8.0},
        {"available": True, "used_gb": 2.5, "total_gb": 8.0},
    ])
    monkeypatch.setattr(gpu_memory_service, "get_gpu_memory_usage", usage_reader)
    application = create_app(configuration_directory, token=TOKEN)

    with TestClient(application, base_url="http://127.0.0.1", client=("127.0.0.1", 51100)) as client:
        first_response = client.get("/api/v1/system/gpu-memory", headers=AUTH)
        second_response = client.get("/api/v1/system/gpu-memory", headers=AUTH)

    assert first_response.status_code == 200
    assert first_response.json() == {
        "success": True,
        "data": {"available": True, "used_gb": 1.25, "total_gb": 8.0},
        "message": "",
    }
    assert second_response.json()["data"]["used_gb"] == 2.5
    assert second_response.headers["cache-control"] == "no-store"
    assert usage_reader.call_count == 2


def test_gpu_memory_endpoint_returns_unavailable_without_gpu(tmp_path, monkeypatch):
    """验证显存不可用时接口仍返回 HTTP 200 和空数值。

    Args:
        tmp_path: pytest 提供的临时目录。
        monkeypatch: pytest 属性替换工具。

    Returns:
        None  # 不可用状态仍按成功响应返回
    """
    configuration_directory = create_configuration_directory(tmp_path)
    monkeypatch.setattr(
        gpu_memory_service,
        "get_gpu_memory_usage",
        lambda: {"available": False, "used_gb": None, "total_gb": None},
    )
    application = create_app(configuration_directory, token=TOKEN)

    with TestClient(application, base_url="http://127.0.0.1", client=("127.0.0.1", 51101)) as client:
        response = client.get("/api/v1/system/gpu-memory", headers=AUTH)

    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "data": {"available": False, "used_gb": None, "total_gb": None},
        "message": "",
    }


def test_gpu_memory_endpoint_requires_existing_session_token(tmp_path):
    """验证显存接口沿用现有本机会话认证。

    Args:
        tmp_path: pytest 提供的临时目录。

    Returns:
        None  # 缺少令牌时请求被拒绝
    """
    application = create_app(create_configuration_directory(tmp_path), token=TOKEN)

    with TestClient(application, base_url="http://127.0.0.1", client=("127.0.0.1", 51102)) as client:
        response = client.get("/api/v1/system/gpu-memory")

    assert response.status_code == 401
    assert response.json()["success"] is False


def test_gpu_memory_endpoint_is_sync_route_for_thread_pool_execution(tmp_path):
    """验证显存路由使用同步处理函数。

    Args:
        tmp_path: pytest 提供的临时目录。

    Returns:
        None  # 路由端点不是异步函数
    """
    application = create_app(create_configuration_directory(tmp_path), token=TOKEN)
    route = next(
        route
        for route in iter_route_contexts(application.routes)
        if route.path == "/api/v1/system/gpu-memory"
    )

    assert route.endpoint.__name__ == "get_gpu_memory"
    assert not inspect.iscoroutinefunction(route.endpoint)
