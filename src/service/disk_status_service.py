"""提供证据目录所在磁盘的容量查询。"""

from pathlib import Path
import shutil

import yaml

from src.config_util import read_configuration_settings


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
    """读取证据目录所在磁盘的容量并判断状态。"""
    try:
        existing_path = find_existing_path(evidence_directory.resolve())
        usage = shutil.disk_usage(existing_path)
        total_bytes = int(usage.total)
        used_bytes = int(usage.used)
        free_bytes = int(usage.free)
        if total_bytes <= 0 or used_bytes < 0 or free_bytes < 0:
            return unavailable_disk_status()
        if free_bytes <= WARNING_THRESHOLD_BYTES:
            status = "critical"
        elif free_bytes <= NORMAL_THRESHOLD_BYTES:
            status = "warning"
        else:
            status = "normal"
        volume = existing_path.drive or existing_path.anchor or str(existing_path)
        return {
            "available": True,
            "volume": volume,
            "total_bytes": total_bytes,
            "used_bytes": used_bytes,
            "free_bytes": free_bytes,
            "status": status,
        }
    except (OSError, ValueError):
        return unavailable_disk_status()


class DiskStatusService:
    """按最新配置读取证据目录所在磁盘容量。"""

    def __init__(self, configuration_directory: Path) -> None:
        self.configuration_directory = configuration_directory

    def get_disk_status(self) -> dict:
        """读取当前配置对应磁盘的状态。"""
        try:
            settings = read_configuration_settings(self.configuration_directory)
            evidence_directory = settings["evidence_directory"]
        except (OSError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError):
            return unavailable_disk_status()
        return get_disk_status(evidence_directory)
