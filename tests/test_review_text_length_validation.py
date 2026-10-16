"""校验人工复核保存前的 >8、8、3、2 位位数规则。"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from src.database import initialize_database_schema
from src.repo.cycle_record_repo import CycleRecordRepo
from src.service.cycle_record_service import (
    CycleRecordService,
    CycleRecordServiceError,
    validate_reviewed_line_lengths,
)
from src.service.evidence_service import EvidenceService


LONG_TEXT = "BATCH20261016G"
EIGHT_TEXT = "1234567A"
SECOND_EIGHT_TEXT = "7654321B"
THREE_TEXT = "003"
TWO_TEXT = "45"


def create_pending_review_service(tmp_path: Path) -> tuple[CycleRecordService, Path]:
    """建立一条缺少可靠 2 位文字、带两张证据图片的待复核记录。

    Args:
        tmp_path: 本次测试使用的临时目录。

    Returns:
        (CycleRecordService, Path)  # 周期记录服务和该周期的证据图片目录
    """
    database_path = tmp_path / "database.sqlite3"
    evidence_directory = tmp_path / "evidence" / "cycle-1"
    evidence_directory.mkdir(parents=True)
    initialize_database_schema(database_path)
    values = (
        "machine-1",
        "start",
        "finish",
        json.dumps([LONG_TEXT, EIGHT_TEXT, THREE_TEXT]),
        50.0,
        str(evidence_directory),
        "[]",
        1,
        "没有可靠的 2 位文字",
    )
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        CycleRecordRepo.insert_or_verify_record(connection, "cycle-1", values)
    for filename in ("1.jpg", "2.jpg"):
        (evidence_directory / filename).write_bytes(b"jpeg")
    return CycleRecordService(CycleRecordRepo(database_path)), evidence_directory


def get_image_id(service: CycleRecordService, filename: str) -> str:
    return EvidenceService.build_image_id("cycle-1", filename)


def test_valid_review_lengths_are_accepted() -> None:
    validate_reviewed_line_lengths([LONG_TEXT, EIGHT_TEXT, THREE_TEXT, TWO_TEXT])


def test_multiple_eight_character_lines_are_accepted() -> None:
    validate_reviewed_line_lengths(
        [LONG_TEXT, EIGHT_TEXT, SECOND_EIGHT_TEXT, THREE_TEXT, TWO_TEXT]
    )


@pytest.mark.parametrize(
    ("reviewed_lines", "expected_problem"),
    [
        # 8 位文字代替了 >8 位类别。
        ([EIGHT_TEXT, THREE_TEXT, TWO_TEXT], ">8 位文字需要 1 条，当前 0 条"),
        # 两条 >8 位文字。
        ([LONG_TEXT, "BATCH20261017H", EIGHT_TEXT, THREE_TEXT, TWO_TEXT], ">8 位文字需要 1 条，当前 2 条"),
        # 没有 8 位文字。
        ([LONG_TEXT, THREE_TEXT, TWO_TEXT], "缺少 8 位文字"),
        # 3 位文字写成 4 位。
        ([LONG_TEXT, EIGHT_TEXT, "0034", TWO_TEXT], "3 位文字需要 1 条，当前 0 条"),
        # 没有 2 位文字。
        ([LONG_TEXT, EIGHT_TEXT, THREE_TEXT], "2 位文字需要 1 条，当前 0 条"),
        # 7 位和 1 位文字落在四个类别之外。
        ([LONG_TEXT, "1234567", THREE_TEXT, "4"], "位数不合格的文字：1234567、4"),
    ],
)
def test_invalid_review_lengths_are_rejected(reviewed_lines: list[str], expected_problem: str) -> None:
    with pytest.raises(CycleRecordServiceError, match=expected_problem):
        validate_reviewed_line_lengths(reviewed_lines)


def test_complete_review_rejects_wrong_lengths_and_keeps_record(tmp_path: Path) -> None:
    service, evidence_directory = create_pending_review_service(tmp_path)

    with pytest.raises(CycleRecordServiceError, match="2 位文字需要 1 条"):
        service.complete_review(
            "cycle-1",
            f"{LONG_TEXT}\n{EIGHT_TEXT}\n{THREE_TEXT}\n",
            [get_image_id(service, "1.jpg")],
        )

    assert service.get_record("cycle-1")["record"]["reviewed_at"] is None
    assert {path.name for path in evidence_directory.iterdir()} == {"1.jpg", "2.jpg"}


def test_complete_review_accepts_valid_lines_and_saves_order(tmp_path: Path) -> None:
    service, evidence_directory = create_pending_review_service(tmp_path)

    result = service.complete_review(
        "cycle-1",
        f"{LONG_TEXT}\n{EIGHT_TEXT}\n{SECOND_EIGHT_TEXT}\n{THREE_TEXT}\n{TWO_TEXT}",
        [get_image_id(service, "1.jpg")],
    )

    assert result["retained_count"] == 1
    assert [path.name for path in evidence_directory.iterdir()] == ["1.jpg"]
    assert service.get_record("cycle-1")["record"]["reviewed_lines"] == (
        LONG_TEXT,
        EIGHT_TEXT,
        SECOND_EIGHT_TEXT,
        THREE_TEXT,
        TWO_TEXT,
    )


def test_complete_review_normalizes_text_before_length_check(tmp_path: Path) -> None:
    service, _ = create_pending_review_service(tmp_path)

    service.complete_review(
        "cycle-1",
        f" batch 2026 1016g \n {EIGHT_TEXT} \n{THREE_TEXT}\n{TWO_TEXT} ",
        [get_image_id(service, "1.jpg")],
    )

    assert service.get_record("cycle-1")["record"]["reviewed_lines"] == (
        "BATCH20261016G",
        EIGHT_TEXT,
        THREE_TEXT,
        TWO_TEXT,
    )


def test_confirm_original_result_skips_length_check(tmp_path: Path) -> None:
    service, _ = create_pending_review_service(tmp_path)

    service.complete_review("cycle-1", None, [get_image_id(service, "1.jpg")])

    assert service.get_record("cycle-1")["record"]["reviewed_lines"] is None
