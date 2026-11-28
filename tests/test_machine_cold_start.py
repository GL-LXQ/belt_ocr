"""验证单机冷启动参数的保存、旧库补列与监测快照。"""

import sqlite3
from contextlib import closing, nullcontext

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.config_util import MachineConfig, load_config
from src.database import initialize_database_schema
from src.runtime import runtime_host as host_module
from src.service.machine_service import MachineService


MACHINE_IDENTITY = {"machine_name": "测试机器", "camera_serial": "CAM1", "frequency_meter_serial": "FREQ1"}


@pytest.fixture
def machine_client(tmp_path, monkeypatch):
    """通过实际机台接口访问隔离的 SQLite 主库。"""
    (tmp_path / "config.yaml").write_text(
        "application: {database_path: main.sqlite3, evidence_directory: evidence}\n"
        "camera: {mvs_development_directory: sdk, capture_timeout_ms: 5000}\n"
        "roi: {x: 0, y: 436, w: 1280, h: 192}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(host_module, "HardwareOwnershipLock", nullcontext)
    token = "c" * 32
    application = create_app(tmp_path, token=token)
    with TestClient(
        application,
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 1),
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        yield client


def test_database_defaults_and_partial_migration_preserve_existing_value(tmp_path):
    database_path = tmp_path / "main.sqlite3"
    query = "SELECT cold_start_duration_ms, cold_start_interval_ms FROM machine"
    initialize_database_schema(database_path)
    with closing(sqlite3.connect(database_path)) as connection, connection:
        columns = {row[1]: row for row in connection.execute("PRAGMA table_info(machine)")}
        assert columns["cold_start_duration_ms"][2:5] == ("INTEGER", 1, "1500")
        assert columns["cold_start_interval_ms"][2:5] == ("INTEGER", 1, "50")
        connection.execute(
            "INSERT INTO machine (machine_name, camera_serial, frequency_meter_serial) VALUES (?, ?, ?)",
            tuple(MACHINE_IDENTITY.values()),
        )
        assert connection.execute(query).fetchone() == (1500, 50)

        # 模拟只有冷启动时间的旧库，补列时保留已有机台的配置。
        connection.execute("UPDATE machine SET cold_start_duration_ms = 0")
        connection.execute("ALTER TABLE machine DROP COLUMN cold_start_interval_ms")

    initialize_database_schema(database_path)
    with closing(sqlite3.connect(database_path)) as connection, connection:
        assert connection.execute(query).fetchone() == (0, 50)
        connection.execute("UPDATE machine SET cold_start_interval_ms = 75")
        for field, value in (
            ("cold_start_duration_ms", -1),
            ("cold_start_interval_ms", 0),
            ("cold_start_interval_ms", 30.5),
        ):
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(f"UPDATE machine SET {field} = ?", (value,))
        assert connection.execute(query).fetchone() == (0, 75)


def test_machine_api_saves_defaults_and_partial_changes(machine_client, tmp_path):
    machines_path = "/api/v1/machines"
    response = machine_client.get(f"{machines_path}/defaults")
    assert response.is_success, response.text
    defaults = response.json()["data"]
    assert (defaults["cold_start_duration_ms"], defaults["cold_start_interval_ms"]) == (1500, 50)

    # 第一台使用默认参数，第二台允许时间窗超过超时、间隔短于硬件帧周期。
    first = machine_client.post(machines_path, json=MACHINE_IDENTITY)
    assert first.status_code == 200, first.text
    second_identity = {"machine_name": "第二台", "camera_serial": "CAM2", "frequency_meter_serial": "FREQ2"}
    second = machine_client.post(machines_path, json={
        **second_identity, "capture_fps": 10, "cold_start_duration_ms": 6000, "cold_start_interval_ms": 60,
    })
    assert second.status_code == 200, second.text
    first_row, second_row = machine_client.get(machines_path).json()["data"]["machines"]
    assert (first_row["cold_start_duration_ms"], first_row["cold_start_interval_ms"]) == (1500, 50)

    config = load_config(tmp_path)
    snapshot = MachineService.build_machine_config(second_row, config)
    assert snapshot.cold_start_duration_ms == 6000 > config.capture_timeout_ms
    assert snapshot.cold_start_interval_ms == 60 < 1000 / snapshot.capture_fps
    assert MachineConfig("3", "直接构造", "CAM3", "FREQ3").cold_start_duration_ms == 0

    # 单独修改任一字段和编辑其他设置均保留省略字段，旧监测快照不变。
    second_path = f"{machines_path}/{second_row['id']}"
    assert machine_client.put(second_path, json={**second_identity, "cold_start_interval_ms": 75}).is_success
    _, edited = machine_client.get(machines_path).json()["data"]["machines"]
    assert (edited["cold_start_duration_ms"], edited["cold_start_interval_ms"]) == (6000, 75)
    assert machine_client.put(second_path, json={**second_identity, "cold_start_duration_ms": 0}).is_success
    assert machine_client.put(second_path, json={**second_identity, "remark": "停用抽帧"}).is_success
    first_after, second_after = machine_client.get(machines_path).json()["data"]["machines"]
    assert first_after == first_row
    assert second_after["remark"] == "停用抽帧"
    restarted_snapshot = MachineService.build_machine_config(second_after, config)
    assert (restarted_snapshot.cold_start_duration_ms, restarted_snapshot.cold_start_interval_ms) == (0, 75)
    assert (snapshot.cold_start_duration_ms, snapshot.cold_start_interval_ms) == (6000, 60)


@pytest.mark.parametrize(("field", "value"), [
    ("cold_start_duration_ms", -1),
    ("cold_start_duration_ms", 25.0),
    ("cold_start_duration_ms", True),
    ("cold_start_duration_ms", "25"),
    ("cold_start_duration_ms", None),
    ("cold_start_interval_ms", -1),
    ("cold_start_interval_ms", 0),
    ("cold_start_interval_ms", 25.5),
    ("cold_start_interval_ms", True),
    ("cold_start_interval_ms", "25"),
    ("cold_start_interval_ms", None),
])
def test_machine_api_reports_invalid_cold_start_field(machine_client, field, value):
    machines_path = "/api/v1/machines"
    assert machine_client.post(machines_path, json={**MACHINE_IDENTITY, "cold_start_duration_ms": 0}).is_success
    original = machine_client.get(machines_path).json()["data"]["machines"]

    # 关闭抽帧后仍校验间隔，两个写入入口均保留已有机台。
    payload = {**MACHINE_IDENTITY, "cold_start_duration_ms": 0, field: value}
    for method, path in (("POST", machines_path), ("PUT", f"{machines_path}/{original[0]['id']}")):
        response = machine_client.request(method, path, json=payload)
        assert response.status_code == 422
        assert response.json()["data"]["errors"][0]["field"] == f"body.{field}"
    assert machine_client.get(machines_path).json()["data"]["machines"] == original
