"""验证频率相机的公共配置、旧库补列及机器管理接口。"""

import sqlite3
from contextlib import closing, nullcontext

import httpx
import pytest
import yaml

from src.api.app import create_app
from src.config_util import DEFAULT_FREQUENCY_EXPOSURE, DEFAULT_FREQUENCY_REGION, FREQUENCY_ROI_FIELDS, load_config
from src.enums import FrequencyMode
from src.exceptions import ConfigurationValidationError, ValidationError
from src.runtime import runtime_host as host_module
from src.service.configuration_service import ConfigurationService


@pytest.fixture
def frequency_configuration(tmp_path):
    """写入可用于应用启动和机器配置的独立 YAML。"""
    document = {
        "application": {
            "database_path": "machines.sqlite3",
            "evidence_directory": "evidence",
        },
        "camera": {
            "mvs_development_directory": "sdk",
        },
        "roi": {
            "x": 0,
            "y": 436,
            "w": 1280,
            "h": 192,
        },
        "io": {
            "modbus_serial_port": "COM3",
        },
        "frequency": {
            "template_directory": "digits",
            "start_ignore_ms": 300,
            "close_tail_window_ms": 1100,
            "camera_width": 800,
            "camera_height": 600,
            "camera_fps": 10,
            "default_roi": [20, 40, 500, 300],
            "default_exposure": -7,
        },
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    return document


def test_load_frequency_configuration(tmp_path, frequency_configuration):
    # 加载自定义目录、周期窗口和相机默认值。
    config = load_config(tmp_path)
    assert config.frequency_mode == FrequencyMode.ENABLED
    assert config.template_directory == tmp_path / "digits"
    assert (config.start_ignore_ms, config.close_tail_window_ms) == (300, 1100)
    assert (config.camera_width, config.camera_height, config.camera_fps) == (800, 600, 10)
    assert config.default_roi == (20, 40, 500, 300)
    assert config.default_exposure == -7

    # 旧配置中的模拟间隔不参与运行，缺省参数使用默认值。
    frequency_configuration["frequency"] = {"frequency_interval_ms": 80}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(frequency_configuration), encoding="utf-8")
    config = load_config(tmp_path)
    assert not hasattr(config, "frequency_interval_ms")
    assert config.template_directory == tmp_path / "frequency_templates"
    assert (config.start_ignore_ms, config.close_tail_window_ms) == (0, 1200)
    assert (config.camera_width, config.camera_height, config.camera_fps) == (640, 480, 10)
    assert config.default_roi == DEFAULT_FREQUENCY_REGION
    assert config.default_exposure == DEFAULT_FREQUENCY_EXPOSURE


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("template_directory", ""),
        ("start_ignore_ms", -1),
        ("close_tail_window_ms", 0),
        ("camera_width", True),
        ("camera_height", 0),
        ("camera_fps", 2.5),
        ("default_roi", [0, 0, 2000, 480]),
        ("default_roi", [0, 100, 30]),
        ("default_exposure", -6.5),
        ("default_exposure", float("inf")),
    ],
)
def test_invalid_frequency_settings_identify_field(tmp_path, frequency_configuration, field, value):
    # 在相机连接前拦截非法的公共配置。
    frequency_configuration["frequency"][field] = value
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(frequency_configuration), encoding="utf-8")
    with pytest.raises(ConfigurationValidationError) as error:
        load_config(tmp_path)
    assert error.value.field == field


@pytest.mark.parametrize("mode", ["unknown", "DISABLED", "", None, False, 1, ["disabled"]])
def test_rejects_invalid_frequency_mode(tmp_path, frequency_configuration, mode):
    # 手动写入非法模式，监测配置和页面保存都应拒绝。
    configuration_path = tmp_path / "config.yaml"
    frequency_configuration["frequency"]["mode"] = mode
    configuration_path.write_text(yaml.safe_dump(frequency_configuration), encoding="utf-8")
    original_bytes = configuration_path.read_bytes()
    with pytest.raises(ConfigurationValidationError, match=r"frequency\.mode") as error:
        load_config(tmp_path)
    assert error.value.field == "frequency_mode"

    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()
    with pytest.raises(ValidationError, match=r"frequency\.mode") as error:
        service.save_configuration(
            {"capture_timeout_ms": 4000},
            lambda: {"machines": []},
            expected_revision=snapshot["revision"],
        )
    assert error.value.field == "frequency_mode"
    assert configuration_path.read_bytes() == original_bytes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("roi_format", "mode"),
    [(None, None), ("flow", "enabled"), ("flow", "capture_only"), ("block", "disabled")],
)
async def test_frequency_configuration_api_round_trips_settings(
    tmp_path,
    frequency_configuration,
    monkeypatch,
    roi_format,
    mode,
):
    # 准备缺省配置，或手写模式、相对模板路径与默认 ROI。
    configuration_path = tmp_path / "config.yaml"
    del frequency_configuration["frequency"]
    source_text = yaml.safe_dump(frequency_configuration)
    if roi_format is not None:
        source_text += (
            "frequency:\n"
            f'  mode: "{mode}"  # 现场频率模式\n'
            '  template_directory: "./screen/digits"  # 实拍模板\n'
        )
    if roi_format == "flow":
        source_text += "  default_roi: [20, 40, 500, 300]  # 默认 ROI 坐标\n"
    elif roi_format == "block":
        source_text += (
            "  default_roi:\n"
            "  - 20  # 横坐标\n"
            "  - 40  # 纵坐标\n"
            "  - 500  # 默认 ROI 宽度\n"
            "  - 300  # 默认 ROI 高度\n"
        )
    configuration_path.write_text(source_text, encoding="utf-8")
    monkeypatch.setattr(host_module, "HardwareOwnershipLock", nullcontext)

    # 通过实际 API 读取、原样保存，再提交全部频率参数的新值。
    application = create_app(tmp_path, token="f" * 32)
    transport = httpx.ASGITransport(app=application, client=("127.0.0.1", 1))
    headers = {"Authorization": "Bearer " + "f" * 32}
    request_path = "/api/v1/configuration"
    updates = {
        "template_directory": "../camera-templates/digits",
        "minimum_frequency_hz": 10.0,
        "maximum_frequency_hz": 600.0,
        "start_ignore_ms": 100,
        "close_tail_window_ms": 1100,
        "camera_width": 800,
        "camera_height": 600,
        "camera_fps": 8,
        "default_roi": [0, 30, 700, 350],
        "default_exposure": -8.0,
    }
    async with application.router.lifespan_context(application), httpx.AsyncClient(
        transport=transport,
        base_url="http://127.0.0.1",
        headers=headers,
    ) as client:
        response = await client.get(request_path)
        assert response.status_code == 200
        snapshot = response.json()["data"]
        assert "frequency_mode" not in snapshot["settings"]
        current_settings = {name: snapshot["settings"][name] for name in updates}
        assert current_settings == {
            "template_directory": "./screen/digits" if roi_format else "frequency_templates",
            "minimum_frequency_hz": 0.01,
            "maximum_frequency_hz": 10000.0,
            "start_ignore_ms": 0,
            "close_tail_window_ms": 1200,
            "camera_width": 640,
            "camera_height": 480,
            "camera_fps": 10,
            "default_roi": [20, 40, 500, 300] if roi_format else list(DEFAULT_FREQUENCY_REGION),
            "default_exposure": DEFAULT_FREQUENCY_EXPOSURE,
        }

        # 原样提交的 JSON 数组保持 YAML 字节和版本不变。
        response = await client.put(request_path, json={"revision": snapshot["revision"], "settings": current_settings})
        assert response.status_code == 200
        assert response.json()["data"]["revision"] == snapshot["revision"]
        assert configuration_path.read_text(encoding="utf-8") == source_text

        # 提交新值后再次读取并核对回显。
        response = await client.put(request_path, json={"revision": snapshot["revision"], "settings": updates})
        assert response.status_code == 200, response.text
        saved_snapshot = response.json()["data"]
        assert saved_snapshot == (await client.get(request_path)).json()["data"]
        assert {name: saved_snapshot["settings"][name] for name in updates} == updates

    # 保留手写模式及注释、相对模板路径和海康区域。
    saved_text = configuration_path.read_text(encoding="utf-8")
    document = yaml.safe_load(saved_text)
    expected_frequency = updates if mode is None else updates | {"mode": mode}
    assert document["frequency"] == expected_frequency
    assert document["roi"] == frequency_configuration["roi"]
    if roi_format is not None:
        assert f'  mode: "{mode}"  # 现场频率模式' in saved_text
        assert 'template_directory: "../camera-templates/digits"' in saved_text
        assert "# 实拍模板" in saved_text
    if roi_format == "flow":
        assert "default_roi: [0, 30, 700, 350]" in saved_text
        assert "# 默认 ROI 坐标" in saved_text
    elif roi_format == "block":
        assert "default_roi:\n  - 0" in saved_text
        assert "# 横坐标" in saved_text
        assert "# 默认 ROI 高度" in saved_text

    # 运行时使用绝对模板目录、四元组和其他保存后的参数。
    config = load_config(tmp_path)
    assert config.frequency_mode == (mode or FrequencyMode.ENABLED)
    assert config.template_directory == (tmp_path / updates["template_directory"]).resolve()
    assert config.default_roi == tuple(updates["default_roi"])
    for name in updates.keys() - {"template_directory", "default_roi"}:
        assert getattr(config, name) == updates[name]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("default_roi", [False, 0, 640, 480]),
        ("default_roi", [0.0, 0, 640, 480]),
        ("default_roi", [0, 0, 640]),
        ("default_roi", {"width": 640}),
        ("default_roi", [2, 0, 800, 600]),
        ("default_roi", [0, 0, 800, 0]),
        ("template_directory", ""),
        ("template_directory", "bad\0path"),
        ("start_ignore_ms", -1),
        ("close_tail_window_ms", 0),
        ("camera_width", True),
        ("camera_height", 0),
        ("camera_fps", 2.5),
        ("default_exposure", -5.5),
        ("roi.x", 100),
    ],
)
def test_frequency_configuration_save_rejects_invalid_value_with_field(
    tmp_path,
    frequency_configuration,
    field,
    value,
):
    # 让布尔值和小数字面值与合法整数的数值相等，仍必须拒绝。
    frequency_configuration["frequency"]["default_roi"] = [0, 0, 640, 480]
    configuration_path = tmp_path / "config.yaml"
    source_text = yaml.safe_dump(frequency_configuration)
    configuration_path.write_text(source_text, encoding="utf-8")
    service = ConfigurationService(tmp_path)
    snapshot = service.read_configuration()

    # 非法草稿携带字段名，并保持原 YAML。
    with pytest.raises(ValidationError) as error:
        service.save_configuration(
            {field: value},
            lambda: {"machines": []},
            expected_revision=snapshot["revision"],
        )
    assert error.value.field == field
    assert configuration_path.read_text(encoding="utf-8") == source_text


@pytest.fixture
def legacy_machine_database(tmp_path):
    """创建含一台旧机台、尚未添加相机配置列的旧库。"""
    database_path = tmp_path / "machines.sqlite3"
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute("""
            CREATE TABLE machine (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                machine_name TEXT NOT NULL,
                camera_serial TEXT NOT NULL,
                frequency_meter_serial TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                is_deleted INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                remark TEXT
            )
        """)
        connection.execute(
            "INSERT INTO machine (machine_name, camera_serial, frequency_meter_serial) VALUES (?, ?, ?)",
            ("旧机台", "CAM1", "UVC1"),
        )
    return database_path


@pytest.mark.asyncio
async def test_application_migrates_machines_with_yaml_defaults(
    tmp_path,
    frequency_configuration,
    legacy_machine_database,
):
    # API 启动时使用旧库当时的 YAML 默认值补列。
    frequency_configuration["io"]["io_machine_channels"] = {"1": 8}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(frequency_configuration), encoding="utf-8")
    application = create_app(tmp_path, token="f" * 32)
    async with application.router.lifespan_context(application):
        machine = application.state.machine_service.list_machines()["machines"][0]
        assert machine["di_channel"] is None
        assert tuple(machine[name] for name in FREQUENCY_ROI_FIELDS) == (20, 40, 500, 300)
        assert machine["frequency_exposure"] == -7

    # 此后更改默认值并重启时保留旧机台的频率设置。
    frequency_configuration["frequency"]["default_roi"] = [0, 0, 800, 600]
    frequency_configuration["frequency"]["default_exposure"] = -5
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(frequency_configuration), encoding="utf-8")
    async with application.router.lifespan_context(application):
        assert application.state.machine_service.list_machines()["machines"][0] == machine

    # 所有频率相机列均不能为空。
    with closing(sqlite3.connect(legacy_machine_database)) as connection:
        columns = {row[1]: row for row in connection.execute("PRAGMA table_info(machine)")}
    assert all(columns[name][3] == 1 for name in (*FREQUENCY_ROI_FIELDS, "frequency_exposure"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "invalid_value"),
    [
        ("default_roi", [0, 0, 5000, 300]),
        ("default_exposure", -6.5),
    ],
)
async def test_invalid_yaml_frequency_defaults_keep_api_available(
    tmp_path,
    frequency_configuration,
    legacy_machine_database,
    monkeypatch,
    field,
    invalid_value,
):
    # 为待迁移的数据库配置非法的默认 ROI 或曝光默认值。
    valid_default = frequency_configuration["frequency"][field]
    frequency_configuration["frequency"][field] = invalid_value
    configuration_path = tmp_path / "config.yaml"
    source_text = yaml.safe_dump(frequency_configuration)
    configuration_path.write_text(source_text, encoding="utf-8")
    monkeypatch.setattr(host_module, "HardwareOwnershipLock", nullcontext)

    # API 仍能启动并读取机台，旧库补列使用程序默认值。
    application = create_app(tmp_path, token="f" * 32)
    transport = httpx.ASGITransport(app=application, client=("127.0.0.1", 1))
    headers = {"Authorization": "Bearer " + "f" * 32}
    async with application.router.lifespan_context(application), httpx.AsyncClient(
        transport=transport,
        base_url="http://127.0.0.1",
        headers=headers,
    ) as client:
        response = await client.get("/api/v1/machines")
        assert response.status_code == 200
        machine, = response.json()["data"]["machines"]
        assert tuple(machine[name] for name in FREQUENCY_ROI_FIELDS) == DEFAULT_FREQUENCY_REGION
        assert machine["frequency_exposure"] == DEFAULT_FREQUENCY_EXPOSURE

        # 配置页面读取原值，使用配置时仍返回错误字段。
        response = await client.get("/api/v1/configuration")
        assert response.status_code == 200
        snapshot = response.json()["data"]
        assert snapshot["settings"][field] == invalid_value
        response = await client.get("/api/v1/machines/defaults")
        assert response.status_code == 400
        assert response.json()["data"]["field"] == field
        response = await client.put("/api/v1/configuration", json={
            "revision": snapshot["revision"],
            "settings": {},
        })
        assert response.status_code == 400
        assert response.json()["data"]["field"] == field

        # 初始化和失败请求都不会改写 YAML。
        assert configuration_path.read_text(encoding="utf-8") == source_text

        # 修正 YAML 中的机台默认值后，可继续通过系统配置接口修正频率范围。
        frequency_configuration["frequency"][field] = valid_default
        frequency_configuration["frequency"]["minimum_frequency_hz"] = -1
        configuration_path.write_text(yaml.safe_dump(frequency_configuration), encoding="utf-8")
        snapshot = (await client.get("/api/v1/configuration")).json()["data"]
        assert snapshot["settings"]["minimum_frequency_hz"] == -1
        response = await client.put("/api/v1/configuration", json={
            "revision": snapshot["revision"],
            "settings": {"minimum_frequency_hz": 0.5},
        })
        assert response.status_code == 200, response.text
        assert load_config(tmp_path).minimum_frequency_hz == 0.5


@pytest.mark.asyncio
async def test_machine_api_applies_defaults_and_validates_partial_updates(
    tmp_path,
    frequency_configuration,
    monkeypatch,
):
    # 使用实际应用路由和机器表，不启动监测硬件。
    monkeypatch.setattr(host_module, "HardwareOwnershipLock", nullcontext)
    application = create_app(tmp_path, token="f" * 32)
    transport = httpx.ASGITransport(app=application, client=("127.0.0.1", 1))
    headers = {"Authorization": "Bearer " + "f" * 32}
    identity = {
        "machine_name": "新机台",
        "camera_serial": "CAM1",
        "frequency_meter_serial": "UVC1",
    }

    async with application.router.lifespan_context(application), httpx.AsyncClient(
        transport=transport,
        base_url="http://127.0.0.1",
        headers=headers,
    ) as client:
        # 新建时对省略的字段使用 YAML 默认值。
        defaults = (await client.get("/api/v1/machines/defaults")).json()["data"]
        response = await client.post("/api/v1/machines", json={**identity, "di_channel": 0, "frequency_roi_width": 450})
        assert response.status_code == 200, response.text
        assert tuple(defaults[name] for name in FREQUENCY_ROI_FIELDS) == (20, 40, 500, 300)
        assert defaults["frequency_exposure"] == -7

        # 修改单个坐标和曝光，再用旧请求格式修改机器备注。
        path = "/api/v1/machines/1"
        response = await client.put(path, json={**identity, "frequency_roi_y": 60, "frequency_exposure": -8})
        assert response.status_code == 200
        assert (await client.put(path, json={**identity, "remark": "新备注"})).status_code == 200
        machine = (await client.get("/api/v1/machines")).json()["data"]["machines"][0]
        assert tuple(machine[name] for name in FREQUENCY_ROI_FIELDS) == (20, 60, 450, 300)
        assert machine["frequency_exposure"] == -8

        # 越界、空值、非整数曝光及类型错误均指向提交字段。
        for field, value in (
            ("frequency_roi_x", 400),
            ("frequency_roi_width", 0),
            ("frequency_roi_height", None),
            ("frequency_exposure", -7.5),
            ("frequency_exposure", None),
        ):
            response = await client.put(path, json={**identity, field: value})
            assert response.status_code == 400
            assert response.json()["data"]["field"] == field
        response = await client.put(path, json={**identity, "frequency_roi_y": True})
        assert response.status_code == 422
        assert response.json()["data"]["errors"][0]["field"] == "body.frequency_roi_y"

        # 重复的频率相机标识仍拒绝保存。
        response = await client.post("/api/v1/machines", json={
            **identity,
            "machine_name": "另一个机台",
            "di_channel": 1,
            "camera_serial": "CAM2",
        })
        assert response.status_code == 409
        assert response.json()["data"]["field"] == "frequency_meter_serial"
        assert (await client.get("/api/v1/machines")).json()["data"]["machines"] == [machine]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", list(FrequencyMode))
async def test_machine_enable_checks_saved_frequency_roi_after_resolution_shrink(
    tmp_path, frequency_configuration, monkeypatch, mode,
):
    # 用实际接口建立一台停用机台，缩小画面时保留它原先的频率 ROI。
    frequency_configuration["frequency"]["mode"] = mode.value
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(frequency_configuration), encoding="utf-8")
    monkeypatch.setattr(host_module, "HardwareOwnershipLock", nullcontext)
    application = create_app(tmp_path, token="f" * 32)
    transport = httpx.ASGITransport(app=application, client=("127.0.0.1", 1))
    identity = {"machine_name": "一号机", "camera_serial": "CAM1", "frequency_meter_serial": "UVC1"}

    async with application.router.lifespan_context(application), httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1", headers={"Authorization": "Bearer " + "f" * 32},
    ) as client:
        created = await client.post("/api/v1/machines", json={**identity, "di_channel": 0, "enabled": False})
        assert created.status_code == 200
        snapshot = (await client.get("/api/v1/configuration")).json()["data"]
        response = await client.put("/api/v1/configuration", json={
            "revision": snapshot["revision"],
            "settings": {"camera_width": 480, "default_roi": [0, 0, 480, 300]},
        })
        assert response.status_code == 200, response.text

        # 快捷启用不提交 ROI，仍按已保存的坐标验证。
        machine_path = "/api/v1/machines/1"
        response = await client.put(machine_path, json={**identity, "enabled": True})
        assert response.status_code == 400
        assert response.json()["data"]["field"] == "frequency_roi_width"
        machine = (await client.get("/api/v1/machines")).json()["data"]["machines"][0]
        assert not machine["enabled"] and machine["frequency_roi_width"] == 500

        # 同一次保存可以把 ROI 修好并成功启用机台。
        response = await client.put(machine_path, json={**identity, "enabled": True, "frequency_roi_width": 450})
        assert response.status_code == 200, response.text

        # 模拟已有配置被外部改坏，保持启用的保存仍需拒绝，停用可恢复。
        with closing(sqlite3.connect(tmp_path / "machines.sqlite3")) as connection, connection:
            connection.execute("UPDATE machine SET frequency_roi_width = 500 WHERE id = 1")
        response = await client.put(machine_path, json={**identity, "enabled": True, "remark": "修改备注"})
        assert response.status_code == 400
        assert response.json()["data"]["field"] == "frequency_roi_width"
        response = await client.put(machine_path, json={**identity, "enabled": False})
        assert response.status_code == 200, response.text
        machine = (await client.get("/api/v1/machines")).json()["data"]["machines"][0]
        assert not machine["enabled"] and machine["frequency_roi_width"] == 500
