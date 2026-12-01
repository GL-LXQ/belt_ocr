"""验证单机固定帧率的校验、整体保存和监测运行保护。"""

import math
import sqlite3
from contextlib import nullcontext

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.app import handle_app_error
from src.api.machine_routes import create_machine_router
from src.database import initialize_database_schema
from src.exceptions import AppError, ConflictError, MachineServiceError, NotFoundError, ValidationError
from src.repo.machine_repo import MachineRepo
from src.runtime import runtime_host as host_module
from src.runtime.runtime_host import RuntimeHost
from src.service.machine_service import MachineService
from tests.machine_fps_helpers import read_machine, save_machine_fps


@pytest.fixture
def machine_service(tmp_path):
    """建立两台机器和真实 SQLite 帧率存储。"""
    database_path = tmp_path / "machines.sqlite3"
    initialize_database_schema(database_path)
    repository = MachineRepo(database_path)
    repository.insert("机器一", "CAM1", "FREQ1")
    repository.insert("机器二", "CAM2", "FREQ2")
    return MachineService(repository)


@pytest.fixture
def machine_api(machine_service, monkeypatch, tmp_path):
    """使用真实命令锁和机器服务。"""
    monkeypatch.setattr(host_module, "HardwareOwnershipLock", nullcontext)
    application = FastAPI()
    application.add_exception_handler(AppError, handle_app_error)
    application.state.machine_service = machine_service
    host = RuntimeHost(tmp_path, machine_service.list_machines)
    application.state.runtime_host = host
    application.include_router(create_machine_router())
    return (
        application,
        host,
    )


def test_new_database_stores_only_fixed_fps_and_leaves_it_unset(machine_service):
    with sqlite3.connect(machine_service.machine_repo.database_path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(machine)")}
        assert "capture_fps" in columns
        assert "capture_schedule_json" not in columns
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'machine_frame_rate_schedule'"
        ).fetchone() is None
        assert connection.execute("SELECT capture_fps FROM machine ORDER BY id").fetchall() == [(None,), (None,)]


def test_fps_update_preserves_other_machine_and_refreshes_modified_time(machine_service):
    # 将首台机器修改时间设为旧值。
    with sqlite3.connect(machine_service.machine_repo.database_path) as connection:
        connection.execute("UPDATE machine SET updated_at = '2000-01-01 00:00:00' WHERE id = 1")
    other_machine = read_machine(machine_service, 2)

    # 保存小数帧率并检查各机独立配置。
    save_machine_fps(machine_service, 1, 12.5)
    machine = read_machine(machine_service, 1)
    assert machine["capture_fps"] == 12.5
    assert machine["updated_at"] != "2000-01-01 00:00:00"
    assert read_machine(machine_service, 2) == other_machine


@pytest.mark.parametrize("capture_fps", [0, -1, True, "5", math.inf, math.nan, 10**400])
def test_invalid_fps_does_not_replace_saved_configuration(machine_service, capture_fps):
    save_machine_fps(machine_service, 1, 5)
    with pytest.raises(ValidationError, match="固定帧率") as raised:
        save_machine_fps(machine_service, 1, capture_fps)
    assert raised.value.field == "capture_fps"
    assert read_machine(machine_service, 1)["capture_fps"] == 5


def test_monitoring_reads_machine_fps_or_reports_missing_configuration(machine_service):
    save_machine_fps(machine_service, 1, 12.5)
    assert MachineService.get_machine_capture_fps(read_machine(machine_service, 1)) == 12.5
    with pytest.raises(MachineServiceError, match="机器二.*固定帧率"):
        MachineService.get_machine_capture_fps(read_machine(machine_service, 2))


@pytest.mark.parametrize("status", ["starting", "running", "stopping", "stopped"])
def test_fps_save_uses_monitoring_guard(machine_api, machine_service, status):
    application, host = machine_api
    host.status = status
    original = machine_service.list_machines()
    payload = {
        "machine_name": "新机器名",
        "camera_serial": "CAM1",
        "frequency_meter_serial": "FREQ1",
        "roi_x": 16,
        "roi_y": 20,
        "roi_width": 640,
        "roi_height": 400,
        "motion_roi_top": 64,
        "motion_roi_bottom": 120,
        "capture_fps": 15.5,
    }
    with TestClient(application) as client:
        response = client.put("/machines/1", json=payload)
    if status == "stopped":
        assert response.json()["success"]
        assert read_machine(machine_service, 1)["capture_fps"] == 15.5
    else:
        assert response.status_code == 409
        assert machine_service.list_machines() == original


def test_cleanup_failure_keeps_fixed_fps_locked(machine_api, machine_service):
    application, host = machine_api
    host.cleanup_failed = True
    payload = {
        "machine_name": "机器一",
        "camera_serial": "CAM1",
        "frequency_meter_serial": "FREQ1",
        "capture_fps": 15.5,
    }
    with TestClient(application) as client:
        assert client.put("/machines/1", json=payload).status_code == 409
    assert read_machine(machine_service, 1)["capture_fps"] is None


@pytest.mark.parametrize("method,machine_id", [("post", 3), ("put", 1)])
def test_machine_api_saves_identity_roi_and_fixed_fps_together(machine_api, method, machine_id):
    application, _ = machine_api
    payload = {
        "machine_name": "新机器名",
        "camera_serial": "NEWCAM",
        "frequency_meter_serial": "NEWFREQ",
        "di_channel": 2,
        "roi_x": 32,
        "roi_y": 48,
        "roi_width": 640,
        "roi_height": 160,
        "motion_roi_top": 64,
        "motion_roi_bottom": 120,
        "capture_fps": 15.5,
    }
    with TestClient(application) as client:
        result = getattr(client, method)("/machines" if method == "post" else "/machines/1", json=payload)
        assert result.json()["success"]
        machines = client.get("/machines").json()["data"]["machines"]
    saved = next(machine for machine in machines if machine["id"] == machine_id)
    assert saved["machine_name"] == "新机器名"
    assert (saved["roi_x"], saved["roi_y"], saved["roi_width"], saved["roi_height"]) == (32, 48, 640, 160)
    assert saved["capture_fps"] == 15.5
    assert "schedule" not in saved


@pytest.mark.parametrize("method", ["post", "put"])
@pytest.mark.parametrize("capture_fps", [0, -1, "5", True, None])
def test_invalid_fps_preserves_machine_and_roi(machine_api, machine_service, method, capture_fps):
    application, _ = machine_api
    original = machine_service.list_machines()
    payload = {
        "machine_name": "新机器名",
        "camera_serial": "NEWCAM",
        "frequency_meter_serial": "NEWFREQ",
        "di_channel": 2,
        "roi_x": 32,
        "roi_y": 48,
        "roi_width": 640,
        "roi_height": 160,
        "motion_roi_top": 64,
        "motion_roi_bottom": 120,
        "capture_fps": capture_fps,
    }
    with TestClient(application) as client:
        result = getattr(client, method)("/machines" if method == "post" else "/machines/1", json=payload)
    assert not result.is_success
    if type(capture_fps) is int:
        assert result.status_code == 400
        assert result.json()["data"]["field"] == "capture_fps"
    else:
        assert result.status_code == 422
    assert machine_service.list_machines() == original


def test_machine_api_rejects_removed_schedule_field(machine_api):
    application, _ = machine_api
    payload = {
        "machine_name": "机器一",
        "camera_serial": "CAM1",
        "frequency_meter_serial": "FREQ1",
        "schedule": [{"after_ms": 0, "fps": 10}],
    }
    with TestClient(application) as client:
        assert client.put("/machines/1", json=payload).status_code == 422
        assert client.get("/machines/1/frame-rate-schedule").status_code == 404


@pytest.mark.parametrize("create", [True, False])
def test_fps_database_failure_rolls_back_machine_fields_and_roi(machine_service, create):
    # 模拟机器配置写入后的数据库错误。
    save_machine_fps(machine_service, 1, 5)
    original = machine_service.list_machines()
    with sqlite3.connect(machine_service.machine_repo.database_path) as connection:
        trigger_event = "AFTER INSERT" if create else "AFTER UPDATE OF capture_fps"
        connection.execute(
            f"CREATE TRIGGER fail_fps {trigger_event} ON machine "
            "BEGIN SELECT RAISE(ABORT, 'fps write failed'); END"
        )

    # 触发错误后核对机器信息、区域和帧率的回滚结果。
    arguments = {
        "roi_settings": {
            "roi_x": 8,
            "roi_y": 16,
            "roi_width": 800,
            "roi_height": 200,
        },
        "motion_settings": {
            "motion_roi_top": 20,
            "motion_roi_bottom": 84,
        },
        "capture_fps": 25,
    }
    with pytest.raises(sqlite3.IntegrityError, match="fps write failed"):
        if create:
            machine_service.create_machine("新机器名", "NEWCAM", "NEWFREQ", di_channel=2, **arguments)
        else:
            machine_service.update_machine(1, "新机器名", "NEWCAM", "NEWFREQ", **arguments)
    assert machine_service.list_machines() == original


def test_machine_api_omission_preserves_existing_fps(machine_api, machine_service):
    application, _ = machine_api
    save_machine_fps(machine_service, 1, 12.5)
    with TestClient(application) as client:
        updated = client.put("/machines/1", json={
            "machine_name": "新机器名",
            "camera_serial": "CAM1",
            "frequency_meter_serial": "FREQ1",
        })
    assert updated.json()["success"]
    assert read_machine(machine_service, 1)["capture_fps"] == 12.5


def test_belt_debug_writes_only_bound_capture_settings(machine_service):
    original = machine_service.list_machines()
    region = (16, 48, 640, 192)
    band = (56, 120)
    saved = machine_service.update_belt_capture_by_serial("CAM1", region, band, 160, replace_roi=True)
    assert saved == {
        "machine_id": 1,
        "machine_name": "机器一",
        "roi": list(region),
        "motion_band": list(band),
        "capture_fps": 160,
    }
    machines = machine_service.list_machines()["machines"]
    assert machines[0] == (original["machines"][0] | {
        "roi_x": 16,
        "roi_y": 48,
        "roi_width": 640,
        "roi_height": 192,
        "motion_roi_top": 56,
        "motion_roi_bottom": 120,
        "capture_fps": 160,
        "updated_at": machines[0]["updated_at"],
    })
    assert machines[1] == original["machines"][1]

    # 只写帧率时，“没有同步 ROI”也表示保留数据库中的位移条带。
    saved = machine_service.update_belt_capture_by_serial("CAM1", region, (120, 160), 80, replace_roi=False)
    assert saved["capture_fps"] == 80 and saved["motion_band"] == list(band)


def test_belt_debug_rejects_invalid_or_unconfirmed_machine_updates(machine_service):
    original = machine_service.list_machines()
    region = (16, 48, 640, 192)
    with pytest.raises(ValidationError, match="条带"):
        machine_service.update_belt_capture_by_serial("CAM1", region, (56, 64), None, replace_roi=True)
    with pytest.raises(ConflictError, match="请确认同步写入"):
        machine_service.update_belt_capture_by_serial("CAM1", region, (56, 120), 160, replace_roi=False)
    with pytest.raises(NotFoundError, match="未绑定"):
        machine_service.update_belt_capture_by_serial("CAM3", region, (56, 120), 160, replace_roi=True)
    assert machine_service.list_machines() == original


def test_belt_debug_capture_settings_roll_back_together(machine_service):
    original = machine_service.list_machines()
    with sqlite3.connect(machine_service.machine_repo.database_path) as connection:
        connection.execute(
            "CREATE TRIGGER fail_belt_update AFTER UPDATE OF capture_fps ON machine "
            "BEGIN SELECT RAISE(ABORT, 'capture write failed'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="capture write failed"):
        machine_service.update_belt_capture_by_serial(
            "CAM1", (16, 48, 640, 192), (56, 120), 160, replace_roi=True,
        )
    assert machine_service.list_machines() == original
