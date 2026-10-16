import json
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.cycle_record_routes import create_cycle_record_router
from src.database import initialize_database_schema
from src.exceptions import CycleRecordServiceError
from src.repo.cycle_record_repo import CycleRecordRepo
from src.service.cycle_record_service import CycleRecordService


def create_text_filter_repository(tmp_path: Path) -> CycleRecordRepo:
    database_path = tmp_path / "database.sqlite3"
    initialize_database_schema(database_path)
    records = {
        "cycle-one": [
            "ABC",
            "ABC123456789012345",
            "12345678",
            "A" * 9,
            "B" * 16,
            "C" * 18,
            "D" * 20,
            "E" * 22,
        ],
        "cycle-two": ["ABCDEFGH"],
        "cycle-three": [],
    }
    with closing(sqlite3.connect(database_path)) as connection, connection:
        for cycle_id, recognized_lines in records.items():
            connection.execute(
                "INSERT INTO cycle_records ("
                "cycle_id, machine_id, start_time, finish_time, recognized_lines, "
                "final_frequency_hz, evidence_directory, measurement_frequencies, needs_review"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    cycle_id,
                    "machine-1",
                    cycle_id,
                    cycle_id,
                    json.dumps(recognized_lines),
                    50.0,
                    str(tmp_path / cycle_id),
                    "[]",
                    0,
                ),
            )
    return CycleRecordRepo(database_path)


def get_cycle_ids(repository: CycleRecordRepo, **filters: object) -> list[str]:
    page = repository.get_record_page(limit=20, **filters)
    return [record["cycle_id"] for record in page["records"]]


def create_combination_repository(tmp_path: Path) -> CycleRecordRepo:
    """创建用于验证周期级多条件筛选的记录。"""
    database_path = tmp_path / "combination.sqlite3"
    initialize_database_schema(database_path)
    records = {
        "cycle-combination-one": ["2926214C", "832", "BATCH20261016"],
        "cycle-combination-two": ["2926214C", "456", "BATCH20261016"],
        "cycle-combination-three": ["2926214C", "832"],
        "cycle-combination-four": ["832", "BATCH20261016"],
    }
    with closing(sqlite3.connect(database_path)) as connection, connection:
        for index, (cycle_id, recognized_lines) in enumerate(records.items()):
            connection.execute(
                "INSERT INTO cycle_records ("
                "cycle_id, machine_id, start_time, finish_time, recognized_lines, "
                "final_frequency_hz, evidence_directory, measurement_frequencies, needs_review"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    cycle_id,
                    "machine-1",
                    cycle_id,
                    f"2026-10-16T00:00:0{index}+00:00",
                    json.dumps(recognized_lines),
                    50.0,
                    str(tmp_path / cycle_id),
                    "[]",
                    0,
                ),
            )
    return CycleRecordRepo(database_path)


def test_text_length_filters_without_text_query(tmp_path: Path) -> None:
    repository = create_text_filter_repository(tmp_path)

    assert get_cycle_ids(repository, text_length=8) == ["cycle-two", "cycle-one"]
    assert get_cycle_ids(repository, text_length="long") == ["cycle-one"]
    assert set(get_cycle_ids(repository)) == {"cycle-one", "cycle-two", "cycle-three"}


def test_text_and_length_must_match_the_same_line(tmp_path: Path) -> None:
    repository = create_text_filter_repository(tmp_path)

    assert get_cycle_ids(repository, text_query="ABC", text_length=8) == ["cycle-two"]
    assert get_cycle_ids(repository, text_query="ABC", text_length=3) == ["cycle-one"]
    assert get_cycle_ids(repository, text_query="ABC", text_length="long") == ["cycle-one"]
    assert get_cycle_ids(
        repository,
        text_query="12345678",
        text_match_mode="contains",
        text_length="long",
    ) == ["cycle-one"]
    assert get_cycle_ids(repository, text_query="A" * 9, text_length="long") == ["cycle-one"]
    assert get_cycle_ids(repository, text_query="B" * 16, text_length="long") == ["cycle-one"]
    assert get_cycle_ids(repository, text_query="C" * 18, text_length="long") == ["cycle-one"]
    assert get_cycle_ids(repository, text_query="D" * 20, text_length="long") == ["cycle-one"]
    assert get_cycle_ids(repository, text_query="E" * 22, text_length="long") == ["cycle-one"]
    assert get_cycle_ids(repository, text_query="ABC") == ["cycle-two", "cycle-one"]
    assert get_cycle_ids(repository, text_query="AB") == ["cycle-two", "cycle-one"]
    assert get_cycle_ids(repository, text_query="ABCDEFGH", text_match_mode="exact") == ["cycle-two"]

    page = repository.get_record_page(text_length=8, limit=1, offset=1)
    assert page["total"] == 2
    assert [record["cycle_id"] for record in page["records"]] == ["cycle-one"]


def test_reviewed_lines_are_used_for_length_filter(tmp_path: Path) -> None:
    repository = create_text_filter_repository(tmp_path)
    with closing(sqlite3.connect(repository.database_path)) as connection, connection:
        connection.execute(
            "UPDATE cycle_records SET reviewed_lines = ? WHERE cycle_id = ?",
            (json.dumps(["ABCDEFGHIJKLMNOPQRST"]), "cycle-three"),
        )

    assert get_cycle_ids(repository, text_length="long") == ["cycle-three", "cycle-one"]


def test_multiple_text_conditions_must_match_same_cycle_on_different_lines(tmp_path: Path) -> None:
    repository = create_combination_repository(tmp_path)

    page = repository.get_record_page(
        text_query="2926",
        text_length=8,
        additional_text_conditions=[
            ("3", "832"),
            ("long", "BATCH"),
        ],
        limit=20,
    )

    assert [record["cycle_id"] for record in page["records"]] == ["cycle-combination-one"]
    assert page["total"] == 1


def test_multiple_text_conditions_support_exact_matching_and_pagination(tmp_path: Path) -> None:
    repository = create_combination_repository(tmp_path)

    # 将第二个周期补齐为同时满足三个文字条件的记录。
    with closing(sqlite3.connect(repository.database_path)) as connection, connection:
        connection.execute(
            "UPDATE cycle_records SET recognized_lines = ? WHERE cycle_id = ?",
            (
                json.dumps(["2926214C", "832", "BATCH20261016"]),
                "cycle-combination-two",
            ),
        )

    # 分别读取第一页和第二页。
    filters = {
        "text_query": "2926214C",
        "text_match_mode": "exact",
        "text_length": 8,
        "additional_text_conditions": [
            ("3", "832"),
            ("long", "BATCH20261016"),
        ],
    }
    first_page = repository.get_record_page(limit=1, offset=0, **filters)
    second_page = repository.get_record_page(limit=1, offset=1, **filters)

    # 校验两页共用的总数和按结束时间倒序排列的记录。
    assert first_page["total"] == second_page["total"] == 2
    assert [record["cycle_id"] for record in first_page["records"]] == [
        "cycle-combination-two"
    ]
    assert [record["cycle_id"] for record in second_page["records"]] == [
        "cycle-combination-one"
    ]


def test_records_route_passes_json_conditions_to_service(tmp_path: Path) -> None:
    # 为记录接口配置真实的服务和数据库。
    service = CycleRecordService(create_combination_repository(tmp_path))
    application = FastAPI()
    application.state.cycle_record_service = service
    application.include_router(create_cycle_record_router())
    conditions_json = json.dumps([
        {"length": "3", "text": " 83 2 "},
        {"length": "long", "text": " batch "},
    ])

    # 通过 HTTP 查询参数传入 JSON，并保留真实的服务处理过程。
    with TestClient(application) as client, patch.object(
        service, "list_records", wraps=service.list_records
    ) as list_records_call:
        response = client.get(
            "/records",
            params={
                "text_query": "2926",
                "text_length": "8",
                "additional_text_conditions": conditions_json,
            },
        )
        assert response.status_code == 200
        assert list_records_call.call_args.kwargs["additional_text_conditions"] == (
            conditions_json
        )

        # 校验服务解析和标准化后的组合查询结果。
        response_data = response.json()["data"]
        assert response_data["total"] == 1
        assert [record["cycle_id"] for record in response_data["records"]] == [
            "cycle-combination-one"
        ]

        # 校验非法 JSON 使用现有业务错误响应。
        invalid_response = client.get(
            "/records", params={"additional_text_conditions": "[invalid"}
        )
        assert invalid_response.status_code == 400
        assert invalid_response.json()["success"] is False
        assert invalid_response.json()["message"] == "附加文字条件格式无效。"


def test_fts_conditions_use_non_correlated_query_plan(tmp_path: Path) -> None:
    repository = create_combination_repository(tmp_path)

    # 使用列表与总数共用的真实 SQL 筛选条件。
    where_clause, parameters = repository._build_record_filters(
        review_status=None,
        machine_id=None,
        start_finish_time=None,
        end_finish_time=None,
        text_query="2926",
        text_match_mode="contains",
        text_length=8,
        additional_text_conditions=[("long", "BATCH")],
    )

    # 读取 SQLite 对组合文字查询生成的执行计划。
    with closing(sqlite3.connect(repository.database_path)) as connection:
        query_plan = connection.execute(
            "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM cycle_records AS record"
            + where_clause,
            parameters,
        ).fetchall()
    plan_details = [row[3] for row in query_plan]

    # 确认 FTS5 使用虚拟表索引，并通过非关联子查询筛选周期。
    assert any("VIRTUAL TABLE INDEX" in detail for detail in plan_details)
    assert sum("LIST SUBQUERY" in detail for detail in plan_details) == 2
    assert not any("CORRELATED" in detail for detail in plan_details)


def test_multiple_text_conditions_use_reviewed_lines(tmp_path: Path) -> None:
    repository = create_combination_repository(tmp_path)
    with closing(sqlite3.connect(repository.database_path)) as connection, connection:
        connection.execute(
            "UPDATE cycle_records SET needs_review = 1, reviewed_at = ?, reviewed_lines = ? "
            "WHERE cycle_id = ?",
            (
                "2026-10-16T01:00:00+00:00",
                json.dumps(["2926214C", "832", "BATCH20261016"]),
                "cycle-combination-three",
            ),
        )

    page = repository.get_record_page(
        review_status="reviewed",
        text_query="2926",
        text_length=8,
        additional_text_conditions=[
            ("3", "832"),
            ("long", "BATCH"),
        ],
        limit=20,
    )

    assert [record["cycle_id"] for record in page["records"]] == ["cycle-combination-three"]


def test_service_normalizes_conditions_and_ignores_blank_text(tmp_path: Path) -> None:
    repository = create_combination_repository(tmp_path)
    service = CycleRecordService(repository)

    result = service.list_records(
        text_length="8",
        additional_text_conditions=json.dumps([
            {"length": "3", "text": " 83 2 "},
            {"length": "long", "text": "  batch  "},
            {"length": "2", "text": "   "},
        ]),
    )

    assert [record["cycle_id"] for record in result["records"]] == ["cycle-combination-one"]


@pytest.mark.parametrize(
    "conditions",
    [
        [{"length": "3", "text": "832"}, {"length": "3", "text": "456"}],
        [{"length": "7", "text": "832"}],
        [{"length": "3", "text": 832}],
        {"length": "3", "text": "832"},
    ],
)
def test_service_rejects_invalid_additional_conditions(tmp_path: Path, conditions: object) -> None:
    service = CycleRecordService(create_combination_repository(tmp_path))

    with pytest.raises(CycleRecordServiceError):
        service.list_records(additional_text_conditions=json.dumps(conditions))


def test_service_rejects_additional_condition_matching_main_length(tmp_path: Path) -> None:
    service = CycleRecordService(create_combination_repository(tmp_path))

    with pytest.raises(CycleRecordServiceError):
        service.list_records(
            text_length="8",
            additional_text_conditions=json.dumps([{"length": "8", "text": "2926"}]),
        )
