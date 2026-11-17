"""验证每机时间表的校验、整体保存事务和监测运行保护。"""

from tests.machine_schedule_helpers import read_machine, save_machine_schedule

import math
import sqlite3
from contextlib import nullcontext

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from src.api.machine_routes import create_machine_router
from src.runtime import runtime_host as host_module
from src.runtime.runtime_host import RuntimeHost
from src.database import initialize_database_schema
from src.exceptions import MachineServiceError
from src.capture_schedule import CaptureScheduleStep, parse_capture_schedule
from src.repo.machine_repo import MachineRepo
from src.service.machine_service import MachineService


@pytest.fixture
def machine_service(tmp_path):
    """建立两台机器和真实 SQLite 时间表存储。"""
    database_path = tmp_path / "machines.sqlite3"
    initialize_database_schema(database_path)
    repository = MachineRepo(database_path)
    repository.insert("机器一", "CAM1", "FREQ1")
    repository.insert("机器二", "CAM2", "FREQ2")
    return MachineService(repository)


def test_new_database_stores_schedules_in_machine_and_uses_empty_default(machine_service):
    # 新库直接使用机器字段，不创建独立时间表。
    database_path = machine_service.machine_repo.database_path
    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'machine_frame_rate_schedule'"
        ).fetchone() is None
        assert connection.execute("SELECT capture_schedule_json FROM machine ORDER BY id").fetchall() == [
            ("[]",),
            ("[]",),
        ]
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE machine SET capture_schedule_json = NULL WHERE id = 1")


def test_schedule_only_save_updates_machine_timestamp_and_preserves_other_machine(machine_service):
    # 时间表写入统一刷新机器的修改时间。
    database_path = machine_service.machine_repo.database_path
    with sqlite3.connect(database_path) as connection:
        connection.execute("UPDATE machine SET updated_at = '2000-01-01 00:00:00' WHERE id = 1")
    other_machine = machine_service.list_machines()["machines"][1]
    save_machine_schedule(machine_service, 1, [{
        "after_ms": 0,
        "fps": 12,
    }])
    machines = machine_service.list_machines()["machines"]
    assert machines[0]["updated_at"] != "2000-01-01 00:00:00"
    assert machines[1] == other_machine
    assert read_machine(machine_service, 2)["schedule"] == []


@pytest.mark.parametrize(
    "schedule, reason",
    [
        ([], "至少配置一档"),
        ([{
            "after_ms": 1,
            "fps": 5,
        }], "第一档"),
        ([{
            "after_ms": -1,
            "fps": 5,
        }], "非负整数"),
        ([{
            "after_ms": True,
            "fps": 5,
        }], "非负整数"),
        ([{
            "after_ms": 0.5,
            "fps": 5,
        }], "非负整数"),
        ([{
            "after_ms": 0,
            "fps": 0,
        }], "大于零"),
        ([{
            "after_ms": 0,
            "fps": -1,
        }], "大于零"),
        ([{
            "after_ms": 0,
            "fps": True,
        }], "有限数值"),
        ([{
            "after_ms": 0,
            "fps": math.inf,
        }], "有限数值"),
        ([{
            "after_ms": 0,
            "fps": math.nan,
        }], "有限数值"),
        ([{
            "after_ms": 0,
            "fps": 10**400,
        }], "有限数值"),
        ([{
            "after_ms": 0,
            "fps": "5",
        }], "有限数值"),
        ([{"after_ms": 0}], "必须包含"),
        ([{
            "after_ms": 0,
            "fps": 5,
        }, {
            "after_ms": 0,
            "fps": 10,
        }], "晚于上一档"),
        ([{
            "after_ms": 0,
            "fps": 5,
        }, {
            "after_ms": 2000,
            "fps": 4,
        }], "不能低于"),
    ],
)
def test_invalid_schedule_does_not_replace_saved_configuration(machine_service, schedule, reason):
    # 先保存有效基线，再提交非法的新配置。
    baseline = [{
        "after_ms": 0,
        "fps": 5,
    }]
    save_machine_schedule(machine_service, 1, baseline)
    with pytest.raises(MachineServiceError, match=reason):
        save_machine_schedule(machine_service, 1, schedule)

    # 保存失败后，数据库中的基线保持完整。
    assert read_machine(machine_service, 1)["schedule"] == baseline
    assert read_machine(machine_service, 2)["schedule"] == []


def test_machine_schedules_are_independent_and_snapshots_do_not_change(machine_service):
    # 不同机器保存不同时间表，同值档位和晚于安全时限的档位仍然合法。
    first_schedule = [
        {
            "after_ms": 0,
            "fps": 5,
        },
        {
            "after_ms": 6000,
            "fps": 5,
        },
    ]
    save_machine_schedule(machine_service, 1, first_schedule)
    save_machine_schedule(machine_service, 2, [{
        "after_ms": 0,
        "fps": 7,
    }])
    first_snapshot = MachineService.parse_machine_capture_schedule(read_machine(machine_service, 1))

    # 修改机器一后，旧快照和机器二均保持原值。
    save_machine_schedule(machine_service, 1, [{
        "after_ms": 0,
        "fps": 9,
    }])
    assert first_snapshot == (CaptureScheduleStep(0, 5), CaptureScheduleStep(6000, 5))
    snapshot = MachineService.parse_machine_capture_schedule(read_machine(machine_service, 1))
    assert snapshot == (CaptureScheduleStep(0, 9),)
    snapshot = MachineService.parse_machine_capture_schedule(read_machine(machine_service, 2))
    assert snapshot == (CaptureScheduleStep(0, 7),)
    reread = MachineService(MachineRepo(machine_service.machine_repo.database_path))
    assert MachineService.parse_machine_capture_schedule(read_machine(reread, 1)) == (CaptureScheduleStep(0, 9),)


def test_missing_and_deleted_machines_report_clear_errors(machine_service):
    # 旧机器不自动生成默认帧率，读取运行配置时提示对应机器。
    with pytest.raises(MachineServiceError, match="机器一.*拍摄时间表"):
        MachineService.parse_machine_capture_schedule(read_machine(machine_service, 1))
    machine_service.machine_repo.soft_delete(1)
    with pytest.raises(MachineServiceError, match="不存在"):
        save_machine_schedule(machine_service, 1, [{
            "after_ms": 0,
            "fps": 5,
        }])


def test_startup_requires_schedules_only_for_enabled_machines(machine_service):
    """停用机器不阻止启动，重新启用时必须补齐该机时间表。"""
    # 只给启用的机器配置时间表。
    save_machine_schedule(machine_service, 1, [
        {
            "after_ms": 0,
            "fps": 5,
        },
    ])
    machine_service.update_machine(2, "机器二", "CAM2", "FREQ2", enabled=False)
    for machine in machine_service.machine_repo.list_enabled():
        MachineService.parse_machine_capture_schedule(machine)

    # 启用未配置的机器时，提示该机缺少时间表。
    machine_service.update_machine(2, "机器二", "CAM2", "FREQ2", enabled=True)
    with pytest.raises(MachineServiceError, match="机器二.*拍摄时间表"):
        for machine in machine_service.machine_repo.list_enabled():
            MachineService.parse_machine_capture_schedule(machine)


@pytest.fixture
def machine_api(machine_service, monkeypatch, tmp_path):
    """使用真实命令锁，仅替换跨进程硬件锁。"""
    monkeypatch.setattr(host_module, "HardwareOwnershipLock", nullcontext)
    application = FastAPI()
    application.state.machine_service = machine_service
    host = RuntimeHost(tmp_path, machine_service.list_machines)
    application.state.runtime_host = host
    application.include_router(create_machine_router())
    return (
        application,
        host,
    )


@pytest.mark.parametrize("method", ["get", "put"])
def test_removed_schedule_endpoints_are_not_registered(machine_api, method):
    application, _ = machine_api
    with TestClient(application) as client:
        options = {} if method == "get" else {"json": {"schedule": [{
            "after_ms": 0,
            "fps": 10,
        }]}}
        response = getattr(client, method)("/machines/1/frame-rate-schedule", **options)
    assert response.status_code == 404
    assert not any("frame-rate-schedule" in path for path in application.openapi()["paths"])


@pytest.mark.parametrize("status", ["starting", "running", "stopping", "stopped"])
@pytest.mark.parametrize("endpoint", ["/machines/1"])
def test_machine_and_schedule_saves_share_monitoring_guard(machine_api, machine_service, status, endpoint):
    application, host = machine_api
    host.status = status
    original_machines = machine_service.list_machines()
    original_schedule = read_machine(machine_service, 1)
    payload = {
        "schedule": [{
            "after_ms": 0,
            "fps": 5,
        }],
    }
    if endpoint == "/machines/1":
        payload.update({
            "machine_name": "新机器名",
            "camera_serial": "CAM1",
            "frequency_meter_serial": "FREQ1",
            "roi_x": 16,
            "roi_y": 20,
            "roi_width": 640,
            "roi_height": 400,
        })

    # 两个写入入口都由真实运行锁保护。
    with TestClient(application) as client:
        response = client.put(endpoint, json=payload)
    if status == "stopped":
        assert response.json()["success"]
        assert read_machine(machine_service, 1)["schedule"] == payload["schedule"]
    else:
        assert response.status_code == 409
        assert machine_service.list_machines() == original_machines
        assert read_machine(machine_service, 1) == original_schedule


@pytest.mark.parametrize("endpoint", ["/machines/1"])
def test_cleanup_failure_keeps_machine_and_schedule_locked(machine_api, endpoint):
    application, host = machine_api
    host.cleanup_failed = True
    payload = {
        "machine_name": "机器一",
        "camera_serial": "CAM1",
        "frequency_meter_serial": "FREQ1",
        "schedule": [{
            "after_ms": 0,
            "fps": 5,
        }],
    }
    if endpoint.endswith("frame-rate-schedule"):
        payload = {"schedule": payload["schedule"]}
    with TestClient(application) as client:
        assert client.put(endpoint, json=payload).status_code == 409


@pytest.mark.parametrize("method,machine_id", [("post", 3), ("put", 1)])
def test_machine_api_saves_identity_roi_and_schedule_together(machine_api, machine_service, method, machine_id):
    application, _ = machine_api
    payload = {
        "machine_name": "新机器名",
        "camera_serial": "NEWCAM",
        "frequency_meter_serial": "NEWFREQ",
        "roi_x": 32,
        "roi_y": 48,
        "roi_width": 640,
        "roi_height": 160,
        "schedule": [{
            "after_ms": 0,
            "fps": 15,
        }],
    }
    with TestClient(application) as client:
        response = getattr(client, method)("/machines" if method == "post" else "/machines/1", json=payload)
    assert response.json()["success"]
    saved = next(row for row in machine_service.list_machines()["machines"] if row["id"] == machine_id)
    assert saved["machine_name"] == "新机器名"
    assert (saved["roi_x"], saved["roi_y"], saved["roi_width"], saved["roi_height"]) == (32, 48, 640, 160)
    assert read_machine(machine_service, machine_id)["schedule"] == payload["schedule"]
    assert read_machine(machine_service, 2)["schedule"] == []


@pytest.mark.parametrize("method", ["post", "put"])
@pytest.mark.parametrize("schedule", [[], [{
    "after_ms": 0,
    "fps": 0,
}], None])
def test_invalid_combined_schedule_preserves_machine_and_roi(machine_api, machine_service, method, schedule):
    application, _ = machine_api
    original = machine_service.list_machines()
    payload = {
        "machine_name": "新机器名",
        "camera_serial": "NEWCAM",
        "frequency_meter_serial": "NEWFREQ",
        "roi_x": 32,
        "roi_y": 48,
        "roi_width": 640,
        "roi_height": 160,
        "schedule": schedule,
    }
    with TestClient(application) as client:
        response = getattr(client, method)("/machines" if method == "post" else "/machines/1", json=payload)
    assert not response.is_success or not response.json()["success"]
    if schedule is not None:
        assert response.json()["data"]["field"] == "schedule"
    assert machine_service.list_machines() == original
    assert read_machine(machine_service, 1)["schedule"] == []


@pytest.mark.parametrize("create", [True, False])
def test_schedule_database_failure_rolls_back_machine_fields_and_roi(machine_service, create):
    # 模拟整条机器配置写入语句执行后的数据库错误。
    save_machine_schedule(machine_service, 1, [{
        "after_ms": 0,
        "fps": 5,
    }])
    original = machine_service.list_machines()
    original_schedule = read_machine(machine_service, 1)
    with sqlite3.connect(machine_service.machine_repo.database_path) as connection:
        trigger_event = "AFTER INSERT" if create else "AFTER UPDATE OF capture_schedule_json"
        connection.execute(
            f"CREATE TRIGGER fail_schedule {trigger_event} ON machine "
            "BEGIN SELECT RAISE(ABORT, 'schedule write failed'); END"
        )

    # 新增和编辑均完整回滚，其他机器的时间表保持不变。
    arguments = {
        "roi_settings": {
            "roi_x": 8,
            "roi_y": 16,
            "roi_width": 800,
            "roi_height": 200,
        },
        "schedule": [{
            "after_ms": 0,
            "fps": 25,
        }],
    }
    with pytest.raises(MachineServiceError, match="机器保存失败"):
        if create:
            machine_service.create_machine("新机器名", "NEWCAM", "NEWFREQ", **arguments)
        else:
            machine_service.update_machine(1, "新机器名", "NEWCAM", "NEWFREQ", **arguments)
    assert machine_service.list_machines() == original
    assert read_machine(machine_service, 1) == original_schedule
    assert read_machine(machine_service, 2)["schedule"] == []


def test_identity_only_update_keeps_existing_schedule(machine_service):
    baseline = [{
        "after_ms": 0,
        "fps": 20,
    }]
    save_machine_schedule(machine_service, 1, baseline)
    machine_service.update_machine(1, "机器一", "CAM1", "FREQ1", enabled=False)
    assert read_machine(machine_service, 1)["schedule"] == baseline


def test_schedule_parser_returns_immutable_steps():
    schedule = [
        {
            "after_ms": 0,
            "fps": 5,
        },
        {
            "after_ms": 2000,
            "fps": 10,
        },
    ]
    steps = parse_capture_schedule(schedule)
    schedule[0]["fps"] = 99
    assert steps == (CaptureScheduleStep(0, 5), CaptureScheduleStep(2000, 10))


@pytest.mark.parametrize("legacy_exposure", [None, True, -1, 80, 500_000, "invalid"])
def test_legacy_exposure_is_ignored_when_loading_and_saving(machine_service, legacy_exposure):
    """旧曝光字段不参与校验、接口返回和新保存内容。"""
    legacy_schedule = [
        {
            "after_ms": 0,
            "fps": 5,
            "exposure_time_us": legacy_exposure,
        },
        {
            "after_ms": 2000,
            "fps": 20,
            "exposure_time_us": 100_000,
        },
    ]
    save_machine_schedule(machine_service.machine_repo, 1, legacy_schedule)
    expected_schedule = [
        {
            "after_ms": 0,
            "fps": 5,
        },
        {
            "after_ms": 2000,
            "fps": 20,
        },
    ]
    assert read_machine(machine_service, 1)["schedule"] == expected_schedule
    snapshot = MachineService.parse_machine_capture_schedule(read_machine(machine_service, 1))
    assert snapshot == (CaptureScheduleStep(0, 5), CaptureScheduleStep(2000, 20))

    # 保存后数据库也只保留生效时间和帧率。
    result = save_machine_schedule(machine_service, 1, legacy_schedule)
    assert result["schedule"] == expected_schedule
    assert read_machine(machine_service.machine_repo, 1)["schedule"] == expected_schedule
    save_machine_schedule(machine_service, 2, expected_schedule)
    for machine in machine_service.machine_repo.list_enabled():
        MachineService.parse_machine_capture_schedule(machine)


def test_two_field_schedule_can_be_used_without_exposure(machine_service):
    """仅有时间和帧率的时间表可以直接启动监测。"""
    schedule = [
        {
            "after_ms": 0,
            "fps": 5,
        },
    ]
    for machine_id in (1, 2):
        save_machine_schedule(machine_service.machine_repo, machine_id, schedule)
    for machine in machine_service.machine_repo.list_enabled():
        MachineService.parse_machine_capture_schedule(machine)
    snapshot = MachineService.parse_machine_capture_schedule(read_machine(machine_service, 1))
    assert snapshot == (CaptureScheduleStep(0, 5),)


@pytest.mark.parametrize("step_data", [None, [0, 5], {
    "after_ms": 0,
    "fps": 5,
    "gain": 1,
}])
def test_invalid_schedule_fields_are_rejected(step_data):
    """只兼容已移除的曝光字段，其他非法字段仍然拒绝。"""
    with pytest.raises(ValueError, match="必须包含生效时间和帧率"):
        parse_capture_schedule([step_data])
