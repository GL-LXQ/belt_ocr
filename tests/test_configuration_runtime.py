import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from src.config_util import load_config, read_log_level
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
            "capture_stop_mode": "duration",
            "capture_window_ms": 2000,
            "capture_target_frame_count": 120,
            "capture_timeout_ms": 3000,
        },
        "roi": {
            "x": 0,
            "y": 450,
            "w": 1280,
            "h": 224,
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
        lambda: {"machines": [{"id": 1, "enabled": True}]},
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
    with pytest.raises(ConfigurationServiceError) as error_information:
        service.save_configuration(
            {"evidence_image_format": image_format},
            lambda: {"machines": [{"id": 1, "enabled": True}]},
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


def test_configuration_saves_preserve_comments_and_unedited_settings(
    tmp_path: Path,
) -> None:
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
  capture_stop_mode: duration
  capture_window_ms: 2000
  capture_target_frame_count: 120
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
  modbus_unit_id: 1
  io_machine_channels:
    "1": 0 # 一号机输入通道
    2: 1 # 二号机输入通道
roi:
  x: 10 # 识别区域左边界
  y: 20
  w: 640
  h: 240
"""
    configuration_path = tmp_path / "config.yaml"
    configuration_path.write_text(source, encoding="utf-8")
    original_document = yaml.safe_load(source)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    machine_reader = lambda: {"machines": [{"id": 1, "enabled": True}]}

    # 同一服务连续保存采集参数、识别区域和机器通道。
    for timeout_ms, camera_gain, region_left, channel in (
        (4500, 2.5, 30, 3),
        (5000, 3.5, 40, 4),
    ):
        snapshot = service.save_configuration(
            {
                "capture_timeout_ms": timeout_ms,
                "camera_gain": camera_gain,
                "roi.x": region_left,
                "io_machine_channels": {"1": channel},
            },
            machine_reader,
            expected_revision=snapshot["revision"],
        )

        # 核对全部原注释以及未编辑字段的引号、列表和空行。
        saved_source = configuration_path.read_text(encoding="utf-8")
        for source_line in source.splitlines():
            if "#" in source_line:
                assert source_line[source_line.index("#"):] in saved_source
        assert 'database_path: "database.sqlite3"' in saved_source
        assert "evidence_directory: 'evidence'" in saved_source
        assert 'mvs_development_directory: "mvs"' in saved_source
        assert "angle_list: [0, 180]" in saved_source
        assert "engine: null" in saved_source
        assert "model_directory: 'models/custom'" in saved_source
        assert f'"1": {channel}' in saved_source
        assert "\n\ncamera:\n" in saved_source
        saved_document = yaml.safe_load(saved_source)
        assert saved_document["ocr"] == original_document["ocr"]
        assert saved_document["roi"]["x"] == region_left
        assert saved_document["io"]["io_machine_channels"] == {"1": channel, 2: 1}

        # 运行配置重新读取修改后的超时、增益和机器通道。
        configuration = load_config(tmp_path)
        assert configuration.capture_timeout_ms == timeout_ms
        assert configuration.camera_gain == camera_gain
        assert configuration.io_machine_channels == {"1": channel, "2": 1}
        assert snapshot["settings"]["roi.x"] == region_left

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
        "capture_timeout_ms: 3000 # 两种模式共用的采集超时",
    )
    configuration_path.write_text(source, encoding="utf-8")
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    original_bytes = configuration_path.read_bytes()
    machine_reader = lambda: {"machines": [{"id": 1, "enabled": True}]}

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
    with pytest.raises(ConfigurationServiceError):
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
    with pytest.raises(ConfigurationConflictError):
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
    draft.update(
        evidence_image_format="bmp",
        camera_gain=2.5,
        camera_frame_rate_enabled=True,
        camera_frame_rate_fps=125.5,
        modbus_baudrate=115200,
        ocr_result_timeout_ms=5000,
        capture_start_delay_ms=1800,
        capture_stop_mode="frames",
        capture_window_ms=2500,
        capture_target_frame_count=240,
        capture_timeout_ms=4500,
    )
    service.save_configuration(draft, machine_reader, expected_revision=snapshot["revision"])

    asyncio.run(run_once())

    assert len(created_runtimes) == 2
    assert loaded_configurations[0].evidence_image_format == "jpg"
    assert loaded_configurations[1].evidence_image_format == "bmp"
    assert loaded_configurations[0].camera_gain == 0.0
    assert loaded_configurations[0].camera_frame_rate_enabled is False
    assert loaded_configurations[0].camera_frame_rate_fps == 100.0
    assert loaded_configurations[0].modbus_baudrate == 9600
    assert loaded_configurations[0].ocr_result_timeout_ms == 30000
    assert loaded_configurations[0].capture_start_delay_ms == 0
    assert loaded_configurations[0].capture_stop_mode == "duration"
    assert loaded_configurations[0].capture_window_ms == 2000
    assert loaded_configurations[0].capture_target_frame_count == 120
    assert loaded_configurations[0].capture_timeout_ms == 3000
    assert loaded_configurations[1].camera_gain == 2.5
    assert loaded_configurations[1].camera_frame_rate_enabled is True
    assert loaded_configurations[1].camera_frame_rate_fps == 125.5
    assert loaded_configurations[1].modbus_baudrate == 115200
    assert loaded_configurations[1].ocr_result_timeout_ms == 5000
    assert loaded_configurations[1].capture_start_delay_ms == 1800
    assert loaded_configurations[1].capture_stop_mode == "frames"
    assert loaded_configurations[1].capture_window_ms == 2500
    assert loaded_configurations[1].capture_target_frame_count == 240
    assert loaded_configurations[1].capture_timeout_ms == 4500


def test_system_runtime_passes_camera_parameters_to_machine_setup(
    tmp_path: Path, monkeypatch
) -> None:
    """验证三台机器都使用公共相机参数和采集超时。"""
    create_configuration_file(tmp_path)
    configuration = replace(
        load_config(tmp_path),
        capture_stop_mode="frames",
        capture_target_frame_count=240,
        capture_timeout_ms=4500,
        camera_frame_rate_enabled=True,
        camera_frame_rate_fps=125.5,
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
                    "machine_name": f"测试机器{machine_number}",
                    "camera_serial": f"CAM{machine_number}",
                    "frequency_meter_serial": f"FREQ{machine_number}",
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
        assert machine_config.camera_exposure_time_us == 80.0
        assert machine_config.camera_gain == 0.0
        assert machine_config.camera_frame_rate_enabled is True
        assert machine_config.camera_frame_rate_fps == 125.5

    # 三个采集对象都接收公共停止模式、目标帧数和超时上限。
    expected_camera_parameters = {
        "capture_stop_mode": "frames",
        "capture_target_frame_count": 240,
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
            camera_frame_rate_fps=100.0,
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
    assert captured_read_arguments == {"address": 0, "count": 1}
    assert runtime.machines["1"].camera.sdk_camera.parameters["image_region"] == (
        (0, 0, 1280, region_height)
    )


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
        "x": 10,
        "y": 20,
        "w": 640,
        "h": 240,
        "reference_width": 1920,
        "reference_height": 1080,
        "scale_if_size_changes": False,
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
        "capture_start_delay_ms": 1800,
        "capture_window_ms": 2500,
        "roi.x": 30,
        "diagnostics.enabled": False,
    })
    saved = service.save_configuration(
        draft,
        lambda: {"machines": [{"id": 1, "enabled": True}]},
        expected_revision=snapshot["revision"],
    )
    expected = yaml.safe_load(yaml.safe_dump(document))
    expected["camera"].update({
        "capture_start_delay_ms": 1800,
        "capture_window_ms": 2500,
    })
    expected["roi"]["x"] = 30
    expected["diagnostics"]["enabled"] = False
    assert yaml.safe_load(configuration_path.read_text(encoding="utf-8")) == expected
    assert service.read_configuration()["settings"] == saved["settings"]
    assert service.read_configuration()["revision"] == saved["revision"]
    assert saved["restart_required"] is False

    # 运行模块重新加载采集参数、ROI 和诊断开关。
    configuration = load_config(tmp_path)
    recognition = load_ocr_configuration(configuration_path)
    assert configuration.capture_start_delay_ms == 1800
    assert configuration.capture_window_ms == 2500
    assert recognition.roi.x == 30
    assert recognition.roi.w == 640
    assert recognition.diagnostics.enabled is False

    # 创建新目录中的官方绑定文件。
    binding_path = tmp_path.parent / "新 SDK/Development/Samples/Python/MvImport"
    binding_path.mkdir(parents=True, exist_ok=True)
    (binding_path / "MvCameraControl_class.py").write_text("", encoding="utf-8")

    # 修改 SDK 路径后按现有规则解析，其他路径仍保持原值。
    saved = service.save_configuration(
        {"mvs_development_directory": "../新 SDK/Development"},
        lambda: {"machines": [{"id": 1, "enabled": True}]},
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
        {"capture_window_ms": 0},
        {"capture_window_ms": True},
        {"capture_start_delay_ms": 1.5},
        {"capture_start_delay_ms": -1},
        {"roi.x": "12"},
        {"roi.y": False},
        {"roi.w": None},
        {"roi.h": 1.5},
        {"roi.enabled": 1},
        {"roi.w": 0, "roi.h": 100},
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
        with pytest.raises(ConfigurationServiceError):
            service.save_configuration(
                draft,
                lambda: {"machines": [{"id": 1, "enabled": True}]},
                expected_revision=snapshot["revision"],
            )
        assert service.configuration_path.read_bytes() == original_bytes
        assert service.read_configuration() == snapshot


def test_missing_roi_is_displayed_empty_and_cannot_be_saved_until_complete(tmp_path):
    """缺失 ROI 时显示空字段，填写完整后才能保存。"""
    create_configuration_file(tmp_path)
    configuration_path = tmp_path / "config.yaml"
    document = yaml.safe_load(configuration_path.read_text(encoding="utf-8"))
    del document["roi"]
    configuration_path.write_text(yaml.safe_dump(document), encoding="utf-8")
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()

    # 缺失值不补默认尺寸，读取结果保持可由页面填写。
    assert "roi.enabled" not in snapshot["settings"]
    for field_name in ("x", "y", "w", "h"):
        assert snapshot["settings"][f"roi.{field_name}"] is None
    with pytest.raises(ConfigurationServiceError, match="roi"):
        service.save_configuration({}, lambda: {"machines": []}, expected_revision=snapshot["revision"])

    # 填写完整区域后按同一配置保存流程生效。
    draft = {
        "roi.x": 0,
        "roi.y": 0,
        "roi.w": 1280,
        "roi.h": 1024,
    }
    saved = service.save_configuration(draft, lambda: {"machines": []}, expected_revision=snapshot["revision"])
    assert all(saved["settings"][name] == value for name, value in draft.items())
    assert "enabled" not in yaml.safe_load(configuration_path.read_text(encoding="utf-8"))["roi"]


def test_configuration_response_includes_independent_section_fields(tmp_path):
    """验证接口保留 ROI 和诊断字段以及原始 SDK 相对路径。"""
    import json

    from src.api.configuration_routes import make_configuration_response
    from src.result import Result

    create_configuration_file(tmp_path)
    snapshot = ConfigurationService(tmp_path).read_configuration()
    response = make_configuration_response(Result.ok(snapshot))
    settings = json.loads(response.body)["data"]["settings"]
    assert "roi.enabled" not in settings
    assert settings["roi.w"] == 1280
    assert settings["diagnostics.enabled"] is False
    assert settings["capture_start_delay_ms"] == 0
    assert settings["capture_stop_mode"] == "duration"
    assert settings["capture_window_ms"] == 2000
    assert settings["capture_target_frame_count"] == 120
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
    machine_reader = lambda: {"machines": [{"id": 1, "enabled": True}]}
    host = RuntimeHost(tmp_path, machine_reader)

    # 复用真实配置保存，只替换硬件锁和快照刷新。
    def save_draft():
        return Result.ok(service.save_configuration(
            {
                "capture_start_delay_ms": 1800,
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
    assert load_config(tmp_path).capture_start_delay_ms == 1800
    assert load_config(tmp_path).evidence_image_format == "bmp"


def test_sdk_path_validation_preserves_file_and_allows_unchanged_path(tmp_path):
    """验证 SDK 路径变更检查绑定文件，原路径不变时可保存其他参数。"""
    import pytest

    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    original_bytes = service.configuration_path.read_bytes()
    machine_reader = lambda: {"machines": [{"id": 1, "enabled": True}]}

    # 不存在的目录和缺少官方绑定的目录均不能保存。
    (tmp_path / "empty-sdk").mkdir()
    for directory in ("missing-sdk", "empty-sdk"):
        with pytest.raises(ConfigurationServiceError) as failure:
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
        {"mvs_development_directory": "mvs", "capture_window_ms": 1500},
        machine_reader,
        expected_revision=snapshot["revision"],
    )
    assert saved["restart_required"] is False
    assert load_config(tmp_path).capture_window_ms == 1500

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
    from fastapi.testclient import TestClient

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
    application.state.configuration_service = service
    application.state.machine_service = SimpleNamespace(
        list_machines=lambda: {"machines": [{"id": 1, "enabled": True}]},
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
            "settings": {"capture_start_delay_ms": 1800},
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


@pytest.mark.parametrize("existing_target_frame_count", [None, 240])
def test_legacy_capture_configuration_uses_duration_mode(
    tmp_path,
    existing_target_frame_count,
):
    """旧配置缺少停止方式时按时长采集，保留已有目标帧数。"""
    create_configuration_file(tmp_path)
    configuration_path = tmp_path / "config.yaml"
    document = yaml.safe_load(configuration_path.read_text(encoding="utf-8"))
    document["camera"].pop("capture_stop_mode")
    document["camera"].pop("capture_target_frame_count")
    document["camera"]["capture_window_ms"] = 1000
    if existing_target_frame_count is not None:
        document["camera"]["capture_target_frame_count"] = existing_target_frame_count
    configuration_path.write_text(yaml.safe_dump(document), encoding="utf-8")

    # 运行配置和页面补充缺省停止方式及缺省目标帧数。
    configuration = load_config(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    expected_target_frame_count = existing_target_frame_count or 120
    assert configuration.capture_start_delay_ms == 0
    assert configuration.capture_stop_mode == "duration"
    assert configuration.capture_window_ms == 1000
    assert configuration.capture_target_frame_count == expected_target_frame_count
    assert snapshot["settings"]["capture_start_delay_ms"] == 0
    assert snapshot["settings"]["capture_stop_mode"] == "duration"
    assert (
        snapshot["settings"]["capture_target_frame_count"]
        == expected_target_frame_count
    )

    # 保存其他配置时保留原有目标帧数。
    saved = service.save_configuration(
        {"capture_start_delay_ms": 1800},
        lambda: {"machines": [{"id": 1, "enabled": True}]},
        expected_revision=snapshot["revision"],
    )
    saved_document = yaml.safe_load(configuration_path.read_text(encoding="utf-8"))
    assert (
        saved_document["camera"].get("capture_target_frame_count")
        == existing_target_frame_count
    )
    assert load_config(tmp_path).capture_start_delay_ms == 1800
    assert (
        saved["settings"]["capture_target_frame_count"] == expected_target_frame_count
    )

    # 切换为按帧数停止，并保存新的目标帧数。
    switched = service.save_configuration(
        {
            "capture_stop_mode": "frames",
            "capture_target_frame_count": 360,
        },
        lambda: {"machines": [{"id": 1, "enabled": True}]},
        expected_revision=saved["revision"],
    )
    configuration = load_config(tmp_path)
    assert configuration.capture_stop_mode == "frames"
    assert configuration.capture_target_frame_count == 360
    assert switched["settings"]["capture_target_frame_count"] == 360


@pytest.mark.parametrize("target_frame_count", [1, 120, 1000000])
def test_capture_stop_mode_round_trip_preserves_inactive_parameters(
    tmp_path,
    target_frame_count,
):
    """双向切换停止方式，保留未启用方式对应的参数。"""
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    machine_reader = lambda: {"machines": [{"id": 1, "enabled": True}]}

    # 配置按帧数停止，同时保留采集时长。
    saved = service.save_configuration(
        {
            "capture_stop_mode": "frames",
            "capture_window_ms": 2500,
            "capture_target_frame_count": target_frame_count,
        },
        machine_reader,
        expected_revision=snapshot["revision"],
    )
    configuration = load_config(tmp_path)
    assert configuration.capture_stop_mode == "frames"
    assert configuration.capture_target_frame_count == target_frame_count
    assert configuration.capture_window_ms == 2500
    assert saved["settings"]["capture_stop_mode"] == "frames"
    assert saved["settings"]["capture_target_frame_count"] == target_frame_count

    # 只切换回按时长停止，原目标帧数保持不变。
    switched = service.save_configuration(
        {"capture_stop_mode": "duration"},
        machine_reader,
        expected_revision=saved["revision"],
    )
    configuration = load_config(tmp_path)
    assert configuration.capture_stop_mode == "duration"
    assert configuration.capture_target_frame_count == target_frame_count
    assert configuration.capture_window_ms == 2500
    assert switched["settings"]["capture_stop_mode"] == "duration"
    assert switched["settings"]["capture_target_frame_count"] == target_frame_count
    assert service.read_configuration()["settings"] == switched["settings"]


@pytest.mark.parametrize(
    ("capture_start_delay_ms", "capture_window_ms"),
    [(0, 1), (1800, 2000), (75, 3125), (10000, 5000)],
)
def test_capture_timing_configuration_round_trip(
    tmp_path, capture_start_delay_ms, capture_window_ms
):
    """验证合法延迟和采集时长经过保存后供下次运行加载。"""
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    draft = {
        "capture_start_delay_ms": capture_start_delay_ms,
        "capture_window_ms": capture_window_ms,
        "capture_timeout_ms": capture_window_ms + 1000,
    }

    # 保存页面草稿并重新读取运行参数。
    saved = service.save_configuration(
        draft,
        lambda: {"machines": [{"id": 1, "enabled": True}]},
        expected_revision=snapshot["revision"],
    )
    configuration = load_config(tmp_path)
    assert configuration.capture_start_delay_ms == capture_start_delay_ms
    assert configuration.capture_window_ms == capture_window_ms
    assert configuration.capture_timeout_ms == capture_window_ms + 1000
    assert saved["settings"]["capture_start_delay_ms"] == capture_start_delay_ms
    assert saved["settings"]["capture_window_ms"] == capture_window_ms
    assert saved["settings"]["capture_timeout_ms"] == capture_window_ms + 1000
    assert saved["restart_required"] is False


@pytest.mark.parametrize("existing_frame_rate_enabled", [None, False, True])
def test_legacy_configuration_uses_default_target_frame_rate(
    tmp_path, existing_frame_rate_enabled
):
    """验证旧配置补充目标帧率，并保留原有开关和其他相机参数。"""
    # 创建缺少目标帧率的旧配置，并保留已有开关。
    create_configuration_file(tmp_path)
    configuration_path = tmp_path / "config.yaml"
    document = yaml.safe_load(configuration_path.read_text(encoding="utf-8"))
    if existing_frame_rate_enabled is not None:
        document["camera"]["camera_frame_rate_enabled"] = existing_frame_rate_enabled
    configuration_path.write_text(yaml.safe_dump(document), encoding="utf-8")

    # 运行配置和页面读取到相同的缺省目标帧率。
    configuration = load_config(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    expected_enabled = existing_frame_rate_enabled is True
    assert configuration.camera_frame_rate_enabled is expected_enabled
    assert configuration.camera_frame_rate_fps == 100.0
    assert snapshot["settings"]["camera_frame_rate_enabled"] is expected_enabled
    assert snapshot["settings"]["camera_frame_rate_fps"] == 100.0

    # 保存其他相机参数后，旧配置继续使用默认目标帧率。
    saved = service.save_configuration(
        {"camera_gain": 2.5},
        lambda: {"machines": [{"id": 1, "enabled": True}]},
        expected_revision=snapshot["revision"],
    )
    assert load_config(tmp_path).camera_frame_rate_fps == 100.0
    assert saved["settings"]["camera_frame_rate_enabled"] is expected_enabled
    assert saved["settings"]["camera_frame_rate_fps"] == 100.0
    assert service.read_configuration()["settings"] == saved["settings"]


@pytest.mark.parametrize("target_frame_rate", [1, 0.5, 125.5, 1000000])
def test_frame_rate_configuration_round_trip_preserves_disabled_target(
    tmp_path, target_frame_rate
):
    """验证保存并切换开关时保留目标 FPS，运行配置使用保存值。"""
    # 准备页面读取基线和机器绑定。
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    machine_reader = lambda: {"machines": [{"id": 1, "enabled": True}]}

    # 开启限制并保存整数或小数目标帧率。
    saved = service.save_configuration(
        {
            "camera_frame_rate_enabled": True,
            "camera_frame_rate_fps": target_frame_rate,
        },
        machine_reader,
        expected_revision=snapshot["revision"],
    )
    configuration = load_config(tmp_path)
    assert configuration.camera_frame_rate_enabled is True
    assert configuration.camera_frame_rate_fps == target_frame_rate
    assert saved["settings"]["camera_frame_rate_fps"] == target_frame_rate

    # 只关闭限制，保存的目标值仍在 camera 段落中。
    disabled = service.save_configuration(
        {"camera_frame_rate_enabled": False},
        machine_reader,
        expected_revision=saved["revision"],
    )
    document = yaml.safe_load(service.configuration_path.read_text(encoding="utf-8"))
    assert document["camera"]["camera_frame_rate_enabled"] is False
    assert document["camera"]["camera_frame_rate_fps"] == target_frame_rate
    assert load_config(tmp_path).camera_frame_rate_fps == target_frame_rate
    assert disabled["settings"]["camera_frame_rate_fps"] == target_frame_rate

    # 新配置服务重新读取后开启限制，继续使用原来的目标值。
    restarted_service = ConfigurationService(tmp_path)
    reread = restarted_service.read_configuration()
    assert reread["settings"]["camera_frame_rate_enabled"] is False
    assert reread["settings"]["camera_frame_rate_fps"] == target_frame_rate
    restarted_service.save_configuration(
        {"camera_frame_rate_enabled": True},
        machine_reader,
        expected_revision=reread["revision"],
    )
    configuration = load_config(tmp_path)
    assert configuration.camera_frame_rate_enabled is True
    assert configuration.camera_frame_rate_fps == target_frame_rate


@pytest.mark.parametrize("frame_rate_enabled", [False, True])
@pytest.mark.parametrize(
    "target_frame_rate",
    [True, False, "100", "", None, 0, -1, float("inf"), -float("inf"), float("nan")],
)
def test_frame_rate_configuration_rejects_invalid_target_without_writing(
    tmp_path, frame_rate_enabled, target_frame_rate
):
    """验证两种开关状态均拒绝非法 FPS，失败草稿不改写配置。"""
    # 准备完整运行配置与原始文件基线。
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    original_bytes = service.configuration_path.read_bytes()
    configuration = load_config(tmp_path)

    # 直接运行配置校验，确认布尔值、文本和非正有限数都被拒绝。
    invalid_configuration = replace(
        configuration,
        camera_frame_rate_enabled=frame_rate_enabled,
        camera_frame_rate_fps=target_frame_rate,
    )
    with pytest.raises(ValueError, match="camera_frame_rate_fps"):
        invalid_configuration.validate()

    # 页面保存失败时指出目标帧率字段，原文件和服务基线保持不变。
    with pytest.raises(ConfigurationServiceError) as failure:
        service.save_configuration(
            {
                "camera_frame_rate_enabled": frame_rate_enabled,
                "camera_frame_rate_fps": target_frame_rate,
            },
            lambda: {"machines": [{"id": 1, "enabled": True}]},
            expected_revision=snapshot["revision"],
        )
    assert failure.value.field == "camera_frame_rate_fps"
    assert service.configuration_path.read_bytes() == original_bytes
    assert service.read_configuration() == snapshot

    # 手工写入非法目标值后，下次启动读取同样拒绝该配置。
    document = yaml.safe_load(original_bytes.decode("utf-8"))
    document["camera"]["camera_frame_rate_enabled"] = frame_rate_enabled
    document["camera"]["camera_frame_rate_fps"] = target_frame_rate
    service.configuration_path.write_text(yaml.safe_dump(document), encoding="utf-8")
    with pytest.raises(ValueError, match="camera_frame_rate_fps"):
        load_config(tmp_path)


@pytest.mark.parametrize("frame_rate_enabled", [None, 0, 1, "false"])
def test_frame_rate_configuration_rejects_non_boolean_switch(
    tmp_path, frame_rate_enabled
):
    """验证帧率限制开关只接受布尔值，非法草稿不写入文件。"""
    # 准备配置读取基线。
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    original_bytes = service.configuration_path.read_bytes()

    # 提交非法开关并检查字段提示与原文件。
    with pytest.raises(ConfigurationServiceError) as failure:
        service.save_configuration(
            {"camera_frame_rate_enabled": frame_rate_enabled},
            lambda: {"machines": [{"id": 1, "enabled": True}]},
            expected_revision=snapshot["revision"],
        )
    assert failure.value.field == "camera_frame_rate_enabled"
    assert service.configuration_path.read_bytes() == original_bytes
    assert service.read_configuration() == snapshot


@pytest.mark.parametrize(
    ("parameter_name", "parameter_value"),
    [
        ("capture_start_delay_ms", -1),
        ("capture_start_delay_ms", 10001),
        ("capture_start_delay_ms", True),
        ("capture_start_delay_ms", 1.5),
        ("capture_start_delay_ms", "1800"),
        ("capture_start_delay_ms", None),
        ("capture_stop_mode", "both"),
        ("capture_stop_mode", "frames "),
        ("capture_stop_mode", "DURATION"),
        ("capture_stop_mode", ""),
        ("capture_stop_mode", True),
        ("capture_stop_mode", 1),
        ("capture_stop_mode", None),
        ("capture_stop_mode", []),
        ("capture_stop_mode", {}),
        ("capture_target_frame_count", 0),
        ("capture_target_frame_count", -1),
        ("capture_target_frame_count", True),
        ("capture_target_frame_count", 120.0),
        ("capture_target_frame_count", "120"),
        ("capture_target_frame_count", None),
        ("capture_target_frame_count", []),
        ("capture_window_ms", 0),
        ("capture_window_ms", -1),
        ("capture_window_ms", 5001),
        ("capture_window_ms", False),
        ("capture_window_ms", 2000.0),
        ("capture_window_ms", "2000"),
        ("capture_window_ms", None),
    ],
)
def test_capture_configuration_rejects_invalid_page_and_file_values(
    tmp_path, parameter_name, parameter_value
):
    """验证页面保存和直接修改 YAML 均执行相同的采集参数校验。"""
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    original_bytes = service.configuration_path.read_bytes()

    # 页面提交非法值时保留原文件和读取基线。
    with pytest.raises(ConfigurationServiceError) as failure:
        service.save_configuration(
            {parameter_name: parameter_value},
            lambda: {"machines": [{"id": 1, "enabled": True}]},
            expected_revision=snapshot["revision"],
        )
    assert failure.value.field == parameter_name
    assert service.configuration_path.read_bytes() == original_bytes
    assert service.read_configuration() == snapshot

    # 直接修改 YAML 后，运行配置加载同样拒绝非法值。
    document = yaml.safe_load(original_bytes.decode("utf-8"))
    document["camera"][parameter_name] = parameter_value
    service.configuration_path.write_text(yaml.safe_dump(document), encoding="utf-8")
    with pytest.raises(ValueError, match=parameter_name):
        load_config(tmp_path)


@pytest.mark.parametrize(
    ("capture_stop_mode", "capture_timeout_ms"),
    [
        ("duration", 2001),
        ("duration", 4500),
        ("frames", 1),
        ("frames", 1500),
        ("frames", 1000000),
    ],
)
def test_capture_timeout_configuration_round_trip(
    tmp_path, capture_stop_mode, capture_timeout_ms
):
    """验证两种停止模式都能保存并重新读取独立采集超时。"""
    # 读取页面基线，准备可编辑的采集参数。
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    draft = {
        "capture_stop_mode": capture_stop_mode,
        "capture_window_ms": 2000,
        "capture_target_frame_count": 240,
        "capture_timeout_ms": capture_timeout_ms,
    }

    # 保存超时时间，按帧数模式允许超时小于未启用的采集时长。
    saved = service.save_configuration(
        draft,
        lambda: {"machines": [{"id": 1, "enabled": True}]},
        expected_revision=snapshot["revision"],
    )
    configuration = load_config(tmp_path)
    document = yaml.safe_load(service.configuration_path.read_text(encoding="utf-8"))
    assert configuration.capture_stop_mode == capture_stop_mode
    assert configuration.capture_timeout_ms == capture_timeout_ms
    assert document["camera"]["capture_timeout_ms"] == capture_timeout_ms
    assert saved["settings"]["capture_timeout_ms"] == capture_timeout_ms
    assert saved["restart_required"] is False

    # 新建配置服务与运行配置读取到相同的保存结果。
    restarted_service = ConfigurationService(tmp_path)
    reread = restarted_service.read_configuration()
    assert reread["settings"]["capture_timeout_ms"] == capture_timeout_ms
    assert reread["settings"]["capture_window_ms"] == 2000
    assert reread["settings"]["capture_target_frame_count"] == 240


def test_capture_mode_switch_preserves_timeout_and_inactive_parameters(tmp_path):
    """验证双向切换停止模式时保留采集超时和两种正常停止参数。"""
    # 准备页面基线和机器绑定。
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    machine_reader = lambda: {"machines": [{"id": 1, "enabled": True}]}

    # 先按帧数保存，设置独立的采集时长与超时。
    snapshot = service.save_configuration(
        {
            "capture_stop_mode": "frames",
            "capture_window_ms": 2500,
            "capture_target_frame_count": 360,
            "capture_timeout_ms": 3500,
        },
        machine_reader,
        expected_revision=snapshot["revision"],
    )

    # 只提交模式切换，超时与两种停止参数始终保持原值。
    for capture_stop_mode in ("duration", "frames"):
        snapshot = service.save_configuration(
            {"capture_stop_mode": capture_stop_mode},
            machine_reader,
            expected_revision=snapshot["revision"],
        )
        configuration = load_config(tmp_path)
        assert configuration.capture_stop_mode == capture_stop_mode
        assert configuration.capture_window_ms == 2500
        assert configuration.capture_target_frame_count == 360
        assert configuration.capture_timeout_ms == 3500
        assert snapshot["settings"]["capture_timeout_ms"] == 3500

    # 单独修改采集时长后，独立超时和目标帧数保持原值。
    snapshot = service.save_configuration(
        {"capture_window_ms": 1500},
        machine_reader,
        expected_revision=snapshot["revision"],
    )
    configuration = load_config(tmp_path)
    assert configuration.capture_window_ms == 1500
    assert configuration.capture_target_frame_count == 360
    assert configuration.capture_timeout_ms == 3500
    assert snapshot["settings"]["capture_timeout_ms"] == 3500


@pytest.mark.parametrize("capture_stop_mode", ["duration", "frames"])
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
def test_capture_timeout_rejects_invalid_values_without_writing(
    tmp_path, capture_stop_mode, capture_timeout_ms
):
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
        capture_stop_mode=capture_stop_mode,
        capture_timeout_ms=capture_timeout_ms,
    )
    with pytest.raises(ValueError, match="capture_timeout_ms"):
        invalid_configuration.validate()

    # 页面保存失败时定位超时字段，不修改文件和读取基线。
    with pytest.raises(ConfigurationServiceError) as failure:
        service.save_configuration(
            {
                "capture_stop_mode": capture_stop_mode,
                "capture_timeout_ms": capture_timeout_ms,
            },
            lambda: {"machines": [{"id": 1, "enabled": True}]},
            expected_revision=snapshot["revision"],
        )
    assert failure.value.field == "capture_timeout_ms"
    assert service.configuration_path.read_bytes() == original_bytes
    assert service.read_configuration() == snapshot

    # 手工写入非法超时后，下次监测读取同样拒绝该配置。
    document = yaml.safe_load(original_bytes.decode("utf-8"))
    document["camera"]["capture_stop_mode"] = capture_stop_mode
    document["camera"]["capture_timeout_ms"] = capture_timeout_ms
    service.configuration_path.write_text(yaml.safe_dump(document), encoding="utf-8")
    with pytest.raises(ValueError, match="capture_timeout_ms"):
        load_config(tmp_path)


@pytest.mark.parametrize("capture_timeout_ms", [1, 1999, 2000])
def test_duration_timeout_must_exceed_capture_window_without_writing(
    tmp_path, capture_timeout_ms
):
    """验证时间模式的超时必须大于采集时长，失败时定位超时字段。"""
    # 准备默认时间模式和原始文件基线。
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    original_bytes = service.configuration_path.read_bytes()
    configuration = load_config(tmp_path)

    # 运行配置拒绝小于或等于采集时长的超时。
    invalid_configuration = replace(configuration, capture_timeout_ms=capture_timeout_ms)
    with pytest.raises(ValueError, match="capture_timeout_ms"):
        invalid_configuration.validate()

    # 保存同样的非法组合时保留文件和服务读取基线。
    with pytest.raises(ConfigurationServiceError) as failure:
        service.save_configuration(
            {"capture_timeout_ms": capture_timeout_ms},
            lambda: {"machines": [{"id": 1, "enabled": True}]},
            expected_revision=snapshot["revision"],
        )
    assert failure.value.field == "capture_timeout_ms"
    assert service.configuration_path.read_bytes() == original_bytes
    assert service.read_configuration() == snapshot


@pytest.mark.parametrize(
    ("capture_stop_mode", "parameter_name", "parameter_value"),
    [
        ("frames", "capture_window_ms", 0),
        ("frames", "capture_window_ms", 5001),
        ("frames", "capture_window_ms", 2000.0),
        ("duration", "capture_target_frame_count", 0),
        ("duration", "capture_target_frame_count", True),
    ],
)
def test_capture_timeout_keeps_inactive_parameter_validation(
    tmp_path, capture_stop_mode, parameter_name, parameter_value
):
    """验证增加独立超时后，隐藏的正常停止参数仍沿用原有校验。"""
    # 准备有效超时和原始文件基线。
    create_configuration_file(tmp_path)
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    original_bytes = service.configuration_path.read_bytes()
    draft = {
        "capture_stop_mode": capture_stop_mode,
        "capture_timeout_ms": 6000,
        parameter_name: parameter_value,
    }

    # 提交未启用模式的非法参数时，仍定位原字段并保留原文件。
    with pytest.raises(ConfigurationServiceError) as failure:
        service.save_configuration(
            draft,
            lambda: {"machines": [{"id": 1, "enabled": True}]},
            expected_revision=snapshot["revision"],
        )
    assert failure.value.field == parameter_name
    assert service.configuration_path.read_bytes() == original_bytes
    assert service.read_configuration() == snapshot
