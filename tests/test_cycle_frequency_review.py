"""验证人工频率的输入、事务、原始读数和历史查询。"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.config_util import AppConfig, read_configuration_settings
from src.database import Database, initialize_database_schema
from src.evidence_storage import FREQUENCY_IMAGE_PATH
from src.repo.cycle_record_repo import CycleRecord, CycleRecordRepo
from src.service.evidence_service import EvidenceService


@pytest.fixture(name="frequency_api")
def open_frequency_api(tmp_path):
    """通过正式应用读取测试配置并升级业务库。"""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "application:\n  database_path: main.db\n  evidence_directory: evidence\n"
        "camera:\n  mvs_development_directory: sdk\n"
        "frequency:\n  minimum_frequency_hz: 120.29\n  maximum_frequency_hz: 150.25\n",
        encoding="utf-8",
    )
    database = Database(AppConfig(**read_configuration_settings(tmp_path)))

    # 启动带鉴权和配置读取的接口。
    token = "f" * 32
    with TestClient(
        create_app(tmp_path, token=token),
        base_url="http://127.0.0.1/api/v1/",
        client=("127.0.0.1", 50000),
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        yield client, database


def insert_frequency_cycle(database: Database, original: float | None, pending: bool) -> CycleRecord:
    """写入一条周期记录、两张皮带图和一张表屏图。"""
    directory = database.config.evidence_directory / "cycle"
    (directory / FREQUENCY_IMAGE_PATH).parent.mkdir(parents=True)
    for filename in ("keep.jpg", "extra.jpg", FREQUENCY_IMAGE_PATH):
        (directory / filename).write_bytes(filename.encode())

    # 从采集入口写入正式读数。
    cycle = CycleRecord(
        machine_id="1",
        cycle_id="cycle",
        start_time="2026-10-10T00:00:00+00:00",
        finish_time="2026-10-10T00:00:01+00:00",
        recognized_lines=("ABC",),
        final_frequency_hz=original,
        measurement_frequencies=(),
        evidence_directory=directory,
        needs_review=pending,
        review_reason="缺少频率" if original is None and pending else None,
        frequency_image_path=FREQUENCY_IMAGE_PATH,
    )
    database.write_cycle_record(cycle)
    return cycle


@pytest.mark.parametrize(("original", "edits", "final", "handled"), [
    (None, {"reviewed_frequency_hz": "133.25"}, 133.25, True),
    (133.0, {"reviewed_frequency_hz": 135.5}, 135.5, True),
    (133.0, {"reviewed_frequency_hz": None}, None, True),
    (None, {"reviewed_frequency_hz": ""}, None, True),
    (133.125, {}, 133.125, False),
])
def test_pending_frequency_review(frequency_api, original, edits, final, handled):
    client, database = frequency_api
    cycle = insert_frequency_cycle(database, original, True)
    review = {
        "edited_text": "EDIT",
        "selected_image_ids": [],
        **edits,
    }

    # 留存选择为空时，即使只缺频率也不能提交。
    assert client.post("records/cycle/review", json=review).status_code == 422
    assert database.cycle_record_repo.get_record("cycle")["frequency_reviewed"] == 0
    assert (cycle.evidence_directory / "extra.jpg").is_file()

    # 同一提交保存文字、读数、留存清单并清理未选图。
    review["selected_image_ids"] = [EvidenceService.build_image_id("cycle", "keep.jpg")]
    response = client.post("records/cycle/review", json=review)
    assert response.status_code == 200
    assert response.json()["data"]["deleted_count"] == 1
    assert client.post("records/cycle/review", json=review).status_code == 409

    # 重启及采集重试均保留人工结果。
    initialize_database_schema(database.config.database_path)
    database.write_cycle_record(cycle)
    detail = client.get("records/cycle").json()["data"]["record"]
    listed = client.get("records?review_status=reviewed").json()["data"]["records"][0]
    for record in (detail, listed):
        assert record["original_frequency_hz"] == original
        assert record["final_frequency_hz"] == final
        assert record["reviewed_frequency_hz"] == (final if handled else None)
        assert record["frequency_reviewed"] is handled
        assert record["reviewed_lines"] == ["EDIT"]
        assert record["retained_evidence_filenames"] == ["keep.jpg"]

    # 只留下选中图及独立表屏截图。
    assert not (cycle.evidence_directory / "extra.jpg").exists()
    assert (cycle.evidence_directory / FREQUENCY_IMAGE_PATH).is_file()


@pytest.mark.parametrize("reviewed", [False, True])
@pytest.mark.parametrize("original", [None, 133.0])
def test_independent_frequency_edits_preserve_record_and_images(frequency_api, reviewed, original):
    client, database = frequency_api
    cycle = insert_frequency_cycle(database, original, reviewed)
    if reviewed:
        review = {
            "reviewed_items": [{"category": "3", "text": "XYZ"}],
            "selected_image_ids": [EvidenceService.build_image_id("cycle", "keep.jpg")],
        }
        assert client.post("records/cycle/review", json=review).status_code == 200
        (cycle.evidence_directory / "extra.jpg").write_bytes(b"extra.jpg")

    # 逐次比较全部非频率字段，包括复核时间、文字及证据清理状态。
    previous = client.get("records/cycle").json()["data"]["record"]
    status = "reviewed" if reviewed else "normal"
    for frequency in (120.29, 140, "150.25", None, "133.0", ""):
        response = client.put("records/cycle/frequency", json={"reviewed_frequency_hz": frequency})
        assert response.status_code == 200
        final = float(frequency) if frequency not in (None, "") else None
        expected = {
            **previous,
            "frequency_reviewed": True,
            "reviewed_frequency_hz": final,
            "final_frequency_hz": final,
        }
        assert client.get("records/cycle").json()["data"]["record"] == expected
        listing = client.get("records", params={"review_status": status}).json()["data"]["records"]
        assert len(listing) == 1 and listing[0]["final_frequency_hz"] == final

    # 独立修改期间未选皮带图和表屏图也完整保留。
    for filename in ("keep.jpg", "extra.jpg", FREQUENCY_IMAGE_PATH):
        assert (cycle.evidence_directory / filename).read_bytes() == filename.encode()


@pytest.mark.parametrize("pending", [True, False])
def test_invalid_frequency_inputs_leave_every_field_and_image_untouched(frequency_api, pending):
    client, database = frequency_api
    cycle = insert_frequency_cycle(database, 133.0, pending)
    previous = database.cycle_record_repo.get_record("cycle")
    image_id = EvidenceService.build_image_id("cycle", "keep.jpg")

    # 对两个接口提交相同的非法原文，数字字面量保留实际小数位数。
    invalid_tokens = (
        '" "', '" 133"', '"133 "', '"abc"', '"+133"', '"1e2"', '"１２３"', r'"133\t"',
        "true", "[]", "133.125", "133.250", "1.33e2", "120.28", "150.26",
    )
    for token in invalid_tokens:
        fields = f'"reviewed_frequency_hz":{token}'
        if pending:
            fields += f',"edited_text":"EDIT","selected_image_ids":{json.dumps([image_id])}'
        response = client.request(
            "POST" if pending else "PUT",
            "records/cycle/review" if pending else "records/cycle/frequency",
            content="{" + fields + "}",
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code in (400, 422), token
        assert "频率" in response.text
        assert database.cycle_record_repo.get_record("cycle") == previous
    assert (cycle.evidence_directory / "extra.jpg").is_file()


def test_frequency_reads_current_range_and_checks_target_status(frequency_api, tmp_path):
    client, database = frequency_api
    insert_frequency_cycle(database, 133.0, False)
    payload = {"reviewed_frequency_hz": "125"}

    # 停机后读取新保存的范围，已打开页面的旧输入也须重新校验。
    config_path = tmp_path / "config.yaml"
    config_path.write_text(config_path.read_text().replace("120.29", "130.01"), encoding="utf-8")
    assert client.get("configuration/frequency-range").json()["data"]["minimum_frequency_hz"] == "130.01"
    assert client.put("records/cycle/frequency", json=payload).status_code == 400

    # 监测期间读取运行快照的范围。
    client.app.state.cycle_record_service.database_provider = lambda: database
    assert client.get("configuration/frequency-range").json()["data"]["minimum_frequency_hz"] == "120.29"
    assert client.put("records/cycle/frequency", json=payload).status_code == 200

    # 独立接口必须显式提供频率，且只能作用于正常或已复核记录。
    assert client.put("records/cycle/frequency", json={}).status_code == 422
    assert client.put("records/missing/frequency", json=payload).status_code == 404
    with closing(sqlite3.connect(database.config.database_path)) as connection, connection:
        connection.execute("UPDATE cycle_records SET needs_review = 1")
    assert client.put("records/cycle/frequency", json={"reviewed_frequency_hz": None}).status_code == 409
    assert database.cycle_record_repo.get_record("cycle")["final_frequency_hz"] == 125


def test_upgrade_copies_original_frequency_only_once(tmp_path: Path):
    database_path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(database_path)) as connection, connection:
        # 用旧周期表和原有文字索引写入两种历史读数。
        connection.execute("""
            CREATE TABLE cycle_records (
                cycle_id TEXT PRIMARY KEY, machine_id TEXT, start_time TEXT, finish_time TEXT,
                recognized_lines TEXT, final_frequency_hz REAL, measurement_frequencies TEXT DEFAULT '[]',
                evidence_directory TEXT, needs_review INTEGER DEFAULT 0, review_reason TEXT,
                reviewed_at TEXT, reviewed_lines TEXT
            )
        """)
        CycleRecordRepo.initialize_text_index_schema(connection)
        connection.executemany(
            "INSERT INTO cycle_records (cycle_id, recognized_lines, final_frequency_hz) VALUES (?, '[]', ?)",
            [("measured", 133.0), ("missing", None)],
        )

    # 升级后，仅已有读数的周期有原始值。
    initialize_database_schema(database_path)
    repository = CycleRecordRepo(database_path)
    for cycle_id, original in (("measured", 133.0), ("missing", None)):
        record = repository.get_record(cycle_id)
        assert record["original_frequency_hz"] == record["final_frequency_hz"] == original
        assert record["reviewed_frequency_hz"] is None and not record["frequency_reviewed"]

    # 重复启动不回填原缺失记录，也不撤销已清空记录。
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.executemany(
            "UPDATE cycle_records SET final_frequency_hz = ?, frequency_reviewed = 1 WHERE cycle_id = ?",
            [(None, "measured"), (120.5, "missing")],
        )
    initialize_database_schema(database_path)
    cleared = repository.get_record("measured")
    filled = repository.get_record("missing")
    assert cleared["original_frequency_hz"] == 133.0 and cleared["final_frequency_hz"] is None
    assert filled["original_frequency_hz"] is None and filled["reviewed_frequency_hz"] == 120.5
