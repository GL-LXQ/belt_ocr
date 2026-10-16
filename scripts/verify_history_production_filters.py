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

from scripts.generate_ocr_history_data import build_fixed_records, insert_records
from src.config_util import load_config
from src.repo.cycle_record_repo import CycleRecordRepo
from src.service.cycle_record_service import CycleRecordService


def matches_record(record: dict, parameters: dict) -> bool:
    """从原始文字和业务字段独立计算周期是否符合查询条件。"""
    # 按人工最终文字选择参与匹配的完整文字行。
    stored_lines = record["reviewed_lines"]
    if stored_lines is None:
        stored_lines = record["recognized_lines"]
    lines = ["".join(line.split()).upper() for line in json.loads(stored_lines)]

    # 将主条件和附加条件逐项匹配到同一周期的完整文字行。
    conditions = [(parameters["text_length"], parameters["text_query"])]
    conditions.extend(
        (condition["length"], condition["text"])
        for condition in parameters.get("additional_text_conditions", [])
    )
    for length, query in conditions:
        candidates = [
            line for line in lines
            if (len(line) > 8 if length == "long" else len(line) == int(length))
        ]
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


def verify_history_filters() -> None:
    """串联数据检查、最小补充、实际服务查询和报告输出。"""
    # 读取正式配置并建立本次验证的输出目录。
    config = load_config(PROJECT_DIRECTORY / "config")
    output_directory = PROJECT_DIRECTORY / "runtime" / "history-filter-verification"
    output_directory.mkdir(parents=True, exist_ok=True)
    repository = CycleRecordRepo(config.database_path)
    service = CycleRecordService(repository)

    # 保存原始周期和数据库结构快照。
    with closing(sqlite3.connect(config.database_path)) as connection:
        connection.row_factory = sqlite3.Row
        original_records = [dict(row) for row in connection.execute(
            "SELECT * FROM cycle_records ORDER BY cycle_id"
        )]
        original_schema = connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()

    # 查找同时具备多个八位和三位文字的现有周期。
    multiple_records = []
    for record in original_records:
        lines = json.loads(record["reviewed_lines"] or record["recognized_lines"])
        if sum(len(line) == 8 for line in lines) > 1:
            if sum(len(line) == 3 for line in lines) > 1:
                multiple_records.append(record["cycle_id"])
    added_cycles = []
    backup_path = None
    if not multiple_records:
        import msvcrt

        # 持有监测使用的独占锁，确认监测停止并阻止写入期间启动。
        with config.database_path.with_suffix(".lock").open("r+b") as lock_file:
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            try:
                # 使用 SQLite 在线备份接口保存整个原业务库。
                timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
                backup_path = output_directory / f"before-{timestamp}.sqlite3"
                with closing(sqlite3.connect(config.database_path)) as source:
                    with closing(sqlite3.connect(backup_path)) as destination:
                        source.backup(destination)
                        assert destination.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

                # 复用固定数据模板，仅增加多行命中这一项对照。
                template = build_fixed_records(config.evidence_directory)[0]
                cycle_id = "SIM_FILTER_MULTI_20261016"
                supplement = replace(
                    template,
                    cycle_id=cycle_id,
                    recognized_lines=template.recognized_lines + ("2926214D", "834"),
                    measurement_frequencies=(),
                    evidence_directory=str(config.evidence_directory / cycle_id),
                )
                with closing(sqlite3.connect(config.database_path)) as connection:
                    # 将本次连接的 SQLite 临时处理保存在内存中。
                    connection.execute("PRAGMA temp_store=MEMORY")
                    with connection:
                        connection.execute("BEGIN IMMEDIATE")
                        insert_records(connection, [supplement])
                added_cycles.append(cycle_id)
            finally:
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)

    # 重新读取周期并核对原始记录和数据库结构未发生变化。
    with closing(sqlite3.connect(config.database_path)) as connection:
        connection.row_factory = sqlite3.Row
        records = [dict(row) for row in connection.execute(
            "SELECT * FROM cycle_records ORDER BY cycle_id"
        )]
        current_records = {record["cycle_id"]: record for record in records}
        assert all(current_records[record["cycle_id"]] == record for record in original_records)
        assert original_schema == connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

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
                machine_id="3", review_status="reviewed",
                start_date=target_date, end_date=target_date,
            )

        # 根据原始业务字段生成完整预期集合，不使用查询索引计算预期。
        expected_records = [record for record in records if matches_record(record, parameters)]
        expected_records.sort(
            key=lambda record: (record["finish_time"], record["cycle_id"]), reverse=True
        )
        expected_cycles = [record["cycle_id"] for record in expected_records]
        excluded_cycles = sorted(set(current_records) - set(expected_cycles))

        # 调用真实服务并逐页检查顺序、总数、重复和越界空页。
        page_size = 1 if name == "分页每页一条" else 100
        actual_cycles = []
        pages = []
        page_count = max(1, (len(expected_cycles) + page_size - 1) // page_size)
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
