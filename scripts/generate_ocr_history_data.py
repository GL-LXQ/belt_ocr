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
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

# 将项目根目录加入脚本的模块搜索路径。
PROJECT_DIRECTORY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIRECTORY))

from src.database import initialize_database_schema
from src.repo.cycle_record_repo import CycleRecordRepo, get_local_finish_date
from src.config_util import (
    load_config,
    load_default_camera_region,
    load_default_motion_band,
    load_frequency_camera_defaults,
    validate_motion_band,
)


DEFAULT_OUTPUT_ROOT = PROJECT_DIRECTORY / "runtime" / "ocr-history-test"
DEFAULT_PRODUCTION_OUTPUT_ROOT = PROJECT_DIRECTORY / "runtime" / "ocr-history-production"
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
    machine_ids: tuple[str, ...] = ("1", "2", "3", "4"),
) -> list[FixtureRecord]:
    """生成指定数量的随机生产记录和 45 条分页专项记录。

    Args:
        record_count: 随机生产记录数量。
        evidence_root: 周期证据目录根路径。
        random_generator: 固定种子的随机数生成器。
        machine_ids: 可用机器编号。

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
        machine_id = machine_ids[record_index % len(machine_ids)]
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

        # 按完成日计算模拟证据的目录。
        day_directory = evidence_root / finish_time.astimezone().strftime("%Y/%m/%d")

        # 整理一条周期记录的完整字段。
        records.append(FixtureRecord(
            cycle_id=cycle_id,
            machine_id=machine_id,
            start_time=format_timestamp(finish_time - timedelta(minutes=1)),
            finish_time=format_timestamp(finish_time),
            recognized_lines=recognized_lines,
            final_frequency_hz=final_frequency_hz,
            measurement_frequencies=measurement_frequencies,
            evidence_directory=str(day_directory / machine_id / cycle_id),
            needs_review=review_status in {"pending", "reviewed"},
            review_reason=review_reason,
            reviewed_at=reviewed_at,
            reviewed_lines=reviewed_lines,
        ))
    return records


def build_fixed_records(
    evidence_root: Path,
    machine_ids: tuple[str, ...] = ("1", "2", "3", "4"),
) -> list[FixtureRecord]:
    """生成用于人工核对组合筛选的 T01 至 T10 固定记录。

    Args:
        evidence_root: 周期证据目录根路径。
        machine_ids: 可用机器编号。

    Returns:
        list[FixtureRecord]: 固定验证记录。
    """
    fixed_data = (
        ("T01", 0, "2026-10-16T15:40:00+00:00", ("2926214C", "832", "14", "BATCH20261016"), 50.0, False, None, None),
        ("T02", 1, "2026-10-16T15:41:00+00:00", ("2926214D", "832", "14", "BATCH20261016"), 50.0, False, None, None),
        ("T03", 2, "2026-10-16T15:42:00+00:00", ("2926214C", "456", "14", "BATCH20261016"), 50.0, False, None, None),
        ("T04", 3, "2026-10-16T15:43:00+00:00", ("2926214C", "14", "BATCH20261016"), 50.0, True, None, None),
        ("T05", 0, "2026-10-16T15:44:00+00:00", ("2926214C", "832", "14", "BATCH20261017"), 50.0, False, None, None),
        ("T06", 1, "2026-10-16T15:45:00+00:00", ("2926214C", "832", "BATCH20261016"), 50.0, True, None, None),
        (
            "T07",
            2,
            "2026-10-16T15:46:00+00:00",
            ("2926214D", "832", "14", "BATCH20261016"),
            50.0,
            True,
            "2026-10-16T15:50:00+00:00",
            ("2926214C", "832", "14", "BATCH20261016"),
        ),
        (
            "T08",
            3,
            "2026-10-16T15:47:00+00:00",
            ("2926214C", "832", "14", "BATCH20261016"),
            50.0,
            True,
            "2026-10-16T15:51:00+00:00",
            ("2926214C", "834", "14", "BATCH20261016"),
        ),
        ("T09", 0, "2026-10-16T15:48:00+00:00", (), None, True, None, None),
        ("T10", 1, "2026-10-16T15:49:00+00:00", ("8326214C", "456", "07", "BATCH20261016"), 50.0, False, None, None),
    )
    records = []
    for cycle_id, machine_index, finish_time, lines, frequency, needs_review, reviewed_at, reviewed_lines in fixed_data:
        machine_id = machine_ids[machine_index]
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
        day_directory = evidence_root / get_local_finish_date(finish_time).strftime("%Y/%m/%d")
        records.append(FixtureRecord(
            cycle_id=cycle_id,
            machine_id=machine_id,
            start_time=format_timestamp(finish_datetime - timedelta(minutes=1)),
            finish_time=finish_time,
            recognized_lines=lines,
            final_frequency_hz=frequency,
            measurement_frequencies=measurement_frequencies,
            evidence_directory=str(day_directory / machine_id / cycle_id),
            needs_review=needs_review,
            review_reason=review_reason,
            reviewed_at=reviewed_at,
            reviewed_lines=reviewed_lines,
        ))
    return records


def serialize_reviewed_lines(lines: tuple[str, ...] | None) -> str | None:
    """按模拟文字所属类别保存人工结果。"""
    if lines is None:
        return None

    # 模拟数据中的七位和一位残字分别来自八位和两位栏。
    items = []
    for line in lines:
        length = len(line)
        if length > 8:
            category = "long"
        elif length in (7, 8):
            category = "8"
        else:
            category = "3" if length == 3 else "2"
        items.append({
            "category": category,
            "text": line,
        })
    return json.dumps(items, ensure_ascii=False)


def insert_records(connection: sqlite3.Connection, records: Iterable[FixtureRecord], month_alias: str) -> None:
    """批量写入周期记录，让数据库触发器维护文字索引。

    Args:
        connection: 主流程已开启事务的数据库连接。
        records: 待写入的周期记录。
        month_alias: 调用方分配给本批月库的连接别名。

    Returns:
        None: 周期记录已写入，事务由主流程提交。
    """
    # 读取机器实际绑定的频率仪序列号。
    machines = {str(machine_id): (name, serial) for machine_id, name, serial in connection.execute(
        "SELECT id, machine_name, frequency_meter_serial FROM machine"
    )}

    record_values = []

    # 将业务字段转换为周期表的 JSON 和标志位。
    for record in records:
        measurement_frequencies = [
            {
                **measurement,
                "frequency_meter_serial": machines[record.machine_id][1],
            }
            for measurement in record.measurement_frequencies
        ]
        record_values.append((
            record.cycle_id,
            record.machine_id,
            record.start_time,
            record.finish_time,
            json.dumps(record.recognized_lines, ensure_ascii=False),
            record.final_frequency_hz,
            json.dumps(measurement_frequencies, ensure_ascii=False),
            record.evidence_directory,
            int(record.needs_review),
            record.review_reason,
            record.reviewed_at,
            serialize_reviewed_lines(record.reviewed_lines),
            machines[record.machine_id][0],
        ))

    # 批量插入周期记录，并由触发器同步文字索引。
    connection.executemany(
        f"INSERT INTO {month_alias}.cycle_records ("
        "cycle_id, machine_id, start_time, finish_time, recognized_lines, "
        "final_frequency_hz, measurement_frequencies, evidence_directory, "
        "needs_review, review_reason, reviewed_at, reviewed_lines, machine_name"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        record_values,
    )


def write_machines(
    connection: sqlite3.Connection,
    camera_region: tuple[int, int, int, int],
    motion_band: tuple[int, int],
    frequency_region: tuple[int, int, int, int],
    frequency_exposure: float,
) -> tuple[str, ...]:
    """补齐供历史页面筛选使用的四台模拟皮带机。

    Args:
        connection: 主流程已开启事务的数据库连接。
        camera_region: 当前测试配置中的海康相机默认区域。
        motion_band: 新建测试机器的默认位移条带。
        frequency_region: 当前测试配置中的频率相机默认粗框。
        frequency_exposure: 当前测试配置中的频率相机默认手动曝光。

    Returns:
        tuple[str, ...]: 可用于周期记录的机器编号。
    """
    # 读取现有机器及其占用的名称和设备序列号。
    existing_machines = connection.execute(
        "SELECT id, machine_name, camera_serial, frequency_meter_serial "
        "FROM machine WHERE is_deleted = 0 ORDER BY id"
    ).fetchall()
    machine_ids = [str(machine[0]) for machine in existing_machines[:4]]
    if len(machine_ids) == 4:
        return tuple(machine_ids)

    # 按将要写入的 ROI 校验新机器的默认条带。
    validate_motion_band(*motion_band, camera_region[1], camera_region[3])

    # 收集已有机器占用的标识。
    machine_names = {machine[1] for machine in existing_machines}
    camera_serials = {machine[2] for machine in existing_machines}
    frequency_meter_serials = {machine[3] for machine in existing_machines}

    # 跳过已占用的名称和序列号，补齐四台机器。
    machine_number = 0
    while len(machine_ids) < 4:
        machine_number += 1
        machine_name = f"皮带机 {machine_number}"
        camera_serial = f"CAM-TEST-{machine_number}"
        frequency_meter_serial = f"FREQ-{machine_number}"
        if (
            machine_name in machine_names
            or camera_serial in camera_serials
            or frequency_meter_serial in frequency_meter_serials
        ):
            continue

        cursor = connection.execute(
            "INSERT INTO machine "
            "(machine_name, camera_serial, frequency_meter_serial, enabled, remark, "
            "roi_x, roi_y, roi_width, roi_height, motion_roi_top, motion_roi_bottom, "
            "frequency_roi_x, frequency_roi_y, frequency_roi_width, frequency_roi_height, frequency_exposure) "
            "VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                machine_name,
                camera_serial,
                frequency_meter_serial,
                "历史筛选模拟数据",
                *camera_region,
                *motion_band,
                *frequency_region,
                frequency_exposure,
            ),
        )
        machine_ids.append(str(cursor.lastrowid))
    return tuple(machine_ids)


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
    database_path: Path | None = None,
    machine_ids: tuple[str, ...] = ("1", "2", "3", "4"),
) -> dict[str, object]:
    """生成固定查询、分页和状态统计的机器可读预期清单。

    Args:
        output_root: 独立测试输出目录。
        mode: basic 或 stress 数据模式。
        records: 已生成的全部周期记录。
        random_record_count: 随机生产记录数量。
        database_path: 数据库路径，省略时使用输出目录中的测试数据库。
        machine_ids: 可用机器编号。

    Returns:
        dict[str, object]: 可序列化的预期查询清单。
    """
    # 统计分页记录、状态数量和固定筛选所需的周期编号。
    page_records = [record.cycle_id for record in records if record.cycle_id.startswith("PAGE")]
    cross_day_records = [record.cycle_id for record in records if record.cycle_id.startswith("R")][-2:]
    page_slices = [page_records[index:index + 20] for index in range(0, len(page_records), 20)]
    manifest_database_path = database_path or output_root / "data" / "history.sqlite3"
    try:
        manifest_database_path_value = str(manifest_database_path.relative_to(output_root))
    except ValueError:
        manifest_database_path_value = str(manifest_database_path)
    status_counts = {
        "normal": sum(not record.needs_review for record in records),
        "pending": sum(record.needs_review and record.reviewed_at is None for record in records),
        "reviewed": sum(record.needs_review and record.reviewed_at is not None for record in records),
    }
    return {
        "mode": mode,
        "database_path": manifest_database_path_value,
        "record_count": len(records),
        "random_record_count": random_record_count,
        "fixed_record_count": 10,
        "machine_ids": list(machine_ids),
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


def backup_history_databases(database_path: Path, backup_directory: Path) -> Path:
    """备份导入前的主库和已有月库，返回备份内的主库路径。"""
    backup_directory.mkdir(parents=True, exist_ok=False)
    for source_path in [database_path, *CycleRecordRepo(database_path).list_month_databases()]:
        # 保留主库和月库的相对位置。
        backup_path = backup_directory / source_path.relative_to(database_path.parent)
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(source_path)) as source, closing(sqlite3.connect(backup_path)) as destination:
            source.backup(destination)
    return backup_directory / database_path.name


def generate_history_fixture(
    output_root: Path,
    mode: str = "basic",
    force: bool = False,
    database_path: Path | None = None,
    evidence_root: Path | None = None,
) -> dict[str, object]:
    """生成 OCR 历史模拟记录并写入指定数据库。

    Args:
        output_root: 独立测试输出目录。
        mode: basic 生成 410 条记录，stress 生成 3410 条记录。
        force: 是否覆盖本脚本已生成的独立文件，仅适用于独立测试数据库。
        database_path: 可选业务数据库路径，提供后直接写入该数据库。
        evidence_root: 可选证据目录，省略时使用输出目录下的 evidence。

    Returns:
        dict[str, object]: 数据库、配置、备份和清单路径及记录数量。
    """
    output_root = output_root.resolve()
    use_business_database = database_path is not None
    database_path = (database_path or output_root / "data" / "history.sqlite3").resolve()
    repository = CycleRecordRepo(database_path)
    manifest_path = output_root / "expected_results.json"
    if use_business_database:
        config_path = PROJECT_DIRECTORY / "config" / "config.yaml"
    else:
        config_path = output_root / "config" / "config.yaml"

    # 清理本脚本上一次生成的独立文件。
    if use_business_database and force:
        raise ValueError("业务数据库模式不能使用 --force，请先确认后手动清理数据库。")
    if database_path.exists() and not force and not use_business_database:
        raise FileExistsError(f"测试数据库已存在，请先清理或使用 --force：{database_path}")
    if force and not use_business_database:
        for database_file in (
            database_path,
            Path(f"{database_path}-wal"),
            Path(f"{database_path}-shm"),
        ):
            database_file.unlink(missing_ok=True)
        shutil.rmtree(repository.month_directory, ignore_errors=True)
        manifest_path.unlink(missing_ok=True)
        config_path.unlink(missing_ok=True)
        shutil.rmtree(output_root / "evidence", ignore_errors=True)

    output_root.mkdir(parents=True, exist_ok=True)
    database_path.parent.mkdir(parents=True, exist_ok=True)
    evidence_root = (evidence_root or output_root / "evidence").resolve()
    evidence_root.mkdir(parents=True, exist_ok=True)

    # 通过 SQLite 在线备份保存业务数据库当前内容。
    backup_path = None
    if use_business_database and database_path.exists():
        backup_time = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        backup_path = backup_history_databases(database_path, output_root / f"before-import-{backup_time}")

    # 准备独立配置或使用现有业务配置。
    if not use_business_database:
        write_test_config(output_root)

    # 新增测试机器显式使用同一份 YAML 中的两台相机设置。
    camera_region = load_default_camera_region(config_path.parent)
    motion_band = load_default_motion_band(config_path.parent)
    _, frequency_region, frequency_exposure = load_frequency_camera_defaults(config_path.parent)

    random_record_count = 400 if mode == "basic" else 3400
    random_generator = random.Random(RANDOM_SEED)

    # 复用现有方法初始化表结构和触发器。
    initialize_database_schema(
        database_path,
        default_motion_band=motion_band,
        default_frequency_region=frequency_region,
        default_frequency_exposure=frequency_exposure,
    )

    # 先按各周期的本地完成时间分组，准备本批写入的月库。
    templates = build_production_records(random_record_count, evidence_root, random_generator)
    templates.extend(build_fixed_records(evidence_root))
    records_by_month = {}
    for record in templates:
        month = get_local_finish_date(record.finish_time).strftime("%Y-%m")
        records_by_month.setdefault(month, []).append(record)

    # 在主库事务开始前，每个月只创建或校验一次。
    month_batches = {
        repository.ensure_month_database(batch[0].finish_time): batch for batch in records_by_month.values()
    }

    # 在同一事务中补齐机台并写入各月记录，重复导入时整批回滚。
    records = []
    with closing(sqlite3.connect(database_path, timeout=3)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        machine_ids = write_machines(connection, camera_region, motion_band, frequency_region, frequency_exposure)
        for index, (month_path, batch) in enumerate(month_batches.items()):
            month_alias = f"month_{index}"
            connection.execute("ATTACH DATABASE ? AS " + month_alias, (str(month_path),))

            # 使用实际机台编号生成该月的记录和证据目录。
            month_records = []
            for record in batch:
                machine_id = machine_ids[int(record.machine_id) - 1]
                day_directory = Path(record.evidence_directory).parent.parent
                evidence_directory = str(day_directory / machine_id / record.cycle_id)
                month_records.append(replace(record, machine_id=machine_id, evidence_directory=evidence_directory))

            # 批量插入本月模拟数据。
            insert_records(connection, month_records, month_alias)
            records.extend(month_records)

    # 汇总所有月份的记录数量。
    total_record_count = 0
    for month_path in repository.list_month_databases():
        with closing(sqlite3.connect(month_path)) as connection:
            total_record_count += connection.execute("SELECT COUNT(*) FROM cycle_records").fetchone()[0]

    # 创建固定记录的空证据目录。
    for record in records:
        if record.cycle_id.startswith("T"):
            Path(record.evidence_directory).mkdir(parents=True, exist_ok=True)

    # 保存机器可读取的预期查询结果。
    manifest = build_manifest(
        output_root,
        mode,
        records,
        400 if mode == "basic" else 3400,
        database_path,
        machine_ids,
    )
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "output_root": str(output_root),
        "database_path": str(database_path),
        "config_path": str(config_path),
        "manifest_path": str(manifest_path),
        "backup_path": str(backup_path) if backup_path else None,
        "record_count": len(records),
        "total_record_count": total_record_count,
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
    argument_parser.add_argument("--production", action="store_true", help="直接写入开发阶段业务数据库")
    return argument_parser.parse_args()


def main() -> None:
    """串联参数解析、数据生成或测试目录清理并输出结果。"""
    arguments = parse_arguments()
    if arguments.clean:
        if arguments.production:
            raise ValueError("业务数据库模式不能使用 --clean，请保留业务数据库并按需手动清理记录。")
        clean_history_fixture(arguments.output_root)
        print(f"已清理：{arguments.output_root.resolve()}")
        return
    if arguments.production:
        config = load_config(PROJECT_DIRECTORY / "config")
        output_root = arguments.output_root
        if output_root == DEFAULT_OUTPUT_ROOT:
            output_root = DEFAULT_PRODUCTION_OUTPUT_ROOT
        result = generate_history_fixture(
            output_root,
            arguments.mode,
            arguments.force,
            config.database_path,
            config.evidence_directory,
        )
    else:
        result = generate_history_fixture(arguments.output_root, arguments.mode, arguments.force)
    print(f"模式：{result['mode']}")
    print(f"记录数：{result['record_count']}")
    print(f"数据库总记录数：{result['total_record_count']}")
    print(f"测试目录：{result['output_root']}")
    print(f"数据库：{result['database_path']}")
    print(f"配置：{result['config_path']}")
    print(f"预期清单：{result['manifest_path']}")
    if result["backup_path"]:
        print(f"导入前备份：{result['backup_path']}")


if __name__ == "__main__":
    main()
