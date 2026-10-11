"""按数据库记录授权读取现存证据，不接受外部文件路径。"""

import hashlib
import logging
import os
import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from src.evidence_order import build_evidence_image_sort_key
from src.service.cycle_record_service import CycleRecordService


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EvidenceFile:
    """保存证据图片编号及其文件路径。"""

    image_id: str
    path: Path


class EvidenceAccessError(Exception):
    """保存可展示的证据访问故障及 HTTP 状态。"""

    def __init__(self, message: str, status_code: int = 404) -> None:
        """保存本次证据访问失败。

        Args:
            message: 可展示的中文提示。
            status_code: 对应 HTTP 状态码。

        Returns:
            None  # 错误对象已初始化
        """
        super().__init__(message)
        self.status_code = status_code


class EvidenceService:
    """列出并打开周期记录对应目录中的证据图片。"""

    def __init__(self, cycle_record_service: CycleRecordService) -> None:
        """保存周期记录查询服务。

        Args:
            cycle_record_service: 现有周期记录服务。

        Returns:
            None  # 服务已初始化
        """
        self.cycle_record_service = cycle_record_service

    @staticmethod
    def build_image_id(cycle_id: str, filename: str) -> str:
        """根据周期和文件名生成只属于当前周期的图片编号。"""
        return hashlib.sha256(f"{cycle_id}\0{filename}".encode("utf-8")).hexdigest()

    def read_saved_directory(self, cycle_id: str) -> Path:
        """读取数据库中保存的证据目录，不接受请求指定的文件路径。

        Args:
            cycle_id: 请求查看的周期编号。

        Returns:
            Path("D:/evidence/session")  # 记录保存的绝对路径
        """
        record = self.cycle_record_service.get_record(cycle_id)["record"]
        if record is None:
            raise EvidenceAccessError("周期记录不存在。")

        # 只使用记录保存的路径，配置迁移后仍可查看旧证据。
        saved_directory = record["evidence_directory"]
        if not saved_directory:
            raise EvidenceAccessError("该记录未保存证据目录。")
        directory = Path(saved_directory)
        if not directory.is_absolute():
            raise EvidenceAccessError("证据目录不是绝对路径，请核对原始记录。", 409)
        return directory

    def resolve_directory(self, cycle_id: str) -> Path:
        """核对数据库目录存在且不经符号链接跳转。

        Args:
            cycle_id: 请求查看的周期编号。

        Returns:
            Path("D:/evidence/session")  # 已验证的实际证据目录
        """
        directory = self.read_saved_directory(cycle_id)
        return self.validate_directory(directory)

    @staticmethod
    def validate_directory(directory: Path) -> Path:
        """核对已授权的目录存在且不经符号链接跳转。

        Args:
            directory: 从周期记录读取的绝对路径。

        Returns:
            Path("D:/evidence/session")  # 已验证的实际证据目录
        """
        try:
            # 拒绝目录本身及父目录中的链接或 Windows 目录联接。
            for ancestor in (directory, *directory.parents):
                if ancestor.is_symlink() or ancestor.is_junction():
                    raise EvidenceAccessError("证据目录包含链接，无法安全打开。", 403)
            resolved = directory.resolve(strict=True)
            if not resolved.is_dir():
                raise EvidenceAccessError("证据目录不存在或已不是文件夹。")
            return resolved
        except PermissionError as error:
            raise EvidenceAccessError("没有证据目录访问权限。", 403) from error
        except (FileNotFoundError, NotADirectoryError) as error:
            raise EvidenceAccessError("证据目录不存在。") from error
        except OSError as error:
            raise EvidenceAccessError("证据目录读取失败。", 409) from error

    def list_files(self, cycle_id: str) -> tuple[list[EvidenceFile], str]:
        """仅枚举一条记录目录当前层的 JPG 和 JPEG 文件。

        Args:
            cycle_id: 请求查看的周期编号。

        Returns:
            (
                [EvidenceFile("sha256", Path("D:/evidence/frame.jpg"))],  # 当前证据文件
                "available",  # 目录读取状态
            )
        """
        return self._list_files(cycle_id, apply_retained=True)

    def list_all_files(self, cycle_id: str) -> tuple[list[EvidenceFile], str]:
        """枚举当前周期目录内的全部普通 JPG/JPEG 文件。

        Args:
            cycle_id: 请求处理的周期编号。

        Returns:
            (证据文件列表, 目录状态)  # 不应用已复核周期的留存清单
        """
        return self._list_files(cycle_id, apply_retained=False)

    def _list_files(self, cycle_id: str, apply_retained: bool) -> tuple[list[EvidenceFile], str]:
        """枚举证据文件并按需要应用已保存的留存清单。"""
        # 先确认周期记录和证据目录字段存在。
        self.read_saved_directory(cycle_id)
        record_data = self.cycle_record_service.get_record(cycle_id)["record"]
        retained_names = None
        if apply_retained and record_data is not None:
            retained_names = record_data.get("retained_evidence_filenames")
        try:
            directory = self.resolve_directory(cycle_id)

            # 只列出当前目录中的普通 JPG 文件，为每张图片生成编号。
            files = []
            with os.scandir(directory) as entries:
                for entry in entries:
                    if Path(entry.name).suffix.lower() not in (".jpg", ".jpeg"):
                        continue
                    if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                        continue
                    if retained_names is not None and entry.name not in retained_names:
                        continue
                    image_id = self.build_image_id(cycle_id, entry.name)
                    files.append(EvidenceFile(image_id, Path(entry.path)))
        except EvidenceAccessError as error:
            states = {404: "missing_directory", 403: "access_denied"}
            return [], states.get(error.status_code, "read_error")
        except PermissionError:
            return [], "access_denied"
        except OSError:
            return [], "read_error"

        # 按图片中的数值帧号排序。
        files.sort(key=lambda image: build_evidence_image_sort_key(image.path))
        return files, "available" if files else "no_jpg"

    def validate_selected_images(
        self,
        cycle_id: str,
        selected_image_ids: list[str],
    ) -> list[str]:
        """核对人工选择的图片属于当前周期且仍可读取。

        Args:
            cycle_id: 待复核周期编号。
            selected_image_ids: 前端提交的证据图片编号。

        Returns:
            list[str]  # 去重后、按目录顺序排列的留存图片文件名
        """
        unique_ids = list(dict.fromkeys(selected_image_ids))
        if not unique_ids:
            raise EvidenceAccessError("请至少选择一张留存证据图片。", 422)

        files, state = self.list_all_files(cycle_id)
        if state != "available":
            messages = {
                "no_jpg": "证据目录中没有可选择的 JPG / JPEG 图片。",
                "missing_directory": "证据目录不存在，无法完成复核。",
                "access_denied": "没有读取证据目录的权限，无法完成复核。",
                "read_error": "证据目录读取失败，无法完成复核。",
            }
            raise EvidenceAccessError(messages.get(state, "证据目录不可读取，无法完成复核。"), 422)

        files_by_id = {image.image_id: image for image in files}
        if any(image_id not in files_by_id for image_id in unique_ids):
            raise EvidenceAccessError("选中的证据图片不属于当前周期或已不存在。", 422)

        retained_names = []
        for image_id in unique_ids:
            image_path = files_by_id[image_id].path
            try:
                with image_path.open("rb") as image_file:
                    os.fstat(image_file.fileno())
                    image_file.read(1)
            except (OSError, PermissionError) as error:
                raise EvidenceAccessError("选中的证据图片不可读取，无法完成复核。", 422) from error
            retained_names.append(image_path.name)
        return retained_names

    def cleanup_unretained_images(self, cycle_id: str) -> dict[str, int | bool]:
        """删除已复核周期中未列入留存清单的普通图片。

        Args:
            cycle_id: 已完成复核的周期编号。

        Returns:
            dict  # 包含 deleted_count、failed_count 和 cleanup_pending
        """
        record = self.cycle_record_service.get_record(cycle_id)["record"]
        if record is None:
            raise EvidenceAccessError("周期记录不存在。", 404)
        retained_names = record.get("retained_evidence_filenames")
        if not record.get("reviewed_at") or not isinstance(retained_names, list) or not retained_names:
            raise EvidenceAccessError("该记录没有有效的留存证据清单。", 409)

        files, state = self.list_all_files(cycle_id)
        if state == "missing_directory":
            failed_count = 1
            self._save_cleanup_status(cycle_id, True, failed_count)
            return {"deleted_count": 0, "failed_count": failed_count, "cleanup_pending": True}
        if state in ("access_denied", "read_error"):
            failed_count = max(1, len(files))
            self._save_cleanup_status(cycle_id, True, failed_count)
            return {"deleted_count": 0, "failed_count": failed_count, "cleanup_pending": True}

        deleted_count = 0
        failed_count = 0
        retained_set = set(retained_names)
        for image in files:
            if image.path.name in retained_set:
                continue
            try:
                if image.path.is_symlink():
                    continue
                image.path.unlink()
                deleted_count += 1
            except FileNotFoundError:
                deleted_count += 1
            except OSError:
                failed_count += 1
                logger.exception("证据图片清理失败，文件：%s", image.path)

        cleanup_pending = failed_count > 0
        if not self._save_cleanup_status(cycle_id, cleanup_pending, failed_count):
            cleanup_pending = True
            failed_count = max(1, failed_count)
        return {
            "deleted_count": deleted_count,
            "failed_count": failed_count,
            "cleanup_pending": cleanup_pending,
        }

    def _save_cleanup_status(self, cycle_id: str, cleanup_pending: bool, failed_count: int) -> bool:
        """保存清理状态，数据库暂时繁忙时保留待重试状态。"""
        try:
            return self.cycle_record_service.cycle_record_repo.update_evidence_cleanup_status(
                cycle_id, cleanup_pending, failed_count
            )
        except sqlite3.Error:
            logger.exception("证据清理状态保存失败 cycle_id=%s", cycle_id)
            return False

    def open_image(self, cycle_id: str, image_id: str) -> tuple[BinaryIO, str, int]:
        """按图片列表中的编号打开对应证据文件。

        Args:
            cycle_id: 请求查看的周期编号。
            image_id: 列表接口返回的不透明图片编号。

        Returns:
            (
                file_object,  # 调用方负责关闭的二进制文件
                "frame.jpg",  # 原始图片文件名
                1024,  # 文件字节数
            )
        """
        # 先按原记录核对目录授权，再直接查找请求编号。
        saved_directory = self.read_saved_directory(cycle_id)
        record = self.cycle_record_service.get_record(cycle_id)["record"]
        retained_names = record.get("retained_evidence_filenames") if record else None
        image_path = None
        try:
            directory = self.validate_directory(saved_directory)

            # 逐项匹配图片编号，不保存其他文件条目。
            with os.scandir(directory) as entries:
                for entry in entries:
                    if Path(entry.name).suffix.lower() not in (".jpg", ".jpeg"):
                        continue
                    if retained_names is not None and entry.name not in retained_names:
                        continue
                    if self.build_image_id(cycle_id, entry.name) != image_id:
                        continue

                    # 命中编号后只接受普通图片文件。
                    if not entry.is_symlink() and entry.is_file(follow_symlinks=False):
                        image_path = Path(entry.path)
                    break
        except (EvidenceAccessError, OSError) as error:
            raise EvidenceAccessError("证据目录不可读取，请刷新后重试。") from error
        if image_path is None:
            raise EvidenceAccessError("图片已不存在，请刷新图片列表。")

        # 打开时再次拒绝链接，文件句柄固定本次响应读取的对象。
        image_file = None
        try:
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(image_path, flags)
            image_file = os.fdopen(descriptor, "rb")

            # 核对打开的文件仍对应原目录和图片，拒绝读取期间被替换的路径。
            opened = os.fstat(image_file.fileno())
            directory = self.resolve_directory(cycle_id)
            current = image_path.lstat()
            if image_path.resolve(strict=True).parent != directory or image_path.is_symlink():
                raise EvidenceAccessError("图片路径已改变，请刷新后重试。", 409)
            if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
                raise EvidenceAccessError("图片已改变，请刷新后重试。", 409)
            return image_file, image_path.name, opened.st_size
        except (OSError, EvidenceAccessError) as error:
            # 读取失败时关闭已打开的文件。
            if image_file is not None:
                image_file.close()

            # 将文件错误转换为页面可展示的访问提示。
            if isinstance(error, EvidenceAccessError):
                raise
            status_code = 403 if isinstance(error, PermissionError) else 404
            raise EvidenceAccessError("图片不可读取，请刷新后重试。", status_code) from error
