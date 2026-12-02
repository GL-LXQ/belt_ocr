"""验证机台 DI 写入契约、离线快照和旧 YAML 的保存过渡。"""

import pytest
import yaml

from src.config_util import load_config
from src.repo.machine_repo import MachineRepo
from src.service.configuration_service import EDITABLE_SECTIONS
from src.service.machine_service import MachineService


MACHINES = "/api/v1/machines"
FIRST_MACHINE = {"machine_name": "一号机", "camera_serial": "CAM1", "frequency_meter_serial": "FREQ1"}
SECOND_MACHINE = {"machine_name": "二号机", "camera_serial": "CAM2", "frequency_meter_serial": "FREQ2"}


def test_machine_channel_schema_matches_write_contract(machine_client):
    """接口文档中两种写入均只接受整数，只有创建要求提交。"""
    schemas = machine_client.app.openapi()["components"]["schemas"]
    for name in ("MachineInput", "MachineUpdateInput"):
        schema = schemas[name]
        channel = schema["properties"]["di_channel"]
        assert channel["type"] == "integer"
        assert (channel["minimum"], channel["maximum"]) == (0, 1999)
        assert ("di_channel" in schema["required"]) == (name == "MachineInput")


@pytest.mark.parametrize("channel", [None, -1, 2000, 1.5, True, "0"])
def test_machine_writes_reject_invalid_channel(machine_client, channel):
    assert machine_client.post(MACHINES, json=FIRST_MACHINE | {"di_channel": 0}).is_success
    original = machine_client.get(MACHINES).json()["data"]
    for method, path in (("POST", MACHINES), ("PUT", f"{MACHINES}/1")):
        response = machine_client.request(method, path, json=SECOND_MACHINE | {"di_channel": channel})
        assert response.status_code == 422
        assert response.json()["data"]["errors"][0]["field"] == "body.di_channel"
    assert machine_client.get(MACHINES).json()["data"] == original


def test_machine_bindings_follow_soft_delete_and_partial_updates(machine_client):
    missing = machine_client.post(MACHINES, json=FIRST_MACHINE)
    assert missing.status_code == 422
    assert missing.json()["data"]["errors"][0]["field"] == "body.di_channel"

    # 最末通道可绑定给停用机，零号通道可独立编辑。
    assert machine_client.post(MACHINES, json=FIRST_MACHINE | {"di_channel": 1999, "enabled": False}).is_success
    conflict = machine_client.post(MACHINES, json=SECOND_MACHINE | {"di_channel": 1999})
    assert conflict.status_code == 409 and conflict.json()["data"]["field"] == "di_channel"
    assert machine_client.post(MACHINES, json=SECOND_MACHINE | {"di_channel": 0}).is_success
    assert machine_client.put(f"{MACHINES}/2", json=SECOND_MACHINE | {"di_channel": 0}).is_success
    conflict = machine_client.put(f"{MACHINES}/2", json=SECOND_MACHINE | {"di_channel": 1999})
    assert conflict.status_code == 409 and conflict.json()["data"]["field"] == "di_channel"

    # 列表五字段请求保留零号绑定，删除第一台后可以换绑其通道。
    toggle = SECOND_MACHINE | {"enabled": False, "remark": ""}
    assert machine_client.put(f"{MACHINES}/2", json=toggle).is_success
    rows = machine_client.get(MACHINES).json()["data"]["machines"]
    assert [(row["enabled"], row["di_channel"]) for row in rows] == [(False, 1999), (False, 0)]
    assert machine_client.delete(f"{MACHINES}/1").is_success
    assert machine_client.put(f"{MACHINES}/2", json=toggle | {"di_channel": 1999}).is_success
    assert machine_client.get(MACHINES).json()["data"]["machines"][0]["di_channel"] == 1999


@pytest.mark.parametrize("legacy_value", ['{1: 8, "88": .nan}', "失效的旧映射"])
def test_unbound_machine_and_legacy_yaml_can_be_managed_independently(machine_client, tmp_path, legacy_value):
    path = tmp_path / "config.yaml"
    with path.open("a", encoding="utf-8") as output:
        output.write(f"io:\n  modbus_serial_port: COM3 # 现场串口\n  io_machine_channels: {legacy_value}\n")
    original = path.read_bytes()
    config = load_config(tmp_path)
    repository = MachineRepo(config.database_path)
    repository.insert("一号机", "CAM1", "FREQ1", enabled=False, capture_fps=80)

    # 旧机台可快捷启用，离线周期共用的快照也可在没有 DI 时建立。
    toggle = FIRST_MACHINE | {"enabled": True, "remark": ""}
    assert machine_client.put(f"{MACHINES}/1", json=toggle).is_success
    row = machine_client.get(MACHINES).json()["data"]["machines"][0]
    assert row["enabled"] and MachineService.build_machine_config(row, config).di_channel is None

    # 页面读取过滤旧键，非法草稿保留原文件，成功保存时清理旧映射。
    route = "/api/v1/configuration"
    snapshot = machine_client.get(route).json()["data"]
    assert "io_machine_channels" not in snapshot["settings"] and snapshot["invalid_fields"] == []
    draft = {"revision": snapshot["revision"], "settings": {"modbus_serial_port": " "}}
    invalid = machine_client.put(route, json=draft)
    assert invalid.status_code == 400 and invalid.json()["data"]["field"] == "modbus_serial_port"
    assert path.read_bytes() == original
    draft["settings"] = {key: value for key, value in snapshot["settings"].items() if key in EDITABLE_SECTIONS}
    draft["settings"]["io_machine_channels"] = {"1": 5}
    saved = machine_client.put(route, json=draft)
    assert saved.is_success, saved.text
    assert "io_machine_channels" not in saved.json()["data"]["settings"]
    source = path.read_text(encoding="utf-8")
    assert "# 现场串口" in source
    assert yaml.safe_load(source)["io"] == {"modbus_serial_port": "COM3"}
    assert load_config(tmp_path).modbus_serial_port == "COM3"
    assert repository.list_all()[0]["di_channel"] is None
