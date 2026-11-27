"""验证分类复核、旧版纯文本兼容和保存前校验。"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.app import handle_app_error
from src.api.cycle_record_routes import create_cycle_record_router
from src.database import initialize_database_schema
from src.exceptions import AppError, ValidationError
from src.repo.cycle_record_repo import CycleRecord, CycleRecordRepo
from src.service.cycle_record_service import CycleRecordService, validate_reviewed_line_lengths
from src.service.evidence_service import EvidenceService


LONG_TEXT = "BATCH20261016G"
THREE_TEXT = "003"


def create_pending_review_service(tmp_path: Path, eight_count: int = 1) -> tuple[CycleRecordService, Path]:
    """建立一条缺少可靠 2 位文字、带两张证据图片的待复核记录。

    Args:
        tmp_path: 本次测试使用的临时目录。
        eight_count: OCR 识别出的 8 位文字数量。

    Returns:
        (CycleRecordService, Path)  # 周期记录服务和该周期的证据图片目录
    """
    # 建立数据库和证据目录。
    database_path = tmp_path / "database.sqlite3"
    evidence_directory = tmp_path / "evidence" / "cycle-1"
    evidence_directory.mkdir(parents=True)
    initialize_database_schema(database_path)

    # 写入带指定数量 OCR 文字的待复核记录。
    record = CycleRecord(
        machine_id="machine-1",
        cycle_id="cycle-1",
        start_time="2026-10-16T00:00:00+00:00",
        finish_time="2026-10-16T00:00:01+00:00",
        recognized_lines=(LONG_TEXT, *(f"1234567{index}" for index in range(eight_count)), THREE_TEXT),
        final_frequency_hz=50.0,
        evidence_directory=evidence_directory,
        measurement_frequencies=(),
        needs_review=True,
        review_reason="需要复核",
    )
    values = CycleRecordRepo.serialize_record_values(record)
    month_path = CycleRecordRepo(database_path).ensure_month_database(record.finish_time)
    with closing(sqlite3.connect(month_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        CycleRecordRepo.insert_or_verify_record(connection, "cycle-1", values)

    # 准备两张证据图片。
    for filename in ("1.jpg", "2.jpg"):
        (evidence_directory / filename).write_bytes(b"jpeg")
    return (
        CycleRecordService(CycleRecordRepo(database_path)),
        evidence_directory,
    )


def get_image_id(service: CycleRecordService, filename: str) -> str:
    return EvidenceService.build_image_id("cycle-1", filename)


def create_review_items(eight_count: int = 1) -> list[dict[str, str]]:
    """创建每个类别都有内容的复核请求。"""
    eight_items = [
        {
            "category": "8",
            "text": "292621",
        }
        for _ in range(eight_count)
    ]
    return [
        {
            "category": ">8",
            "text": LONG_TEXT,
        },
        *eight_items,
        {
            "category": "3",
            "text": "12",
        },
        {
            "category": "2",
            "text": "0",
        },
    ]


@pytest.mark.parametrize("category", ["8", "3", "2"])
def test_length_check_accepts_zero_through_maximum(category: str) -> None:
    for length in range(int(category) + 1):
        item = {
            "category": category,
            "text": "字" * length,
        }
        validate_reviewed_line_lengths([item])


@pytest.mark.parametrize(("category", "text"), [("8", "123456789"), ("3", "1234"), ("2", "123")])
def test_length_check_rejects_over_maximum(category: str, text: str) -> None:
    item = {
        "category": category,
        "text": text,
    }
    with pytest.raises(ValidationError, match=f"{category}位文字最多允许{category}个字符"):
        validate_reviewed_line_lengths([item])


@pytest.mark.parametrize("text", ["123456", "aBc12", "02", "123", "12345678"])
def test_short_text_validates_by_input_category_and_saves(tmp_path: Path, text: str) -> None:
    # 准备合法的短字母数字组合。
    service, evidence_directory = create_pending_review_service(tmp_path)
    items = create_review_items()
    items[1]["text"] = text
    items[2]["text"] = "ab"
    items[3]["text"] = "9"

    # 提交分类复核并保存留存证据。
    service.complete_review("cycle-1", None, [get_image_id(service, "1.jpg")], reviewed_items=items)

    # 重新创建服务并读取持久化的类别和兼容文字列表。
    reloaded_service = CycleRecordService(CycleRecordRepo(service.cycle_record_repo.database_path))
    record = reloaded_service.get_record("cycle-1")["record"]
    assert record["reviewed_lines"] == (LONG_TEXT, text.upper(), "AB", "9")
    assert [item["category"] for item in record["reviewed_items"]] == ["long", "8", "3", "2"]
    assert record["reviewed_items"][1]["text"] == text.upper()
    assert [path.name for path in evidence_directory.iterdir()] == ["1.jpg"]
    assert reloaded_service.list_records()["records"][0]["reviewed_items"] == record["reviewed_items"]

    # 保存后的短文字可按原 8 位类别精确查找。
    assert reloaded_service.list_records(text_query=text, text_match_mode="exact", text_length=8)["total"] == 1
    assert reloaded_service.list_records(text_query=text, text_match_mode="exact", text_length=3)["total"] == 0


@pytest.mark.parametrize("category", [">8", "8", "3", "2"])
def test_submit_ignores_empty_items(tmp_path: Path, category: str) -> None:
    # 将指定类别清空。
    service, evidence_directory = create_pending_review_service(tmp_path)
    items = create_review_items()
    next(item for item in items if item["category"] == category)["text"] = ""

    # 空输入项被移除，其余内容仍正常保存。
    service.complete_review("cycle-1", None, [get_image_id(service, "1.jpg")], reviewed_items=items)
    record = service.get_record("cycle-1")["record"]
    assert record["reviewed_at"] is not None
    assert len(record["reviewed_items"]) == 3
    assert all(item["text"] for item in record["reviewed_items"])
    assert {path.name for path in evidence_directory.iterdir()} == {"1.jpg"}


@pytest.mark.parametrize("invalid_text", [" ", " \t ", "12 34", "4226152-E", "2449/8/", "字!", "a-字!?"])
def test_submit_rejects_non_alphanumeric_review_text(tmp_path: Path, invalid_text: str) -> None:
    # 分类复核和旧版纯文本复核均拒绝空格、符号和中文，且不修改数据库和图片。
    service, evidence_directory = create_pending_review_service(tmp_path)
    items = create_review_items()
    items[1]["text"] = invalid_text
    with pytest.raises(ValidationError, match="8位文字仅支持英文字母和数字"):
        service.complete_review("cycle-1", None, [get_image_id(service, "1.jpg")], reviewed_items=items)
    with pytest.raises(ValidationError, match="人工复核文字仅支持英文字母和数字"):
        service.complete_review("cycle-1", f"{LONG_TEXT}\n{invalid_text}\n", [get_image_id(service, "1.jpg")])
    assert service.get_record("cycle-1")["record"]["reviewed_at"] is None
    assert {path.name for path in evidence_directory.iterdir()} == {"1.jpg", "2.jpg"}


@pytest.mark.parametrize("eight_count", [1, 2])
def test_submit_can_have_fewer_items_than_ocr(tmp_path: Path, eight_count: int) -> None:
    service, _ = create_pending_review_service(tmp_path, eight_count=3)
    service.complete_review(
        "cycle-1",
        None,
        [get_image_id(service, "1.jpg")],
        reviewed_items=create_review_items(eight_count),
    )
    assert len(service.get_record("cycle-1")["record"]["reviewed_items"]) == eight_count + 3


@pytest.mark.parametrize("eight_count", [10, 11])
def test_submit_limits_eight_category_to_ten(tmp_path: Path, eight_count: int) -> None:
    service, _ = create_pending_review_service(tmp_path)
    if eight_count == 11:
        with pytest.raises(ValidationError, match="8位文字最多允许10条"):
            service.complete_review(
                "cycle-1",
                None,
                [get_image_id(service, "1.jpg")],
                reviewed_items=create_review_items(eight_count),
            )
    else:
        service.complete_review(
            "cycle-1",
            None,
            [get_image_id(service, "1.jpg")],
            reviewed_items=create_review_items(eight_count),
        )
        assert len(service.get_record("cycle-1")["record"]["reviewed_lines"]) == 13


@pytest.mark.parametrize("category", [">8", "3", "2"])
def test_single_item_categories_reject_duplicates(tmp_path: Path, category: str) -> None:
    service, _ = create_pending_review_service(tmp_path)
    items = create_review_items()
    items.append(next(item.copy() for item in items if item["category"] == category))

    # 单项类别出现第二条时拒绝保存。
    with pytest.raises(ValidationError, match=f"{category}位文字最多允许1条"):
        service.complete_review("cycle-1", None, [get_image_id(service, "1.jpg")], reviewed_items=items)


@pytest.mark.parametrize("category", [">8", "8", "3", "2"])
def test_submit_accepts_absent_category(tmp_path: Path, category: str) -> None:
    service, _ = create_pending_review_service(tmp_path)
    items = [item for item in create_review_items() if item["category"] != category]
    service.complete_review("cycle-1", None, [get_image_id(service, "1.jpg")], reviewed_items=items)
    assert len(service.get_record("cycle-1")["record"]["reviewed_items"]) == 3


def test_long_category_has_no_maximum_length(tmp_path: Path) -> None:
    service, _ = create_pending_review_service(tmp_path)
    items = create_review_items()
    items[0]["text"] = "AB1" * 10000
    service.complete_review("cycle-1", None, [get_image_id(service, "1.jpg")], reviewed_items=items)
    assert service.get_record("cycle-1")["record"]["reviewed_lines"][0] == items[0]["text"]


@pytest.mark.parametrize(("request_kind", "expected_status"), [("eleven", 400), ("both", 422), ("unknown", 422)])
def test_http_rejects_extra_items_and_ambiguous_formats(
    tmp_path: Path,
    request_kind: str,
    expected_status: int,
) -> None:
    # 构造超量、双格式或未知类别的外部请求。
    service, _ = create_pending_review_service(tmp_path)
    payload = {
        "reviewed_items": create_review_items(11 if request_kind == "eleven" else 1),
        "selected_image_ids": [get_image_id(service, "1.jpg")],
    }
    if request_kind == "both":
        payload["edited_text"] = "旧版文字"
    if request_kind == "unknown":
        payload["reviewed_items"][1]["category"] = "6"

    # 请求必须在写入和图片清理之前被拒绝。
    application = FastAPI()
    application.add_exception_handler(AppError, handle_app_error)
    application.state.cycle_record_service = service
    application.include_router(create_cycle_record_router())
    with TestClient(application) as client:
        response = client.post("/records/cycle-1/review", json=payload)
    assert response.status_code == expected_status
    assert service.get_record("cycle-1")["record"]["reviewed_at"] is None
    if request_kind == "eleven":
        assert "8位文字最多允许10条" in response.json()["message"]


@pytest.mark.parametrize("category", [">8", "8", "3", "2"])
def test_http_rejects_invalid_lengths_without_frontend(tmp_path: Path, category: str) -> None:
    # 绕过输入框限制构造错误长度。
    service, evidence_directory = create_pending_review_service(tmp_path)
    items = create_review_items()
    next(item for item in items if item["category"] == category)["text"] = (
        "12345678" if category == ">8" else "X" * (int(category) + 1)
    )
    # 直接调用真实复核路由。
    application = FastAPI()
    application.add_exception_handler(AppError, handle_app_error)
    application.state.cycle_record_service = service
    application.include_router(create_cycle_record_router())
    with TestClient(application) as client:
        response = client.post(
            "/records/cycle-1/review",
            json={
                "reviewed_items": items,
                "selected_image_ids": [get_image_id(service, "1.jpg")],
            },
        )
    # 拒绝请求后不写入复核结果，也不清理图片。
    assert response.status_code == 400
    assert service.get_record("cycle-1")["record"]["reviewed_at"] is None
    assert {path.name for path in evidence_directory.iterdir()} == {"1.jpg", "2.jpg"}


@pytest.mark.parametrize("structured", [False, True])
def test_http_accepts_both_formats(tmp_path: Path, structured: bool) -> None:
    # 分别准备新版分类格式和旧版纯文本格式。
    service, _ = create_pending_review_service(tmp_path)
    payload = {
        "selected_image_ids": [get_image_id(service, "1.jpg")],
    }
    if structured:
        payload["reviewed_items"] = create_review_items()
    else:
        payload["edited_text"] = "batch20261016g\n292621\n12\n0\n"

    # 使用真实路由提交复核请求。
    application = FastAPI()
    application.add_exception_handler(AppError, handle_app_error)
    application.state.cycle_record_service = service
    application.include_router(create_cycle_record_router())
    with TestClient(application) as client:
        response = client.post("/records/cycle-1/review", json=payload)

    # 新版读取类别，旧版仍读取纯文字且不推断类别。
    assert response.status_code == 200
    record = service.get_record("cycle-1")["record"]
    assert record["reviewed_lines"] == (LONG_TEXT, "292621", "12", "0")
    if structured:
        assert record["reviewed_items"][1] == create_review_items()[1]
    else:
        assert record["reviewed_items"] is None


def test_initialize_database_keeps_historical_plain_text(tmp_path: Path) -> None:
    # 写入历史纯文本复核结果。
    service, _ = create_pending_review_service(tmp_path)
    month_path = service.cycle_record_repo.find_record_month("cycle-1")
    with closing(sqlite3.connect(month_path)) as connection, connection:
        connection.execute(
            "UPDATE cycle_records SET reviewed_lines = ?, reviewed_at = ? WHERE cycle_id = ?",
            (json.dumps(["123456", "12", "0"]), "2026-10-16T00:00:00+00:00", "cycle-1"),
        )
    # 再次初始化仍读取原结果，不推断类别。
    with closing(sqlite3.connect(month_path)) as connection, connection:
        CycleRecordRepo.initialize_schema(connection)
    record = service.get_record("cycle-1")["record"]
    assert record["reviewed_lines"] == ("123456", "12", "0")
    assert record["reviewed_items"] is None


def test_empty_review_replaces_ocr_and_clears_index(tmp_path: Path) -> None:
    service, _ = create_pending_review_service(tmp_path, eight_count=3)
    items = create_review_items()
    for item in items:
        item["text"] = ""
    service.complete_review("cycle-1", None, [get_image_id(service, "1.jpg")], reviewed_items=items)

    # 全部留空表示人工最终结果为空，不回退到原 OCR。
    record = service.get_record("cycle-1")["record"]
    assert record["reviewed_lines"] == ()
    assert record["reviewed_items"] == []
    assert record["recognized_lines"]
    assert service.list_records(text_query=LONG_TEXT)["total"] == 0


def test_blank_items_do_not_count_towards_category_limit(tmp_path: Path) -> None:
    service, _ = create_pending_review_service(tmp_path)
    items = create_review_items(10)
    for category in (">8", "8", "3", "2"):
        items.append({
            "category": category,
            "text": "",
        })
    service.complete_review("cycle-1", None, [get_image_id(service, "1.jpg")], reviewed_items=items)
    assert len(service.get_record("cycle-1")["record"]["reviewed_items"]) == 13


def test_confirm_original_result_skips_length_check(tmp_path: Path) -> None:
    service, _ = create_pending_review_service(tmp_path)

    service.complete_review("cycle-1", None, [get_image_id(service, "1.jpg")])

    assert service.get_record("cycle-1")["record"]["reviewed_lines"] is None


def test_ocr_display_categories_match_index_and_survive_review(tmp_path: Path) -> None:
    service, _ = create_pending_review_service(tmp_path)
    month_path = service.cycle_record_repo.find_record_month("cycle-1")

    # 为原 OCR 准备四类文字和一条没有类别的旧文字。
    with closing(sqlite3.connect(month_path)) as connection, connection:
        connection.execute(
            "UPDATE cycle_records SET recognized_lines = ? WHERE cycle_id = ?",
            (json.dumps([LONG_TEXT, "2926215C", "123", "02", "OTHER"]), "cycle-1"),
        )
        indexed_items = set(connection.execute(
            "SELECT text_category, text_value FROM cycle_text_index WHERE cycle_id = ?",
            ("cycle-1",),
        ).fetchall())

    # 展示类别与原 OCR 的索引类别一致。
    original_items = service.get_record("cycle-1")["record"]["recognized_items"]
    assert {(item["category"], item["text"]) for item in original_items} == indexed_items
    assert [item["category"] for item in original_items] == ["long", "8", "3", "2", None]

    # 复核后保留原 OCR 标签，人工短文字按保存的类别显示。
    service.complete_review(
        "cycle-1",
        None,
        [get_image_id(service, "1.jpg")],
        reviewed_items=create_review_items(),
    )
    record = service.get_record("cycle-1")["record"]
    assert record["recognized_items"] == original_items
    assert record["reviewed_items"][1]["category"] == "8"
    assert record["reviewed_items"][1]["text"] == "292621"
