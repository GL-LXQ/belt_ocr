"""按本地完成月份封存周期台账和证据图片。"""

from collections.abc import Iterable
from contextlib import closing
import csv
from datetime import date, datetime
import errno
import json
import logging
import os
from pathlib import Path, PureWindowsPath
import shutil
import sqlite3
import stat

from src.config_util import AppConfig
from src.evidence_storage import FREQUENCY_IMAGE_PATH
from src.repo.archive_repo import ArchiveRepo
from src.repo.sqlite_config import DATABASE_WRITE_LOCK


logger = logging.getLogger(__name__)
CSV_COLUMNS = (
    "周期编号", "机器编号", "机器名称", "开始时间", "完成时间", "最终文字", "原始识别文字",
    "人工复核文字", "最终频率(Hz)", "原始频率(Hz)", "人工复核频率(Hz)",
    "状态", "复核原因", "复核时间", "皮带图片相对路径", "频率图片相对路径",
)
LEGACY_CSV_COLUMNS = tuple(column for column in CSV_COLUMNS if column not in ("原始频率(Hz)", "人工复核频率(Hz)"))


def get_retention_start(today: date, months: int) -> date:
    """返回当前月向前推指定整月数后的月初。"""
    year, month_index = divmod(today.year * 12 + today.month - 1 - months, 12)
    return date(year, month_index + 1, 1) if year >= 1 else date.min


def build_csv_row(record: sqlite3.Row, image_path: str, frequency_image_path: str) -> dict:
    """按列名整理一条周期记录的归档内容。

    Args:
        record: 含机器名称及复核字段的数据库记录。
        image_path: 月份目录内的图片路径，原图缺失时为空。
        frequency_image_path: 月份目录内的表屏截图路径，没有截图时为空。

    Returns:
        由台账表头选择输出的字段。
    """
    # 旧版复核存文字列表，新版存带类别的文字对象。
    original = "\n".join(json.loads(record["recognized_lines"]))
    reviewed_items = json.loads(record["reviewed_lines"]) if record["reviewed_lines"] is not None else []
    reviewed = "\n".join(item["text"] if isinstance(item, dict) else item for item in reviewed_items)

    # 存在人工文字修订时按人工结果输出，未改动文字时沿用原始识别文字。
    reviewed_at = record["reviewed_at"]
    final_text = reviewed if record["reviewed_lines"] is not None else original
    status = "已复核" if reviewed_at else "待复核" if record["needs_review"] else "正常"

    # 时间按本机时区显示到秒。
    def format_time(value: str | None) -> str:
        return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M:%S") if value else ""

    return {
        "周期编号": record["cycle_id"],
        "机器编号": record["machine_id"],
        "机器名称": record["machine_name"],
        "开始时间": format_time(record["start_time"]),
        "完成时间": format_time(record["finish_time"]),
        "最终文字": final_text,
        "原始识别文字": original,
        "人工复核文字": reviewed,
        "最终频率(Hz)": record["final_frequency_hz"],
        "原始频率(Hz)": record["original_frequency_hz"],
        "人工复核频率(Hz)": record["reviewed_frequency_hz"],
        "状态": status,
        "复核原因": record["review_reason"],
        "复核时间": format_time(reviewed_at),
        "皮带图片相对路径": image_path,
        "频率图片相对路径": frequency_image_path,
    }


def sync_directory_entries(directories: Iterable[Path], archive_root: Path) -> None:
    """在支持目录同步的平台落盘本批新增或改名的目录项。"""
    if os.name == "nt":
        return

    # 从下往上同步共享的父目录，每批每层只同步一次。
    parents = {archive_root.parent}
    for directory in directories:
        while directory.is_relative_to(archive_root) and directory not in parents:
            parents.add(directory)
            directory = directory.parent
    for parent in sorted(parents, key=lambda path: len(path.parts), reverse=True):
        descriptor = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def copy_evidence_across_volumes(source: Path | None, destination: Path, staging: Path, archive_root: Path) -> None:
    """跨盘复制完整目录，再清理原目录并发布图片。

    Args:
        source: 已核对的原证据目录，恢复已删除的源目录时为空。
        destination: 最终归档目录。
        staging: 该周期在目标盘的临时目录。
        archive_root: 归档根目录。

    Returns:
        成功后目标目录包含全部图片，中断时完整副本留待重试。
    """
    # 复制中的文件和完整副本分别存放。
    copying = staging / "copying"
    ready = staging / "ready"
    if not ready.is_dir():
        if source is None:
            raise FileNotFoundError("未找到原图或完整跨盘副本。")
        staging.mkdir(exist_ok=True)
        if copying.exists():
            shutil.rmtree(copying)

        # 同步每张图片后才将整份副本标记为就绪。
        def copy_image(source_file, target_file):
            shutil.copyfile(source_file, target_file)
            with open(target_file, "rb+") as image:
                os.fsync(image.fileno())
            shutil.copystat(source_file, target_file)
            return target_file

        # 跳过表屏目录或文件的链接，避免跨盘复制时读到证据目录外。
        frequency_path = source / FREQUENCY_IMAGE_PATH

        def ignore_frequency_links(directory, names):
            source_directory = Path(directory)
            for path in (frequency_path.parent, frequency_path):
                if path.parent == source_directory and path.name in names and (path.is_symlink() or path.is_junction()):
                    return (path.name,)
            return ()

        shutil.copytree(source, copying, copy_function=copy_image, ignore=ignore_frequency_links)
        sync_directory_entries((Path(path) for path, _, _ in os.walk(copying)), archive_root)
        copying.rename(ready)

    # 源目录清理失败时保留就绪副本，重试时接着清理。
    sync_directory_entries([staging], archive_root)
    if source is not None:
        shutil.rmtree(source)
    ready.rename(destination)
    staging.rmdir()


def move_evidence_directory(
    record: sqlite3.Row,
    day: str,
    month_directory: Path,
    evidence_root: Path,
) -> tuple[str, int]:
    """移动周期原图，并向上移除证据根目录内的空文件夹。

    Args:
        record: 包含原图目录、机器和周期编号的记录。
        day: 本地完成日的两位日号。
        month_directory: 本地完成月份的归档目录。
        evidence_root: 配置的活跃证据根目录。

    Returns:
        图片相对路径和本次实际移动的目录数。
    """
    # 周期和机器编号各占一层目录。
    for name in (record["machine_id"], record["cycle_id"]):
        if name in ("", ".", "..") or PureWindowsPath(name).name != name:
            raise OSError(f"编号不能用作图片目录名：{name}")
    relative = Path("evidence", day, record["machine_id"], record["cycle_id"])
    destination = month_directory / relative
    staging = destination.with_name(f".{destination.name}.moving")
    if destination.resolve() != destination or staging.resolve() != staging:
        raise OSError("归档图片路径包含目录链接。")

    # 区分缺图、重复执行及仍在跨盘复制的周期。
    source = Path(record["evidence_directory"])
    try:
        source_mode = source.stat().st_mode if record["evidence_directory"] else None
    except FileNotFoundError:
        source_mode = None
    if source_mode is None and not staging.exists() and not destination.is_dir():
        return (
            "",
            0,
        )

    # 只移动证据根目录下实际保存的周期文件夹。
    if source_mode is not None:
        if not stat.S_ISDIR(source_mode) or source.resolve() != source or evidence_root not in source.parents:
            raise OSError(f"原图路径不是证据目录内的独立文件夹：{source}")
        if destination.exists():
            raise FileExistsError(f"原图和归档图片目录同时存在：{destination}")

    # 同盘直接改名，跨盘使用可恢复的完整副本。
    moved = 0
    if destination.is_dir():
        # 图片已发布时只需移除上次中断留下的空临时目录。
        if staging.is_dir():
            staging.rmdir()
    elif staging.exists():
        copy_source = source if source_mode is not None else None
        copy_evidence_across_volumes(copy_source, destination, staging, month_directory.parent)
        moved = 1
    elif source_mode is not None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            source.rename(destination)
        except OSError as error:
            if error.errno != errno.EXDEV:
                raise
            copy_evidence_across_volumes(source, destination, staging, month_directory.parent)
        moved = 1

    # 仅删除空父目录，保留其他周期和证据根目录。
    for parent in source.parents:
        if evidence_root not in parent.parents:
            break
        try:
            parent.rmdir()
        except FileNotFoundError:
            continue
        except OSError as error:
            if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                logger.warning("周期 %s 的原图空目录清理失败：%s", record["cycle_id"], error)
            break
    return (
        relative.as_posix(),
        moved,
    )


def recover_csv_append(connection: sqlite3.Connection) -> None:
    """撤回上次未提交批次追加的 CSV 内容。

    Args:
        connection: 归档工作线程的业务库连接。

    Returns:
        台账恢复到已提交位置后清除恢复标记。
    """
    pending = connection.execute("SELECT pending_csv, csv_offset FROM cycle_archive_state").fetchone()
    if pending["pending_csv"] is None:
        return

    # 检查恢复标记中的台账路径。
    csv_path = Path(pending["pending_csv"])
    if csv_path.resolve() != csv_path:
        raise OSError(f"待恢复的归档台账路径包含链接：{csv_path}")
    offset = pending["csv_offset"]

    # 首批未提交时移除新台账，并同步月份目录。
    if offset == 0:
        csv_path.unlink(missing_ok=True)
        if csv_path.parent.is_dir():
            sync_directory_entries([csv_path.parent], csv_path.parent.parent)
    else:
        # 后续批次只截去未提交内容，保留原有台账。
        with csv_path.open("rb+") as ledger:
            if ledger.seek(0, os.SEEK_END) < offset:
                raise OSError(f"归档台账短于已提交位置，请核对文件：{csv_path}")
            ledger.truncate(offset)
            ledger.flush()
            os.fsync(ledger.fileno())

    # 只在恢复落盘成功后清除追加位置。
    with DATABASE_WRITE_LOCK, connection:
        connection.execute("UPDATE cycle_archive_state SET pending_csv = NULL, csv_offset = NULL")


def commit_archive_batch(connection: sqlite3.Connection, month_directory: Path, image_paths: dict[str, str]) -> int:
    """同步追加本批台账，然后在统一写锁内提交周期删除。

    Args:
        connection: 当前工作线程的业务库连接。
        month_directory: 本批所属的月份目录。
        image_paths: 可归档周期编号及对应图片相对路径。

    Returns:
        本批已写入台账并移出主库的周期条数。
    """
    # 记录追加前的文件长度，断电重启后可撤回未提交的尾部。
    (month_directory / "evidence").mkdir(parents=True, exist_ok=True)
    csv_path = month_directory / "records.csv"
    if csv_path.resolve() != csv_path:
        raise OSError("归档台账路径包含链接。")
    offset = csv_path.stat().st_size if csv_path.exists() else 0

    # 追加时沿用该月台账已有的列名和顺序。
    columns = CSV_COLUMNS
    if offset:
        with csv_path.open(encoding="utf-8-sig", newline="") as ledger:
            columns = tuple(next(csv.reader(ledger), ()))
        if columns not in (CSV_COLUMNS, LEGACY_CSV_COLUMNS):
            raise ValueError(f"归档台账表头无法识别：{csv_path}")

    # 保存本批开始前的位置。
    with DATABASE_WRITE_LOCK, connection:
        connection.execute("UPDATE cycle_archive_state SET pending_csv = ?, csv_offset = ?", (str(csv_path), offset))

    # 锁定当前复核结果，新的复核不能插入写台账和删记录之间。
    with DATABASE_WRITE_LOCK, connection:
        connection.execute("BEGIN IMMEDIATE")
        records = ArchiveRepo.read_ledger_records(connection, list(image_paths))
        with csv_path.open("a", encoding="utf-8-sig", newline="") as ledger:
            writer = csv.DictWriter(ledger, fieldnames=columns, extrasaction="ignore")
            if offset == 0:
                writer.writeheader()

            # 只记录已随目录归档的普通表屏截图。
            for record in records:
                image_path = image_paths[record["cycle_id"]]
                frequency_image_path = ""
                if image_path and record["frequency_image_path"] == FREQUENCY_IMAGE_PATH:
                    relative_path = Path(image_path) / FREQUENCY_IMAGE_PATH
                    frequency_file = month_directory / relative_path
                    if (
                        not frequency_file.parent.is_symlink()
                        and not frequency_file.parent.is_junction()
                        and not frequency_file.is_symlink()
                        and frequency_file.is_file()
                    ):
                        frequency_image_path = relative_path.as_posix()
                writer.writerow(build_csv_row(record, image_path, frequency_image_path))
            ledger.flush()
            os.fsync(ledger.fileno())

        # 落盘月份目录和图片目录的名称。
        directories = {month_directory / "evidence"}
        directories.update((month_directory / path).parent for path in image_paths.values() if path)
        sync_directory_entries(directories, month_directory.parent)

        # 删除周期时由既有触发器清除文字索引和全文索引。
        connection.executemany("DELETE FROM cycle_records WHERE cycle_id = ?", ((row["cycle_id"],) for row in records))
        connection.execute("UPDATE cycle_archive_state SET pending_csv = NULL, csv_offset = NULL")
    return len(records)


class ArchiveService:
    """执行后台月度归档。"""

    def __init__(self, repository: ArchiveRepo) -> None:
        self.repository = repository

    def archive_expired_months(self, config: AppConfig, now: datetime, trigger: str) -> dict | None:
        """移动到期图片、写入月度台账、删除主库记录并保存本次摘要。

        Args:
            config: 任务受理时的配置。
            now: 本次按整月判断的本地时间。
            trigger: manual 表示操作员触发，auto 表示每日定时触发。

        Returns:
            运行摘要，定时检查没有到期记录时返回 None。
        """
        # 校验并解析本次归档使用的实际根目录。
        config.validate_archive()
        archive_root = config.archive_directory.resolve()
        evidence_root = config.evidence_directory.resolve()

        # 固定本次保留边界并初始化归档统计。
        cutoff = get_retention_start(now.date(), config.archive_retention_months)
        archived = moved = skipped = 0
        archived_months: list[str] = []
        status = "success"
        message = ""

        with closing(self.repository.connect()) as connection:
            try:
                # 先恢复上次中断的台账，再按小批归档。
                recover_csv_append(connection)
                for month, batch in self.repository.iter_expired_batches(connection, cutoff):
                    month_directory = archive_root / month
                    image_paths = {}

                    # 图片缺失仍可入账，移动失败仅跳过对应周期。
                    for record, day in batch:
                        cycle_id = record["cycle_id"]
                        try:
                            path, count = move_evidence_directory(record, day, month_directory, evidence_root)
                            image_paths[cycle_id] = path
                            moved += count
                        except OSError as error:
                            skipped += 1

                            # 自动归档的异常详情保留首个失败周期和文件错误。
                            if trigger == "auto" and skipped == 1:
                                message = f"周期 {cycle_id} 图片移动失败：{error}。"
                            logger.warning("跳过归档周期 %s，图片移动失败：%s", cycle_id, error)

                    # 台账和删除均成功后计入本次归档条数，并记录已产出月份。
                    if image_paths:
                        committed = commit_archive_batch(connection, month_directory, image_paths)
                        archived += committed
                        if committed > 0 and month not in archived_months:
                            archived_months.append(month)
            except Exception as error:
                status = "failed"
                message = f"归档中断：{error}。"
                logger.exception("月度归档中断")
                try:
                    recover_csv_append(connection)
                except (OSError, sqlite3.Error):
                    logger.exception("台账追加位置将在下次归档时重试恢复")

        # 自动空检查不覆盖上次结果，手动空检查给出明确提示。
        if status != "failed":
            status = "partial" if skipped else "success" if archived else "empty"
            if status == "empty" and trigger == "auto":
                return None
        counts = f"已归档 {archived} 条，移动图片目录 {moved} 个，失败跳过 {skipped} 条。"

        # 存在实际归档产出时附上具体目录路径，方便直接定位备份。
        location_note = ""
        if len(archived_months) == 1:
            location_note = f"归档位置：{archive_root / archived_months[0]}"
        elif len(archived_months) > 1:
            location_note = f"归档位置：{archive_root}（{'、'.join(archived_months)}）"

        summary = {
            "executed_at": now.astimezone().isoformat(),
            "trigger": trigger,
            "archived_count": archived,
            "moved_count": moved,
            "skipped_count": skipped,
            "status": status,
            "archive_directory": str(archive_root),
            "archived_months": archived_months,
            "message": "当前没有可归档的整月记录。" if status == "empty" else message + counts + location_note,
        }

        # 主库本身不可写时，仍将准确条数返回给当前页面。
        try:
            self.repository.save_last_run(summary)
        except sqlite3.Error as error:
            logger.exception("归档摘要写入失败")
            summary["status"] = "failed"
            summary["message"] += f"本次摘要未能保存：{error}"
        return summary
