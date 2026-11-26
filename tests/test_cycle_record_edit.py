"""验证正常和已复核周期的事后编辑、全文检索同步、校验和写锁串行。"""

import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.config_util import AppConfig, read_configuration_settings
from src.database import Database
from src.evidence_storage import FREQUENCY_IMAGE_PATH
from src.repo.cycle_record_repo import CycleRecord
from src.service.cycle_record_service import CycleRecordService
from src.service.evidence_service import EvidenceService


def make_item(category: str, text: str) -> dict[str, str]:
    """构造单条人工分类文字请求项。"""
    return {
        "category": category,
        "text": text,
    }


@pytest.fixture(name="edit_api")
def open_edit_api(tmp_path: Path):
    """通过正式应用读取测试配置并准备带鉴权的接口客户端。"""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "application:\n  database_path: main.db\n  evidence_directory: evidence\n"
        "camera:\n  mvs_development_directory: sdk\n"
        "frequency:\n  minimum_frequency_hz: 120.29\n  maximum_frequency_hz: 150.25\n",
        encoding="utf-8",
    )
    database = Database(AppConfig(**read_configuration_settings(tmp_path)))

    token = "e" * 32
    headers = {
        "Authorization": f"Bearer {token}",
    }
    with TestClient(
        create_app(tmp_path, token=token),
        base_url="http://127.0.0.1/api/v1/",
        client=("127.0.0.1", 50001),
        headers=headers,
    ) as client:
        yield client, database


def insert_cycle(
    database: Database,
    cycle_id: str,
    *,
    lines: tuple[str, ...] = ("BATCH20261016G", "1234567A", "003", "45"),
    frequency: float | None = 133.0,
    pending: bool = False,
) -> CycleRecord:
    """写入一条带皮带图和表屏图的周期记录。"""
    directory = database.config.evidence_directory / cycle_id
    (directory / FREQUENCY_IMAGE_PATH).parent.mkdir(parents=True)
    for filename in ("keep.jpg", "extra.jpg", FREQUENCY_IMAGE_PATH):
        (directory / filename).write_bytes(filename.encode())

    cycle = CycleRecord(
        machine_id="1",
        cycle_id=cycle_id,
        start_time="2026-10-10T00:00:00+00:00",
        finish_time="2026-10-10T00:00:01+00:00",
        recognized_lines=lines,
        final_frequency_hz=frequency,
        measurement_frequencies=(),
        evidence_directory=directory,
        needs_review=pending,
        review_reason="请复核" if pending else None,
        frequency_image_path=FREQUENCY_IMAGE_PATH,
    )
    database.write_cycle_record(cycle)
    return cycle


@pytest.mark.parametrize("reviewed", [False, True])
def test_post_hoc_edit_updates_text_frequency_and_search_index(edit_api, reviewed: bool):
    client, database = edit_api
    cycle = insert_cycle(database, "cycle-edit", frequency=133.125, pending=reviewed)
    if reviewed:
        review = {
            "reviewed_items": [
                make_item(">8", "BATCH20261016G"),
                make_item("8", "1234567A"),
                make_item("3", "003"),
                make_item("2", "45"),
            ],
            "selected_image_ids": [EvidenceService.build_image_id("cycle-edit", "keep.jpg")],
        }
        assert client.post("records/cycle-edit/review", json=review).status_code == 200
        (cycle.evidence_directory / "extra.jpg").write_bytes(b"extra.jpg")

    before = client.get("records/cycle-edit").json()["data"]["record"]
    expected_status = "reviewed" if reviewed else "normal"

    # 仅修改文字时，保留 3 位小数原读数且不改写状态和证据文件。
    text_only_payload = {
        "reviewed_items": [
            make_item(">8", "UPDATEDBELT01"),
            make_item("8", "7654321B"),
            make_item("3", "999"),
            make_item("2", "88"),
        ],
    }
    response = client.put("records/cycle-edit", json=text_only_payload)
    assert response.status_code == 200
    updated = response.json()["data"]["record"]
    assert updated["recognized_lines"] == list(cycle.recognized_lines)
    assert updated["reviewed_lines"] == ["UPDATEDBELT01", "7654321B", "999", "88"]
    assert updated["final_frequency_hz"] == 133.125
    assert updated["original_frequency_hz"] == 133.125
    assert updated["frequency_reviewed"] is False
    assert updated["needs_review"] is before["needs_review"]
    assert updated["reviewed_at"] == before["reviewed_at"]

    # 文字索引与 FTS5 立即同步：新文字可搜出，旧文字不再命中，状态筛选保持原状态。
    updated_search = {
        "text_query": "7654321B",
        "text_length": "8",
        "review_status": expected_status,
    }
    old_search = {
        "text_query": "1234567A",
    }
    assert client.get("records", params=updated_search).json()["data"]["total"] == 1
    assert client.get("records", params=old_search).json()["data"]["total"] == 0

    # 同时修改文字和频率并支持多次修改。
    both_payload = {
        "reviewed_items": [
            make_item("3", "777"),
        ],
        "reviewed_frequency_hz": "142.5",
    }
    response = client.put("records/cycle-edit", json=both_payload)
    assert response.status_code == 200
    second = response.json()["data"]["record"]
    assert second["reviewed_lines"] == ["777"]
    assert second["final_frequency_hz"] == 142.5
    assert second["original_frequency_hz"] == 133.125
    assert second["frequency_reviewed"] is True
    second_search = {
        "text_query": "777",
        "text_length": "3",
    }
    previous_search = {
        "text_query": "7654321B",
    }
    assert client.get("records", params=second_search).json()["data"]["total"] == 1
    assert client.get("records", params=previous_search).json()["data"]["total"] == 0

    # 全部文字和频率同时清空后，原始读数和原文保留，文字检索不再命中。
    clear_payload = {
        "reviewed_items": [],
        "reviewed_frequency_hz": None,
    }
    clear_response = client.put("records/cycle-edit", json=clear_payload)
    assert clear_response.status_code == 200
    cleared = clear_response.json()["data"]["record"]
    assert cleared["recognized_lines"] == list(cycle.recognized_lines)
    assert cleared["reviewed_lines"] == []
    assert cleared["reviewed_items"] == []
    assert cleared["original_frequency_hz"] == 133.125
    assert cleared["final_frequency_hz"] is None
    assert cleared["frequency_reviewed"] is True
    assert cleared["reviewed_at"] == before["reviewed_at"]
    cleared_text_search = {
        "text_query": "777",
    }
    status_search = {
        "review_status": expected_status,
    }
    assert client.get("records", params=cleared_text_search).json()["data"]["total"] == 0
    assert client.get("records", params=status_search).json()["data"]["total"] == 1

    # 事后编辑全程不改动已存证据文件。
    for filename in ("keep.jpg", "extra.jpg", FREQUENCY_IMAGE_PATH):
        assert (cycle.evidence_directory / filename).read_bytes() == filename.encode()


def test_post_hoc_edit_frequency_only_preserves_unmodified_reviewed_lines(edit_api):
    client, database = edit_api
    insert_cycle(database, "cycle-freq-only", frequency=133.0, pending=False)

    # 仅改频率时，不无故写入 reviewed_lines。
    payload = {
        "reviewed_frequency_hz": "135.25",
    }
    response = client.put("records/cycle-freq-only", json=payload)
    assert response.status_code == 200
    record = response.json()["data"]["record"]
    assert record["reviewed_lines"] is None
    assert record["reviewed_items"] is None
    assert record["original_frequency_hz"] == 133.0
    assert record["final_frequency_hz"] == 135.25
    assert record["needs_review"] is False
    assert record["reviewed_at"] is None


def test_post_hoc_edit_rejects_invalid_inputs_and_wrong_statuses(edit_api):
    client, database = edit_api
    insert_cycle(database, "cycle-normal", frequency=133.0, pending=False)
    insert_cycle(database, "cycle-pending", frequency=133.0, pending=True)
    before_normal = database.cycle_record_repo.get_record("cycle-normal")
    before_pending = database.cycle_record_repo.get_record("cycle-pending")

    # 缺少修订字段或携带多余字段返回 422。
    extra_field_payload = {
        "reviewed_items": [],
        "extra": 1,
    }
    assert client.put("records/cycle-normal", json={}).status_code == 422
    assert client.put("records/cycle-normal", json=extra_field_payload).status_code == 422

    # 文字非法时连带频率也不会写入。
    bad_text = {
        "reviewed_items": [make_item("3", "A B")],
        "reviewed_frequency_hz": "140",
    }
    assert client.put("records/cycle-normal", json=bad_text).status_code == 400
    assert database.cycle_record_repo.get_record("cycle-normal") == before_normal

    # 频率非法时连带文字也不会写入。
    bad_frequency = {
        "reviewed_items": [make_item("3", "999")],
        "reviewed_frequency_hz": "133.125",
    }
    assert client.put("records/cycle-normal", json=bad_frequency).status_code == 400
    assert database.cycle_record_repo.get_record("cycle-normal") == before_normal

    # 待复核记录返回 409，不存在记录返回 404。
    valid_payload = {
        "reviewed_items": [make_item("3", "999")],
    }
    assert client.put("records/cycle-pending", json=valid_payload).status_code == 409
    assert database.cycle_record_repo.get_record("cycle-pending") == before_pending
    assert client.put("records/missing", json=valid_payload).status_code == 404


def test_post_hoc_edit_uses_unified_database_write_lock(tmp_path: Path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "application:\n  database_path: main.db\n  evidence_directory: evidence\n"
        "camera:\n  mvs_development_directory: sdk\n"
        "frequency:\n  minimum_frequency_hz: 10\n  maximum_frequency_hz: 200\n",
        encoding="utf-8",
    )
    database = Database(AppConfig(**read_configuration_settings(tmp_path)))
    database.initialize()
    try:
        insert_cycle(database, "cycle-lock-edit", frequency=50.0, pending=False)
        service = CycleRecordService(
            database.cycle_record_repo,
            lambda: database,
            configuration_directory=tmp_path,
        )

        # 持有监测写锁期间，事后编辑必须排队等待，释放后写入生效。
        started = threading.Event()
        finished = threading.Event()

        def run_edit() -> None:
            started.set()
            service.update_record(
                "cycle-lock-edit",
                reviewed_items=[make_item("3", "888")],
                frequency_text="66.5",
            )
            finished.set()

        with database._database_write_lock:
            worker = threading.Thread(target=run_edit)
            worker.start()
            assert started.wait(1)
            assert not finished.wait(0.05)
        worker.join(2)

        assert finished.is_set()
        saved = service.get_record("cycle-lock-edit")["record"]
        assert saved["reviewed_lines"] == ("888",)
        assert saved["final_frequency_hz"] == 66.5
        assert saved["original_frequency_hz"] == 50.0
    finally:
        database.close()
