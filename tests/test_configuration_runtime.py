import asyncio
import errno
from contextlib import nullcontext
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from src.api.app import create_app, handle_app_error
from src.config_util import (
    DEFAULT_SCHEDULED_RESCAN_CONFIG,
    ScheduledRescanConfig,
    load_config,
    load_scheduled_rescan_config,
    read_log_level,
)
from src.database import initialize_database_schema
from src.exceptions import AppError, ConflictError, ValidationError
from src.ocr_pipeline.config import load_ocr_pipeline_config
from src.repo.machine_repo import MachineRepo
from src.runtime import runtime_host as runtime_host_module
from src.runtime import system_runtime as system_runtime_module
from src.runtime.runtime_host import RuntimeHost
from src.service import configuration_service as configuration_service_module
from src.service.configuration_service import ConfigurationService, EDITABLE_SECTIONS


DEFAULT_SCHEDULE_SETTINGS = {
    "scheduled_rescan.enabled": False,
    "scheduled_rescan.start_time": "02:00",
    "scheduled_rescan.end_time": "06:00",
}


def create_configuration_file(configuration_directory: Path) -> None:
    """创建配置保存测试使用的最小完整配置。"""
    document = {
        "application": {
            "database_path": "database.sqlite3",
            "evidence_directory": "evidence",
        },
        "camera": {
            "mvs_development_directory": "mvs",
            "camera_exposure_time_us": 80.0,
            "camera_gain": 0.0,
            "capture_timeout_ms": 3000,
        },
        "roi": {
            "x": 0,
            "y": 450,
            "w": 1280,
            "h": 224,
        },
        "ocr": {"ocr_result_timeout_ms": 30000},
        "frequency": {
            "minimum_frequency_hz": 0.01,
            "maximum_frequency_hz": 10000.0,
        },
        "machine": {"max_cycle_open_ms": 60000},
        "io": {
            "modbus_serial_port": "COM3",
            "modbus_baudrate": 9600,
            "modbus_unit_id": 1,
        },
    }
    (configuration_directory / "config.yaml").write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )


def test_missing_scheduled_rescan_shows_defaults_until_full_draft_is_saved(tmp_path, caplog):
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    original_bytes = service.configuration_path.read_bytes()
    snapshot = service.read_configuration()
    assert load_scheduled_rescan_config(tmp_path) == DEFAULT_SCHEDULED_RESCAN_CONFIG
    assert "定时离线重扫配置无效，已停用定时调度" in caplog.text
    assert {key: snapshot["settings"][key] for key in DEFAULT_SCHEDULE_SETTINGS} == DEFAULT_SCHEDULE_SETTINGS
    assert service.configuration_path.read_bytes() == original_bytes
    saved = service.save_configuration(
        DEFAULT_SCHEDULE_SETTINGS, lambda: {"machines": []}, expected_revision=snapshot["revision"],
    )
    assert saved["revision"] != snapshot["revision"]
    assert yaml.safe_load(service.configuration_path.read_text(encoding="utf-8"))["scheduled_rescan"] == (
        DEFAULT_SCHEDULED_RESCAN_CONFIG.model_dump()
    )


@pytest.mark.parametrize(
    "raw_section",
    [
        None, [True, "02:00"], "invalid", {"enabled": True, "time": "02:00"},
        {"enabled": True, "start_time": "02:00"},
        {"start_time": "02:00", "end_time": "06:00"},
        {"enabled": True, "start_time": "02:00", "end_time": "02:00"},
    ],
)
def test_invalid_scheduled_rescan_is_disabled_and_repairable(tmp_path, caplog, raw_section):
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    with service.configuration_path.open("a", encoding="utf-8") as output:
        output.write(yaml.safe_dump({"scheduled_rescan": raw_section}))

    assert load_scheduled_rescan_config(tmp_path) == DEFAULT_SCHEDULED_RESCAN_CONFIG
    assert "定时离线重扫配置无效，已停用定时调度" in caplog.text
    assert load_config(tmp_path).database_path == tmp_path / "database.sqlite3"
    snapshot = service.read_configuration()
    assert {key: snapshot["settings"][key] for key in DEFAULT_SCHEDULE_SETTINGS} == DEFAULT_SCHEDULE_SETTINGS

    # 完整草稿中的安全默认值也能修复磁盘上已有的错误段落。
    saved = service.save_configuration(
        DEFAULT_SCHEDULE_SETTINGS, lambda: {"machines": []}, expected_revision=snapshot["revision"],
    )
    assert saved["revision"] != snapshot["revision"]
    assert yaml.safe_load(service.configuration_path.read_text(encoding="utf-8"))["scheduled_rescan"] == (
        DEFAULT_SCHEDULED_RESCAN_CONFIG.model_dump()
    )


@pytest.mark.parametrize("existing_section", ["missing", "legacy", "current"])
def test_scheduled_rescan_save_quotes_times_and_preserves_comments(tmp_path, existing_section):
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    if existing_section != "missing":
        with service.configuration_path.open("a", encoding="utf-8") as output:
            output.write("\nscheduled_rescan: # 定时计划\n  enabled: false # 开关\n")
            if existing_section == "legacy":
                output.write("  time: 02:00 # 执行时刻\n")
            else:
                output.write('  start_time: "02:00" # 执行时刻\n  end_time: "06:00" # 截止时刻\n')

    snapshot = service.read_configuration()
    service.save_configuration(
        {
            "scheduled_rescan.enabled": True,
            "scheduled_rescan.start_time": "23:30",
            "scheduled_rescan.end_time": "10:50",
        },
        lambda: {"machines": []},
        expected_revision=snapshot["revision"],
    )

    saved_text = service.configuration_path.read_text(encoding="utf-8")
    assert '  start_time: "23:30"' in saved_text
    assert '  end_time: "10:50"' in saved_text
    assert "\n  time:" not in saved_text
    if existing_section != "missing":
        assert "scheduled_rescan: # 定时计划" in saved_text
        assert "enabled: true" in saved_text and "# 开关" in saved_text
        assert 'start_time: "23:30" # 执行时刻' in saved_text
    if existing_section == "current":
        assert 'end_time: "10:50" # 截止时刻' in saved_text
    assert load_scheduled_rescan_config(tmp_path) == ScheduledRescanConfig(
        enabled=True, start_time="23:30", end_time="10:50",
    )


def test_application_starts_and_configuration_opens_with_invalid_schedule(tmp_path, caplog):
    create_configuration_file(tmp_path)
    configuration_path = tmp_path / "config.yaml"
    with configuration_path.open("a", encoding="utf-8") as output:
        output.write("\nscheduled_rescan:\n  enabled: true\n  time: 23:30\n")

    app = create_app(tmp_path, token="c" * 32)
    with TestClient(
        app,
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 1),
        headers={"Authorization": "Bearer " + "c" * 32},
    ) as client:
        response = client.get("/api/v1/configuration")
        assert response.status_code == 200
        assert response.json()["data"]["settings"]["scheduled_rescan.enabled"] is False
        assert app.state.rescan_scheduler.config == DEFAULT_SCHEDULED_RESCAN_CONFIG

    assert "定时离线重扫配置无效，已停用定时调度" in caplog.text
    assert load_ocr_pipeline_config(configuration_path).roi.w == 1280


def test_obsolete_archive_section_is_ignored_on_start_and_save(tmp_path):
    create_configuration_file(tmp_path)
    config_file = tmp_path / "config.yaml"
    with config_file.open("a", encoding="utf-8") as output:
        output.write("\narchive:\n  archive_directory: evidence\n  archive_time: 25:75\n")
        output.write("  auto_archive_enabled: obsolete\n")

    # 旧段内的无效时间和重叠路径也不参与启动或保存校验。
    assert load_config(tmp_path).evidence_directory == tmp_path / "evidence"
    service = ConfigurationService(tmp_path)
    original = service.read_configuration()
    assert not any("archive" in key for key in original["settings"])
    saved = service.save_configuration(
        {"evidence_image_format": "bmp"},
        lambda: {"machines": []},
        expected_revision=original["revision"],
    )
    assert saved["settings"]["evidence_image_format"] == "bmp"
    assert load_config(tmp_path).evidence_image_format == "bmp"


@pytest.mark.parametrize("use_explicit_values", [False, True])
def test_runtime_defaults_and_explicit_values(tmp_path: Path, use_explicit_values: bool) -> None:
    # 准备含显式旧值或缺省字段的配置文档。
    create_configuration_file(tmp_path)
    configuration_path = tmp_path / "config.yaml"
    document = yaml.safe_load(configuration_path.read_bytes())
    if use_explicit_values:
        document["application"]["frame_screening_memory_limit_mib"] = 2048
        document["machine"]["max_inflight_cycles"] = 2
        document["machine"]["frame_screening_queue_capacity"] = 256
    else:
        del document["camera"]["capture_timeout_ms"]
        del document["io"]["modbus_baudrate"]
    source_bytes = yaml.safe_dump(document, allow_unicode=True).encode("utf-8")
    configuration_path.write_bytes(source_bytes)

    # 核对运行配置生效的五项数值。
    configuration = load_config(tmp_path)
    values = (
        configuration.frame_screening_memory_limit_mib,
        configuration.capture_timeout_ms,
        configuration.max_inflight_cycles,
        configuration.frame_screening_queue_capacity,
        configuration.modbus_baudrate,
    )
    expected_values = (2048, 3000, 2, 256, 9600) if use_explicit_values else (4096, 5000, 8, 1024, 115200)
    assert values == expected_values

    # 核对配置页保持现有回填范围。
    settings = ConfigurationService(tmp_path).read_configuration()["settings"]
    assert settings["capture_timeout_ms"] == configuration.capture_timeout_ms
    assert ("modbus_baudrate" in settings) is use_explicit_values
    assert configuration_path.read_bytes() == source_bytes


@pytest.mark.parametrize("image_format", [None, "jpg", "bmp"])
def test_evidence_image_format_loads_default_and_configured_values(
    tmp_path: Path,
    image_format: str | None,
) -> None:
    """验证旧配置默认 JPG，显式 JPG 和 BMP 保持原值。"""
    # 为当前场景写入可选的证据图片保存格式。
    create_configuration_file(tmp_path)
    configuration_path = tmp_path / "config.yaml"
    document = yaml.safe_load(configuration_path.read_text(encoding="utf-8"))
    if image_format is not None:
        document["application"]["evidence_image_format"] = image_format
        configuration_path.write_text(
            yaml.safe_dump(document, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )

    # 运行配置和页面快照使用相同的格式默认值。
    configuration = load_config(tmp_path)
    snapshot = ConfigurationService(tmp_path).read_configuration()
    expected_format = image_format or "jpg"
    assert configuration.evidence_image_format == expected_format
    assert snapshot["settings"]["evidence_image_format"] == expected_format


@pytest.mark.parametrize("image_format", ["bmp", "jpg"])
def test_evidence_image_format_saves_to_application_section(
    tmp_path: Path,
    image_format: str,
) -> None:
    """验证保存格式沿用现有配置流程并写回 application。"""
    # 从相反的已保存格式开始读取页面草稿。
    create_configuration_file(tmp_path)
    configuration_path = tmp_path / "config.yaml"
    document = yaml.safe_load(configuration_path.read_text(encoding="utf-8"))
    document["application"]["evidence_image_format"] = (
        "jpg" if image_format == "bmp" else "bmp"
    )
    configuration_path.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()

    # 保存单个格式字段并重新读取页面和运行配置。
    saved_snapshot = service.save_configuration(
        {"evidence_image_format": image_format},
        lambda: {"machines": [{
            "id": 1,
            "enabled": True,
        }]},
        expected_revision=snapshot["revision"],
    )
    saved_document = yaml.safe_load(configuration_path.read_text(encoding="utf-8"))
    assert saved_document["application"]["evidence_image_format"] == image_format
    assert saved_snapshot["settings"]["evidence_image_format"] == image_format
    assert saved_snapshot["restart_required"] is False
    assert load_config(tmp_path).evidence_image_format == image_format


@pytest.mark.parametrize(
    "image_format",
    ["jpeg", "BMP", "png", "", None, True, 85, ["bmp"], {"format": "bmp"}],
)
def test_evidence_image_format_rejects_invalid_configuration_and_drafts(
    tmp_path: Path,
    image_format: object,
) -> None:
    """验证非法格式被启动校验和页面保存拒绝。"""
    # 从合法文件读取页面基线后提交非法格式。
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    configuration_path = tmp_path / "config.yaml"
    original_bytes = configuration_path.read_bytes()
    with pytest.raises(ValidationError) as error_information:
        service.save_configuration(
            {"evidence_image_format": image_format},
            lambda: {"machines": [{
                "id": 1,
                "enabled": True,
            }]},
            expected_revision=snapshot["revision"],
        )
    assert error_information.value.field == "evidence_image_format"
    assert configuration_path.read_bytes() == original_bytes

    # 手工写入相同非法值时，启动读取同样拒绝。
    document = yaml.safe_load(original_bytes)
    document["application"]["evidence_image_format"] = image_format
    configuration_path.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="evidence_image_format 必须是 jpg 或 bmp"):
        load_config(tmp_path)


@pytest.mark.parametrize("line_ending", ["\n", "\r\n"])
def test_configuration_saves_preserve_comments_and_unedited_settings(tmp_path: Path, line_ending: str) -> None:
    """验证连续保存保留中文注释、引号和未编辑的 OCR 参数。"""
    # 写入包含头注释、行尾注释和独立段落的完整配置。
    source = """# 现场系统配置，请保留参数说明。

application:
  database_path: "database.sqlite3" # 业务数据库路径
  evidence_directory: 'evidence'

camera:
  mvs_development_directory: "mvs" # 相机 SDK 路径
  camera_exposure_time_us: 80.0
  camera_gain: 0.0 # 相机增益
  # 两种采集模式共用的超时时间，单位毫秒。
  capture_timeout_ms: 3000 # 现场采集保护

ocr:
  ocr_result_timeout_ms: 30000
  # 保留未在系统页面展示的模型参数。
  angle_list: [0, 180] # 识别角度
  engine: null
  model_directory: 'models/custom'
frequency:
  minimum_frequency_hz: 0.01
  maximum_frequency_hz: 10000.0
machine:
  max_cycle_open_ms: 60000
io:
  modbus_serial_port: COM3
  modbus_baudrate: 9600
  modbus_unit_id: 1 # 从站地址
roi:
  x: 10 # 识别区域左边界
  y: 20
  w: 640
  h: 240
"""
    configuration_path = tmp_path / "config.yaml"
    source_bytes = source.replace("\n", line_ending).encode("utf-8")
    configuration_path.write_bytes(source_bytes)
    original_document = yaml.safe_load(source)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    assert snapshot["revision"] == sha256(source_bytes).hexdigest()
    machine_reader = lambda: {"machines": [{
        "id": 1,
        "enabled": True,
    }]}

    # 没有配置变化时保留文件的原始字节和版本。
    saved = service.save_configuration({}, machine_reader, expected_revision=snapshot["revision"])
    assert saved["revision"] == snapshot["revision"]
    assert configuration_path.read_bytes() == source_bytes

    # 同一服务连续保存采集参数和从站地址。
    for timeout_ms, camera_gain, unit_id in (
        (4500, 2.5, 3),
        (5000, 3.5, 4),
    ):
        snapshot = service.save_configuration(
            {
                "capture_timeout_ms": timeout_ms,
                "camera_gain": camera_gain,
                "modbus_unit_id": unit_id,
            },
            machine_reader,
            expected_revision=snapshot["revision"],
        )

        # 核对全部原注释以及未编辑字段的引号、列表和空行。
        saved_bytes = configuration_path.read_bytes()
        assert snapshot["revision"] == sha256(saved_bytes).hexdigest()
        assert saved_bytes.count(b"\r\n") == (saved_bytes.count(b"\n") if line_ending == "\r\n" else 0)
        saved_source = saved_bytes.decode("utf-8").replace("\r\n", "\n")
        for source_line in source.splitlines():
            if "#" in source_line:
                assert source_line[source_line.index("#"):] in saved_source
        assert 'database_path: "database.sqlite3"' in saved_source
        assert "evidence_directory: 'evidence'" in saved_source
        assert 'mvs_development_directory: "mvs"' in saved_source
        assert "angle_list: [0, 180]" in saved_source
        assert "engine: null" in saved_source
        assert "model_directory: 'models/custom'" in saved_source
        assert "\n\ncamera:\n" in saved_source
        saved_document = yaml.safe_load(saved_source)
        assert saved_document["ocr"] == original_document["ocr"]
        assert saved_document["roi"] == original_document["roi"]
        assert saved_document["io"]["modbus_unit_id"] == unit_id

        # 运行配置重新读取修改后的超时、增益和从站地址。
        configuration = load_config(tmp_path)
        assert configuration.capture_timeout_ms == timeout_ms
        assert configuration.camera_gain == camera_gain
        assert configuration.modbus_unit_id == unit_id
        assert "roi.x" not in snapshot["settings"]

    # 新建服务读取与连续保存后的页面配置保持一致。
    assert ConfigurationService(tmp_path).read_configuration() == snapshot


def test_unchanged_or_rejected_saves_preserve_commented_file(tmp_path: Path) -> None:
    """验证无变化、非法草稿和版本冲突均不改写带注释的配置。"""
    # 为完整配置添加中文头注释和超时字段行尾说明。
    create_configuration_file(tmp_path)
    configuration_path = tmp_path / "config.yaml"
    source = "# 现场配置说明\n\n" + configuration_path.read_text(encoding="utf-8")
    source = source.replace(
        "capture_timeout_ms: 3000",
        "capture_timeout_ms: 3000 # 采集安全超时",
    )
    source += yaml.safe_dump({"scheduled_rescan": DEFAULT_SCHEDULED_RESCAN_CONFIG.model_dump()})
    configuration_path.write_text(source, encoding="utf-8")
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    original_bytes = configuration_path.read_bytes()
    machine_reader = lambda: {"machines": [{
        "id": 1,
        "enabled": True,
    }]}

    # 提交页面完整未修改草稿时，文件字节和版本保持不变。
    draft = {
        name: value
        for name, value in snapshot["settings"].items()
        if name in EDITABLE_SECTIONS
    }
    unchanged = service.save_configuration(
        draft,
        machine_reader,
        expected_revision=snapshot["revision"],
    )
    assert unchanged == snapshot
    assert configuration_path.read_bytes() == original_bytes

    # 非法超时被拒绝后，原注释和读取基线保持不变。
    with pytest.raises(ValidationError):
        service.save_configuration(
            {"capture_timeout_ms": 0},
            machine_reader,
            expected_revision=snapshot["revision"],
        )
    assert configuration_path.read_bytes() == original_bytes
    assert service.source_bytes == original_bytes

    # 外部新增注释后，过期页面保存被拒绝并保留外部文件。
    external_bytes = original_bytes + "\n# 外部补充说明\n".encode("utf-8")
    configuration_path.write_bytes(external_bytes)
    with pytest.raises(ConflictError):
        service.save_configuration(
            {"camera_gain": 2.5},
            machine_reader,
            expected_revision=snapshot["revision"],
        )
    assert configuration_path.read_bytes() == external_bytes
    assert service.source_bytes == original_bytes


def test_saved_configuration_is_loaded_by_next_runtime(tmp_path: Path) -> None:
    """验证保存后的配置文件可由下一次运行重新读取。"""
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    draft = {
        key: value for key, value in snapshot["settings"].items() if key in EDITABLE_SECTIONS
    }
    draft.update(
        camera_exposure_time_us=160.0,
        camera_gain=2.5,
        modbus_serial_port="COM8",
        modbus_baudrate=115200,
        modbus_unit_id=4,
        ocr_result_timeout_ms=5000,
        max_cycle_open_ms=15000,
    )

    service.save_configuration(
        draft,
        lambda: {"machines": [{
            "id": 1,
            "enabled": True,
        }]},
        expected_revision=snapshot["revision"],
    )

    configuration = load_config(tmp_path)
    assert configuration.camera_exposure_time_us == 160.0
    assert configuration.camera_gain == 2.5
    assert configuration.modbus_serial_port == "COM8"
    assert configuration.modbus_baudrate == 115200
    assert configuration.modbus_unit_id == 4
    assert configuration.ocr_result_timeout_ms == 5000
    assert configuration.max_cycle_open_ms == 15000


def test_runtime_host_uses_latest_configuration_on_each_start(tmp_path: Path, monkeypatch) -> None:
    """验证停止后再次启动会重新加载最新配置并传给运行时。"""
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    machine_reader = lambda: {"machines": [{
        "id": 1,
        "enabled": True,
    }]}
    loaded_configurations = []
    created_runtimes = []

    class FakeOwnershipLock:
        def acquire(self):
            return None

        def release(self):
            return None

    class FakeRuntime:
        failure = None
        cleanup_failed = False
        database = SimpleNamespace(abnormal_event_repo=SimpleNamespace())
        machines = {}

        async def start(self, **callbacks):
            callbacks["notify_runtime_ready"](self)
            host.stop_requested.set()

        async def stop(self):
            return None

    def create_runtime(configuration, **kwargs):
        loaded_configurations.append(configuration)
        runtime = FakeRuntime()
        created_runtimes.append(runtime)
        return runtime

    host = RuntimeHost(
        tmp_path,
        machine_reader,
        runtime_factory=create_runtime,
        configuration_loader=load_config,
    )
    host.collect_runtime_snapshot = lambda *args: None
    monkeypatch.setattr(runtime_host_module, "HardwareOwnershipLock", FakeOwnershipLock)

    async def run_once() -> None:
        host.loop = asyncio.get_running_loop()
        host.stop_requested.clear()
        await host.run_runtime()

    asyncio.run(run_once())

    snapshot = service.read_configuration()
    draft = {
        key: value for key, value in snapshot["settings"].items() if key in EDITABLE_SECTIONS
    }
    draft.update(
        evidence_image_format="bmp",
        camera_gain=2.5,
        modbus_baudrate=115200,
        ocr_result_timeout_ms=5000,
        capture_timeout_ms=4500,
    )
    service.save_configuration(draft, machine_reader, expected_revision=snapshot["revision"])

    asyncio.run(run_once())

    assert len(created_runtimes) == 2
    assert loaded_configurations[0].evidence_image_format == "jpg"
    assert loaded_configurations[1].evidence_image_format == "bmp"
    assert loaded_configurations[0].camera_gain == 0.0
    assert loaded_configurations[0].capture_qualified_frame_count == 24
    assert loaded_configurations[0].modbus_baudrate == 9600
    assert loaded_configurations[0].ocr_result_timeout_ms == 30000
    assert loaded_configurations[0].capture_timeout_ms == 3000
    assert loaded_configurations[1].camera_gain == 2.5
    assert loaded_configurations[1].modbus_baudrate == 115200
    assert loaded_configurations[1].ocr_result_timeout_ms == 5000
    assert loaded_configurations[1].capture_timeout_ms == 4500


def test_system_runtime_passes_camera_parameters_to_machine_setup(
    tmp_path: Path, monkeypatch
) -> None:
    """验证三台机器都使用公共相机参数和采集超时。"""
    create_configuration_file(tmp_path)
    configuration = replace(
        load_config(tmp_path),
        capture_timeout_ms=4500,
        displacement_filter={
            "enabled": False,
            "min_shift_px": 115,
            "min_response": 0.62,
            "motion_roi_top": 800,
            "motion_roi_bottom": 850,
        },
    )
    captured_machine_configs = []
    captured_camera_parameters = []

    class FakeDatabase:
        def __init__(self, config):
            return None

    class FakeTextRecognizer:
        def __init__(self, configuration_directory):
            return None

    class FakeMachineRepository:
        def __init__(self, database_path):
            return None

        def list_enabled(self):
            return [
                {
                    "id": machine_number,
                    "di_channel": machine_number - 1,
                    "machine_name": f"测试机器{machine_number}",
                    "camera_serial": f"CAM{machine_number}",
                    "frequency_meter_serial": f"FREQ{machine_number}",
                    "roi_x": machine_number * 4,
                    "roi_y": 100,
                    "roi_width": 640,
                    "roi_height": 400,
                    "motion_roi_top": 100 * machine_number,
                    "motion_roi_bottom": 100 * machine_number + 40,
                    "capture_fps": 10.0,
                    "cold_start_duration_ms": 1500 * machine_number,
                    "cold_start_interval_ms": 30 * machine_number,
                    "frequency_roi_x": machine_number * 2,
                    "frequency_roi_y": 40,
                    "frequency_roi_width": 320,
                    "frequency_roi_height": 240,
                    "frequency_exposure": -machine_number - 5,
                }
                for machine_number in (1, 2, 3)
            ]

    class FakeCamera:
        def __init__(self, *arguments, **keyword_arguments):
            captured_camera_parameters.append(keyword_arguments)

    class FakeFrequencyAdapter:
        def __init__(self, *args):
            return None

    class FakeMachineRuntime:
        def __init__(self, **kwargs):
            captured_machine_configs.append(kwargs["machine_config"])

    monkeypatch.setattr(system_runtime_module, "Database", FakeDatabase)
    monkeypatch.setattr(system_runtime_module, "TextRecognizer", FakeTextRecognizer)
    monkeypatch.setattr(system_runtime_module, "MachineRepo", FakeMachineRepository)
    monkeypatch.setattr(system_runtime_module, "Camera", FakeCamera)
    monkeypatch.setattr(system_runtime_module, "FrequencyAdapter", FakeFrequencyAdapter)
    monkeypatch.setattr(system_runtime_module, "MachineRuntime", FakeMachineRuntime)

    runtime = system_runtime_module.SystemRuntime(
        configuration, configuration_directory=tmp_path
    )
    runtime.initialize_machines()
    runtime.capture_executor.shutdown(wait=True)

    # 各台机器保留独立身份并使用相同相机参数。
    assert len(captured_machine_configs) == 3
    for machine_number, machine_config in enumerate(captured_machine_configs, start=1):
        assert machine_config.machine_id == str(machine_number)
        assert machine_config.di_channel == machine_number - 1
        assert machine_config.camera_exposure_time_us == 80.0
        assert machine_config.camera_gain == 0.0
        assert machine_config.camera_region == (machine_number * 4, 100, 640, 400)
        assert machine_config.displacement_filter.motion_band == (100 * machine_number, 100 * machine_number + 40)
        assert machine_config.displacement_filter.min_shift_px == 115
        assert machine_config.displacement_filter.min_response == 0.62
        assert machine_config.capture_fps == 10
        assert machine_config.cold_start_duration_ms == 1500 * machine_number
        assert machine_config.cold_start_interval_ms == 30 * machine_number
        assert machine_config.frequency_region == (machine_number * 2, 40, 320, 240)
        assert machine_config.frequency_exposure == -machine_number - 5

    # 三个采集对象都接收公共停止模式、目标帧数和超时上限。
    expected_camera_parameters = {
        "qualified_frame_count": configuration.capture_qualified_frame_count,
        "capture_timeout_ms": 4500,
    }
    assert captured_camera_parameters == [expected_camera_parameters] * 3


@pytest.mark.parametrize("region_height", [224, 1024])
def test_system_runtime_passes_modbus_and_camera_roi_parameters(tmp_path: Path, monkeypatch, region_height) -> None:
    """验证启动监测时相机区域和 Modbus 参数来自当前配置目录。"""
    create_configuration_file(tmp_path)
    configuration_path = tmp_path / "config.yaml"
    document = yaml.safe_load(configuration_path.read_text(encoding="utf-8"))
    document["roi"] = {
        "x": 0,
        "y": 0,
        "w": 1280,
        "h": region_height,
    }
    configuration_path.write_text(yaml.safe_dump(document), encoding="utf-8")
    configuration = load_config(tmp_path)

    # 启动设备前保存本机固定帧率。
    initialize_database_schema(configuration.database_path)
    machine_repo = MachineRepo(configuration.database_path)
    machine_repo.insert("测试机器", "CAM1", "FREQ1", capture_fps=100)
    captured_client_arguments = {}
    captured_read_arguments = {}

    class FakeDatabase:
        def __init__(self, config):
            return None

        def initialize(self, *, check_current_month):
            assert check_current_month

    class FakeTextRecognizer:
        def __init__(self, configuration_directory):
            return None

        def set_failure_handler(self, callback):
            return None

        async def initialize_async(self):
            return None

    class FakeModbusClient:
        def __init__(self, **kwargs):
            captured_client_arguments.update(kwargs)

        async def read_discrete_inputs(self, **kwargs):
            captured_read_arguments.update(kwargs)
            return [False]

    class FakeCameraSdk:
        def open_camera(self, serial_number, **kwargs):
            return SimpleNamespace(
                serial_number=serial_number,
                parameters=kwargs,
                prepare_capture_fps=Mock(return_value=100.0),
            )

    class FakeMachine:
        machine_config = SimpleNamespace(
            machine_id="1",
            machine_name="测试机器",
            di_channel=0,
            camera_serial="CAM1",
            camera_pixel_format=None,
            camera_exposure_time_us=configuration.camera_exposure_time_us,
            camera_gain=configuration.camera_gain,
            camera_line_selector=None,
            camera_line_mode=None,
            camera_line_source=None,
            camera_strobe_enabled=None,
            camera_region=(0, 0, 1280, region_height),
            capture_fps=100.0,
        )
        camera = SimpleNamespace(sdk_camera=None)
        frequency_adapter = SimpleNamespace(
            open=AsyncMock(return_value=None),
            listen_measurements=AsyncMock(),
            snapshot=lambda: None,
        )
        waiting_cycle_reset = False
        initialized = False
        audited_system_error = None

        async def listen_events(self):
            return None

        def notify_overall_status(self):
            return None

    monkeypatch.setattr(system_runtime_module, "Database", FakeDatabase)
    monkeypatch.setattr(system_runtime_module, "TextRecognizer", FakeTextRecognizer)
    monkeypatch.setattr(system_runtime_module, "ModbusClient", FakeModbusClient)
    monkeypatch.setattr(system_runtime_module, "load_mvs_sdk", lambda *args: FakeCameraSdk())
    vision_factory = Mock()
    monkeypatch.setattr(system_runtime_module, "FrequencyVision", vision_factory)

    runtime = system_runtime_module.SystemRuntime(configuration, configuration_directory=tmp_path)
    runtime.initialize_machines = lambda **kwargs: setattr(runtime, "machines", {"1": FakeMachine()})
    runtime.handle_io_states = lambda states: asyncio.sleep(0)
    runtime.run_worker = lambda name, operation, **options: asyncio.sleep(0)

    try:
        asyncio.run(runtime.start())
    finally:
        runtime.hardware_lock.release()

    assert captured_client_arguments == {
        "serial_port": "COM3",
        "baudrate": 9600,
        "parity": "N",
        "stopbits": 1,
        "bytesize": 8,
        "unit_id": 1,
        "timeout": 0.5,
    }
    assert captured_read_arguments == {
        "address": 0,
        "count": 1,
    }
    assert runtime.machines["1"].camera.sdk_camera.parameters["image_region"] == (
        (0, 0, 1280, region_height)
    )
    vision_factory.assert_called_once_with(
        configuration.template_directory,
        configuration.minimum_frequency_hz,
        configuration.maximum_frequency_hz,
    )
    runtime.machines["1"].frequency_adapter.open.assert_awaited_once_with(vision_factory.return_value)


def test_configuration_revision_mismatch_uses_conflict_error(tmp_path: Path) -> None:
    """验证配置版本变化使用专用冲突异常。"""
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    service.read_configuration()

    with pytest.raises(ConflictError) as error:
        service.save_configuration({}, lambda: {"machines": []}, expected_revision="0" * 64)
    assert error.value.field == "revision"


@pytest.mark.parametrize(
    "legacy_enabled, legacy_fps",
    [(False, 100), (True, 125.5), ("invalid", 0), (None, None), (True, -1), (False, float("inf"))],
)
def test_legacy_common_frame_rate_settings_are_ignored(tmp_path, legacy_enabled, legacy_fps):
    """旧帧率字段不参与运行校验、不显示在页面，也不影响其他配置保存。"""
    create_configuration_file(tmp_path)
    configuration_path = tmp_path / "config.yaml"
    document = yaml.safe_load(configuration_path.read_text(encoding="utf-8"))
    document["camera"]["camera_frame_rate_enabled"] = legacy_enabled
    document["camera"]["camera_frame_rate_fps"] = legacy_fps
    configuration_path.write_text(yaml.safe_dump(document), encoding="utf-8")

    # 运行对象与页面快照均不再包含旧字段。
    configuration = load_config(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    for name in ("camera_frame_rate_enabled", "camera_frame_rate_fps"):
        assert name not in vars(configuration)
        assert name not in snapshot["settings"]
        assert name not in EDITABLE_SECTIONS

    # 保存其他参数时不重新启用旧帧率逻辑。
    machine_reader = lambda: {
        "machines": [
            {
                "id": 1,
                "enabled": True,
            },
        ],
    }
    saved = service.save_configuration({"camera_gain": 1.5}, machine_reader, expected_revision=snapshot["revision"])
    assert load_config(tmp_path).camera_gain == 1.5
    assert "camera_frame_rate_fps" not in saved["settings"]


def test_configuration_validation_error_is_not_conflict_error(tmp_path: Path) -> None:
    """验证普通配置校验错误不使用冲突异常。"""
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    draft = {key: value for key, value in snapshot["settings"].items() if key in EDITABLE_SECTIONS}
    draft["camera_gain"] = "invalid"

    with pytest.raises(ValidationError) as error:
        service.save_configuration(
            draft,
            lambda: {"machines": []},
            expected_revision=snapshot["revision"],
        )
    assert error.value.field == "camera_gain"


def test_extended_configuration_round_trip_preserves_hidden_settings(tmp_path):
    """验证新增字段写回所属段落，并传入运行模块的配置读取器。"""
    create_configuration_file(tmp_path)
    configuration_path = tmp_path / "config.yaml"
    document = yaml.safe_load(configuration_path.read_text(encoding="utf-8"))
    document["roi"] = {
        "x": 10,
        "y": 20,
        "w": 640,
        "h": 240,
        "reference_width": 1920,
        "reference_height": 1080,
        "scale_if_size_changes": False,
    }
    document["diagnostics"] = {
        "enabled": True,
        "future_option": "保留",
    }
    document["custom_section"] = {
        "path": "../original",
        "value": 42,
    }
    configuration_path.write_text(yaml.safe_dump(document), encoding="utf-8")
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    assert "roi.x" not in snapshot["settings"]
    assert snapshot["settings"]["diagnostics.enabled"] is True
    assert snapshot["settings"]["mvs_development_directory"] == "mvs"

    # 修改新增字段，并保留所有未展示的配置。
    draft = {
        name: value
        for name, value in snapshot["settings"].items()
        if name in EDITABLE_SECTIONS
    }
    draft.update({
        "capture_timeout_ms": 2500,
        "diagnostics.enabled": False,
    })
    saved = service.save_configuration(
        draft,
        lambda: {"machines": [{
            "id": 1,
            "enabled": True,
        }]},
        expected_revision=snapshot["revision"],
    )
    expected = yaml.safe_load(yaml.safe_dump(document))
    expected["camera"].update({
        "capture_timeout_ms": 2500,
    })
    expected["diagnostics"]["enabled"] = False
    expected["scheduled_rescan"] = DEFAULT_SCHEDULED_RESCAN_CONFIG.model_dump()
    assert yaml.safe_load(configuration_path.read_text(encoding="utf-8")) == expected
    assert service.read_configuration()["settings"] == saved["settings"]
    assert service.read_configuration()["revision"] == saved["revision"]
    assert saved["restart_required"] is False

    # 运行模块重新加载采集参数、ROI 和诊断开关。
    configuration = load_config(tmp_path)
    recognition = load_ocr_pipeline_config(configuration_path)
    assert configuration.capture_timeout_ms == 2500
    assert recognition.roi.x == 10
    assert recognition.roi.w == 640
    assert recognition.diagnostics.enabled is False

    # 创建新目录中的官方绑定文件。
    binding_path = tmp_path.parent / "新 SDK/Development/Samples/Python/MvImport"
    binding_path.mkdir(parents=True, exist_ok=True)
    (binding_path / "MvCameraControl_class.py").write_text("", encoding="utf-8")

    # 修改 SDK 路径后按现有规则解析，其他路径仍保持原值。
    saved = service.save_configuration(
        {"mvs_development_directory": "../新 SDK/Development"},
        lambda: {"machines": [{
            "id": 1,
            "enabled": True,
        }]},
        expected_revision=saved["revision"],
    )
    configuration = load_config(tmp_path)
    assert configuration.mvs_development_directory == (
        tmp_path / "../新 SDK/Development"
    ).resolve()
    assert configuration.database_path == (tmp_path / "database.sqlite3").resolve()
    assert saved["restart_required"] is True


def test_extended_configuration_rejects_invalid_values_without_writing(tmp_path):
    """验证非法类型和范围被拒绝，配置文件及读取基线保持不变。"""
    import pytest

    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    original_bytes = service.configuration_path.read_bytes()
    invalid_drafts = [
        {"capture_timeout_ms": 0},
        {"capture_timeout_ms": True},
        {"roi.x": "12"},
        {"roi.y": False},
        {"roi.w": None},
        {"roi.h": 1.5},
        {"roi.enabled": 1},
        {
            "roi.w": 0,
            "roi.h": 100,
        },
        {
            "roi.x": -1,
            "roi.w": 1280,
            "roi.h": 224,
        },
        {
            "roi.y": -1,
            "roi.w": 1280,
            "roi.h": 224,
        },
        {"diagnostics.enabled": "false"},
        {"mvs_development_directory": None},
        {"mvs_development_directory": "   "},
        {"mvs_development_directory": "sdk\x00path"},
        {"roi.reference_width": 100},
    ]

    # 逐项提交非法草稿，核对原文件和服务基线。
    for draft in invalid_drafts:
        with pytest.raises(ValidationError):
            service.save_configuration(
                draft,
                lambda: {"machines": [{
                    "id": 1,
                    "enabled": True,
                }]},
                expected_revision=snapshot["revision"],
            )
        assert service.configuration_path.read_bytes() == original_bytes
        assert service.read_configuration() == snapshot


def test_default_roi_is_not_edited_through_global_configuration(tmp_path):
    """系统配置不展示或写入新建机器默认区域。"""
    create_configuration_file(tmp_path)
    configuration_path = tmp_path / "config.yaml"
    document = yaml.safe_load(configuration_path.read_text(encoding="utf-8"))
    del document["roi"]
    configuration_path.write_text(yaml.safe_dump(document), encoding="utf-8")
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()

    # 其他系统配置可以保存，不从页面补写默认区域。
    assert not any(name.startswith("roi.") for name in snapshot["settings"])
    saved = service.save_configuration(
        {"diagnostics.enabled": True}, lambda: {"machines": []}, expected_revision=snapshot["revision"]
    )
    original_bytes = configuration_path.read_bytes()
    with pytest.raises(ValidationError, match="roi.x"):
        service.save_configuration(
            {"roi.x": 0}, lambda: {"machines": []}, expected_revision=saved["revision"]
        )
    assert configuration_path.read_bytes() == original_bytes
    assert "roi" not in yaml.safe_load(configuration_path.read_text(encoding="utf-8"))


def test_configuration_response_includes_independent_section_fields(tmp_path):
    """验证接口仅保留诊断字段与 SDK 路径，不返回单机区域编辑项。"""
    import json

    from src.api.configuration_routes import make_configuration_response
    from src.result import Result

    create_configuration_file(tmp_path)
    snapshot = ConfigurationService(tmp_path).read_configuration()
    response = make_configuration_response(Result.ok(snapshot))
    settings = json.loads(response.body)["data"]["settings"]
    assert "roi.enabled" not in settings
    assert "roi.w" not in settings
    assert settings["diagnostics.enabled"] is False
    assert settings["capture_timeout_ms"] == 3000
    assert settings["capture_timeout_ms"] == 3000
    assert settings["evidence_image_format"] == "jpg"
    assert settings["mvs_development_directory"] == "mvs"


def test_runtime_guard_blocks_extended_configuration_save(tmp_path, monkeypatch):
    """验证监测活动期间不写入配置，完全停止后允许保存。"""
    from src.result import Result

    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    original_bytes = service.configuration_path.read_bytes()
    machine_reader = lambda: {"machines": [{
        "id": 1,
        "enabled": True,
    }]}
    host = RuntimeHost(tmp_path, machine_reader)

    # 复用真实配置保存，只替换硬件锁和快照刷新。
    def save_draft():
        return Result.ok(service.save_configuration(
            {
                "capture_timeout_ms": 4500,
                "diagnostics.enabled": True,
                "evidence_image_format": "bmp",
            },
            machine_reader,
            expected_revision=snapshot["revision"],
        ))

    async def refresh_machines():
        return None

    monkeypatch.setattr(host, "perform_locked_mutation", lambda operation: operation())
    monkeypatch.setattr(host, "refresh_machines", refresh_machines)

    # 启动、运行和停止清理均禁止保存。
    async def check_monitoring_guard():
        for status in ("starting", "running", "stopping"):
            host.status = status
            result = await host.run_mutation(save_draft)
            assert result.success is False
            assert service.configuration_path.read_bytes() == original_bytes
        host.status = "stopped"
        result = await host.run_mutation(save_draft)
        assert result.success is True

    asyncio.run(check_monitoring_guard())
    assert load_config(tmp_path).capture_timeout_ms == 4500
    assert load_config(tmp_path).evidence_image_format == "bmp"


@pytest.fixture
def configuration_api(tmp_path, monkeypatch):
    """使用真实配置接口和命令锁。"""
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    machine_service = SimpleNamespace(list_machines=lambda: {"machines": []})
    host = RuntimeHost(tmp_path, machine_service.list_machines)
    application = create_app(tmp_path, token="c" * 32)
    application.state.configuration_service = service
    application.state.machine_service = machine_service
    application.state.runtime_host = host
    monkeypatch.setattr(runtime_host_module, "HardwareOwnershipLock", nullcontext)
    client = TestClient(
        application,
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 1),
        headers={"Authorization": "Bearer " + "c" * 32},
    )
    yield (
        client,
        host,
        service,
    )
    client.close()


def test_configuration_api_distinguishes_validation_conflict_and_monitoring_guard(configuration_api):
    client, host, service = configuration_api
    route = "/api/v1/configuration"
    revision = client.get(route).json()["data"]["revision"]
    original_bytes = service.configuration_path.read_bytes()

    # 配置版本过期时提示重新读取。
    conflict = client.put(route, json={"settings": {}, "revision": "0" * 64})
    assert conflict.status_code == 409
    assert conflict.json()["data"] == {"field": "revision"}

    # 配置业务错误需定位表单字段。
    invalid = client.put(route, json={"settings": {"capture_timeout_ms": 0}, "revision": revision})
    assert invalid.status_code == 400
    assert invalid.json()["data"] == {"field": "capture_timeout_ms"}

    # 监测运行时拒绝修改，不标记为版本冲突。
    host.status = "running"
    blocked = client.put(route, json={"settings": {}, "revision": revision})
    assert blocked.status_code == 400
    assert "监测" in blocked.json()["message"]
    assert blocked.json()["data"] is None
    assert service.configuration_path.read_bytes() == original_bytes


@pytest.mark.parametrize(
    "field,value",
    [
        ("enabled", "true"), ("enabled", 1), ("enabled", None),
        ("start_time", "24:00"), ("start_time", "12:60"), ("start_time", "2:00"),
        ("start_time", "02:00\n"), ("start_time", "０２:００"), ("start_time", 200),
        ("start_time", ""), ("start_time", None), ("end_time", "24:00"),
        ("end_time", ""), ("end_time", None),
    ],
)
def test_configuration_api_strictly_validates_schedule_even_if_disabled(configuration_api, field, value):
    client, _, service = configuration_api
    route = "/api/v1/configuration"
    revision = client.get(route).json()["data"]["revision"]
    original_bytes = service.configuration_path.read_bytes()
    field_key = f"scheduled_rescan.{field}"
    response = client.put(route, json={
        "settings": {**DEFAULT_SCHEDULE_SETTINGS, field_key: value},
        "revision": revision,
    })

    assert response.status_code == 400
    assert response.json()["data"] == {"field": field_key}
    assert service.configuration_path.read_bytes() == original_bytes


@pytest.mark.parametrize("enabled", [True, False])
def test_configuration_api_localizes_equal_schedule_times_to_end_time(configuration_api, enabled):
    client, _, service = configuration_api
    route = "/api/v1/configuration"
    revision = client.get(route).json()["data"]["revision"]
    original_bytes = service.configuration_path.read_bytes()
    response = client.put(route, json={
        "settings": {
            "scheduled_rescan.enabled": enabled,
            "scheduled_rescan.start_time": "00:00",
            "scheduled_rescan.end_time": "00:00",
        },
        "revision": revision,
    })

    assert response.status_code == 400
    assert response.json()["data"] == {"field": "scheduled_rescan.end_time"}
    assert response.json()["message"] == "最晚停止时间不能与开始时间相同。"
    assert service.configuration_path.read_bytes() == original_bytes


@pytest.mark.parametrize("missing_field", DEFAULT_SCHEDULE_SETTINGS)
def test_configuration_api_requires_complete_schedule_when_missing_from_disk(configuration_api, missing_field):
    client, _, service = configuration_api
    route = "/api/v1/configuration"
    revision = client.get(route).json()["data"]["revision"]
    original_bytes = service.configuration_path.read_bytes()
    response = client.put(route, json={
        "settings": {key: value for key, value in DEFAULT_SCHEDULE_SETTINGS.items() if key != missing_field},
        "revision": revision,
    })

    assert response.status_code == 400
    assert response.json()["data"] == {"field": missing_field}
    assert service.configuration_path.read_bytes() == original_bytes


def test_configuration_api_refreshes_scheduler_after_successful_save(configuration_api):
    client, _, service = configuration_api
    route = "/api/v1/configuration"
    revision = client.get(route).json()["data"]["revision"]
    changes = []

    def update_config(schedule):
        # 热更新交给事件循环，且回调运行时磁盘已写入新配置。
        changes.append((schedule, load_scheduled_rescan_config(service.configuration_directory)))
        assert asyncio.get_running_loop().is_running()

    client.app.state.rescan_scheduler = SimpleNamespace(update_config=update_config)
    submitted = {**DEFAULT_SCHEDULE_SETTINGS, "scheduled_rescan.enabled": True, "scheduled_rescan.start_time": "23:59"}
    conflict = client.put(route, json={"settings": submitted, "revision": "0" * 64})
    assert conflict.status_code == 409
    assert changes == []

    saved = client.put(route, json={"settings": submitted, "revision": revision})
    assert saved.status_code == 200
    assert saved.json()["message"] == "配置已保存。"
    expected = ScheduledRescanConfig(enabled=True, start_time="23:59", end_time="06:00")
    assert changes == [(expected, expected)]

    # 已有完整段落可通过 API 只改最晚停止时间。
    changed = client.put(route, json={
        "settings": {"scheduled_rescan.end_time": "00:00"},
        "revision": saved.json()["data"]["revision"],
    })
    assert changed.status_code == 200
    expected = ScheduledRescanConfig(enabled=True, start_time="23:59", end_time="00:00")
    assert changes[-1] == (expected, expected)


@pytest.mark.asyncio
async def test_cancelled_configuration_request_still_refreshes_committed_schedule(configuration_api, monkeypatch):
    client, _, service = configuration_api
    snapshot = service.read_configuration()
    original_save = service.save_configuration
    loop = asyncio.get_running_loop()
    write_started = asyncio.Event()
    finish_write = Event()
    update_config = Mock()
    client.app.state.rescan_scheduler = SimpleNamespace(update_config=update_config)

    def pause_save(*args, **kwargs):
        loop.call_soon_threadsafe(write_started.set)
        assert finish_write.wait(2)
        return original_save(*args, **kwargs)

    monkeypatch.setattr(service, "save_configuration", pause_save)
    async with AsyncClient(
        transport=ASGITransport(app=client.app, client=("127.0.0.1", 1)),
        base_url="http://127.0.0.1",
        headers=client.headers,
    ) as async_client:
        request = asyncio.create_task(async_client.put("/api/v1/configuration", json={
            "settings": {**DEFAULT_SCHEDULE_SETTINGS, "scheduled_rescan.enabled": True},
            "revision": snapshot["revision"],
        }))
        try:
            await asyncio.wait_for(write_started.wait(), 2)
            request.cancel()
        finally:
            finish_write.set()
        with pytest.raises(asyncio.CancelledError):
            await request

    expected = ScheduledRescanConfig(enabled=True, start_time="02:00", end_time="06:00")
    assert load_scheduled_rescan_config(service.configuration_directory) == expected
    update_config.assert_called_once_with(expected)


def test_configuration_api_reports_unavailable_file_and_preserves_failed_save(configuration_api, monkeypatch):
    client, _, service = configuration_api
    route = "/api/v1/configuration"
    revision = client.get(route).json()["data"]["revision"]
    original_bytes = service.configuration_path.read_bytes()

    def fail_to_sync_configuration(file_descriptor):
        raise OSError(errno.ENOSPC, "磁盘空间不足")

    # 模拟临时文件写入失败，检查提示和清理结果。
    monkeypatch.setattr(configuration_service_module, "os", SimpleNamespace(fsync=fail_to_sync_configuration))
    failed = client.put(route, json={"settings": {"capture_timeout_ms": 1500}, "revision": revision})
    assert failed.status_code == 400
    assert "请检查磁盘空间和文件权限" in failed.json()["message"]
    assert service.configuration_path.read_bytes() == original_bytes
    assert list(service.configuration_directory.glob(".config-*.tmp")) == []

    # 文件缺失时提示检查配置目录。
    service.configuration_path.unlink()
    missing = client.get(route)
    assert missing.status_code == 400
    assert "未找到配置文件" in missing.json()["message"]


def test_sdk_path_validation_preserves_file_and_allows_unchanged_path(tmp_path):
    """验证 SDK 路径变更检查绑定文件，原路径不变时可保存其他参数。"""
    import pytest

    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    original_bytes = service.configuration_path.read_bytes()
    machine_reader = lambda: {"machines": [{
        "id": 1,
        "enabled": True,
    }]}

    # 不存在的目录和缺少官方绑定的目录均不能保存。
    (tmp_path / "empty-sdk").mkdir()
    for directory in ("missing-sdk", "empty-sdk"):
        with pytest.raises(ValidationError) as failure:
            service.save_configuration(
                {"mvs_development_directory": directory},
                machine_reader,
                expected_revision=snapshot["revision"],
            )
        assert failure.value.field == "mvs_development_directory"
        assert "MvCameraControl_class.py" in str(failure.value)
        assert service.configuration_path.read_bytes() == original_bytes
        assert service.read_configuration() == snapshot

    # 原 SDK 路径不存在但未修改时，允许保存普通参数。
    saved = service.save_configuration(
        {
            "mvs_development_directory": "mvs",
            "capture_timeout_ms": 1500,
        },
        machine_reader,
        expected_revision=snapshot["revision"],
    )
    assert saved["restart_required"] is False
    assert load_config(tmp_path).capture_timeout_ms == 1500

    # 无变化保存不要求重启，也不改写文件。
    saved_bytes = service.configuration_path.read_bytes()
    unchanged = service.save_configuration(
        {"mvs_development_directory": "mvs"},
        machine_reader,
        expected_revision=saved["revision"],
    )
    assert unchanged["restart_required"] is False
    assert service.configuration_path.read_bytes() == saved_bytes


def test_saved_sdk_change_reports_restart_and_keeps_loader_guard(tmp_path, monkeypatch):
    """验证接口提示与已加载 SDK 后的路径切换保护一致。"""
    import pytest
    from fastapi import FastAPI

    from src.api.configuration_routes import create_configuration_router
    from src.camera import hikrobot_sdk
    from src.exceptions import MvsError

    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    binding_path = tmp_path / "new-sdk" / hikrobot_sdk.MVS_BINDING_RELATIVE_PATH
    binding_path.parent.mkdir(parents=True)
    binding_path.write_text("", encoding="utf-8")

    # 模拟本进程已经加载旧 SDK，保留真实加载函数的目录保护。
    dll_directory = tmp_path / "runtime"
    monkeypatch.setattr(
        hikrobot_sdk,
        "_binding_directories",
        ((tmp_path / "mvs").resolve(), dll_directory),
    )

    # 使用真实配置接口和保存服务，仅替换宿主写入调度。
    async def run_mutation(operation):
        return operation()

    application = FastAPI()
    application.add_exception_handler(AppError, handle_app_error)
    application.state.configuration_service = service
    application.state.machine_service = SimpleNamespace(
        list_machines=lambda: {"machines": [{
            "id": 1,
            "enabled": True,
        }]},
    )
    application.state.runtime_host = SimpleNamespace(run_mutation=run_mutation)
    application.include_router(create_configuration_router())
    with TestClient(application) as client:
        response = client.put("/configuration", json={
            "settings": {"mvs_development_directory": "new-sdk"},
            "revision": snapshot["revision"],
        })
        assert response.status_code == 200
        result = response.json()
        assert result["data"]["restart_required"] is True
        assert result["message"] == (
            "SDK 路径已保存，请完全退出并重新打开软件后再启动监测。"
        )

        # 保存普通参数后继续保留 SDK 的重启要求。
        response = client.put("/configuration", json={
            "settings": {"capture_timeout_ms": 4500},
            "revision": result["data"]["revision"],
        })
        assert response.status_code == 200
        assert response.json()["data"]["restart_required"] is True
        assert response.json()["message"] == result["message"]

        # 重新读取和无变化保存都不能清除重启要求。
        snapshot = client.get("/configuration").json()["data"]
        assert snapshot["restart_required"] is True
        response = client.put("/configuration", json={
            "settings": {},
            "revision": snapshot["revision"],
        })
        assert response.json()["data"]["restart_required"] is True
        assert response.json()["message"] == result["message"]

    # 软件重新启动后，新建配置服务不继承旧的内存标记。
    restarted_service = ConfigurationService(tmp_path)
    assert restarted_service.read_configuration()["restart_required"] is False

    # 新路径已保存，但同一进程仍拒绝加载不同的 SDK。
    configuration = load_config(tmp_path)
    with pytest.raises(MvsError, match="SDK 路径修改后请重启应用"):
        hikrobot_sdk.load_mvs_sdk(configuration.mvs_development_directory, dll_directory)


def test_read_log_level_returns_declared_value_and_none_when_missing(tmp_path):
    """验证只读取 logging.log_level，缺失段或文件时返回 None。"""
    configuration_path = tmp_path / "config.yaml"
    configuration_path.write_text("logging:\n  log_level: debug\n", encoding="utf-8")
    assert read_log_level(tmp_path) == "debug"

    configuration_path.write_text("application: {}\n", encoding="utf-8")
    assert read_log_level(tmp_path) is None

    configuration_path.unlink()
    assert read_log_level(tmp_path) is None


def test_read_log_level_rejects_malformed_configuration(tmp_path):
    """验证 YAML 解析失败时明确报错。"""
    (tmp_path / "config.yaml").write_text("logging: [", encoding="utf-8")
    with pytest.raises(ValueError, match="配置文件解析失败"):
        read_log_level(tmp_path)


@pytest.mark.parametrize("capture_timeout_ms", [1, 1500, 2001, 4500, 1000000])
def test_capture_timeout_configuration_round_trip(tmp_path, capture_timeout_ms):
    """安全超时独立保存，不再与正常采集时长或原始张数关联。"""
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()

    # 保存独立安全超时。
    saved = service.save_configuration(
        {"capture_timeout_ms": capture_timeout_ms},
        lambda: {
            "machines": [
                {
                    "id": 1,
                    "enabled": True,
                },
            ],
        },
        expected_revision=snapshot["revision"],
    )
    configuration = load_config(tmp_path)
    document = yaml.safe_load(service.configuration_path.read_text(encoding="utf-8"))
    assert configuration.capture_timeout_ms == capture_timeout_ms
    assert document["camera"]["capture_timeout_ms"] == capture_timeout_ms
    assert saved["settings"]["capture_timeout_ms"] == capture_timeout_ms

    # 新建页面服务后仍读取到已保存值。
    reread = ConfigurationService(tmp_path).read_configuration()
    assert reread["settings"]["capture_timeout_ms"] == capture_timeout_ms


@pytest.mark.parametrize(
    "capture_timeout_ms",
    [
        True,
        False,
        "3000",
        None,
        0,
        -1,
        3000.0,
        1.5,
        float("inf"),
        float("nan"),
        [],
    ],
)
def test_capture_timeout_rejects_invalid_values_without_writing(tmp_path, capture_timeout_ms):
    """验证采集超时只接受正整数，非法页面值和文件值均被拒绝。"""
    # 保存运行配置和文件基线。
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    original_bytes = service.configuration_path.read_bytes()
    configuration = load_config(tmp_path)

    # 直接校验运行配置，拒绝布尔值、小数、文本和非正数。
    invalid_configuration = replace(
        configuration,
        capture_timeout_ms=capture_timeout_ms,
    )
    with pytest.raises(ValueError, match="capture_timeout_ms"):
        invalid_configuration.validate()

    # 页面保存失败时定位超时字段，不修改文件和读取基线。
    with pytest.raises(ValidationError) as failure:
        service.save_configuration(
            {
                "capture_timeout_ms": capture_timeout_ms,
            },
            lambda: {"machines": [{
                "id": 1,
                "enabled": True,
            }]},
            expected_revision=snapshot["revision"],
        )
    assert failure.value.field == "capture_timeout_ms"
    assert service.configuration_path.read_bytes() == original_bytes
    assert service.read_configuration() == snapshot

    # 手工写入非法超时后，下次监测读取同样拒绝该配置。
    document = yaml.safe_load(original_bytes.decode("utf-8"))
    document["camera"]["capture_timeout_ms"] = capture_timeout_ms
    service.configuration_path.write_text(yaml.safe_dump(document), encoding="utf-8")
    with pytest.raises(ValueError, match="capture_timeout_ms"):
        load_config(tmp_path)


@pytest.mark.parametrize("legacy_mode", ["duration", "frames", "qualified_frames"])
def test_removed_capture_settings_are_ignored_when_reading_legacy_files(tmp_path, legacy_mode):
    """旧配置中的废弃采集参数不再进入运行对象或配置页面。"""
    create_configuration_file(tmp_path)
    configuration_path = tmp_path / "config.yaml"
    document = yaml.safe_load(configuration_path.read_text(encoding="utf-8"))

    # 写入已经失效的停止方式、时长和张数参数。
    document["camera"].update({
        "capture_stop_mode": legacy_mode,
        "capture_window_ms": 0,
        "capture_target_frame_count": None,
        "camera_frame_rate_enabled": True,
        "camera_frame_rate_fps": 12.5,
    })
    configuration_path.write_text(yaml.safe_dump(document), encoding="utf-8")

    # 保留独立安全超时，废弃字段不进入页面或运行对象。
    configuration = load_config(tmp_path)
    snapshot = ConfigurationService(tmp_path).read_configuration()
    for field in (
        "capture_stop_mode",
        "capture_window_ms",
        "capture_target_frame_count",
        "camera_frame_rate_enabled",
        "camera_frame_rate_fps",
    ):
        assert field not in vars(configuration)
        assert field not in snapshot["settings"]
    assert configuration.capture_timeout_ms == 3000


@pytest.mark.parametrize(
    "field",
    [
        "capture_stop_mode",
        "capture_window_ms",
        "capture_target_frame_count",
        "camera_frame_rate_enabled",
        "camera_frame_rate_fps",
    ],
)
def test_configuration_rejects_updates_to_removed_capture_settings(tmp_path, field):
    """旧页面提交废弃字段时拒绝保存，不重新引入旧停止逻辑。"""
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    original_bytes = service.configuration_path.read_bytes()

    # 废弃字段已经离开可编辑配置集合。
    with pytest.raises(ValidationError) as failure:
        service.save_configuration(
            {field: 1},
            lambda: {
                "machines": [
                    {
                        "id": 1,
                        "enabled": True,
                    },
                ],
            },
            expected_revision=snapshot["revision"],
        )
    assert failure.value.field == field
    assert service.configuration_path.read_bytes() == original_bytes


@pytest.mark.parametrize("qualified_frame_count", [None, 1, 7, 32])
def test_qualified_frame_count_defaults_and_configuration_round_trip(tmp_path, qualified_frame_count):
    """目标合格帧数默认二十四张，并可独立保存为任意正整数。"""
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    assert snapshot["settings"]["capture_qualified_frame_count"] == 24
    assert load_config(tmp_path).capture_qualified_frame_count == 24
    if qualified_frame_count is None:
        return

    # 保存目标数量并保留独立超时和帧率设置。
    saved = service.save_configuration(
        {"capture_qualified_frame_count": qualified_frame_count},
        lambda: {
            "machines": [
                {
                    "id": 1,
                    "enabled": True,
                },
            ],
        },
        expected_revision=snapshot["revision"],
    )

    # 新建配置服务和运行配置均使用保存后的数量。
    configuration = load_config(tmp_path)
    reread = ConfigurationService(tmp_path).read_configuration()
    document = yaml.safe_load(service.configuration_path.read_text(encoding="utf-8"))
    assert configuration.capture_qualified_frame_count == qualified_frame_count
    assert configuration.capture_timeout_ms == 3000
    assert saved["settings"]["capture_qualified_frame_count"] == qualified_frame_count
    assert reread["settings"]["capture_qualified_frame_count"] == qualified_frame_count
    assert document["camera"]["capture_qualified_frame_count"] == qualified_frame_count


@pytest.mark.parametrize("invalid_count", [0, -1, True, False, 1.0, 1.5, "32", None, [], {}])
def test_qualified_frame_count_rejects_invalid_configuration_and_drafts(tmp_path, invalid_count):
    """运行配置、页面草稿和配置文件均拒绝非正整数目标数量。"""
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    original_bytes = service.configuration_path.read_bytes()

    # 非法目标数量不进入运行配置，也不能覆盖已有配置文件。
    configuration = replace(load_config(tmp_path), capture_qualified_frame_count=invalid_count)
    with pytest.raises(ValueError, match="capture_qualified_frame_count"):
        configuration.validate()
    with pytest.raises(ValidationError) as failure:
        service.save_configuration(
            {"capture_qualified_frame_count": invalid_count},
            lambda: {
                "machines": [
                    {
                        "id": 1,
                        "enabled": True,
                    },
                ],
            },
            expected_revision=snapshot["revision"],
        )
    assert failure.value.field == "capture_qualified_frame_count"
    assert service.configuration_path.read_bytes() == original_bytes

    # 直接写入 YAML 的非法目标数量同样无法用于启动监测。
    document = yaml.safe_load(original_bytes.decode("utf-8"))
    document["camera"]["capture_qualified_frame_count"] = invalid_count
    service.configuration_path.write_text(yaml.safe_dump(document), encoding="utf-8")
    with pytest.raises(ValueError, match="capture_qualified_frame_count"):
        load_config(tmp_path)


def test_new_configuration_fields_defaults_round_trip_and_apply_log_level(tmp_path):
    """验证新增十项配置的默认值、接口暴露、保存落盘和日志级别即时生效。"""
    import json
    import logging

    from src.api.configuration_routes import make_configuration_response
    from src.result import Result

    # 读取未显式配置新字段的最小 YAML，核对默认值且不暴露原始嵌套位移字典。
    create_configuration_file(tmp_path)
    configuration_path = tmp_path / "config.yaml"
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    response_settings = json.loads(make_configuration_response(Result.ok(snapshot)).body)["data"]["settings"]
    assert "displacement_filter" not in response_settings
    assert response_settings["di_debounce_ms"] == 150
    assert response_settings["diagnostics.max_cycles"] == 20
    assert response_settings["ocr.final_text_min_confidence"] == 0.9
    assert response_settings["ocr.worker_count"] == 1
    assert response_settings["logging.log_level"] == "INFO"
    assert "displacement_filter.enabled" not in response_settings
    assert response_settings["displacement_filter.min_shift_px"] == 100
    assert response_settings["displacement_filter.min_response"] == 0.45
    assert "displacement_filter.motion_roi_top" not in response_settings
    assert "displacement_filter.motion_roi_bottom" not in response_settings

    # 记录当前全局日志级别，保存后核对新级别即时生效并在结束时恢复。
    root_logger = logging.getLogger()
    src_logger = logging.getLogger("src")
    previous_root_level = root_logger.level
    previous_src_level = src_logger.level
    try:
        saved = service.save_configuration(
            {
                "di_debounce_ms": 220,
                "diagnostics.enabled": True,
                "diagnostics.max_cycles": 50,
                "ocr.final_text_min_confidence": 0.85,
                "ocr.worker_count": 2,
                "logging.log_level": "debug",
                "displacement_filter.min_shift_px": 120.5,
                "displacement_filter.min_response": 0.6,
            },
            lambda: {
                "machines": [
                    {
                        "id": 1,
                        "enabled": True,
                    },
                ],
            },
            expected_revision=snapshot["revision"],
        )

        # 核对返回值、YAML 段落、各运行加载器和即时生效的日志级别。
        assert saved["restart_required"] is False
        assert saved["settings"]["logging.log_level"] == "DEBUG"
        assert root_logger.level == logging.DEBUG
        assert src_logger.level == logging.DEBUG
        document = yaml.safe_load(configuration_path.read_text(encoding="utf-8"))
        assert document["io"]["di_debounce_ms"] == 220
        assert document["diagnostics"]["max_cycles"] == 50
        assert document["ocr"]["final_text_min_confidence"] == 0.85
        assert document["ocr"]["worker_count"] == 2
        assert document["logging"]["log_level"] == "DEBUG"
        assert document["camera"]["displacement_filter"] == {
            "min_shift_px": 120.5,
            "min_response": 0.6,
        }
        runtime_config = load_config(tmp_path)
        pipeline_config = load_ocr_pipeline_config(configuration_path)
        assert runtime_config.di_debounce_ms == 220
        assert runtime_config.displacement_filter.min_shift_px == 120.5
        assert runtime_config.displacement_filter.min_response == 0.6
        assert runtime_config.displacement_filter.motion_roi_top == 465
        assert runtime_config.displacement_filter.motion_roi_bottom == 580
        assert pipeline_config.diagnostics.max_cycles == 50
        assert pipeline_config.ocr.final_text_min_confidence == 0.85
        assert pipeline_config.ocr.worker_count == 2
        assert read_log_level(tmp_path) == "DEBUG"
    finally:
        root_logger.setLevel(previous_root_level)
        src_logger.setLevel(previous_src_level)


@pytest.mark.parametrize("legacy_enabled", [True, False])
def test_save_removes_legacy_switch_without_changing_yaml_band(tmp_path, legacy_enabled):
    """只清理旧位移开关的保存也会落盘，并保留条带和其他开关。"""
    create_configuration_file(tmp_path)
    configuration_path = tmp_path / "config.yaml"
    document = yaml.safe_load(configuration_path.read_bytes())
    document["camera"]["displacement_filter"] = {
        "enabled": legacy_enabled,
        "motion_roi_top": 700,
        "motion_roi_bottom": 725,
    }
    document["diagnostics"] = {"enabled": False}
    configuration_path.write_text(yaml.safe_dump(document), encoding="utf-8")

    # 加载时只检查默认行号的顺序，机器保存时再检查单机范围。
    assert load_config(tmp_path).displacement_filter.motion_band == (700, 725)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    assert "displacement_filter.enabled" not in snapshot["settings"]

    # 以原值保存，只有旧开关被清理。
    result = service.save_configuration({}, lambda: {"machines": []}, expected_revision=snapshot["revision"])
    del document["camera"]["displacement_filter"]["enabled"]
    assert yaml.safe_load(configuration_path.read_bytes()) == document
    assert result["revision"] != snapshot["revision"]


def test_invalid_yaml_band_points_to_configuration_file(tmp_path):
    """系统配置页保存遇到非法默认行号时提示修改 YAML。"""
    create_configuration_file(tmp_path)
    configuration_path = tmp_path / "config.yaml"
    document = yaml.safe_load(configuration_path.read_bytes())
    document["camera"]["displacement_filter"] = {
        "motion_roi_top": 800,
        "motion_roi_bottom": 800,
    }
    configuration_path.write_text(yaml.safe_dump(document), encoding="utf-8")

    # 保存公共门槛时提示文件位置，保留原始配置。
    service = ConfigurationService(tmp_path)
    revision = service.read_configuration()["revision"]
    with pytest.raises(ValidationError, match=r"config\.yaml") as failure:
        service.save_configuration(
            {"displacement_filter.min_response": 0.5},
            lambda: {"machines": []},
            expected_revision=revision,
        )
    assert failure.value.field is None
    assert yaml.safe_load(configuration_path.read_bytes()) == document


def test_new_configuration_fields_preserve_existing_comments(tmp_path):
    """验证更新新增配置项时保留所属段落中的原有中文注释。"""
    source = """application:
  database_path: database.sqlite3
  evidence_directory: evidence
camera:
  mvs_development_directory: mvs
  displacement_filter:
    enabled: true # 位移去重总开关
    min_shift_px: 100 # 最小横向位移
    min_response: 0.45 # 相位响应门槛
    motion_roi_top: 465 # 条带上沿
    motion_roi_bottom: 580 # 条带下沿
ocr:
  ocr_result_timeout_ms: 30000
  worker_count: 3 # OCR 进程数
  final_text_min_confidence: 0.9 # 终选最低置信度
frequency:
  minimum_frequency_hz: 0.01
  maximum_frequency_hz: 10000.0
machine:
  max_cycle_open_ms: 60000
io:
  modbus_serial_port: COM3
  modbus_baudrate: 115200
  modbus_unit_id: 1
  di_debounce_ms: 150 # 去抖时间
logging:
  log_level: INFO # 日志级别
diagnostics:
  enabled: false
  max_cycles: 20 # 调试报告保留上限
roi:
  x: 0
  y: 436
  w: 1280
  h: 192
"""
    configuration_path = tmp_path / "config.yaml"
    configuration_path.write_text(source, encoding="utf-8")
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()

    # 仅修改部分新字段，确认未修改项及全部行尾注释保持不变。
    service.save_configuration(
        {
            "di_debounce_ms": 180,
            "diagnostics.max_cycles": 30,
            "ocr.final_text_min_confidence": 0.92,
            "displacement_filter.min_shift_px": 140,
        },
        lambda: {
            "machines": [
                {
                    "id": 1,
                    "enabled": True,
                },
            ],
        },
        expected_revision=snapshot["revision"],
    )
    saved_source = configuration_path.read_text(encoding="utf-8")
    assert "enabled" not in yaml.safe_load(saved_source)["camera"]["displacement_filter"]
    for comment in (
        "# 最小横向位移",
        "# 相位响应门槛",
        "# 条带上沿",
        "# 条带下沿",
        "# OCR 进程数",
        "# 终选最低置信度",
        "# 去抖时间",
        "# 日志级别",
        "# 调试报告保留上限",
    ):
        assert comment in saved_source


@pytest.mark.parametrize(
    "draft, expected_field",
    [
        ({"di_debounce_ms": 0}, "di_debounce_ms"),
        ({"di_debounce_ms": True}, "di_debounce_ms"),
        ({"di_debounce_ms": 1.5}, "di_debounce_ms"),
        ({"diagnostics.max_cycles": 0}, "diagnostics.max_cycles"),
        ({"diagnostics.max_cycles": False}, "diagnostics.max_cycles"),
        ({"ocr.worker_count": 0}, "ocr.worker_count"),
        ({"ocr.worker_count": 1.5}, "ocr.worker_count"),
        ({"ocr.final_text_min_confidence": -0.1}, "ocr.final_text_min_confidence"),
        ({"ocr.final_text_min_confidence": 1.1}, "ocr.final_text_min_confidence"),
        ({"ocr.final_text_min_confidence": True}, "ocr.final_text_min_confidence"),
        ({"ocr.final_text_min_confidence": float("nan")}, "ocr.final_text_min_confidence"),
        ({"logging.log_level": "TRACE"}, "logging.log_level"),
        ({"logging.log_level": None}, "logging.log_level"),
        ({"displacement_filter.enabled": "true"}, "displacement_filter.enabled"),
        ({"displacement_filter.min_shift_px": 0}, "displacement_filter.min_shift_px"),
        ({"displacement_filter.min_shift_px": float("inf")}, "displacement_filter.min_shift_px"),
        ({"displacement_filter.min_response": 0}, "displacement_filter.min_response"),
        ({"displacement_filter.min_response": 1.2}, "displacement_filter.min_response"),
        ({"displacement_filter.motion_roi_top": -1}, "displacement_filter.motion_roi_top"),
        ({"displacement_filter.motion_roi_top": 600}, "displacement_filter.motion_roi_top"),
        ({"displacement_filter.motion_roi_bottom": 1.5}, "displacement_filter.motion_roi_bottom"),
    ],
)
def test_new_configuration_fields_reject_invalid_drafts_with_exact_field(tmp_path, draft, expected_field):
    """验证新增十项配置的非法草稿均被拒绝、返回准确字段名且不改写配置文件。"""
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    original_bytes = service.configuration_path.read_bytes()

    with pytest.raises(ValidationError) as failure:
        service.save_configuration(
            draft,
            lambda: {
                "machines": [
                    {
                        "id": 1,
                        "enabled": True,
                    },
                ],
            },
            expected_revision=snapshot["revision"],
        )
    assert failure.value.field == expected_field
    assert service.configuration_path.read_bytes() == original_bytes


def test_frequency_camera_size_shrink_rejects_enabled_machine_roi_overflow(tmp_path):
    """验证缩小频率相机画面尺寸时，会拦截越界的启用机器并忽略停用机器。"""
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    original_bytes = service.configuration_path.read_bytes()

    # 准备一台宽 500、高 400 的启用机器，检查宽度和高度越界拦截。
    enabled_machine = {
        "id": 1,
        "machine_name": "1号机",
        "enabled": True,
        "frequency_roi_x": 100,
        "frequency_roi_y": 50,
        "frequency_roi_width": 400,
        "frequency_roi_height": 350,
    }
    for draft, expected_field in (
        (
            {
                "camera_width": 480,
                "default_roi": [0, 0, 480, 480],
            },
            "camera_width",
        ),
        (
            {
                "camera_height": 360,
                "default_roi": [0, 0, 640, 360],
            },
            "camera_height",
        ),
    ):
        with pytest.raises(ValidationError, match="1号机") as failure:
            service.save_configuration(
                draft,
                lambda: {
                    "machines": [enabled_machine],
                },
                expected_revision=snapshot["revision"],
            )
        assert failure.value.field == expected_field
        assert service.configuration_path.read_bytes() == original_bytes

    # 仅停用机器 ROI 超出新尺寸时允许保存。
    disabled_machine = {
        **enabled_machine,
        "enabled": False,
    }
    saved = service.save_configuration(
        {
            "camera_width": 480,
            "camera_height": 360,
            "default_roi": [0, 0, 480, 360],
        },
        lambda: {
            "machines": [disabled_machine],
        },
        expected_revision=snapshot["revision"],
    )
    assert saved["settings"]["camera_width"] == 480
    assert saved["settings"]["camera_height"] == 360
