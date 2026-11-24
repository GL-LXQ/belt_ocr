from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.disk_status_routes import create_disk_status_router
from src.service import disk_status_service


def test_disk_status_reads_usage_and_thresholds(monkeypatch):
    monkeypatch.setattr(
        disk_status_service.shutil,
        "disk_usage",
        lambda path: SimpleNamespace(total=100, used=75, free=25_000_000_001),
    )

    result = disk_status_service.get_disk_status(Path("D:/evidence"))

    assert result["available"] is True
    assert result["free_bytes"] == 25_000_000_001
    assert result["status"] == "normal"


def test_disk_status_threshold_boundaries(monkeypatch):
    for free_bytes, expected_status in (
        (20_000_000_000, "warning"),
        (10_000_000_000, "critical"),
    ):
        monkeypatch.setattr(
            disk_status_service.shutil,
            "disk_usage",
            lambda path, free=free_bytes: SimpleNamespace(total=100, used=0, free=free),
        )
        assert disk_status_service.get_disk_status(Path("D:/evidence"))["status"] == expected_status


def test_disk_status_returns_unavailable_on_os_error(monkeypatch):
    def raise_error(path):
        raise OSError("disk unavailable")

    monkeypatch.setattr(disk_status_service.shutil, "disk_usage", raise_error)

    result = disk_status_service.get_disk_status(Path("D:/evidence"))

    assert result == {
        "available": False,
        "volume": None,
        "total_bytes": None,
        "used_bytes": None,
        "free_bytes": None,
        "status": "unavailable",
    }


@pytest.mark.parametrize(
    "configuration_bytes",
    [
        None,
        b"application: [unterminated\n",
        b"- invalid\n",
        b"application: [invalid]\n",
        b"application: {}\n",
        b"camera:\n  evidence_directory: storage\n",
        b"application:\n  evidence_directory: null\n",
        b"application:\n  evidence_directory: ''\n",
        b"application:\n  evidence_directory: '  '\n",
        b"application:\n  evidence_directory: false\n",
        b"\xff",
    ],
)
def test_invalid_evidence_configuration_skips_disk_query(tmp_path, monkeypatch, configuration_bytes):
    # 准备缺失或无有效证据目录的配置。
    if configuration_bytes is not None:
        (tmp_path / "config.yaml").write_bytes(configuration_bytes)
    usage_reader = Mock()
    monkeypatch.setattr(disk_status_service.shutil, "disk_usage", usage_reader)

    # 证据目录不可用时直接返回对应状态。
    result = disk_status_service.DiskStatusService(tmp_path).get_disk_status()
    assert result == disk_status_service.unavailable_disk_status()
    usage_reader.assert_not_called()


def test_disk_status_route_reloads_only_configured_evidence_directory(tmp_path, monkeypatch):
    # 创建配置目录和两个用于查询容量的目录。
    configuration_directory = tmp_path / "configuration"
    previous_directory = tmp_path / "previous"
    current_directory = tmp_path / "current"
    for directory in (configuration_directory, previous_directory, current_directory):
        directory.mkdir()

    # 写入证据路径和无效的其他业务段落。
    configuration_path = configuration_directory / "config.yaml"
    configuration_path.write_text(
        "application:\n  evidence_directory: ../previous/not-created\ncamera: [invalid]\nio: false\n",
        encoding="utf-8",
    )

    # 构建磁盘状态路由并记录容量查询路径。
    usage_reader = Mock(return_value=SimpleNamespace(total=64_000_000_000, used=39_000_000_000, free=25_000_000_000))
    monkeypatch.setattr(disk_status_service.shutil, "disk_usage", usage_reader)
    application = FastAPI()
    application.include_router(create_disk_status_router(configuration_directory))
    route = "/system/disk-status"
    with TestClient(application) as client:
        # 相对路径从配置目录解析，未创建的证据目录使用最近存在的父目录。
        response = client.get(route)
        assert response.status_code == 200
        assert response.json()["data"]["status"] == "normal"
        usage_reader.assert_called_once_with(previous_directory.resolve())

        # 配置删除后再次查询，接口返回不可用状态。
        configuration_path.unlink()
        usage_reader.reset_mock()
        response = client.get(route)
        assert response.status_code == 200
        assert response.json()["data"] == disk_status_service.unavailable_disk_status()
        usage_reader.assert_not_called()

        # 配置恢复后使用新写入的绝对证据路径。
        configuration_path.write_text(
            yaml.safe_dump({"application": {"evidence_directory": str(current_directory)}}),
            encoding="utf-8",
        )
        response = client.get(route)
        assert response.status_code == 200
        assert response.json()["data"]["status"] == "normal"
        usage_reader.assert_called_once_with(current_directory.resolve())


def test_disk_status_returns_unavailable_when_evidence_path_has_link_loop(tmp_path, monkeypatch):
    # 模拟证据路径解析时遇到循环链接。
    evidence_directory = tmp_path / "loop"
    path_resolver = Path.resolve

    def resolve_evidence_path(path, *args, **kwargs):
        """解析指定证据路径时报告循环链接。"""
        if path == evidence_directory:
            raise RuntimeError("Symlink loop")
        return path_resolver(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve_evidence_path)

    # 循环链接无法解析时返回不可用状态。
    assert disk_status_service.get_disk_status(evidence_directory) == disk_status_service.unavailable_disk_status()
