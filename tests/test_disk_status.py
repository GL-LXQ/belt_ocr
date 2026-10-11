from pathlib import Path
from types import SimpleNamespace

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
