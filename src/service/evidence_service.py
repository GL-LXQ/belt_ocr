"""按数据库记录授权读取现存证据，不接受外部文件路径。"""

import hashlib
import logging
import os
import sqlite3
import stat
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from errno import ELOOP
from pathlib import Path
from time import sleep
from typing import BinaryIO

from src.config_util import read_configuration_settings
from src.evidence_order import build_evidence_image_sort_key
from src.evidence_storage import FREQUENCY_IMAGE_PATH
from src.exceptions import ConflictError, ForbiddenError, NotFoundError, ValidationError
from src.service.cycle_record_service import CycleRecordService


logger = logging.getLogger(__name__)
EVIDENCE_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".bmp")
EVIDENCE_DELETE_RETRY_DELAYS = (0.05, 0.1)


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

    def read_saved_directory(self, cycle_id: str, record: dict | None = None) -> Path:
        """读取数据库中保存的证据目录，不接受请求指定的文件路径。

        Args:
            cycle_id: 请求查看的周期编号。
            record: 已读取的周期记录，未传时按编号读取。

        Returns:
            Path("D:/evidence/session")  # 记录保存的绝对路径
        """
        # 按周期编号读取记录。
        if record is None:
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

    def get_relative_directory(self, cycle_id: str, record: dict) -> str | None:
        """返回缺失目录在当前证据根下的路径，根外目录不提供相对路径。

        Args:
            cycle_id: 请求查看的周期编号。
            record: 已定位的周期记录。

        Returns:
            用正斜线分隔的相对路径，无法对应当前根目录时为空。
        """
        # 获取当前运行配置。
        service = self.cycle_record_service
        database = service.database_provider() if service.database_provider else None

        try:
            if database is None:
                # 停机时从 YAML 读取已解析的证据根目录。
                if service.configuration_directory is None:
                    return None
                root = read_configuration_settings(service.configuration_directory)["evidence_directory"]
            else:
                # 统一运行配置中的相对路径、上级目录和目录别名。
                root = database.config.evidence_directory
                if not root.is_absolute():
                    if service.configuration_directory is None:
                        return None
                    root = service.configuration_directory / root
                root = root.resolve()
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
            return None

        # 只展示已登记目录在证据根下的部分。
        directory = self.read_saved_directory(cycle_id, record)
        if ".." in directory.parts or not directory.is_relative_to(root):
            return None
        return directory.relative_to(root).as_posix()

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

    def list_files(self, cycle_id: str, record: dict | None = None) -> tuple[list[EvidenceFile], str]:
        """仅枚举一条记录目录当前层的 JPG、JPEG 和 BMP 文件。

        Args:
            cycle_id: 请求查看的周期编号。
            record: 同一请求中已读取的周期记录。

        Returns:
            (
                [EvidenceFile("sha256", Path("D:/evidence/frame.jpg"))],  # 当前证据文件
                "available",  # 目录读取状态
            )
        """
        return self._list_files(cycle_id, apply_retained=True, record=record)

    def list_all_files(self, cycle_id: str, record: dict | None = None) -> tuple[list[EvidenceFile], str]:
        """枚举当前周期目录内的全部普通 JPG、JPEG 和 BMP 文件。

        Args:
            cycle_id: 请求处理的周期编号。
            record: 已定位的周期记录。

        Returns:
            (证据文件列表, 目录状态)  # 不应用已复核周期的留存清单
        """
        return self._list_files(cycle_id, apply_retained=False, record=record)

    def find_frequency_image(self, cycle_id: str, record: dict | None = None) -> EvidenceFile | None:
        """查找当前周期单独保存的表屏截图。

        Args:
            cycle_id: 请求查看的周期编号。
            record: 同一请求中已读取的周期记录。

        Returns:
            表屏截图的编号与路径，不可用时为空。
        """
        # 只接受周期记录中登记的固定截图路径。
        if record is None:
            record = self.cycle_record_service.get_record(cycle_id)["record"]
        if not record or record.get("frequency_image_path") != FREQUENCY_IMAGE_PATH:
            return None

        # 截图不可用时仍保留皮带图列表。
        try:
            image_path = self._resolve_frequency_image(self.read_saved_directory(cycle_id, record))
        except (NotFoundError, ForbiddenError, ConflictError):
            return None
        return EvidenceFile(self.build_image_id(cycle_id, FREQUENCY_IMAGE_PATH), image_path)

    def _list_files(
        self,
        cycle_id: str,
        apply_retained: bool,
        record: dict | None = None,
    ) -> tuple[list[EvidenceFile], str]:
        """枚举证据文件并按需要应用已保存的留存清单。"""
        # 先确认周期记录和证据目录字段存在。
        if record is None:
            record = self.cycle_record_service.get_record(cycle_id)["record"]
        saved_directory = self.read_saved_directory(cycle_id, record)

        # 读取已保存的留存清单。
        retained_names = record.get("retained_evidence_filenames") if apply_retained and record else None

        # 只列出当前目录中的普通证据图片。
        try:
            directory = self.validate_directory(saved_directory)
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

    def cleanup_unretained_images(
        self,
        cycle_id: str,
        *,
        automatic: bool = False,
        record: dict | None = None,
        month_path: Path | None = None,
    ) -> dict[str, int | bool]:
        """删除已复核周期中未列入留存清单的普通图片。

        Args:
            cycle_id: 已完成复核的周期编号。
            automatic: 自动补偿时跳过不可用目录和未变化的状态。
            record: 已定位并重新读取的周期记录。
            month_path: 已定位的月库路径，省略时按周期编号定位。

        Returns:
            dict  # 包含 deleted_count、failed_count 和 cleanup_pending
        """
        if record is None:
            record = self.cycle_record_service.get_record(cycle_id, month_path=month_path)["record"]
        if record is None:
            raise NotFoundError("周期记录不存在。")

        # 核对复核记录中的留存清单，自动补偿只接受当前层图片名。
        retained_names = record.get("retained_evidence_filenames")
        if not record.get("reviewed_at") or not isinstance(retained_names, list) or not retained_names:
            raise ConflictError("该记录没有有效的留存证据清单。")
        if automatic and any(
            not isinstance(filename, str) or not filename
            or any(separator in filename for separator in ("/", "\\", "\0"))
            or Path(filename).name != filename or Path(filename).suffix.lower() not in EVIDENCE_IMAGE_SUFFIXES
            for filename in retained_names
        ):
            raise ConflictError("留存证据清单包含无效图片文件名。")

        # 读取待清理文件和目录状态。
        files, state = self._list_files(cycle_id, apply_retained=False, record=record)
        directory_unavailable = state in ("missing_directory", "access_denied", "read_error")
        failed_files = []
        if directory_unavailable:
            deleted_count = 0
            failed_count = max(1, len(files))
        else:
            retained_set = set(retained_names)
            paths = [image.path for image in files if image.path.name not in retained_set]
            deleted_count, failed_files, directory_unavailable = self._delete_evidence_files(paths)
            failed_count = len(failed_files)

        # 自动补偿遇到不可用目录或相同错误时保留原状态，避免重复日志和写入。
        cleanup_pending = failed_count > 0
        result = {
            "deleted_count": deleted_count,
            "failed_count": failed_count,
            "cleanup_pending": cleanup_pending,
        }
        if automatic and (directory_unavailable or (
            cleanup_pending == record["evidence_cleanup_pending"]
            and failed_count == record["evidence_cleanup_failed_count"]
        )):
            return result

        # 仅记录最终删除失败，并保存本次清理状态。
        for path, error in failed_files:
            logger.error("证据图片清理失败，文件：%s", path, exc_info=error)
        try:
            update_cleanup_status = getattr(self.cycle_record_service, "update_evidence_cleanup_status", None)
            if update_cleanup_status is None:
                update_cleanup_status = self.cycle_record_service.cycle_record_repo.update_evidence_cleanup_status
            location = {"month_path": month_path} if month_path is not None else {}
            status_saved = update_cleanup_status(cycle_id, cleanup_pending, failed_count, **location)
        except sqlite3.Error:
            logger.exception("证据清理状态保存失败 cycle_id=%s", cycle_id)
            status_saved = False

        # 回写失败时返回待清理状态。
        if not status_saved:
            result.update(cleanup_pending=True, failed_count=max(1, failed_count))
        return result

    def _delete_evidence_files(self, paths: list[Path]) -> tuple[int, list[tuple[Path, OSError]], bool]:
        """先尝试删除所有文件，再分批重试权限错误。

        Args:
            paths: 同一已验证证据目录下需删除的图片路径。

        Returns:
            删除数量、最终失败的路径及异常、重试期间目录是否变得不可用。
        """
        deleted_count = 0
        failed_files = []
        blocked_files = []
        directory_unavailable = False
        for retry_delay in (0.0, *EVIDENCE_DELETE_RETRY_DELAYS):
            if not paths:
                break
            if retry_delay:
                # 整批共用等待时间，等待后重新核对目录未变为链接。
                sleep(retry_delay)
                try:
                    self.validate_directory(paths[0].parent)
                except (NotFoundError, ForbiddenError, ConflictError):
                    directory_unavailable = True
                    break

            # 删除前再次核对目标仍是普通文件。
            blocked_files = []
            for path in paths:
                try:
                    if not stat.S_ISREG(path.lstat().st_mode):
                        continue
                    path.unlink()
                    deleted_count += 1
                except FileNotFoundError:
                    deleted_count += 1
                except PermissionError as error:
                    blocked_files.append((path, error))
                except OSError as error:
                    failed_files.append((path, error))
            paths = [path for path, _ in blocked_files]

        return deleted_count, [*failed_files, *blocked_files], directory_unavailable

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
        # 核对周期记录授权的证据目录。
        record = self.cycle_record_service.get_record(cycle_id)["record"]
        saved_directory = self.read_saved_directory(cycle_id, record)
        directory = self.validate_directory(saved_directory)

        # 表屏截图按独立编号定位，皮带图继续按留存清单查找。
        frequency_id = self.build_image_id(cycle_id, FREQUENCY_IMAGE_PATH)
        relative_parent = Path()
        if image_id == frequency_id and record and record.get("frequency_image_path") == FREQUENCY_IMAGE_PATH:
            relative_parent = Path(FREQUENCY_IMAGE_PATH).parent
            image_path = self._resolve_frequency_image(saved_directory)
        else:
            retained_names = record.get("retained_evidence_filenames") if record else None
            image_path = self._resolve_belt_image(directory, cycle_id, image_id, retained_names)

        return self._open_evidence_file(image_path, lambda: self.read_saved_directory(cycle_id) / relative_parent)

    def read_listed_image(self, image: EvidenceFile, saved_directory: Path) -> bytes:
        """读取已枚举的周期原图，按打开时的实际文件和目录重新核对归属。

        Args:
            image: 当前周期目录枚举出的皮带证据文件。
            saved_directory: 同一周期记录保存的证据目录。

        Returns:
            原图编码字节。
        """
        image_file, _, _ = self._open_evidence_file(image.path, lambda: saved_directory)
        with image_file:
            return image_file.read()

    def _open_evidence_file(
        self, image_path: Path, read_directory: Callable[[], Path],
    ) -> tuple[BinaryIO, str, int]:
        """按当前授权目录安全打开证据，由调用方关闭句柄。"""
        # 打开时再次拒绝链接，文件句柄固定本次响应读取的对象。
        try:
            no_follow_flag = getattr(os, "O_NOFOLLOW", 0)
            with ExitStack() as file_resources:
                image_file = file_resources.enter_context(
                    open(image_path, "rb", opener=lambda path, flags: os.open(path, flags | no_follow_flag))
                )

                # 核对图片路径仍在原证据目录中。
                opened = os.fstat(image_file.fileno())
                directory = self.validate_directory(read_directory())
                current = image_path.lstat()
                if image_path.is_symlink():
                    raise ForbiddenError("证据图片包含链接，无法安全打开。")
                if image_path.resolve(strict=True).parent != directory:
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

    def _resolve_frequency_image(self, directory: Path) -> Path:
        """核对频率截图位于固定子目录并且是普通文件。"""
        # 拒绝截图子目录及其上层目录中的链接。
        relative_path = Path(FREQUENCY_IMAGE_PATH)
        frequency_directory = self.validate_directory(directory / relative_path.parent)
        image_path = frequency_directory / relative_path.name

        # 查看文件本身，拒绝符号链接和非普通文件。
        try:
            image_mode = image_path.lstat().st_mode
            if stat.S_ISLNK(image_mode):
                raise ForbiddenError("证据图片包含链接，无法安全打开。")
            if stat.S_ISREG(image_mode):
                return image_path
        except PermissionError as error:
            raise ForbiddenError("没有证据图片访问权限。") from error
        except OSError as error:
            raise NotFoundError("图片不可读取，请刷新后重试。") from error
        raise NotFoundError("图片已不存在，请刷新图片列表。")

    def _resolve_belt_image(
        self,
        directory: Path,
        cycle_id: str,
        image_id: str,
        retained_names: list[str] | None,
    ) -> Path:
        """在周期目录当前层查找对应的皮带证据图片。"""
        # 逐项匹配允许查看的图片编号。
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
                        return Path(entry.path)
                    break
        except PermissionError as error:
            raise ForbiddenError("没有证据目录访问权限。") from error
        except OSError as error:
            raise NotFoundError("证据目录不可读取，请刷新后重试。") from error
        raise NotFoundError("图片已不存在，请刷新图片列表。")
