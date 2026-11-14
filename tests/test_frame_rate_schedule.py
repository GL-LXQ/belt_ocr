"""验证每机时间表的保存校验、独立持久化和运行中编辑入口。"""

import math
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from src.api.machine_routes import create_machine_router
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
    machine_service.save_capture_schedule(1, baseline)
    with pytest.raises(MachineServiceError, match=reason):
        machine_service.save_capture_schedule(1, schedule)

    # 保存失败后，数据库中的基线保持完整。
    assert machine_service.get_capture_schedule(1)["schedule"] == baseline
    assert machine_service.get_capture_schedule(2)["schedule"] == []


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
    machine_service.save_capture_schedule(1, first_schedule)
    machine_service.save_capture_schedule(2, [{
        "after_ms": 0,
        "fps": 7,
    }])
    first_snapshot = machine_service.load_capture_schedule(1)

    # 修改机器一后，旧快照和机器二均保持原值。
    machine_service.save_capture_schedule(1, [{
        "after_ms": 0,
        "fps": 9,
    }])
    assert first_snapshot == (CaptureScheduleStep(0, 5), CaptureScheduleStep(6000, 5))
    assert machine_service.load_capture_schedule(1) == (CaptureScheduleStep(0, 9),)
    assert machine_service.load_capture_schedule(2) == (CaptureScheduleStep(0, 7),)
    reread = MachineService(MachineRepo(machine_service.machine_repo.database_path))
    assert reread.load_capture_schedule(1) == (CaptureScheduleStep(0, 9),)


def test_missing_and_deleted_machines_report_clear_errors(machine_service):
    # 旧机器不自动生成默认帧率，读取运行配置时提示对应机器。
    with pytest.raises(MachineServiceError, match="机器一.*拍摄时间表"):
        machine_service.load_capture_schedule(1)
    machine_service.machine_repo.soft_delete(1)
    with pytest.raises(MachineServiceError, match="不存在"):
        machine_service.save_capture_schedule(1, [{
            "after_ms": 0,
            "fps": 5,
        }])


def test_startup_requires_schedules_only_for_enabled_machines(machine_service):
    """停用机器不阻止启动，重新启用时必须补齐该机时间表。"""
    # 只给启用的机器配置时间表。
    machine_service.save_capture_schedule(1, [
        {
            "after_ms": 0,
            "fps": 5,
        },
    ])
    machine_service.update_machine(2, "机器二", "CAM2", "FREQ2", enabled=False)
    machine_service.validate_enabled_capture_schedules()

    # 启用未配置的机器时，提示该机缺少时间表。
    machine_service.update_machine(2, "机器二", "CAM2", "FREQ2", enabled=True)
    with pytest.raises(MachineServiceError, match="机器二.*拍摄时间表"):
        machine_service.validate_enabled_capture_schedules()


def test_monitoring_allows_schedule_save_without_unlocking_machine_identity(machine_service):
    # 机器信息仍受运行保护，时间表使用独立的保存入口。
    application = FastAPI()
    application.state.machine_service = machine_service
    run_mutation = Mock(side_effect=AssertionError("时间表不应调用机器信息的停止监测保护"))
    application.state.runtime_host = SimpleNamespace(running=True, run_mutation=run_mutation)
    application.include_router(create_machine_router())
    with TestClient(application) as client:
        payload = {
            "schedule": [
                {
                    "after_ms": 0,
                    "fps": 5,
                },
                {
                    "after_ms": 2000,
                    "fps": 10,
                },
            ],
        }
        response = client.put("/machines/1/frame-rate-schedule", json=payload)
        assert response.json()["success"]
        assert client.get("/machines/1/frame-rate-schedule").json()["data"]["schedule"] == payload["schedule"]

    # 时间表保存不修改机器身份，也不调用受保护的机器信息写入。
    assert machine_service.list_machines()["machines"][0]["camera_serial"] == "CAM1"
    run_mutation.assert_not_called()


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
    machine_service.machine_repo.save_capture_schedule(1, legacy_schedule)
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
    assert machine_service.get_capture_schedule(1)["schedule"] == expected_schedule
    assert machine_service.load_capture_schedule(1) == (CaptureScheduleStep(0, 5), CaptureScheduleStep(2000, 20))

    # 保存后数据库也只保留生效时间和帧率。
    result = machine_service.save_capture_schedule(1, legacy_schedule)
    assert result["schedule"] == expected_schedule
    assert machine_service.machine_repo.get_capture_schedule(1)["schedule"] == expected_schedule
    machine_service.save_capture_schedule(2, expected_schedule)
    machine_service.validate_enabled_capture_schedules()


def test_two_field_schedule_can_be_used_without_exposure(machine_service):
    """仅有时间和帧率的时间表可以直接启动监测。"""
    schedule = [
        {
            "after_ms": 0,
            "fps": 5,
        },
    ]
    for machine_id in (1, 2):
        machine_service.machine_repo.save_capture_schedule(machine_id, schedule)
    machine_service.validate_enabled_capture_schedules()
    assert machine_service.load_capture_schedule(1) == (CaptureScheduleStep(0, 5),)


@pytest.mark.parametrize("step_data", [None, [0, 5], {"after_ms": 0, "fps": 5, "gain": 1}])
def test_invalid_schedule_fields_are_rejected(step_data):
    """只兼容已移除的曝光字段，其他非法字段仍然拒绝。"""
    with pytest.raises(ValueError, match="必须包含生效时间和帧率"):
        parse_capture_schedule([step_data])
