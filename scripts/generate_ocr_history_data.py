"""生成独立工业 OCR 历史记录筛选测试数据。"""

from __future__ import annotations

import argparse
import json
import random
import re
import shutil
import sqlite3
import sys
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

# 将项目根目录加入脚本的模块搜索路径。
PROJECT_DIRECTORY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIRECTORY))

from src.database import initialize_database_schema
from src.repo.machine_repo import MachineRepo


DEFAULT_OUTPUT_ROOT = PROJECT_DIRECTORY / "runtime" / "ocr-history-test"
REFERENCE_TIME = datetime(2026, 10, 16, 16, 0, tzinfo=timezone.utc)
RANDOM_SEED = 20261016
MACHINE_NAMES = ("皮带机 1", "皮带机 2", "皮带机 3", "皮带机 4")
PAGE_EIGHT_TEXT = "6868214C"
PAGE_THREE_TEXT = "731"
PAGE_BATCH_TEXT = "BATCHPAGE20261016"


@dataclass(frozen=True)
class FixtureRecord:
    """保存一条待写入测试数据库的周期记录。"""

    cycle_id: str
    machine_id: str
    start_time: str
    finish_time: str
    recognized_lines: tuple[str, ...]
    final_frequency_hz: float | None
    measurement_frequencies: tuple[dict[str, object], ...]
    evidence_directory: str
    needs_review: bool
    review_reason: str | None
    reviewed_at: str | None = None
    reviewed_lines: tuple[str, ...] | None = None


def format_timestamp(value: datetime) -> str:
    """将带时区时间格式化为固定的 UTC ISO 字符串。"""
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def select_review_status(record_index: int, recognized_lines: tuple[str, ...], is_page_record: bool) -> str:
    """按固定比例和识别结果选择一条生产记录的复核状态。"""
    if is_page_record:
        return "normal"
    if not recognized_lines:
        return "pending"
    status_slot = (record_index * 7) % 20
    if status_slot < 15:
        return "normal"
    if status_slot < 18:
        return "pending"
    return "reviewed"


def edit_reviewed_lines(recognized_lines: tuple[str, ...], record_index: int) -> tuple[str, ...] | None:
    """为部分已复核记录生成一份人工修正后的文字。"""
    if not recognized_lines or record_index % 2 == 1:
        return None
    edited_lines = list(recognized_lines)
    for line_index, line_text in enumerate(edited_lines):
        if len(line_text) == 8:
            replacement_character = "A" if line_text[-1] != "A" else "B"
            edited_lines[line_index] = line_text[:-1] + replacement_character
            return tuple(edited_lines)
    return None


def build_production_lines(record_index: int, random_generator: random.Random) -> tuple[str, ...]:
    """生成一条随机生产记录的 OCR 文字，覆盖完整、缺失和错误识别场景。"""
    if record_index % 53 == 0:
        return ()

    batch_names = (
        "BATCHPROD20261010A",
        "BATCHPROD20261011B",
        "BATCHPROD20261012C",
        "BATCHPROD20261013D",
        "BATCHPROD20261014E",
        "BATCHPROD20261015F",
        "BATCHPROD20261016G",
        "BATCHPROD20261016H",
        "BATCHPROD20261017J",
        "BATCHPROD20261018K",
    )
    eight_values = ("1234567A", "7654321B", "6808214C", "4900123D", "9080706E", "5321009F")
    three_values = ("731", "456", "902", "117", "268", "590", "032")
    two_values = ("07", "14", "22", "35", "48", "63")

    batch_text = batch_names[(record_index // 35) % len(batch_names)]
    eight_text = eight_values[(record_index * 3) % len(eight_values)]
    three_text = three_values[(record_index * 5) % len(three_values)]
    two_text = two_values[(record_index * 7) % len(two_values)]

    if record_index % 29 == 0:
        eight_text = eight_text[:-1]
    if record_index % 31 == 0:
        three_text = three_text[:-1] + ("A" if three_text[-1] != "A" else "B")
    if record_index % 37 == 0:
        two_text = two_text[:-1]

    recognized_lines: list[str] = [batch_text]
    if record_index % 17 != 0:
        recognized_lines.append(eight_text)
    if record_index % 11 != 0:
        recognized_lines.append(three_text)
    if record_index % 13 != 0:
        recognized_lines.append(two_text)

    if record_index % 41 == 0 and len(eight_text) == 8:
        second_eight_text = eight_values[(record_index + 1) % len(eight_values)]
        recognized_lines.append(second_eight_text)
    if record_index % 43 == 0 and len(three_text) == 3:
        second_three_text = three_values[(record_index + 2) % len(three_values)]
        recognized_lines.append(second_three_text)

    random_generator.shuffle(recognized_lines)
    return tuple(recognized_lines)


def build_production_records(
    record_count: int,
    evidence_root: Path,
    random_generator: random.Random,
) -> list[FixtureRecord]:
    """生成指定数量的随机生产记录和 45 条分页专项记录。

    Args:
        record_count: 随机生产记录数量。
        evidence_root: 周期证据目录根路径。
        random_generator: 固定种子的随机数生成器。

    Returns:
        list[FixtureRecord]: 待写入数据库的生产记录。
    """
    records: list[FixtureRecord] = []
    page_record_count = 45
    time_step_seconds = 7 * 24 * 60 * 60 / record_count

    # 按固定时间间隔生成最近七天内的生产周期。
    for record_index in range(record_count):
        is_page_record = record_index < page_record_count
        cycle_id = f"PAGE{record_index + 1:03d}" if is_page_record else f"R{record_index - page_record_count + 1:04d}"
        machine_id = str(record_index % len(MACHINE_NAMES) + 1)
        finish_time = REFERENCE_TIME - timedelta(seconds=(record_index + 1) * time_step_seconds)
        if record_index == record_count - 2:
            finish_time = datetime(2026, 10, 16, 14, 59, tzinfo=timezone.utc)
        if record_index == record_count - 1:
            finish_time = datetime(2026, 10, 16, 15, 1, tzinfo=timezone.utc)

        # 写入分页专项文字或生成随机 OCR 文字。
        if is_page_record:
            recognized_lines = (PAGE_BATCH_TEXT, PAGE_EIGHT_TEXT, PAGE_THREE_TEXT, "14")
        else:
            recognized_lines = build_production_lines(record_index, random_generator)

        # 根据识别结果写入频率、复核状态和人工最终文字。
        review_status = select_review_status(record_index, recognized_lines, is_page_record)
        final_frequency_hz = None if review_status == "pending" and record_index % 4 == 0 else 50.0
        if not recognized_lines:
            final_frequency_hz = None
        measurement_frequencies = () if final_frequency_hz is None else (
            {
                "cycle_id": cycle_id,
                "frequency_meter_serial": f"FREQ-{machine_id}",
                "value_hz": final_frequency_hz,
            },
        )
        reviewed_lines = edit_reviewed_lines(recognized_lines, record_index) if review_status == "reviewed" else None
        reviewed_at = format_timestamp(finish_time + timedelta(minutes=5)) if review_status == "reviewed" else None
        review_reason = None
        if review_status == "pending":
            review_reason = "OCR 文字识别失败" if not recognized_lines else "OCR 文字或频率缺失"

        # 整理一条周期记录的完整字段。
        records.append(FixtureRecord(
            cycle_id=cycle_id,
            machine_id=machine_id,
            start_time=format_timestamp(finish_time - timedelta(minutes=1)),
            finish_time=format_timestamp(finish_time),
            recognized_lines=recognized_lines,
            final_frequency_hz=final_frequency_hz,
            measurement_frequencies=measurement_frequencies,
            evidence_directory=str(evidence_root / cycle_id),
            needs_review=review_status in {"pending", "reviewed"},
            review_reason=review_reason,
            reviewed_at=reviewed_at,
            reviewed_lines=reviewed_lines,
        ))
    return records


def build_fixed_records(evidence_root: Path) -> list[FixtureRecord]:
    """生成用于人工核对组合筛选的 T01 至 T10 固定记录。

    Args:
        evidence_root: 周期证据目录根路径。

    Returns:
        list[FixtureRecord]: 固定验证记录。
    """
    fixed_data = (
        ("T01", "1", "2026-10-16T15:40:00+00:00", ("2926214C", "832", "14", "BATCH20261016"), 50.0, False, None, None),
        ("T02", "2", "2026-10-16T15:41:00+00:00", ("2926214D", "832", "14", "BATCH20261016"), 50.0, False, None, None),
        ("T03", "3", "2026-10-16T15:42:00+00:00", ("2926214C", "456", "14", "BATCH20261016"), 50.0, False, None, None),
        ("T04", "4", "2026-10-16T15:43:00+00:00", ("2926214C", "14", "BATCH20261016"), 50.0, True, None, None),
        ("T05", "1", "2026-10-16T15:44:00+00:00", ("2926214C", "832", "14", "BATCH20261017"), 50.0, False, None, None),
        ("T06", "2", "2026-10-16T15:45:00+00:00", ("2926214C", "832", "BATCH20261016"), 50.0, True, None, None),
        (
            "T07",
            "3",
            "2026-10-16T15:46:00+00:00",
            ("2926214D", "832", "14", "BATCH20261016"),
            50.0,
            True,
            "2026-10-16T15:50:00+00:00",
            ("2926214C", "832", "14", "BATCH20261016"),
        ),
        (
            "T08",
            "4",
            "2026-10-16T15:47:00+00:00",
            ("2926214C", "832", "14", "BATCH20261016"),
            50.0,
            True,
            "2026-10-16T15:51:00+00:00",
            ("2926214C", "834", "14", "BATCH20261016"),
        ),
        ("T09", "1", "2026-10-16T15:48:00+00:00", (), None, True, None, None),
        ("T10", "2", "2026-10-16T15:49:00+00:00", ("8326214C", "456", "07", "BATCH20261016"), 50.0, False, None, None),
    )
    records = []
    for cycle_id, machine_id, finish_time, lines, frequency, needs_review, reviewed_at, reviewed_lines in fixed_data:
        measurement_frequencies = () if frequency is None else (
            {
                "cycle_id": cycle_id,
                "frequency_meter_serial": f"FREQ-{machine_id}",
                "value_hz": frequency,
            },
        )
        review_reason = "OCR 文字识别失败" if cycle_id == "T09" else (
            "OCR 文字缺失" if needs_review and reviewed_at is None else "OCR 文字人工修正" if reviewed_lines else None
        )
        finish_datetime = datetime.fromisoformat(finish_time)
        records.append(FixtureRecord(
            cycle_id=cycle_id,
            machine_id=machine_id,
            start_time=format_timestamp(finish_datetime - timedelta(minutes=1)),
            finish_time=finish_time,
            recognized_lines=lines,
            final_frequency_hz=frequency,
            measurement_frequencies=measurement_frequencies,
            evidence_directory=str(evidence_root / cycle_id),
            needs_review=needs_review,
            review_reason=review_reason,
            reviewed_at=reviewed_at,
            reviewed_lines=reviewed_lines,
        ))
    return records


def serialize_optional_lines(lines: tuple[str, ...] | None) -> str | None:
    """将可选文字列表转换为数据库 JSON。"""
    return None if lines is None else json.dumps(lines, ensure_ascii=False)


def insert_records(database_path: Path, records: Iterable[FixtureRecord]) -> None:
    """批量写入周期记录，让数据库触发器维护文字索引。

    Args:
        database_path: 独立测试数据库路径。
        records: 待写入的周期记录。

    Returns:
        None: 周期记录已写入数据库。
    """
    record_values = []

    # 将业务字段转换为周期表的 JSON 和标志位。
    for record in records:
        record_values.append((
            record.cycle_id,
            record.machine_id,
            record.start_time,
            record.finish_time,
            json.dumps(record.recognized_lines, ensure_ascii=False),
            record.final_frequency_hz,
            json.dumps(record.measurement_frequencies, ensure_ascii=False),
            record.evidence_directory,
            int(record.needs_review),
            record.review_reason,
            record.reviewed_at,
            serialize_optional_lines(record.reviewed_lines),
        ))
    # 在同一事务中批量插入周期记录。
    with closing(sqlite3.connect(database_path)) as connection, connection:
        # 将本次批量插入的 SQLite 临时数据放入内存。
        connection.execute("PRAGMA temp_store=MEMORY")
        connection.executemany(
            "INSERT INTO cycle_records ("
            "cycle_id, machine_id, start_time, finish_time, recognized_lines, "
            "final_frequency_hz, measurement_frequencies, evidence_directory, "
            "needs_review, review_reason, reviewed_at, reviewed_lines"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            record_values,
        )


def write_machines(database_path: Path) -> None:
    """写入供历史页面筛选使用的四台模拟皮带机。"""
    machine_repository = MachineRepo(database_path)
    for machine_index, machine_name in enumerate(MACHINE_NAMES, start=1):
        machine_repository.insert(
            machine_name,
            f"CAM-TEST-{machine_index}",
            f"FREQ-{machine_index}",
            enabled=True,
            remark="历史筛选模拟数据",
        )


def write_test_config(output_root: Path) -> Path:
    """复制项目配置并改为指向独立测试数据库和证据目录。

    Args:
        output_root: 独立测试输出目录。

    Returns:
        Path: 生成的独立配置文件路径。
    """
    config_directory = output_root / "config"
    config_directory.mkdir(parents=True, exist_ok=True)
    source_config_path = PROJECT_DIRECTORY / "config" / "config.yaml"
    config_text = source_config_path.read_text(encoding="utf-8")
    config_text = re.sub(r"database_path:\s*.*", "database_path: ../data/history.sqlite3", config_text, count=1)
    config_text = re.sub(r"evidence_directory:\s*.*", "evidence_directory: ../evidence", config_text, count=1)
    config_path = config_directory / "config.yaml"
    config_path.write_text(config_text, encoding="utf-8")
    return config_path


def build_manifest(
    output_root: Path,
    mode: str,
    records: list[FixtureRecord],
    random_record_count: int,
) -> dict[str, object]:
    """生成固定查询、分页和状态统计的机器可读预期清单。

    Args:
        output_root: 独立测试输出目录。
        mode: basic 或 stress 数据模式。
        records: 已生成的全部周期记录。
        random_record_count: 随机生产记录数量。

    Returns:
        dict[str, object]: 可序列化的预期查询清单。
    """
    # 统计分页记录、状态数量和固定筛选所需的周期编号。
    page_records = [record.cycle_id for record in records if record.cycle_id.startswith("PAGE")]
    cross_day_records = [record.cycle_id for record in records if record.cycle_id.startswith("R")][-2:]
    page_slices = [page_records[index:index + 20] for index in range(0, len(page_records), 20)]
    status_counts = {
        "normal": sum(not record.needs_review for record in records),
        "pending": sum(record.needs_review and record.reviewed_at is None for record in records),
        "reviewed": sum(record.needs_review and record.reviewed_at is not None for record in records),
    }
    return {
        "mode": mode,
        "database_path": str((output_root / "data" / "history.sqlite3").relative_to(output_root)),
        "record_count": len(records),
        "random_record_count": random_record_count,
        "fixed_record_count": 10,
        "machine_ids": ["1", "2", "3", "4"],
        "status_counts": status_counts,
        "fixed_record_ids": [f"T{index:02d}" for index in range(1, 11)],
        "cross_day_record_ids": cross_day_records,
        "query_cases": [
            {
                "name": "fixed_exact_8_3_long",
                "conditions": {
                    "text_query": "2926214C",
                    "text_match_mode": "exact",
                    "text_length": "8",
                    "additional_text_conditions": [
                        {"length": "3", "text": "832"},
                        {"length": "long", "text": "BATCH20261016"},
                    ],
                },
                "expected_cycle_ids": ["T07", "T06", "T01"],
            },
            {
                "name": "fixed_exact_8_3_long_and_2",
                "conditions": {
                    "text_query": "2926214C",
                    "text_match_mode": "exact",
                    "text_length": "8",
                    "additional_text_conditions": [
                        {"length": "3", "text": "832"},
                        {"length": "long", "text": "BATCH20261016"},
                        {"length": "2", "text": "14"},
                    ],
                },
                "expected_cycle_ids": ["T07", "T01"],
            },
            {
                "name": "fixed_contains_8_832_and_3_832",
                "conditions": {
                    "text_query": "832",
                    "text_match_mode": "contains",
                    "text_length": "8",
                    "additional_text_conditions": [{"length": "3", "text": "832"}],
                },
                "expected_cycle_ids": [],
            },
            {
                "name": "fixed_batch_20261017_and_3_832",
                "conditions": {
                    "text_query": "BATCH20261017",
                    "text_match_mode": "exact",
                    "text_length": "long",
                    "additional_text_conditions": [{"length": "3", "text": "832"}],
                },
                "expected_cycle_ids": ["T05"],
            },
            {
                "name": "page_exact_combination",
                "conditions": {
                    "text_query": PAGE_EIGHT_TEXT,
                    "text_match_mode": "exact",
                    "text_length": "8",
                    "additional_text_conditions": [
                        {"length": "3", "text": PAGE_THREE_TEXT},
                        {"length": "long", "text": PAGE_BATCH_TEXT},
                    ],
                },
                "expected_total": 45,
                "expected_pages": page_slices,
            },
        ],
        "record_ids": [record.cycle_id for record in records],
    }


def generate_history_fixture(output_root: Path, mode: str = "basic", force: bool = False) -> dict[str, object]:
    """创建独立 OCR 历史模拟数据库、配置和预期清单。

    Args:
        output_root: 独立测试输出目录。
        mode: basic 生成 410 条记录，stress 生成 3410 条记录。
        force: 是否覆盖本脚本已生成的独立文件。

    Returns:
        dict[str, object]: 输出目录、数据库、配置和清单路径及记录数量。
    """
    output_root = output_root.resolve()
    database_path = output_root / "data" / "history.sqlite3"
    manifest_path = output_root / "expected_results.json"
    config_path = output_root / "config" / "config.yaml"

    # 清理本脚本上一次生成的独立文件。
    if database_path.exists() and not force:
        raise FileExistsError(f"测试数据库已存在，请先清理或使用 --force：{database_path}")
    if force:
        for database_file in (
            database_path,
            Path(f"{database_path}-wal"),
            Path(f"{database_path}-shm"),
        ):
            database_file.unlink(missing_ok=True)
        manifest_path.unlink(missing_ok=True)
        config_path.unlink(missing_ok=True)
        shutil.rmtree(output_root / "evidence", ignore_errors=True)

    output_root.mkdir(parents=True, exist_ok=True)
    database_path.parent.mkdir(parents=True, exist_ok=True)
    evidence_root = output_root / "evidence"
    evidence_root.mkdir(parents=True, exist_ok=True)

    # 准备独立配置、随机记录和固定验证记录。
    write_test_config(output_root)

    random_record_count = 400 if mode == "basic" else 3400
    random_generator = random.Random(RANDOM_SEED)
    records = build_production_records(random_record_count, evidence_root, random_generator)
    records.extend(build_fixed_records(evidence_root))

    # 初始化表结构、机器信息和周期文字索引。
    initialize_database_schema(database_path)
    write_machines(database_path)
    insert_records(database_path, records)
    for record in records[-10:]:
        (evidence_root / record.cycle_id).mkdir(parents=True, exist_ok=True)

    # 保存机器可读取的预期查询结果。
    manifest = build_manifest(output_root, mode, records, 400 if mode == "basic" else 3400)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "output_root": str(output_root),
        "database_path": str(database_path),
        "config_path": str(config_path),
        "manifest_path": str(manifest_path),
        "record_count": len(records),
        "mode": mode,
    }


def clean_history_fixture(output_root: Path) -> None:
    """删除指定的独立历史测试目录。

    Args:
        output_root: 要删除的独立测试输出目录。

    Returns:
        None: 输出目录已删除或不存在。
    """
    shutil.rmtree(output_root.resolve(), ignore_errors=True)


def parse_arguments() -> argparse.Namespace:
    """解析模拟数据生成和清理命令行参数。"""
    argument_parser = argparse.ArgumentParser(description="生成工业 OCR 历史记录筛选测试数据")
    argument_parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    argument_parser.add_argument("--mode", choices=("basic", "stress"), default="basic")
    argument_parser.add_argument("--force", action="store_true", help="覆盖指定输出目录中的本脚本生成文件")
    argument_parser.add_argument("--clean", action="store_true", help="删除指定的独立测试输出目录")
    return argument_parser.parse_args()


def main() -> None:
    """串联参数解析、数据生成或测试目录清理并输出结果。"""
    arguments = parse_arguments()
    if arguments.clean:
        clean_history_fixture(arguments.output_root)
        print(f"已清理：{arguments.output_root.resolve()}")
        return
    result = generate_history_fixture(arguments.output_root, arguments.mode, arguments.force)
    print(f"模式：{result['mode']}")
    print(f"记录数：{result['record_count']}")
    print(f"测试目录：{result['output_root']}")
    print(f"数据库：{result['database_path']}")
    print(f"配置：{result['config_path']}")
    print(f"预期清单：{result['manifest_path']}")


if __name__ == "__main__":
    main()
