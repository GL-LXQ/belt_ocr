from pathlib import Path

import yaml

from src.config_util import load_config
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
