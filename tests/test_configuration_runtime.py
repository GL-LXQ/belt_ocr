import asyncio
from pathlib import Path
from types import SimpleNamespace

import yaml

from src.config_util import load_config
from src.exceptions import ConfigurationConflictError, ConfigurationServiceError
from src.runtime import runtime_host as runtime_host_module
from src.runtime import system_runtime as system_runtime_module
from src.runtime.runtime_host import RuntimeHost
from src.service.configuration_service import ConfigurationService, EDITABLE_SECTIONS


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
        },
        "ocr": {"ocr_result_timeout_ms": 30000},
        "frequency": {"minimum_frequency_hz": 0.01, "maximum_frequency_hz": 10000.0},
        "machine": {"max_cycle_open_ms": 60000},
        "io": {
            "modbus_serial_port": "COM3",
            "modbus_baudrate": 9600,
            "modbus_unit_id": 1,
            "io_machine_channels": {"1": 0},
        },
    }
    (configuration_directory / "config.yaml").write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )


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
        io_machine_channels={"1": 3},
        ocr_result_timeout_ms=5000,
        max_cycle_open_ms=15000,
    )

    service.save_configuration(
        draft,
        lambda: {"machines": [{"id": 1, "enabled": True}]},
        expected_revision=snapshot["revision"],
    )

    configuration = load_config(tmp_path)
    assert configuration.camera_exposure_time_us == 160.0
    assert configuration.camera_gain == 2.5
    assert configuration.modbus_serial_port == "COM8"
    assert configuration.modbus_baudrate == 115200
    assert configuration.modbus_unit_id == 4
    assert configuration.io_machine_channels == {"1": 3}
    assert configuration.ocr_result_timeout_ms == 5000
    assert configuration.max_cycle_open_ms == 15000


def test_runtime_host_uses_latest_configuration_on_each_start(tmp_path: Path, monkeypatch) -> None:
    """验证停止后再次启动会重新加载最新配置并传给运行时。"""
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    machine_reader = lambda: {"machines": [{"id": 1, "enabled": True}]}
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
    draft.update(camera_gain=2.5, modbus_baudrate=115200, ocr_result_timeout_ms=5000)
    service.save_configuration(draft, machine_reader, expected_revision=snapshot["revision"])

    asyncio.run(run_once())

    assert len(created_runtimes) == 2
    assert loaded_configurations[0].camera_gain == 0.0
    assert loaded_configurations[0].modbus_baudrate == 9600
    assert loaded_configurations[0].ocr_result_timeout_ms == 30000
    assert loaded_configurations[1].camera_gain == 2.5
    assert loaded_configurations[1].modbus_baudrate == 115200
    assert loaded_configurations[1].ocr_result_timeout_ms == 5000


def test_system_runtime_passes_camera_parameters_to_machine_setup(tmp_path: Path, monkeypatch) -> None:
    """验证运行配置中的相机参数会传入机器初始化对象。"""
    create_configuration_file(tmp_path)
    configuration = load_config(tmp_path)
    captured_machine_configs = []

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
            return [{
                "id": 1,
                "machine_name": "测试机器",
                "camera_serial": "CAM1",
                "frequency_meter_serial": "FREQ1",
            }]

    class FakeCamera:
        def __init__(self, *args):
            return None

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

    runtime = system_runtime_module.SystemRuntime(configuration, configuration_directory=tmp_path)
    runtime.initialize_machines()
    runtime.capture_executor.shutdown(wait=True)

    assert len(captured_machine_configs) == 1
    machine_config = captured_machine_configs[0]
    assert machine_config.camera_exposure_time_us == 80.0
    assert machine_config.camera_gain == 0.0


def test_system_runtime_passes_modbus_parameters_during_start(tmp_path: Path, monkeypatch) -> None:
    """验证启动监测时 Modbus 客户端使用当前运行配置。"""
    create_configuration_file(tmp_path)
    configuration = load_config(tmp_path)
    captured_client_arguments = {}
    captured_read_arguments = {}

    class FakeDatabase:
        def __init__(self, config):
            return None

        def initialize(self):
            return None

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
            return SimpleNamespace(serial_number=serial_number, parameters=kwargs)

    class FakeMachine:
        machine_config = SimpleNamespace(
            machine_id="1",
            machine_name="测试机器",
            camera_serial="CAM1",
            camera_pixel_format=None,
            camera_exposure_time_us=configuration.camera_exposure_time_us,
            camera_gain=configuration.camera_gain,
            camera_line_selector=None,
            camera_line_mode=None,
            camera_line_source=None,
            camera_strobe_enabled=None,
            camera_frame_rate_enabled=False,
        )
        camera = SimpleNamespace(sdk_camera=None)
        frequency_adapter = SimpleNamespace(listen_measurements=lambda: None)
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

    runtime = system_runtime_module.SystemRuntime(configuration, configuration_directory=tmp_path)
    runtime.initialize_machines = lambda **kwargs: setattr(runtime, "machines", {"1": FakeMachine()})
    runtime.validate_io_configuration = lambda: None
    runtime.handle_io_states = lambda states: asyncio.sleep(0)
    runtime.run_worker = lambda name, operation: asyncio.sleep(0)

    asyncio.run(runtime.start())

    assert captured_client_arguments == {
        "serial_port": "COM3",
        "baudrate": 9600,
        "parity": "N",
        "stopbits": 1,
        "bytesize": 8,
        "unit_id": 1,
        "timeout": 0.5,
    }
    assert captured_read_arguments == {"address": 0, "count": 1}


def test_configuration_revision_mismatch_uses_conflict_error(tmp_path: Path) -> None:
    """验证配置版本变化使用专用冲突异常。"""
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    service.read_configuration()

    try:
        service.save_configuration({}, lambda: {"machines": []}, expected_revision="0" * 64)
    except ConfigurationConflictError as error:
        assert error.field == "revision"
    else:
        raise AssertionError("配置版本不匹配时应抛出 ConfigurationConflictError")


def test_configuration_validation_error_is_not_conflict_error(tmp_path: Path) -> None:
    """验证普通配置校验错误不使用冲突异常。"""
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    draft = {key: value for key, value in snapshot["settings"].items() if key in EDITABLE_SECTIONS}
    draft["camera_gain"] = "invalid"

    try:
        service.save_configuration(
            draft,
            lambda: {"machines": []},
            expected_revision=snapshot["revision"],
        )
    except ConfigurationServiceError as error:
        assert not isinstance(error, ConfigurationConflictError)
        assert error.field == "camera_gain"
    else:
        raise AssertionError("非法配置值应抛出 ConfigurationServiceError")


def test_extended_configuration_round_trip_preserves_hidden_settings(tmp_path):
    """验证新增字段写回所属段落，并传入运行模块的配置读取器。"""
    from src.ocr_pipeline.config import load_config as load_ocr_configuration

    create_configuration_file(tmp_path)
    configuration_path = tmp_path / "config.yaml"
    document = yaml.safe_load(configuration_path.read_text(encoding="utf-8"))
    document["roi"] = {
        "enabled": True,
        "x": 10,
        "y": 20,
        "w": 640,
        "h": 240,
        "reference_width": 1920,
        "reference_height": 1080,
        "scale_if_size_changes": True,
    }
    document["diagnostics"] = {"enabled": True, "future_option": "保留"}
    document["custom_section"] = {"path": "../original", "value": 42}
    configuration_path.write_text(yaml.safe_dump(document), encoding="utf-8")
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    assert snapshot["settings"]["roi.x"] == 10
    assert snapshot["settings"]["diagnostics.enabled"] is True
    assert snapshot["settings"]["mvs_development_directory"] == "mvs"

    # 修改新增字段，并保留所有未展示的配置。
    draft = {
        name: value
        for name, value in snapshot["settings"].items()
        if name in EDITABLE_SECTIONS
    }
    draft.update({
        "capture_window_ms": 2000,
        "capture_target_frame_count": 240,
        "roi.enabled": False,
        "roi.x": -10,
        "diagnostics.enabled": False,
    })
    saved = service.save_configuration(
        draft,
        lambda: {"machines": [{"id": 1, "enabled": True}]},
        expected_revision=snapshot["revision"],
    )
    expected = yaml.safe_load(yaml.safe_dump(document))
    expected["camera"].update({
        "capture_window_ms": 2000,
        "capture_target_frame_count": 240,
    })
    expected["roi"].update({"enabled": False, "x": -10})
    expected["diagnostics"]["enabled"] = False
    assert yaml.safe_load(configuration_path.read_text(encoding="utf-8")) == expected
    assert service.read_configuration() == saved

    # 运行模块重新加载采集参数、ROI 和诊断开关。
    configuration = load_config(tmp_path)
    recognition = load_ocr_configuration(configuration_path)
    assert configuration.capture_window_ms == 2000
    assert configuration.capture_target_frame_count == 240
    assert recognition.roi.enabled is False
    assert recognition.roi.x == -10
    assert recognition.roi.w == 640
    assert recognition.diagnostics.enabled is False

    # 修改 SDK 路径后按现有规则解析，其他路径仍保持原值。
    service.save_configuration(
        {"mvs_development_directory": "../新 SDK/Development"},
        lambda: {"machines": [{"id": 1, "enabled": True}]},
        expected_revision=saved["revision"],
    )
    configuration = load_config(tmp_path)
    assert configuration.mvs_development_directory == (
        tmp_path / "../新 SDK/Development"
    ).resolve()
    assert configuration.database_path == (tmp_path / "database.sqlite3").resolve()


def test_extended_configuration_rejects_invalid_values_without_writing(tmp_path):
    """验证非法类型和范围被拒绝，配置文件及读取基线保持不变。"""
    import pytest

    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    original_bytes = service.configuration_path.read_bytes()
    invalid_drafts = [
        {"capture_window_ms": 0},
        {"capture_window_ms": True},
        {"capture_target_frame_count": 1.5},
        {"capture_target_frame_count": -1},
        {"roi.x": "12"},
        {"roi.y": False},
        {"roi.w": None},
        {"roi.h": 1.5},
        {"roi.enabled": 1},
        {"roi.enabled": True, "roi.w": 0, "roi.h": 100},
        {"diagnostics.enabled": "false"},
        {"mvs_development_directory": None},
        {"mvs_development_directory": "   "},
        {"mvs_development_directory": "sdk\x00path"},
        {"roi.reference_width": 100},
    ]

    # 逐项提交非法草稿，核对原文件和服务基线。
    for draft in invalid_drafts:
        with pytest.raises(ConfigurationServiceError):
            service.save_configuration(
                draft,
                lambda: {"machines": [{"id": 1, "enabled": True}]},
                expected_revision=snapshot["revision"],
            )
        assert service.configuration_path.read_bytes() == original_bytes
        assert service.read_configuration() == snapshot


def test_configuration_response_includes_independent_section_fields(tmp_path):
    """验证接口保留 ROI 和诊断字段以及原始 SDK 相对路径。"""
    import json

    from src.api.configuration_routes import make_configuration_response
    from src.result import Result

    create_configuration_file(tmp_path)
    snapshot = ConfigurationService(tmp_path).read_configuration()
    response = make_configuration_response(Result.ok(snapshot))
    settings = json.loads(response.body)["data"]["settings"]
    assert settings["roi.enabled"] is False
    assert settings["roi.w"] == 0
    assert settings["diagnostics.enabled"] is False
    assert settings["capture_window_ms"] == 1000
    assert settings["capture_target_frame_count"] == 120
    assert settings["mvs_development_directory"] == "mvs"


def test_runtime_guard_blocks_extended_configuration_save(tmp_path, monkeypatch):
    """验证监测活动期间不写入配置，完全停止后允许保存。"""
    from src.result import Result

    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    original_bytes = service.configuration_path.read_bytes()
    machine_reader = lambda: {"machines": [{"id": 1, "enabled": True}]}
    host = RuntimeHost(tmp_path, machine_reader)

    # 复用真实配置保存，只替换硬件锁和快照刷新。
    def save_draft():
        return Result.ok(service.save_configuration(
            {"capture_target_frame_count": 240, "diagnostics.enabled": True},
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
    assert load_config(tmp_path).capture_target_frame_count == 240
