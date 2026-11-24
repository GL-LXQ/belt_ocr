"""提供证据目录所在磁盘的容量查询。"""

import shutil
from pathlib import Path

from src.yaml_document import load_yaml_document


NORMAL_THRESHOLD_BYTES = 20_000_000_000
WARNING_THRESHOLD_BYTES = 10_000_000_000


def unavailable_disk_status() -> dict:
    """返回无法读取磁盘时的状态。"""
    return {
        "available": False,
        "volume": None,
        "total_bytes": None,
        "used_bytes": None,
        "free_bytes": None,
        "status": "unavailable",
    }


def find_existing_path(path: Path) -> Path:
    """向上查找最近存在的路径。"""
    current_path = path
    while not current_path.exists() and current_path != current_path.parent:
        current_path = current_path.parent
    return current_path


def get_disk_status(evidence_directory: Path) -> dict:
    """读取证据目录所在磁盘的容量并判断状态。

    Args:
        evidence_directory: 配置中指定的证据目录。

    Returns:
        磁盘容量和状态。无法读取时返回不可用状态。
    """
    # 解析证据目录的实际路径。
    try:
        resolved_directory = evidence_directory.resolve()
    except (OSError, ValueError, RuntimeError):
        return unavailable_disk_status()

    # 查询最近存在的路径所在磁盘的容量。
    try:
        existing_path = find_existing_path(resolved_directory)
        usage = shutil.disk_usage(existing_path)
        total_bytes = int(usage.total)
        used_bytes = int(usage.used)
        free_bytes = int(usage.free)
    except (OSError, ValueError):
        return unavailable_disk_status()

    # 根据剩余容量确定磁盘状态。
    if total_bytes <= 0 or used_bytes < 0 or free_bytes < 0:
        return unavailable_disk_status()
    if free_bytes <= WARNING_THRESHOLD_BYTES:
        status = "critical"
    elif free_bytes <= NORMAL_THRESHOLD_BYTES:
        status = "warning"
    else:
        status = "normal"

    # 返回磁盘标识和容量。
    volume = existing_path.drive or existing_path.anchor or str(existing_path)
    return {
        "available": True,
        "volume": volume,
        "total_bytes": total_bytes,
        "used_bytes": used_bytes,
        "free_bytes": free_bytes,
        "status": status,
    }


class DiskStatusService:
    """按最新配置读取证据目录所在磁盘容量。"""

    def __init__(self, configuration_directory: Path) -> None:
        self.configuration_directory = configuration_directory

    def get_disk_status(self) -> dict:
        """读取当前配置指定的证据磁盘状态。

        Args:
            无外部参数。

        Returns:
            磁盘容量和状态。没有有效证据目录时返回不可用状态。
        """
        # 解析配置目录作为相对路径基准。
        try:
            configuration_directory = self.configuration_directory.resolve()
        except (OSError, ValueError, RuntimeError):
            return unavailable_disk_status()

        # 读取当前配置文件。
        try:
            document = load_yaml_document(configuration_directory / "config.yaml")
        except (OSError, ValueError):
            return unavailable_disk_status()

        # 只读取 application 段中的证据目录。
        application = document.get("application")
        if not isinstance(application, dict):
            return unavailable_disk_status()
        evidence_directory = application.get("evidence_directory")
        if not isinstance(evidence_directory, str) or not evidence_directory.strip():
            return unavailable_disk_status()

        # 查询证据目录所在的磁盘。
        return get_disk_status(configuration_directory / evidence_directory)
