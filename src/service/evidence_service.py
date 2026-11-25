"""按数据库记录授权读取现存证据，不接受外部文件路径。"""

import hashlib
import logging
import os
import sqlite3
import stat
from contextlib import ExitStack
from dataclasses import dataclass
from errno import ELOOP
from pathlib import Path
from typing import BinaryIO

from src.evidence_order import build_evidence_image_sort_key
from src.exceptions import ConflictError, ForbiddenError, NotFoundError, ValidationError
from src.service.cycle_record_service import CycleRecordService


logger = logging.getLogger(__name__)
EVIDENCE_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".bmp")


@dataclass(frozen=True)
class EvidenceFile:
    """保存证据图片编号及其文件路径。"""

    image_id: str
    path: Path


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
        # 按周期编号读取记录。
        record = self.cycle_record_service.get_record(cycle_id)["record"]
        if record is None:
            raise NotFoundError("周期记录不存在。")

        # 只使用记录保存的路径，配置迁移后仍可查看旧证据。
        saved_directory = record["evidence_directory"]
        if not saved_directory:
            raise NotFoundError("该记录未保存证据目录。")
        directory = Path(saved_directory)
        if not directory.is_absolute():
            raise ConflictError("证据目录不是绝对路径，请核对原始记录。")
        return directory

    def resolve_directory(self, cycle_id: str) -> Path:
        """核对周期证据目录存在、可访问且不经链接跳转。

        Args:
            cycle_id: 请求查看的周期编号。

        Returns:
            Path("D:/evidence/session")  # 已验证的实际证据目录
        """
        # 核对周期记录授权的目录路径。
        directory = self.validate_directory(self.read_saved_directory(cycle_id))

        # 确认证据目录可以打开。
        try:
            with os.scandir(directory):
                return directory
        except PermissionError as error:
            raise ForbiddenError("没有证据目录访问权限。") from error
        except (FileNotFoundError, NotADirectoryError) as error:
            raise NotFoundError("证据目录不存在。") from error
        except OSError as error:
            raise ConflictError("证据目录读取失败。") from error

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
                    raise ForbiddenError("证据目录包含链接，无法安全打开。")
            resolved = directory.resolve(strict=True)
            if not resolved.is_dir():
                raise NotFoundError("证据目录不存在或已不是文件夹。")
            return resolved
        except PermissionError as error:
            raise ForbiddenError("没有证据目录访问权限。") from error
        except (FileNotFoundError, NotADirectoryError) as error:
            raise NotFoundError("证据目录不存在。") from error
        except OSError as error:
            raise ConflictError("证据目录读取失败。") from error

    def list_files(self, cycle_id: str) -> tuple[list[EvidenceFile], str]:
        """仅枚举一条记录目录当前层的 JPG、JPEG 和 BMP 文件。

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
        """枚举当前周期目录内的全部普通 JPG、JPEG 和 BMP 文件。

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

        # 读取已保存的留存清单。
        record_data = self.cycle_record_service.get_record(cycle_id)["record"]
        retained_names = None
        if apply_retained and record_data is not None:
            retained_names = record_data.get("retained_evidence_filenames")

        # 只列出当前目录中的普通证据图片。
        try:
            directory = self.validate_directory(self.read_saved_directory(cycle_id))
            files = []
            with os.scandir(directory) as entries:
                for entry in entries:
                    if Path(entry.name).suffix.lower() not in EVIDENCE_IMAGE_SUFFIXES:
                        continue
                    if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                        continue
                    if retained_names is not None and entry.name not in retained_names:
                        continue

                    # 根据当前周期和文件名生成图片编号。
                    image_id = self.build_image_id(cycle_id, entry.name)
                    files.append(EvidenceFile(image_id, Path(entry.path)))
        except (NotFoundError, FileNotFoundError, NotADirectoryError):
            return (
                [],
                "missing_directory",
            )
        except (ForbiddenError, PermissionError):
            return (
                [],
                "access_denied",
            )
        except (ConflictError, OSError):
            return (
                [],
                "read_error",
            )

        # 按图片中的数值帧号排序。
        files.sort(key=lambda image: build_evidence_image_sort_key(image.path))
        return (
            files,
            "available" if files else "no_images",
        )

    def validate_selected_images(self, cycle_id: str, selected_image_ids: list[str]) -> list[str]:
        """核对人工选择的图片属于当前周期且仍可读取。

        Args:
            cycle_id: 待复核周期编号。
            selected_image_ids: 前端提交的证据图片编号。

        Returns:
            list[str]  # 去重后、按选择顺序排列的留存图片文件名
        """
        # 合并重复图片编号并要求至少选择一张。
        unique_ids = list(dict.fromkeys(selected_image_ids))
        if not unique_ids:
            raise ValidationError("请至少选择一张留存证据图片。")

        # 根据目录状态返回当前无法复核的原因。
        files, state = self.list_all_files(cycle_id)
        if state == "no_images":
            raise ValidationError("证据目录中没有可选择的 JPG / JPEG / BMP 图片。")
        if state == "missing_directory":
            raise NotFoundError("证据目录不存在，无法完成复核。")
        if state == "access_denied":
            raise ForbiddenError("没有读取证据目录的权限，无法完成复核。")
        if state == "read_error":
            raise ConflictError("证据目录读取失败，无法完成复核。")

        # 核对图片编号属于当前周期的目录。
        files_by_id = {image.image_id: image for image in files}
        if any(image_id not in files_by_id for image_id in unique_ids):
            raise ValidationError("选中的证据图片不属于当前周期或已不存在。")

        # 逐张核对选中的图片仍可打开和读取。
        retained_names = []
        for image_id in unique_ids:
            image_path = files_by_id[image_id].path
            try:
                with image_path.open("rb") as image_file:
                    os.fstat(image_file.fileno())
                    image_file.read(1)
            except PermissionError as error:
                raise ForbiddenError("没有读取选中证据图片的权限，无法完成复核。") from error
            except (FileNotFoundError, NotADirectoryError) as error:
                raise NotFoundError("选中的证据图片已不存在，无法完成复核。") from error
            except OSError as error:
                raise ConflictError("选中的证据图片不可读取，无法完成复核。") from error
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
            raise NotFoundError("周期记录不存在。")

        # 核对复核记录中已有留存清单。
        retained_names = record.get("retained_evidence_filenames")
        if not record.get("reviewed_at") or not isinstance(retained_names, list) or not retained_names:
            raise ConflictError("该记录没有有效的留存证据清单。")

        # 读取待清理文件和目录状态。
        files, state = self.list_all_files(cycle_id)
        deleted_count = 0
        failed_count = 0

        # 目录不可用时记为待清理。
        if state in ("missing_directory", "access_denied", "read_error"):
            failed_count = max(1, len(files))
        else:
            # 逐张删除留存清单外的普通图片。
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

        # 保存本次清理状态，优先经由周期服务走统一写锁。
        cleanup_pending = failed_count > 0
        try:
            update_cleanup_status = getattr(
                self.cycle_record_service,
                "update_evidence_cleanup_status",
                None,
            )
            if update_cleanup_status is not None:
                status_saved = update_cleanup_status(
                    cycle_id,
                    cleanup_pending,
                    failed_count,
                )
            else:
                status_saved = self.cycle_record_service.cycle_record_repo.update_evidence_cleanup_status(
                    cycle_id,
                    cleanup_pending,
                    failed_count,
                )
        except sqlite3.Error:
            logger.exception("证据清理状态保存失败 cycle_id=%s", cycle_id)
            status_saved = False

        # 回写失败时返回待清理状态。
        if not status_saved:
            cleanup_pending = True
            failed_count = max(1, failed_count)
        return {
            "deleted_count": deleted_count,
            "failed_count": failed_count,
            "cleanup_pending": cleanup_pending,
        }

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
        # 按原记录核对目录授权并读取留存清单。
        saved_directory = self.read_saved_directory(cycle_id)
        record = self.cycle_record_service.get_record(cycle_id)["record"]
        retained_names = record.get("retained_evidence_filenames") if record else None
        directory = self.validate_directory(saved_directory)

        # 逐项匹配图片编号，不保存其他文件条目。
        image_path = None
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if Path(entry.name).suffix.lower() not in EVIDENCE_IMAGE_SUFFIXES:
                        continue
                    if retained_names is not None and entry.name not in retained_names:
                        continue
                    if self.build_image_id(cycle_id, entry.name) != image_id:
                        continue

                    # 拒绝与请求编号匹配的链接。
                    if entry.is_symlink():
                        raise ForbiddenError("证据图片包含链接，无法安全打开。")

                    # 只打开普通图片文件。
                    if entry.is_file(follow_symlinks=False):
                        image_path = Path(entry.path)
                    break
        except PermissionError as error:
            raise ForbiddenError("没有证据目录访问权限。") from error
        except OSError as error:
            raise NotFoundError("证据目录不可读取，请刷新后重试。") from error

        # 缺少与请求编号匹配的普通图片时返回未找到。
        if image_path is None:
            raise NotFoundError("图片已不存在，请刷新图片列表。")

        # 打开时再次拒绝链接，文件句柄固定本次响应读取的对象。
        try:
            no_follow_flag = getattr(os, "O_NOFOLLOW", 0)
            with ExitStack() as file_resources:
                image_file = file_resources.enter_context(
                    open(image_path, "rb", opener=lambda path, flags: os.open(path, flags | no_follow_flag))
                )

                # 核对图片路径仍在原证据目录中。
                opened = os.fstat(image_file.fileno())
                directory = self.validate_directory(self.read_saved_directory(cycle_id))
                current = image_path.lstat()
                resolved_path = image_path.resolve(strict=True)
                if image_path.is_symlink():
                    raise ForbiddenError("证据图片包含链接，无法安全打开。")
                if resolved_path.parent != directory:
                    raise ConflictError("图片路径已改变，请刷新后重试。")

                # 核对打开的文件与当前路径指向同一张普通图片。
                opened_identity = (opened.st_dev, opened.st_ino)
                current_identity = (current.st_dev, current.st_ino)
                if not stat.S_ISREG(opened.st_mode) or opened_identity != current_identity:
                    raise ConflictError("图片已改变，请刷新后重试。")

                # 验证完成后由响应持有并关闭文件句柄。
                file_resources.pop_all()
                return (
                    image_file,
                    image_path.name,
                    opened.st_size,
                )
        except PermissionError as error:
            raise ForbiddenError("没有证据图片访问权限。") from error
        except OSError as error:
            if error.errno == ELOOP:
                raise ForbiddenError("证据图片包含链接，无法安全打开。") from error
            raise NotFoundError("图片不可读取，请刷新后重试。") from error
