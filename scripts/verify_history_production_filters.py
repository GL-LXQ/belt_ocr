"""检查真实业务库的历史组合筛选并输出逐项验证结果。"""

import json
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

PROJECT_DIRECTORY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIRECTORY))

from scripts.generate_ocr_history_data import backup_history_databases, build_fixed_records, insert_records
from src.config_util import load_config
from src.database import Database
from src.repo.cycle_record_repo import CycleRecordRepo
from src.service.cycle_record_service import CycleRecordService


def read_categorized_lines(record: dict) -> list[tuple[str | None, str]]:
    """读取实际参与查询的文字及其类别。"""
    # 人工结果以保存的类别为准，旧纯文字没有类别。
    if record["reviewed_lines"] is not None:
        items = json.loads(record["reviewed_lines"])
        return [(item["category"], item["text"]) if isinstance(item, dict) else (None, item) for item in items]

    # OCR 原值按终选位数对应到各栏。
    lines = []
    for text in json.loads(record["recognized_lines"]):
        length = len(text)
        category = "long" if length > 8 else str(length) if length in (8, 3, 2) else None
        lines.append((category, text))
    return lines


def matches_record(record: dict, parameters: dict) -> bool:
    """从原始文字和业务字段独立计算周期是否符合查询条件。"""
    lines = read_categorized_lines(record)

    # 将主条件和附加条件逐项匹配到同一周期的完整文字行。
    conditions = [(parameters["text_length"], parameters["text_query"])]
    conditions.extend(
        (condition["length"], condition["text"])
        for condition in parameters.get("additional_text_conditions", [])
    )
    for length, query in conditions:
        candidates = [text for category, text in lines if category == str(length)]
        if parameters["text_match_mode"] == "exact":
            matched = query in candidates
        else:
            matched = any(query in line for line in candidates)
        if not matched:
            return False

    # 独立检查机器和复核状态。
    if "machine_id" in parameters:
        if record["machine_id"] != parameters["machine_id"]:
            return False
    status = "normal"
    if record["needs_review"]:
        status = "reviewed" if record["reviewed_at"] else "pending"
    if parameters.get("review_status", status) != status:
        return False

    # 按服务所在系统的本地日期检查日期范围。
    finish_date = datetime.fromisoformat(record["finish_time"]).astimezone().date()
    if finish_date < parameters.get("start_date", date.min):
        return False
    return finish_date <= parameters.get("end_date", date.max)


def read_history_snapshot(repository: CycleRecordRepo) -> tuple[list[dict], dict]:
    """读取各月的记录与结构，供筛选结果逐项对照。"""
    records = []
    schemas = {}
    for month_path in repository.list_month_databases():
        with repository.open_month_database(month_path) as connection:
            connection.row_factory = sqlite3.Row
            records.extend(dict(row) for row in connection.execute("SELECT * FROM cycle_records ORDER BY cycle_id"))
            schema_query = "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
            schemas[month_path] = connection.execute(schema_query).fetchall()
            assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    return (
        records,
        schemas,
    )


def verify_history_filters() -> None:
    """串联数据检查、最小补充、实际服务查询和报告输出。"""
    # 读取正式配置并建立本次验证的输出目录。
    config = load_config(PROJECT_DIRECTORY / "config")
    output_directory = PROJECT_DIRECTORY / "runtime" / "history-filter-verification"
    output_directory.mkdir(parents=True, exist_ok=True)
    repository = CycleRecordRepo(config.database_path)
    service = CycleRecordService(repository)

    # 保存原始周期和数据库结构快照。
    original_records, original_schema = read_history_snapshot(repository)

    # 查找同时具备多个八位和三位文字的现有周期。
    multiple_records = []
    for record in original_records:
        categories = [category for category, text in read_categorized_lines(record)]
        if categories.count("8") > 1 and categories.count("3") > 1:
            multiple_records.append(record["cycle_id"])
    added_cycles = []
    backup_path = None
    if not multiple_records:
        # 使用监测进程的实例锁，备份主库和已有月库。
        database = Database(config)
        try:
            database.initialize_runtime_database()
            timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            backup_path = backup_history_databases(config.database_path, output_directory / f"before-{timestamp}")

            # 从固定记录生成同一机台的多行文字对照。
            template = build_fixed_records(config.evidence_directory)[0]
            original = next(record for record in original_records if record["cycle_id"] == template.cycle_id)
            cycle_id = "SIM_FILTER_MULTI_20261016"
            supplement = replace(
                template,
                cycle_id=cycle_id,
                machine_id=original["machine_id"],
                recognized_lines=template.recognized_lines + ("2926214D", "834"),
                measurement_frequencies=(),
                evidence_directory=str(Path(original["evidence_directory"]).with_name(cycle_id)),
            )

            # 只向补充记录所属的月份写入。
            month_path = repository.ensure_month_database(supplement.finish_time)
            with closing(sqlite3.connect(config.database_path)) as connection, connection:
                connection.execute("ATTACH DATABASE ? AS target_month", (str(month_path),))
                connection.execute("PRAGMA temp_store=MEMORY")
                connection.execute("BEGIN IMMEDIATE")
                insert_records(connection, [supplement], "target_month")
            added_cycles.append(cycle_id)
        finally:
            database.close()

    # 重新读取周期并核对原始记录和数据库结构未发生变化。
    records, schemas = read_history_snapshot(repository)
    current_records = {record["cycle_id"]: record for record in records}
    assert all(current_records[record["cycle_id"]] == record for record in original_records)
    assert all(schemas[path] == schema for path, schema in original_schema.items())

    # 定义生产场景的查询条件，附加条件沿用现有接口字段。
    scenarios = [
        ("完整八位精确", "2926214C", 8, "exact", []),
        ("部分八位包含", "2926", 8, "contains", []),
        ("长批次跨机器", "BATCH20261016", "long", "exact", []),
        ("八位三位长文本", "2926214C", 8, "exact", [("3", "832"), ("long", "BATCH20261016")]),
        ("八位三位两位", "2926214C", 8, "exact", [("3", "832"), ("2", "14")]),
        ("同周期多行命中", "292", 8, "contains", [("3", "83")]),
        ("不同周期不可拼接", "2926214D", 8, "exact", [("long", "BATCH20261017")]),
        ("两位必须独立成行", "2926214C", 8, "exact", [("2", "14")]),
        ("缺少三位不能命中", "2926214C", 8, "exact", [("3", "832")]),
        ("复核新八位", "2926214C", 8, "exact", []),
        ("复核旧八位", "2926214D", 8, "exact", []),
        ("复核新三位", "834", 3, "exact", []),
        ("复核旧三位", "832", 3, "exact", []),
        ("机器日期复核组合", "2926214C", 8, "exact", [("3", "832")]),
        ("分页每页一条", "2926214C", 8, "exact", [("3", "832"), ("long", "BATCH20261016")]),
        ("删除长文本条件", "2926214C", 8, "exact", [("3", "832")]),
        ("整行相等不匹配部分", "2926", 8, "exact", []),
    ]
    results = []
    for name, query, length, mode, additional in scenarios:
        parameters = {
            "text_query": query,
            "text_length": length,
            "text_match_mode": mode,
            "additional_text_conditions": [
                {"length": category, "text": text} for category, text in additional
            ],
        }
        if name == "机器日期复核组合":
            target_date = datetime.fromisoformat(
                current_records["T07"]["finish_time"]
            ).astimezone().date()
            parameters.update(
                machine_id=current_records["T07"]["machine_id"], review_status="reviewed",
                start_date=target_date, end_date=target_date,
            )

        # 根据原始业务字段生成完整预期集合，不使用查询索引计算预期。
        expected_records = [record for record in records if matches_record(record, parameters)]
        expected_records.sort(
            key=lambda record: (record["finish_time"], record["cycle_id"]), reverse=True
        )
        expected_capped = len(expected_records) >= service.max_total_count
        expected_cycles = [record["cycle_id"] for record in expected_records[:service.max_total_count]]
        excluded_cycles = sorted(set(current_records) - set(expected_cycles))

        # 调用真实服务并逐页检查顺序、总数、重复和越界空页。
        page_size = 1 if name == "分页每页一条" else 100
        page_count = max(1, (len(expected_cycles) + page_size - 1) // page_size)
        actual_cycles = []
        pages = []
        for page_number in range(1, page_count + 2):
            response = service.list_records(
                **parameters, page=page_number, page_size=page_size
            )
            page_cycles = [record["cycle_id"] for record in response["records"]]
            offset = (page_number - 1) * page_size
            pages.append({
                "page": page_number,
                "cycles": page_cycles,
                "total": response["total"],
                "passed": page_cycles == expected_cycles[offset:offset + page_size]
                and response["total"] == len(expected_cycles)
                and response["total_capped"] == expected_capped
                and response["total_pages"] == page_count,
            })
            actual_cycles.extend(page_cycles)
        results.append({
            "scenario": name,
            "parameters": {**parameters, "page_size": page_size},
            "expected_cycles": expected_cycles,
            "excluded_cycles": excluded_cycles,
            "actual_cycles": actual_cycles,
            "total": pages[0]["total"],
            "pages": pages,
            "passed": all(page["passed"] for page in pages)
            and len(actual_cycles) == len(set(actual_cycles)),
        })

    # 输出可复现参数、完整排除集合以及各页实际结果。
    report = {
        "database_path": str(config.database_path),
        "before_count": len(original_records),
        "after_count": len(records),
        "added_cycles": added_cycles,
        "backup_path": str(backup_path) if backup_path else None,
        "local_timezone": str(datetime.now().astimezone().tzinfo),
        "original_records_unchanged": True,
        "schema_unchanged": True,
        "results": results,
        "passed": all(result["passed"] for result in results),
    }
    report_path = output_directory / "results.json"
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    for result in results:
        print(result["scenario"], result["actual_cycles"], result["total"], result["passed"])
    print(report_path)
    assert report["passed"], "存在查询结果与预期不一致，详见 results.json"


if __name__ == "__main__":
    verify_history_filters()
