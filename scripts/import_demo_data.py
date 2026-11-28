"""为源码版 BeltVision 离线导入一套可交互的机台、周期、证据与异常样例。"""

import argparse
import os
import re
import sqlite3
import sys
from contextlib import ExitStack, closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

PROJECT_DIRECTORY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIRECTORY))

from scripts.demo_dataset import ASSET_DIRECTORY, read_belt_images, write_cycles, write_events
from src.config_util import load_config
from src.database import Database
from src.exceptions import AppError, HardwareOwnershipError
from src.repo.cycle_record_repo import CycleRecordRepo
from src.runtime.hardware_lock import HardwareOwnershipLock


def select_configuration() -> Path:
    """沿用桌面配置入口；为显式指定的全新目录准备自包含的默认配置。"""
    override = os.environ.get("BELTVISION_CONFIG_DIR")
    if override is None:
        return PROJECT_DIRECTORY / "config"
    directory = Path(override)
    if not directory.is_absolute():
        raise ValueError("BELTVISION_CONFIG_DIR 必须使用绝对路径。")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "config.yaml"
    if not path.is_file():
        if any(directory.iterdir()):
            raise ValueError(f"配置目录非空且缺少 config.yaml：{directory}")
        config = yaml.safe_load((PROJECT_DIRECTORY / "config" / "config.yaml").read_text(encoding="utf-8"))
        config["application"].update(database_path="database/beltvision.sqlite3", evidence_directory="evidence")
        with path.open("x", encoding="utf-8") as output:
            yaml.safe_dump(config, output, allow_unicode=True, sort_keys=False)
    return directory


def contains_business_data(database_path: Path) -> bool:
    """只读检查主库全部业务表，软删除记录和旧业务表也触发覆盖保护。"""
    if not database_path.exists():
        return False
    if not database_path.is_file():
        raise ValueError(f"主库目标不是文件：{database_path}")
    with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as connection:
        tables = connection.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*'")
        for (name,) in tables:
            table = '"' + name.replace('"', '""') + '"'
            if connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                return True
    return False


def undo_log_append(path: Path, offset: int, addition: bytes) -> None:
    """发布失败时仅撤回自己的追加，其他写入方已追加内容时保留现场。"""
    with path.open("r+b") as log_file:
        log_file.seek(offset)
        if addition.startswith(log_file.read(len(addition) + 1)):
            log_file.truncate(offset)


def publish_files(changes: list[tuple[Path, Path | None, Path]], log: Path,
                  additions: dict[Path, list[bytes]]) -> None:
    """按卷交换暂存产物并向已有日志追加，发布失败时逆序还原。

    Args:
        changes: 最终路径、待发布路径（空值代表移除旧文件）、同卷暂存目录。
        log: 正式日志根目录。
        additions: 按相对路径分组的待追加日志行。
    """
    with ExitStack() as rollback:
        for index, (target, staged, work) in enumerate(changes):
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() or target.is_symlink():
                backup = work / "previous" / str(index)
                backup.parent.mkdir(exist_ok=True)
                target.replace(backup)
                rollback.callback(backup.replace, target)
            if staged is not None:
                staged.replace(target)
                rollback.callback(target.replace, staged)

        # 默认日志始终以追加模式打开；同一时刻重试也不会重复写同一条定位行。
        for relative, lines in additions.items():
            target = log / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("a+b") as stream:
                stream.seek(0)
                existing = set(lines).intersection(stream)
                block = b"".join(line for line in lines if line not in existing)
                if not block:
                    continue
                offset = stream.seek(0, os.SEEK_END)
                if offset:
                    stream.seek(-1, os.SEEK_END)
                    if stream.read(1) != b"\n":
                        block = b"\n" + block
                rollback.callback(undo_log_append, target, offset, block)
                stream.write(block)
        rollback.pop_all()


def import_demo(*, reset: bool = False, image_directory: Path | None = None,
                now: datetime | None = None) -> dict:
    """向当前配置发布离线演示数据。

    Args:
        reset: 显式重建所配置的业务库、月库和证据，保留其他日志。
        image_directory: 自选全幅或已裁 ROI 的证据图目录，默认使用随仓素材。
        now: 用于复现边界测试的导入时刻，默认取当前时刻。

    Returns:
        正式文件位置、周期数、异常数及可操作样例编号。
    """
    # 与正式监测和机器配置写入共用系统级排他锁。
    with HardwareOwnershipLock(), ExitStack() as work:
        directory = select_configuration()
        config = load_config(directory)
        main = config.database_path.resolve()
        evidence = config.evidence_directory.resolve()
        target_repository = CycleRecordRepo(main)
        months = target_repository.month_directory
        isolated = "BELTVISION_CONFIG_DIR" in os.environ
        log_path = (directory if isolated else PROJECT_DIRECTORY) / "log"
        log = log_path.resolve()
        isolated_reset = isolated and reset
        source = (image_directory or ASSET_DIRECTORY).resolve()

        # 重置只可操作彼此独立的业务目标，禁止用证据根覆盖配置、源码或素材。
        protected = (directory.resolve(), PROJECT_DIRECTORY, source, main, log)
        if (any(path.is_relative_to(evidence) or path.is_relative_to(months) for path in protected)
                or evidence.is_relative_to(months) or months.is_relative_to(evidence)):
            raise ValueError("配置的证据目录、月库目录与其他目标重叠，无法独立重建。")
        if isolated_reset and (log_path.is_symlink() or log_path.is_junction()
                               or any(path.is_relative_to(log) for path in (main, evidence, months, source, directory))
                               or log == (PROJECT_DIRECTORY / "log").resolve()):
            raise ValueError("隔离日志目录不是独立目录，不能重置。")
        month_files = [
            path for path in target_repository.list_month_entries()
            if re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])\.sqlite3(?:-wal|-shm|-journal)?", path.name)
        ]
        has_data = contains_business_data(main)
        if not reset and (has_data or month_files or (evidence.exists() and any(evidence.iterdir()))):
            raise ValueError(f"目标已有业务数据、月库或证据。请使用新的 BELTVISION_CONFIG_DIR，"
                             f"或确认后加 --reset 重建。主库 {main}，证据 {evidence}")

        # 在目标所在卷构建完整材料，月库记录从一开始就保存最终的绝对证据路径。
        images = read_belt_images(source, directory)
        instant = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        for parent in (main.parent, evidence.parent, log.parent):
            parent.mkdir(parents=True, exist_ok=True)
        db_work = Path(work.enter_context(TemporaryDirectory(dir=main.parent, prefix=".demo-db-")))
        image_work = Path(work.enter_context(TemporaryDirectory(dir=evidence.parent, prefix=".demo-images-")))
        staged_main = db_work / "main.sqlite3"
        staged_evidence = image_work / "evidence"
        database = Database(replace(config, database_path=staged_main))
        count, samples = write_cycles(database, directory, staged_evidence, evidence, images, instant)
        event_count, logs = write_events(database, instant)

        # 只交换正式月库及其 SQLite 附属文件，不涉及同目录中的其他文件。
        new_months = {months / path.name: path for path in database.cycle_record_repo.list_month_databases()}
        obsolete = set(month_files) - new_months.keys()
        obsolete.update(path for suffix in ("-wal", "-shm", "-journal") if (path := Path(str(main) + suffix)).exists())
        changes = [(path, None, db_work) for path in sorted(obsolete)]
        changes += [(target, staged, db_work) for target, staged in new_months.items()]
        changes.append((evidence, staged_evidence, image_work))
        if isolated_reset:
            log_work = Path(work.enter_context(TemporaryDirectory(dir=log.parent, prefix=".demo-logs-")))
            staged_log = log_work / "log"
            for relative, lines in logs.items():
                path = staged_log / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"".join(lines))
            changes.append((log, staged_log, log_work))
            logs = {}
        changes.append((main, staged_main, db_work))
        publish_files(changes, log, logs)

    return {
        "database": main, "evidence": evidence, "logs": log, "months": sorted(path.stem for path in new_months),
        "cycles": count, "events": event_count, "samples": samples,
    }


def main() -> None:
    """处理离线导入参数并报告实际产物位置。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reset", action="store_true", help="重建主库、月库和证据；显式隔离配置同时重建其 log 目录")
    parser.add_argument("--images", type=Path, metavar="DIR", help="使用外部 JPG、BMP 或 PNG 证据素材目录")
    args = parser.parse_args()
    try:
        result = import_demo(reset=args.reset, image_directory=args.images)
    except (ValueError, OSError, sqlite3.Error, AppError, HardwareOwnershipError) as error:
        parser.exit(1, f"导入未完成：{error}\n")
    print(f"已导入 3 台启用机、1 台停用机、1 台退役机的 {result['cycles']} 条检测和 {result['events']} 条异常。")
    print(f"主库 {result['database']}\n月库 {', '.join(result['months'])}\n证据 {result['evidence']}\n日志 {result['logs']}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    main()
