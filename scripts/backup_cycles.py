"""显式备份、校验或恢复业务库与关联证据，不修改或清理源数据。"""

import argparse
import hashlib
import json
import math
import os
import shutil
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath


PROJECT_DIRECTORY = Path(__file__).resolve().parents[1]

# 为所有命令分支加载同一份 src 模块。
sys.path.insert(0, str(PROJECT_DIRECTORY))
from src.evidence_storage import FREQUENCY_IMAGE_PATH
from src.repo.cycle_record_repo import CycleRecordRepo


def find_frequency_image(evidence_directory: Path) -> Path | None:
    """在周期目录中查找普通表屏截图。"""
    # 只接受固定子目录和文件名，拒绝链接。
    image_path = evidence_directory / FREQUENCY_IMAGE_PATH
    if image_path.parent.is_symlink() or image_path.parent.is_junction() or image_path.is_symlink():
        raise ValueError(f"表屏截图路径使用链接：{image_path}")

    # 缺图时允许继续备份，有图时必须是普通文件。
    if not image_path.exists():
        return None
    if not image_path.is_file():
        raise ValueError(f"表屏截图不是普通文件：{image_path}")
    return image_path


def describe_file(file_path: Path, backup_directory: Path) -> dict:
    """计算单个备份文件的相对路径、大小和摘要。

    Args:
        file_path: 已复制到备份目录的文件。
        backup_directory: 备份根目录。

    Returns:
        返回示例：
            {
                "path": "evidence/20261002/1/session/1.jpg",  # 备份内相对路径
                "size": 1024,  # 文件字节数
                "sha256": "abcdef...",  # 文件内容摘要
            }
    """
    # 分块读取文件，避免将大文件整体加载到内存。
    digest = hashlib.sha256()
    with file_path.open("rb") as source_file:
        for chunk in iter(lambda: source_file.read(1024 * 1024), b""):
            digest.update(chunk)
    return {
        "path": file_path.relative_to(backup_directory).as_posix(),
        "size": file_path.stat().st_size,
        "sha256": digest.hexdigest(),
    }


def read_snapshot_records(database_path: Path, format_version: int = 2) -> tuple[list[tuple[str, str]], int]:
    """检查快照完整性并读取周期记录的图片目录与机器数量。

    Args:
        database_path: 要以只读方式检查的数据库快照。
        format_version: 清单格式版本，1 和 2 读取旧单库，3 读取月库。

    Returns:
        返回示例：
            (
                [("session-1", "/data/evidence/20261002/1/session-1")],  # 周期与原图片目录
                1,  # 机器记录总数，含已停用或软删除机器
            )
    """
    # 从主库读取机台数，按清单版本选择记录所在的数据库。
    uri = database_path.as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("业务库完整性检查失败。")
        machine_count = connection.execute("SELECT COUNT(*) FROM machine").fetchone()[0]
        if format_version < 3:
            table = "measurement_records" if format_version == 1 else "cycle_records"
            identity = "session_id" if format_version == 1 else "cycle_id"
            records = connection.execute(f"SELECT {identity}, evidence_directory FROM {table} ORDER BY 1").fetchall()
            return (
                records,
                machine_count,
            )

    # 分别检查每个月的快照并收集对应的证据路径。
    records = []
    for month_path in CycleRecordRepo(database_path).list_month_databases():
        with closing(sqlite3.connect(month_path.as_uri() + "?mode=ro&immutable=1", uri=True)) as connection:
            if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError(f"月库完整性检查失败：{month_path.name}")
            records.extend(connection.execute("SELECT cycle_id, evidence_directory FROM cycle_records"))
    return (
        sorted(records),
        machine_count,
    )


def resolve_backup_path(backup_directory: Path, relative_path: str) -> Path:
    """检查清单中的相对路径并限定到备份目录内部。

    Args:
        backup_directory: 备份根目录绝对路径。
        relative_path: 清单保存的正斜线相对路径。

    Returns:
        返回示例：
            Path("/backup/evidence/20261002/1/session")  # 已验证存在的备份内部路径
    """
    # 拒绝绝对路径、上级跳转和非跨平台路径。
    if not isinstance(relative_path, str) or not relative_path:
        raise ValueError("备份清单路径必须是非空字符串。")
    portable_path = PurePosixPath(relative_path)
    if (
        portable_path.is_absolute() or ".." in portable_path.parts or "\\" in relative_path or ":" in relative_path
        or relative_path != portable_path.as_posix() or relative_path == "."
    ):
        raise ValueError(f"备份清单路径不合法：{relative_path}")

    # 拒绝路径中任意一级使用符号链接。
    candidate = backup_directory
    for component in portable_path.parts:
        candidate = candidate / component
        if candidate.is_symlink():
            raise ValueError(f"备份清单路径使用符号链接：{relative_path}")
    # 确认解析后的路径仍位于备份目录内。
    resolved = candidate.resolve(strict=True)
    if resolved == backup_directory or not resolved.is_relative_to(backup_directory):
        raise ValueError(f"备份清单路径超出目录或使用符号链接：{relative_path}")
    return resolved


def validate_backup_manifest(manifest: dict) -> None:
    """检查外部备份清单的字段类型与基础格式。

    Args:
        manifest: 从 JSON 读取或恢复流程更新的清单。

    Returns:
        返回示例：
            None  # 字段类型有效，内容与实际文件由后续校验核对
    """
    # 检查版本、来源和汇总字段。
    if not isinstance(manifest, dict) or type(manifest.get("format_version")) is not int:
        raise ValueError("备份清单格式不合法。")
    if manifest["format_version"] not in {1, 2, 3}:
        raise ValueError("不支持的备份清单版本。")
    for name in ("created_at_utc", "source_database", "source_evidence_root"):
        if not isinstance(manifest.get(name), str) or not manifest[name]:
            raise ValueError(f"备份清单字段不合法：{name}")
    for name in ("source_database", "source_evidence_root"):
        if not Path(manifest[name]).is_absolute() and not PureWindowsPath(manifest[name]).is_absolute():
            raise ValueError(f"备份清单来源必须是绝对路径：{name}")
    count_key = "measurement_count" if manifest["format_version"] == 1 else "cycle_count"
    for name in (count_key, "machine_count", "image_count"):
        if type(manifest.get(name)) is not int or manifest[name] < 0:
            raise ValueError(f"备份清单数量不合法：{name}")

    # 检查每个文件的路径、大小和 SHA-256 字段。
    if not isinstance(manifest.get("files"), list) or not isinstance(manifest.get("records"), list):
        raise ValueError("备份清单的文件与记录必须是列表。")
    for item in manifest["files"]:
        if not isinstance(item, dict) or set(item) != {"path", "size", "sha256"}:
            raise ValueError("备份文件字段不合法。")
        if not isinstance(item["path"], str) or type(item["size"]) is not int or item["size"] < 0:
            raise ValueError("备份文件路径或大小不合法。")
        digest = item["sha256"]
        if not isinstance(digest, str) or len(digest) != 64 or any(value not in "0123456789abcdef" for value in digest):
            raise ValueError("备份文件 SHA-256 不合法。")

    # 检查每条记录的标识和跨平台原路径。
    identity_key = "session_id" if manifest["format_version"] == 1 else "cycle_id"
    for item in manifest["records"]:
        if not isinstance(item, dict) or set(item) != {identity_key, "source_directory", "backup_directory"}:
            raise ValueError("备份记录字段不合法。")
        if any(not isinstance(value, str) or not value for value in item.values()):
            raise ValueError("备份记录字段必须是非空字符串。")
        source_directory = item["source_directory"]
        if not Path(source_directory).is_absolute() and not PureWindowsPath(source_directory).is_absolute():
            raise ValueError("备份记录的原证据目录必须是绝对路径。")


def verify_backup(backup_directory: Path, *, manifest: dict | None = None) -> dict:
    """核对备份清单、文件摘要、数据库完整性和证据路径映射。

    Args:
        backup_directory: 已发布备份或本次暂存目录。
        manifest: 恢复期间尚未写入的清单；None 表示读取正式清单。

    Returns:
        返回示例：
            {
                "cycle_count": 2,  # 周期记录数
                "machine_count": 1,  # 机器记录数
                "image_count": 8,  # JPG、JPEG 和 BMP 证据文件数
            }
    """
    # 读取清单格式与文件列表，不修改备份文件。
    backup_directory = backup_directory.resolve(strict=True)
    manifest_files = set()
    if manifest is None:
        manifest_path = resolve_backup_path(backup_directory, "manifest.json")
        if not manifest_path.is_file():
            raise ValueError("备份清单不是普通文件。")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest_files.add("manifest.json")
    validate_backup_manifest(manifest)
    files = manifest["files"]
    expected_paths = {item["path"] for item in files}
    if len(expected_paths) != len(files) or "measurements.sqlite3" not in expected_paths:
        raise ValueError("备份清单包含重复文件或缺少业务库。")

    # 逐文件核对清单记录的大小和摘要。
    for item in files:
        file_path = resolve_backup_path(backup_directory, item["path"])
        if not file_path.is_file():
            raise ValueError(f"备份内容不是普通文件：{item['path']}")
        if describe_file(file_path, backup_directory) != item:
            raise ValueError(f"备份文件校验失败：{item['path']}")
    # 检查实际目录中的额外文件、符号链接和特殊文件。
    actual_paths = set()
    for file_path in backup_directory.rglob("*"):
        if file_path.is_symlink():
            raise ValueError(f"备份中不允许符号链接：{file_path}")
        if file_path.is_file():
            actual_paths.add(file_path.relative_to(backup_directory).as_posix())
        elif not file_path.is_dir():
            raise ValueError(f"备份中存在非普通文件：{file_path}")
    if actual_paths != expected_paths | manifest_files:
        raise ValueError("备份文件数量与清单不一致。")

    # 核对清单中的周期编号及原目录是否与数据库记录一致。
    records, machine_count = read_snapshot_records(
        backup_directory / "measurements.sqlite3",
        manifest["format_version"],
    )
    identity_key = "session_id" if manifest["format_version"] == 1 else "cycle_id"
    mappings = manifest["records"]
    if records != [(item[identity_key], item["source_directory"]) for item in mappings]:
        raise ValueError("备份路径映射与数据库记录不一致。")
    # 检查每条记录的备份证据目录。
    image_paths = set()
    for item in mappings:
        evidence_directory = resolve_backup_path(backup_directory, item["backup_directory"])
        relative_directory = PurePosixPath(item["backup_directory"])
        if (
            len(relative_directory.parts) < 2 or relative_directory.parts[0] != "evidence"
            or not evidence_directory.is_dir()
        ):
            raise ValueError(f"备份证据目录不合法：{item[identity_key]}")

        # 收集当前目录中的 JPG、JPEG 和 BMP 证据文件。
        images = [
            path for path in evidence_directory.iterdir()
            if path.is_file() and path.suffix.lower() in {".jpg", ".jpeg", ".bmp"}
        ]

        # 单独核对表屏截图是否随周期备份。
        frequency_image = find_frequency_image(evidence_directory)
        if frequency_image is not None:
            images.append(frequency_image)
        if not images:
            raise ValueError(f"记录缺少 JPG / JPEG / BMP 证据：{item[identity_key]}")
        image_paths.update(path.relative_to(backup_directory).as_posix() for path in images)
    database_files = {"measurements.sqlite3"}
    if manifest["format_version"] == 3:
        months = CycleRecordRepo(backup_directory / "measurements.sqlite3").list_month_databases()
        database_files.update(path.relative_to(backup_directory).as_posix() for path in months)
    if expected_paths != image_paths | database_files:
        raise ValueError("备份图片与记录目录不一致。")

    # 核对清单中的总数并返回检查结果。
    counts = {
        "cycle_count": len(records),
        "machine_count": machine_count,
        "image_count": len(image_paths),
    }
    count_key = "measurement_count" if manifest["format_version"] == 1 else "cycle_count"
    if (
        manifest[count_key] != counts["cycle_count"]
        or manifest["machine_count"] != machine_count
        or manifest["image_count"] != len(image_paths)
    ):
        raise ValueError("备份数量与清单不一致。")
    return counts


def restore_backup(backup_directory: Path, destination: Path) -> Path:
    """在全新目录恢复独立业务库和证据，失败时保留未完成内容。

    Args:
        backup_directory: 已有且可通过校验的备份目录。
        destination: 操作者指定的全新目录，不允许已存在或位于备份及原证据目录内部。

    Returns:
        返回示例：
            Path("/recovered/20261002")  # 记录路径已重映射且完整校验通过的恢复目录
    """
    # 完整校验备份，再读取恢复所需的文件和记录映射。
    backup_directory = backup_directory.resolve(strict=True)
    verify_backup(backup_directory)
    manifest = json.loads((backup_directory / "manifest.json").read_text(encoding="utf-8"))
    validate_backup_manifest(manifest)

    # 拒绝已有目标以及会写入备份或原证据树的目标。
    destination = destination.absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"恢复目标已存在：{destination}")
    destination = destination.resolve()
    source_evidence_root = Path(manifest["source_evidence_root"])
    if destination.is_relative_to(backup_directory):
        raise ValueError("恢复目标不能位于备份目录内部。")
    if source_evidence_root.is_absolute() and destination.is_relative_to(source_evidence_root.resolve()):
        raise ValueError("恢复目标不能位于原证据目录内部。")
    destination.mkdir(parents=True, exist_ok=False)

    # 仅复制清单登记的文件，使用排他创建并同步写盘。
    for item in manifest["files"]:
        source_path = resolve_backup_path(backup_directory, item["path"])
        if not source_path.is_file():
            raise ValueError(f"备份内容不是普通文件：{item['path']}")
        target_path = destination / item["path"]
        target_path.parent.mkdir(parents=True, exist_ok=True)
        if target_path.parent != destination:
            resolve_backup_path(destination, target_path.parent.relative_to(destination).as_posix())
        with source_path.open("rb") as source_file, target_path.open("xb") as target_file:
            shutil.copyfileobj(source_file, target_file)
            target_file.flush()
            os.fsync(target_file.fileno())
    # 在修改证据路径前核对复制内容。
    verify_backup(destination, manifest=manifest)

    # 仅在复制库内按周期重映射路径，其他业务字段保持原值。
    database_path = destination / "measurements.sqlite3"
    # 按原备份结构选择周期表，旧备份保留其原始格式。
    mappings = {item.get("cycle_id", item.get("session_id")): item for item in manifest["records"]}
    version = manifest["format_version"]
    table = "measurement_records" if version == 1 else "cycle_records"
    identity = "session_id" if version == 1 else "cycle_id"
    record_paths = CycleRecordRepo(database_path).list_month_databases() if version == 3 else [database_path]

    # 每个月只连接一次，在同一事务中更新其证据目录。
    for record_path in record_paths:
        with closing(sqlite3.connect(record_path)) as connection, connection:
            connection.execute("PRAGMA journal_mode=WAL" if version == 3 else "PRAGMA journal_mode=DELETE")
            for (cycle_id,) in connection.execute(f"SELECT {identity} FROM {table}"):
                item = mappings[cycle_id]
                item["source_directory"] = str(destination / item["backup_directory"])
                connection.execute(
                    f"UPDATE {table} SET evidence_directory = ? WHERE {identity} = ?",
                    (item["source_directory"], cycle_id),
                )

    # 更新恢复副本的清单并再次核对全部内容。
    manifest["created_at_utc"] = datetime.now(timezone.utc).isoformat()
    manifest["source_database"] = str(database_path)
    manifest["source_evidence_root"] = str(destination / "evidence")
    changed_files = {path.relative_to(destination).as_posix() for path in record_paths}
    for item in manifest["files"]:
        if item["path"] in changed_files:
            item.update(describe_file(destination / item["path"], destination))
    verify_backup(destination, manifest=manifest)

    # 所有内容通过校验后才排他写入正式清单，不覆盖已有文件。
    with (destination / "manifest.json").open("x", encoding="utf-8") as manifest_file:
        json.dump(manifest, manifest_file, ensure_ascii=False, indent=2)
        manifest_file.flush()
        os.fsync(manifest_file.fileno())
    return destination


def create_backup(
    database_path: Path,
    evidence_root: Path,
    destination: Path,
    timeout_seconds: float = 10.0,
) -> Path:
    """生成已校验的业务库与证据备份，失败时保留暂存目录。

    Args:
        database_path: 原业务库文件，必须已经存在。
        evidence_root: 原证据根目录。
        destination: 新备份目录，不允许已存在或位于证据根目录内部。
        timeout_seconds: SQLite 快照操作的最大等待秒数。

    Returns:
        返回示例：
            Path("/backup/20261002")  # 校验通过后发布的备份目录
    """
    # 解析源路径并检查目标，阻止覆盖和递归备份。
    database_path = database_path.resolve(strict=True)
    evidence_root = evidence_root.resolve(strict=True)
    destination = destination.absolute()
    if not database_path.is_file() or not evidence_root.is_dir():
        raise ValueError("必须提供已有业务库文件和证据根目录。")
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("快照等待时间必须是有限的正数。")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"备份目标已存在：{destination}")
    destination = destination.resolve()
    if destination.is_relative_to(evidence_root):
        raise ValueError("备份目标不能位于源证据目录内部。")
    staging_directory = destination.with_name(destination.name + ".partial")
    staging_directory.mkdir(parents=True, exist_ok=False)

    # 通过 SQLite 在线备份接口读取一致快照，超时中止并保留暂存内容。
    deadline = time.monotonic() + timeout_seconds

    def check_progress(status: int, remaining: int, total: int) -> None:
        """在每批快照复制或锁等待后检查超时。

        Args:
            status: SQLite 本批复制状态。
            remaining: 剩余页面数。
            total: 总页面数。

        Returns:
            返回示例：
                None  # 继续复制，超时则抛出 TimeoutError
        """
        if time.monotonic() > deadline:
            raise TimeoutError("业务库快照超时，请避开写入繁忙时段重试。")

    def copy_snapshot(source_path: Path, target: Path) -> dict:
        """生成独立 SQLite 快照并记录摘要。"""
        target.parent.mkdir(parents=True, exist_ok=True)
        uri = source_path.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as source, closing(sqlite3.connect(target)) as copy:
            source.backup(copy, pages=128, progress=check_progress, sleep=0.05)
            copy.execute("PRAGMA journal_mode=DELETE")
        return describe_file(target, staging_directory)

    # 从主库快照识别备份格式。
    snapshot_path = staging_directory / "measurements.sqlite3"
    files = [copy_snapshot(database_path, snapshot_path)]
    with closing(sqlite3.connect(snapshot_path)) as snapshot:
        tables = {row[0] for row in snapshot.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    version = 1 if "measurement_records" in tables else 2 if "cycle_records" in tables else 3

    # 分月安装额外收录全部已有月库。
    if version == 3:
        for month_path in CycleRecordRepo(database_path).list_month_databases():
            files.append(copy_snapshot(month_path, staging_directory / "cycles" / month_path.name))
    database_count = len(files)
    records, machine_count = read_snapshot_records(snapshot_path.resolve(), version)
    identity = "session_id" if version == 1 else "cycle_id"

    # 为快照引用的每个证据目录记录备份路径，同一目录只复制一次。
    mappings = []
    copied_directories = set()
    for cycle_id, source_directory in records:
        if not isinstance(source_directory, str) or not Path(source_directory).is_absolute():
            raise ValueError(f"证据目录不是有效绝对路径：{cycle_id}")
        evidence_directory = Path(source_directory).resolve(strict=True)
        if evidence_directory == evidence_root or not evidence_directory.is_relative_to(evidence_root):
            raise ValueError(f"证据目录超出配置根目录：{cycle_id}")
        relative_directory = Path("evidence") / evidence_directory.relative_to(evidence_root)
        mappings.append({
            identity: cycle_id,
            "source_directory": source_directory,
            "backup_directory": relative_directory.as_posix(),
        })
        if evidence_directory in copied_directories:
            continue

        # 收集当前目录中的普通 JPG、JPEG 和 BMP 证据。
        image_paths = []
        frequency_directory = (evidence_directory / FREQUENCY_IMAGE_PATH).parent
        for image_path in evidence_directory.iterdir():
            if image_path.is_symlink() or image_path.is_junction():
                raise ValueError(f"证据目录存在符号链接或嵌套目录：{image_path}")
            if image_path.is_dir() and image_path != frequency_directory:
                raise ValueError(f"证据目录存在符号链接或嵌套目录：{image_path}")
            if image_path.suffix.lower() in {".jpg", ".jpeg", ".bmp"}:
                if not image_path.is_file():
                    raise ValueError(f"证据不是普通图片文件：{image_path}")
                image_paths.append(image_path)

        # 保留表屏截图在周期目录中的相对路径。
        frequency_image = find_frequency_image(evidence_directory)
        if frequency_image is not None:
            image_paths.append(frequency_image)
        if not image_paths:
            raise ValueError(f"记录缺少 JPG / JPEG / BMP 证据：{cycle_id}")

        # 复制图片并同步写盘，再核对复制前后的摘要。
        target_directory = staging_directory / relative_directory
        target_directory.mkdir(parents=True)
        for image_path in sorted(image_paths):
            target_path = target_directory / image_path.relative_to(evidence_directory)
            if target_path.parent != target_directory:
                target_path.parent.mkdir()
            source_digest = describe_file(image_path, evidence_root)["sha256"]
            shutil.copyfile(image_path, target_path)
            with target_path.open("rb+") as copied_file:
                os.fsync(copied_file.fileno())
            metadata = describe_file(target_path, staging_directory)
            if metadata["sha256"] != source_digest:
                raise ValueError(f"证据图片在复制期间变化或复制校验失败：{image_path}")
            files.append(metadata)
        copied_directories.add(evidence_directory)

    # 保存快照来源、文件清单和恢复时需要的每条记录路径映射。
    manifest = {
        "format_version": version,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "source_database": str(database_path),
        "source_evidence_root": str(evidence_root),
        ("measurement_count" if version == 1 else "cycle_count"): len(records),
        "machine_count": machine_count,
        "image_count": len(files) - database_count,
        "records": mappings,
        "files": files,
    }
    with (staging_directory / "manifest.json").open("w", encoding="utf-8") as manifest_file:
        json.dump(manifest, manifest_file, ensure_ascii=False, indent=2)
        manifest_file.flush()
        os.fsync(manifest_file.fileno())

    # 验证通过后将暂存目录改为正式备份名，不覆盖已有目标。
    verify_backup(staging_directory)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"备份目标已存在：{destination}")
    staging_directory.rename(destination)
    return destination


def main(arguments: list[str] | None = None) -> int:
    """解析显式备份、校验或恢复命令并输出结果。

    Args:
        arguments: 命令参数，None 表示使用进程命令行。

    Returns:
        返回示例：
            0  # 备份、校验或恢复成功
            1  # 操作失败，未修改源数据
    """
    # 读取操作类型、源路径和目标路径。
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--destination", type=Path, help="新备份目录，不允许覆盖")
    actions.add_argument("--verify", type=Path, help="仅检查一个已有备份")
    actions.add_argument("--restore", type=Path, nargs=2, metavar=("BACKUP", "NEW_DIRECTORY"), help="恢复到全新目录")
    parser.add_argument("--config-dir", type=Path, default=PROJECT_DIRECTORY / "config", help="现有配置目录")
    parser.add_argument("--database", type=Path, help="显式覆盖业务库路径，相对当前工作目录")
    parser.add_argument("--evidence-root", type=Path, help="显式覆盖证据根目录，相对当前工作目录")
    parser.add_argument("--timeout-seconds", type=float, default=10.0, help="SQLite 快照最大等待秒数")
    options = parser.parse_args(arguments)

    try:
        # 校验或恢复时直接使用指定的备份目录。
        if options.verify:
            counts = verify_backup(options.verify)
            print(f"备份校验通过：{counts}")
            return 0
        if options.restore:
            destination = restore_backup(*options.restore)
            print(f"恢复完成：{destination}；生产配置未切换。")
            return 0
        # 创建备份时，从配置中补齐未显式指定的源路径。
        settings = {}
        if options.database is None or options.evidence_root is None:
            from src.config_util import read_configuration_settings
            settings = read_configuration_settings(options.config_dir)
        # 创建备份并打印最终目录。
        destination = create_backup(
            options.database or settings["database_path"],
            options.evidence_root or settings["evidence_directory"],
            options.destination,
            options.timeout_seconds,
        )
        print(f"备份完成：{destination}")
        return 0
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError) as error:
        if options.restore:
            print(
                f"恢复失败：{error}；本次恢复未完成。目标：{options.restore[1].absolute()}；"
                "不会自动删除任何内容，请检查后使用新目标重试。",
                file=sys.stderr,
            )
        else:
            print(f"备份失败：{error}；已产生的 .partial 目录保留，请检查后使用新目标重试。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
