import json
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.app import handle_app_error
from src.api.cycle_record_routes import create_cycle_record_router
from src.database import initialize_database_schema
from src.exceptions import AppError, ValidationError
from src.repo.cycle_record_repo import CycleRecordRepo
from src.service.cycle_record_service import CycleRecordService


def create_text_filter_repository(tmp_path: Path) -> CycleRecordRepo:
    database_path = tmp_path / "database.sqlite3"
    initialize_database_schema(database_path)
    month_path = CycleRecordRepo(database_path).ensure_month_database("2026-10-16T12:00:00+00:00")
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
    with closing(sqlite3.connect(month_path)) as connection, connection:
        for cycle_id, recognized_lines in records.items():
            connection.execute(
                "INSERT INTO cycle_records ("
                "cycle_id, machine_id, start_time, finish_time, recognized_lines, "
                "final_frequency_hz, evidence_directory, measurement_frequencies, needs_review"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    cycle_id,
                    "machine-1",
                    "2026-10-16T12:00:00+00:00",
                    "2026-10-16T12:00:00+00:00",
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
    month_path = CycleRecordRepo(database_path).ensure_month_database("2026-10-16T12:00:00+00:00")
    records = {
        "cycle-combination-one": ["2926214C", "832", "BATCH20261016"],
        "cycle-combination-two": ["2926214C", "456", "BATCH20261016"],
        "cycle-combination-three": ["2926214C", "832"],
        "cycle-combination-four": ["832", "BATCH20261016"],
    }
    with closing(sqlite3.connect(month_path)) as connection, connection:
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
    assert get_cycle_ids(repository, text_query="12345678", text_length="long") == ["cycle-one"]
    assert get_cycle_ids(repository, text_query="A" * 9, text_length="long") == ["cycle-one"]
    assert get_cycle_ids(repository, text_query="B" * 16, text_length="long") == ["cycle-one"]
    assert get_cycle_ids(repository, text_query="C" * 18, text_length="long") == ["cycle-one"]
    assert get_cycle_ids(repository, text_query="D" * 20, text_length="long") == ["cycle-one"]
    assert get_cycle_ids(repository, text_query="E" * 22, text_length="long") == ["cycle-one"]
    assert get_cycle_ids(repository, text_query="ABC") == ["cycle-two", "cycle-one"]
    assert get_cycle_ids(repository, text_query="AB") == ["cycle-two", "cycle-one"]
    assert get_cycle_ids(repository, text_query="ABCDEFGH") == ["cycle-two"]

    page = repository.get_record_page(text_length=8, limit=1, offset=1)
    assert page["total"] == 2
    assert [record["cycle_id"] for record in page["records"]] == ["cycle-one"]


def test_legacy_reviewed_lines_are_searchable_without_category(tmp_path: Path) -> None:
    repository = create_text_filter_repository(tmp_path)
    with closing(sqlite3.connect(repository.list_month_databases()[0])) as connection, connection:
        connection.execute(
            "UPDATE cycle_records SET reviewed_lines = ? WHERE cycle_id = ?",
            (json.dumps(["ABCDEFGHIJKLMNOPQRST"]), "cycle-three"),
        )

    assert get_cycle_ids(repository, text_length="long") == ["cycle-one"]
    assert get_cycle_ids(repository, text_query="ABCDEFGHIJKLMNOPQRST") == ["cycle-three"]
    assert get_cycle_ids(repository, text_query="IJK") == ["cycle-three"]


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


def test_full_numbers_and_batch_fragment_share_pagination(tmp_path: Path) -> None:
    repository = create_combination_repository(tmp_path)

    # 将第二个周期补齐为同时满足三个文字条件的记录。
    with closing(sqlite3.connect(repository.list_month_databases()[0])) as connection, connection:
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
        "text_length": 8,
        "additional_text_conditions": [
            ("3", "832"),
            ("long", "26101"),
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
    application.add_exception_handler(AppError, handle_app_error)
    application.state.cycle_record_service = service
    application.include_router(create_cycle_record_router())

    # 核对接口对外公布的文字筛选参数。
    parameters = application.openapi()["paths"]["/records"]["get"]["parameters"]
    assert {item["name"] for item in parameters if "text" in item["name"]} == {
        "text_query",
        "text_length",
        "additional_text_conditions",
        "include_backup_text",
    }

    conditions_json = json.dumps([
        {"length": "3", "text": "832"},
        {"length": "long", "text": "batch"},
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
        text_length=8,
        additional_text_conditions=[("long", "BATCH")],
    )

    # 读取 SQLite 对组合文字查询生成的执行计划。
    with closing(sqlite3.connect(repository.list_month_databases()[0])) as connection:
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
    reviewed_items = [
        {
            "category": "8",
            "text": "292621",
        },
        {
            "category": "3",
            "text": "83",
        },
        {
            "category": "long",
            "text": "BATCH20261016",
        },
    ]
    with closing(sqlite3.connect(repository.list_month_databases()[0])) as connection, connection:
        connection.execute(
            "UPDATE cycle_records SET needs_review = 1, reviewed_at = ?, reviewed_lines = ? "
            "WHERE cycle_id = ?",
            (
                "2026-10-16T01:00:00+00:00",
                json.dumps(reviewed_items),
                "cycle-combination-three",
            ),
        )

    page = repository.get_record_page(
        review_status="reviewed",
        text_query="2926",
        text_length=8,
        additional_text_conditions=[
            ("3", "83"),
            ("long", "BATCH"),
        ],
        limit=20,
    )

    assert [record["cycle_id"] for record in page["records"]] == ["cycle-combination-three"]

    # 同一查询可命中完整的人工短编号，也可命中原始编号中的相同片段。
    shared_cycles = get_cycle_ids(
        repository,
        text_query="292621",
        text_length=8,
        additional_text_conditions=[("3", "83"), ("long", "BATCH20261016")],
    )
    assert shared_cycles == ["cycle-combination-three", "cycle-combination-one"]


def test_service_normalizes_conditions_and_ignores_empty_text(tmp_path: Path) -> None:
    repository = create_combination_repository(tmp_path)
    service = CycleRecordService(repository)

    result = service.list_records(
        text_length="8",
        additional_text_conditions=json.dumps([
            {"length": "3", "text": "832"},
            {"length": "long", "text": "batch"},
            {"length": "2", "text": ""},
        ]),
    )

    assert [record["cycle_id"] for record in result["records"]] == ["cycle-combination-one"]


def test_service_strips_all_whitespace_in_search_queries(tmp_path: Path) -> None:
    service = CycleRecordService(create_combination_repository(tmp_path))

    # 主查询文字去除首尾和中间空白后匹配大小写无关结果。
    main_result = service.list_records(text_query=" batch \t 2026 1016 ", text_length="long")
    assert set(record["cycle_id"] for record in main_result["records"]) == {
        "cycle-combination-one",
        "cycle-combination-two",
        "cycle-combination-four",
    }

    # 附加文字条件去除全部空白后生效，纯空白附加条件视为未填写。
    combined_result = service.list_records(
        text_query=" \t\n ",
        additional_text_conditions=json.dumps([
            {
                "length": "8",
                "text": " 2926 214c ",
            },
            {
                "length": "3",
                "text": " 8\t3 2 ",
            },
            {
                "length": "2",
                "text": "   ",
            },
        ]),
    )
    assert set(record["cycle_id"] for record in combined_result["records"]) == {
        "cycle-combination-one",
        "cycle-combination-three",
    }

    # 主查询和附加条件全为空白时视为不筛选文字。
    unfiltered_result = service.list_records(
        text_query=" \u3000 ",
        additional_text_conditions=json.dumps([
            {
                "length": "3",
                "text": "\t ",
            },
        ]),
    )
    assert len(unfiltered_result["records"]) == 4


@pytest.mark.parametrize("invalid_text", ["4226152-E", " 4226152-E ", "2449/8/", "中文", "A!B"])
def test_service_rejects_non_alphanumeric_search_queries(tmp_path: Path, invalid_text: str) -> None:
    service = CycleRecordService(create_combination_repository(tmp_path))

    # 主查询框和附加文字条件去除空白后仍拒绝符号和中文。
    with pytest.raises(ValidationError, match="搜索文字仅支持英文字母和数字"):
        service.list_records(text_query=invalid_text)
    with pytest.raises(ValidationError, match="3位文字仅支持英文字母和数字"):
        service.list_records(
            additional_text_conditions=json.dumps([{"length": "3", "text": invalid_text}]),
        )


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

    with pytest.raises(ValidationError):
        service.list_records(additional_text_conditions=json.dumps(conditions))


def test_service_rejects_additional_condition_matching_main_length(tmp_path: Path) -> None:
    service = CycleRecordService(create_combination_repository(tmp_path))

    with pytest.raises(ValidationError):
        service.list_records(
            text_length="8",
            additional_text_conditions=json.dumps([{"length": "8", "text": "2926"}]),
        )


def test_category_index_schema_and_normal_ocr_sync(tmp_path: Path) -> None:
    repository = create_text_filter_repository(tmp_path)
    with closing(sqlite3.connect(repository.list_month_databases()[0])) as connection:
        columns = [column[1] for column in connection.execute("PRAGMA table_info(cycle_text_index)")]
        rows = connection.execute(
            "SELECT text_category, text_value FROM cycle_text_index WHERE cycle_id = ?",
            ("cycle-one",),
        ).fetchall()
    assert columns == ["id", "cycle_id", "text_category", "text_value", "text_source"]
    assert ("8", "12345678") in rows
    assert ("3", "ABC") in rows
    assert ("long", "ABC123456789012345") in rows

    # 再次初始化不重复写入索引。
    with closing(sqlite3.connect(repository.list_month_databases()[0])) as connection, connection:
        repository.initialize_schema(connection)
    assert get_cycle_ids(repository, text_query="ABC", text_length=3) == ["cycle-one"]


def test_same_text_in_different_categories_and_null_category_deduplication(tmp_path: Path) -> None:
    repository = create_text_filter_repository(tmp_path)
    reviewed_items = [
        {
            "category": category,
            "text": "12",
        }
        for category in ("8", "8", "3", "2")
    ]

    # 同类别重复文字去重，不同类别的相同文字各保留一条。
    with closing(sqlite3.connect(repository.list_month_databases()[0])) as connection, connection:
        connection.execute(
            "UPDATE cycle_records SET reviewed_lines = ? WHERE cycle_id = ?",
            (json.dumps(reviewed_items), "cycle-three"),
        )
        categories = connection.execute(
            "SELECT text_category FROM cycle_text_index WHERE cycle_id = ? ORDER BY text_category",
            ("cycle-three",),
        ).fetchall()
    assert categories == [("2",), ("3",), ("8",)]
    assert get_cycle_ids(repository, text_query="12", text_length="8") == ["cycle-three", "cycle-one"]
    for category in ("3", "2"):
        cycle_ids = get_cycle_ids(repository, text_query="12", text_length=category)
        assert cycle_ids == ["cycle-three"]

    # 旧版纯文本重复项也去重，不推断类别。
    with closing(sqlite3.connect(repository.list_month_databases()[0])) as connection, connection:
        connection.execute(
            "UPDATE cycle_records SET reviewed_lines = ? WHERE cycle_id = ?",
            (json.dumps(["12", "12"]), "cycle-three"),
        )
        rows = connection.execute(
            "SELECT text_category, text_value FROM cycle_text_index WHERE cycle_id = ?",
            ("cycle-three",),
        ).fetchall()
    assert rows == [(None, "12")]
    assert get_cycle_ids(repository, text_query="12") == ["cycle-three", "cycle-one"]
    assert get_cycle_ids(repository, text_query="12", text_length=2) == []


def test_category_and_fts_indexes_follow_review_update_and_delete(tmp_path: Path) -> None:
    repository = create_text_filter_repository(tmp_path)
    reviewed_items = [{
        "category": "8",
        "text": "ABC",
    }]
    with closing(sqlite3.connect(repository.list_month_databases()[0])) as connection, connection:
        connection.execute(
            "UPDATE cycle_records SET reviewed_lines = ? WHERE cycle_id = ?",
            (json.dumps(reviewed_items), "cycle-three"),
        )
    assert get_cycle_ids(repository, text_query="ABC", text_length=8) == ["cycle-two", "cycle-three"]

    # 只改类别也会刷新索引，文字本身不变。
    reviewed_items[0]["category"] = "3"
    with closing(sqlite3.connect(repository.list_month_databases()[0])) as connection, connection:
        connection.execute(
            "UPDATE cycle_records SET reviewed_lines = ? WHERE cycle_id = ?",
            (json.dumps(reviewed_items), "cycle-three"),
        )
    assert get_cycle_ids(repository, text_query="ABC", text_length=3) == ["cycle-three", "cycle-one"]
    assert get_cycle_ids(repository, text_query="ABC", text_length=8) == ["cycle-two"]

    # 删除周期时清理普通索引和 FTS5 条目。
    with closing(sqlite3.connect(repository.list_month_databases()[0])) as connection, connection:
        connection.execute("DELETE FROM cycle_records WHERE cycle_id = ?", ("cycle-three",))
    assert get_cycle_ids(repository, text_query="ABC", text_length=3) == ["cycle-one"]


@pytest.mark.parametrize(
    "text_query, text_length, expected_category",
    [
        ("14", 2, "2"),
        ("14", "2", "2"),
        ("001", 3, "3"),
        ("001", "3", "3"),
        ("12345678", 8, "8"),
        ("12345678", "8", "8"),
    ],
)
@pytest.mark.parametrize("include_backup", [False, True])
def test_full_length_contains_query_uses_covering_index(
    tmp_path: Path,
    text_query: str,
    text_length: str | int,
    expected_category: str,
    include_backup: bool,
) -> None:
    # 固定位数输满时生成等值条件，检索范围仍由备用字开关决定。
    condition, parameters = CycleRecordRepo._build_text_condition(text_query, text_length, include_backup)
    assert "text_index.text_value = ?" in condition
    assert "cycle_text_fts MATCH" not in condition
    assert "EXISTS" not in condition
    assert ("text_index.text_source = 'formal'" in condition) == (not include_backup)
    assert parameters == [text_query, expected_category]

    # 核对真实 SQLite 执行计划使用精确覆盖索引，不触发全表扫描。
    repository = create_combination_repository(tmp_path)
    where_clause, query_parameters = repository._build_record_filters(
        review_status=None,
        machine_id=None,
        start_finish_time=None,
        end_finish_time=None,
        text_query=text_query,
        text_length=text_length,
        additional_text_conditions=None,
        include_backup_text=include_backup,
    )
    with closing(sqlite3.connect(repository.list_month_databases()[0])) as connection:
        plan_details = [
            row[3]
            for row in connection.execute(
                "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM cycle_records AS record" + where_clause,
                query_parameters,
            ).fetchall()
        ]
    assert any("idx_cycle_text_index_text_value" in detail for detail in plan_details)
    assert not any("SCAN record" in detail for detail in plan_details)


@pytest.mark.parametrize(
    "text_query, text_length, uses_fts",
    [
        ("1", 2, False),
        ("00", 3, False),
        ("123", 8, True),
        ("AB", "long", False),
        ("ABCDEFGHI", "long", True),
        ("14", None, False),
        ("832", None, True),
    ],
)
def test_partial_long_and_uncategorized_contains_queries_keep_substring_matching(
    text_query: str,
    text_length: str | int | None,
    uses_fts: bool,
) -> None:
    # 普通片段都需核对字面包含，满三字符才使用 FTS5。
    condition, _ = CycleRecordRepo._build_text_condition(text_query, text_length)
    assert "instr(text_index.text_value, ?) > 0" in condition
    assert ("cycle_text_fts MATCH ?" in condition) == uses_fts
    assert ("EXISTS" in condition) == (not uses_fts)
    assert "text_index.text_value = ?" not in condition


def test_full_length_contains_returns_accurate_results_with_two_digit_and_short_reviewed_entries(
    tmp_path: Path,
) -> None:
    repository = create_combination_repository(tmp_path)
    with closing(sqlite3.connect(repository.list_month_databases()[0])) as connection, connection:
        # 为两条记录补入 2 位文字及一条较短的人工复核 8 位文字。
        connection.execute(
            "UPDATE cycle_records SET recognized_lines = ? WHERE cycle_id = ?",
            (json.dumps(["2926214C", "832", "14", "BATCH20261016"]), "cycle-combination-one"),
        )
        connection.execute(
            "UPDATE cycle_records SET needs_review = 1, reviewed_at = ?, reviewed_lines = ? "
            "WHERE cycle_id = ?",
            (
                "2026-10-16T01:00:00+00:00",
                json.dumps([
                    {"category": "8", "text": "292621"},
                    {"category": "2", "text": "41"},
                ]),
                "cycle-combination-three",
            ),
        )

    # 满位查询只命中顺序一致的同类文字，主条件和追加条件使用同一规则。
    assert get_cycle_ids(repository, text_query="14", text_length=2) == ["cycle-combination-one"]
    assert get_cycle_ids(
        repository,
        text_query="2926214C",
        text_length=8,
        additional_text_conditions=[("2", "14"), ("3", "832")],
    ) == ["cycle-combination-one"]

    # 未输满位数时仍按子串包含命中较短的人工复核记录和同类数字。
    assert set(get_cycle_ids(repository, text_query="4", text_length=2)) == {
        "cycle-combination-one",
        "cycle-combination-three",
    }
    assert set(get_cycle_ids(repository, text_query="292621", text_length=8)) == {
        "cycle-combination-one",
        "cycle-combination-two",
        "cycle-combination-three",
    }


def test_legacy_review_with_same_text_removes_ocr_category(tmp_path: Path) -> None:
    repository = create_text_filter_repository(tmp_path)
    assert get_cycle_ids(repository, text_query="ABCDEFGH", text_length=8) == ["cycle-two"]

    # 旧版复核文字与 OCR 相同时，类别仍切换为空。
    with closing(sqlite3.connect(repository.list_month_databases()[0])) as connection, connection:
        connection.execute(
            "UPDATE cycle_records SET reviewed_lines = recognized_lines WHERE cycle_id = ?",
            ("cycle-two",),
        )
    assert get_cycle_ids(repository, text_query="ABCDEFGH", text_length=8) == []
    assert get_cycle_ids(repository, text_query="ABCDEFGH") == ["cycle-two"]

    # 清除复核结果后恢复原 OCR 类别。
    with closing(sqlite3.connect(repository.list_month_databases()[0])) as connection, connection:
        connection.execute("UPDATE cycle_records SET reviewed_lines = NULL WHERE cycle_id = ?", ("cycle-two",))
    assert get_cycle_ids(repository, text_query="ABCDEFGH", text_length=8) == ["cycle-two"]


def test_old_index_is_rejected_without_deleting_database_or_evidence(tmp_path: Path) -> None:
    database_path = tmp_path / "old.sqlite3"
    evidence_path = tmp_path / "evidence.jpg"
    evidence_path.write_bytes(b"keep")
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute(
            "CREATE TABLE cycle_text_index "
            "(id INTEGER PRIMARY KEY, cycle_id TEXT, text_length INTEGER, text_value TEXT)"
        )
        connection.execute("INSERT INTO cycle_text_index VALUES (1, 'old-cycle', 6, '123456')")

    # 结构不兼容时明确提示，不重建或迁移旧索引。
    with pytest.raises(ValueError, match="请确认后使用新开发数据库"):
        with closing(sqlite3.connect(database_path)) as connection, connection:
            CycleRecordRepo.initialize_schema(connection)
    with closing(sqlite3.connect(database_path)) as connection:
        assert connection.execute("SELECT * FROM cycle_text_index").fetchall() == [(1, "old-cycle", 6, "123456")]
    assert evidence_path.read_bytes() == b"keep"


def test_backup_changes_and_deletion_sync_fts_for_only_one_cycle(tmp_path: Path) -> None:
    repository = create_text_filter_repository(tmp_path)
    month_path = repository.list_month_databases()[0]
    count_hits = "SELECT COUNT(*) FROM cycle_text_fts WHERE cycle_text_fts MATCH ?"
    with closing(sqlite3.connect(month_path)) as connection, connection:
        # 两条记录共享相同的备用长文本。
        connection.execute(
            "UPDATE cycle_records SET backup_lines = ? WHERE cycle_id IN ('cycle-one', 'cycle-two')",
            ('["SPAREBELT01"]',),
        )
        assert connection.execute(
            "SELECT text_source, COUNT(*) FROM cycle_text_index WHERE text_value = ? GROUP BY text_source",
            ("SPAREBELT01",),
        ).fetchall() == [("backup", 2)]

        # 更换其中一条的备用内容，另一周期的 FTS 命中仍在。
        connection.execute(
            "UPDATE cycle_records SET backup_lines = ? WHERE cycle_id = 'cycle-one'",
            ('["NEWBELT01A"]',),
        )
        assert connection.execute(count_hits, ("SPARE",)).fetchone()[0] == 1
        assert connection.execute(count_hits, ("NEWBELT",)).fetchone()[0] == 1

        # 删除仍有备用索引的周期，核对外部内容表与 FTS5 索引。
        connection.execute("DELETE FROM cycle_records WHERE cycle_id = 'cycle-one'")
        connection.execute("INSERT INTO cycle_text_fts(cycle_text_fts, rank) VALUES ('integrity-check', 1)")
        assert connection.execute(count_hits, ("NEWBELT",)).fetchone()[0] == 0
    assert get_cycle_ids(repository, text_query="SPARE", include_backup_text=True) == ["cycle-two"]
    assert get_cycle_ids(repository, text_query="SPARE") == []
