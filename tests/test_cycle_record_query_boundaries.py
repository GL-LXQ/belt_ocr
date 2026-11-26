import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.database import initialize_database_schema
from src.repo.cycle_record_repo import CycleRecordRepo
from src.service.cycle_record_service import CycleRecordService


def create_query_boundary_repository(tmp_path: Path) -> CycleRecordRepo:
    database_path = tmp_path / "query-boundaries.sqlite3"
    initialize_database_schema(database_path)
    records = [
        (
            "date-before",
            "1",
            "2026-10-15T23:59:59+00:00",
            ["PAGE", "WRONG"],
            0,
            None,
            None,
        ),
        (
            "date-start",
            "1",
            "2026-10-16T00:00:00+00:00",
            ["PAGE", "PENDING"],
            1,
            None,
            None,
        ),
        (
            "date-end",
            "2",
            "2026-10-16T23:59:59+00:00",
            ["WRONG", "REVIEWED"],
            1,
            "2026-10-16T23:59:59+00:00",
            ["FINAL"],
        ),
        (
            "date-next",
            "2",
            "2026-10-17T00:00:00+00:00",
            ["PAGE", "NEXT"],
            0,
            None,
            None,
        ),
    ]
    month_path = CycleRecordRepo(database_path).ensure_month_database(records[0][2])
    with closing(sqlite3.connect(month_path)) as connection, connection:
        for cycle_id, machine_id, finish_time, lines, needs_review, reviewed_at, reviewed_lines in records:
            connection.execute(
                "INSERT INTO cycle_records ("
                "cycle_id, machine_id, start_time, finish_time, recognized_lines, "
                "final_frequency_hz, evidence_directory, measurement_frequencies, "
                "needs_review, reviewed_at, reviewed_lines"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    cycle_id,
                    machine_id,
                    finish_time,
                    finish_time,
                    json.dumps(lines),
                    50.0,
                    str(tmp_path / cycle_id),
                    "[]",
                    needs_review,
                    reviewed_at,
                    json.dumps(reviewed_lines) if reviewed_lines is not None else None,
                ),
            )
    return CycleRecordRepo(database_path)


def get_cycle_ids(repository: CycleRecordRepo, **filters: object) -> list[str]:
    page = repository.get_record_page(limit=20, **filters)
    return [record["cycle_id"] for record in page["records"]]


def test_finish_time_range_is_inclusive_at_start_and_exclusive_at_end(tmp_path: Path) -> None:
    repository = create_query_boundary_repository(tmp_path)

    page = repository.get_record_page(
        start_finish_time="2026-10-16T00:00:00+00:00",
        end_finish_time="2026-10-17T00:00:00+00:00",
        limit=20,
    )

    assert page["total"] == 2
    assert [record["cycle_id"] for record in page["records"]] == ["date-end", "date-start"]


def test_review_status_distinguishes_normal_pending_and_reviewed_records(tmp_path: Path) -> None:
    repository = create_query_boundary_repository(tmp_path)

    assert get_cycle_ids(repository, review_status="normal") == ["date-next", "date-before"]
    assert get_cycle_ids(repository, review_status="pending") == ["date-start"]
    assert get_cycle_ids(repository, review_status="reviewed") == ["date-end"]


def test_reviewed_lines_replace_original_lines_in_text_index(tmp_path: Path) -> None:
    repository = create_query_boundary_repository(tmp_path)

    assert get_cycle_ids(
        repository,
        text_query="FINAL",
        text_match_mode="exact",
    ) == ["date-end"]
    assert get_cycle_ids(
        repository,
        text_query="WRONG",
        text_match_mode="exact",
    ) == ["date-before"]


def test_cycle_routes_distinguish_validation_and_missing_records(tmp_path: Path) -> None:
    # 配置正式应用并使用临时周期数据库。
    token = "c" * 32
    application = create_app(tmp_path, token=token)
    application.state.cycle_record_service = CycleRecordService(create_query_boundary_repository(tmp_path))
    client = TestClient(
        application,
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 50000),
        headers={"Authorization": f"Bearer {token}"},
    )

    # 检查业务日期校验和请求模型校验的响应。
    response = client.get("/api/v1/records", params={"start_date": "2026-10-17", "end_date": "2026-10-16"})
    assert response.status_code == 400
    assert response.json()["message"] == "开始日期不能晚于结束日期。"
    assert client.get("/api/v1/records", params={"end_date": "9999-12-31"}).status_code == 400
    response = client.get("/api/v1/records", params={"end_date": "invalid"})
    assert response.status_code == 422
    assert response.json()["data"]["errors"][0]["field"] == "query.end_date"

    # 确认读取和复核不存在的周期都返回 404。
    assert client.get("/api/v1/records/not-found").status_code == 404
    response = client.post("/api/v1/records/not-found/review", json={"selected_image_ids": ["missing"]})
    assert response.status_code == 404


def test_invalid_stored_cycle_json_returns_global_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 模拟仓储读取到损坏的识别文字 JSON。
    repository = create_query_boundary_repository(tmp_path)
    record = repository.get_record("date-start")
    record["recognized_lines"] = "[invalid"
    monkeypatch.setattr(repository, "get_record", lambda cycle_id: record)

    # 让正式应用处理读取故障并返回通用消息。
    token = "c" * 32
    application = create_app(tmp_path, token=token)
    application.state.cycle_record_service = CycleRecordService(repository)
    client = TestClient(
        application,
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 50000),
        headers={"Authorization": f"Bearer {token}"},
        raise_server_exceptions=False,
    )
    response = client.get("/api/v1/records/date-start")
    assert response.status_code == 500
    assert response.json() == {
        "success": False,
        "data": None,
        "message": "服务处理失败，请查看本机日志后重试。",
    }

