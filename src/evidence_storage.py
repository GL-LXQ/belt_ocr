"""逐帧编码并保存证据图片，记录并清理本次新建的文件和目录。"""

from collections.abc import Callable
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import time

import cv2
import numpy as np

from src.camera.hikrobot_sdk import CameraFrame
from src.exceptions import EvidenceWriteError, ImageEncodingError, MvsError
from src.models import CycleFrame


logger = logging.getLogger(__name__)
FREQUENCY_IMAGE_PATH = "frequency/frequency.jpg"


@dataclass(frozen=True)
class EvidenceWriteResult:
    """保存本轮证据时实际新建的文件和目录。"""

    created_image_paths: tuple[Path, ...]
    created_directory_paths: tuple[Path, ...]


def save_evidence_images(
    evidence_directory: Path,
    evidence_frames: tuple[CycleFrame, ...],
    encode_image: Callable[[CameraFrame], bytes],
    evidence_image_format: str = "jpg",
    *,
    machine_id: str | None = None,
    cycle_id: str | None = None,
    frequency_image: np.ndarray | None = None,
) -> EvidenceWriteResult:
    """逐帧编码并保存证据图片，失败时清理本次新建的图片。

    Args:
        evidence_directory: 本轮证据图片的保存目录。
        evidence_frames: 按保存顺序排列的本轮证据帧。
        encode_image: 将原始相机帧编码为指定格式字节的同步函数。
        evidence_image_format: 本轮监测确定的保存格式，接受 jpg 或 bmp。
        machine_id: 本轮证据所属的机器编号。
        cycle_id: 本轮证据所属的完整周期编号。
        frequency_image: 本轮频率仪表屏截图，没有截图时为空。

    Returns:
        返回示例：
            EvidenceWriteResult(
                created_image_paths=(Path("evidence/cycle/frame.jpg"),),
                created_directory_paths=(Path("evidence/cycle"),),
            )  # 本轮实际新建的图片和目录
    """
    # 记录本次实际新建的证据图片路径。
    created_image_paths: list[Path] = []
    created_directory_paths: list[Path] = []

    # 设置正常保存的统计文案。
    storage_result_format = "已写入：%s张"

    # 记录本轮编码、磁盘写入和总耗时。
    storage_started_at = time.perf_counter()
    encoding_duration_seconds = 0.0
    writing_duration_seconds = 0.0
    saved_image_count = 0
    try:
        # 按传入顺序处理证据帧，跳过已有图片。
        for frame in evidence_frames:
            image_filename = f"{frame.frame_id}.{evidence_image_format}"
            image_path = evidence_directory / image_filename
            if image_path.exists():
                continue

            # 编码当前相机帧，保留 SDK 错误并包装其他编码异常。
            encoding_started_at = time.perf_counter()
            try:
                image_data = encode_image(frame.camera_frame)
            except MvsError:
                raise
            except Exception as error:
                raise ImageEncodingError("相机图片编码失败") from error
            finally:
                encoding_duration_seconds += time.perf_counter() - encoding_started_at

            # 在写入前登记本次新建的文件和目录。
            created_image_paths.append(image_path)
            missing_directories = collect_missing_directories(image_path.parent)
            for directory_path in missing_directories:
                if directory_path not in created_directory_paths:
                    created_directory_paths.append(directory_path)

            # 原子保存图片并累计本帧磁盘写入耗时。
            writing_started_at = time.perf_counter()
            try:
                save_evidence_image(image_data, image_path)
            finally:
                writing_duration_seconds += time.perf_counter() - writing_started_at
            saved_image_count += 1

        # 将表屏截图单独保存为 JPEG。
        if frequency_image is not None:
            frequency_path = evidence_directory / FREQUENCY_IMAGE_PATH
            frequency_directory = frequency_path.parent
            if frequency_directory.is_symlink() or frequency_directory.is_junction() or frequency_path.is_symlink():
                raise EvidenceWriteError("频率证据路径包含链接")
            if frequency_path.exists() and not frequency_path.is_file():
                raise EvidenceWriteError("频率证据路径不是普通文件")
            if not frequency_path.exists():
                try:
                    encoded, image_buffer = cv2.imencode(".jpg", frequency_image)
                except cv2.error as error:
                    raise ImageEncodingError("频率证据 JPEG 编码失败") from error
                if not encoded:
                    raise ImageEncodingError("频率证据 JPEG 编码失败")

                # 登记本次新建的表屏文件和目录，再写入磁盘。
                created_image_paths.append(frequency_path)
                for directory_path in collect_missing_directories(frequency_directory):
                    if directory_path not in created_directory_paths:
                        created_directory_paths.append(directory_path)
                save_evidence_image(image_buffer.tobytes(), frequency_path)
    except Exception as error:
        # 设置失败保存及清理尝试的统计文案。
        storage_result_format = "失败前写入：%s张，结果：保存失败，已尝试清理"

        # 尝试清理本次新建的证据文件和目录。
        cleanup_evidence_write(
            EvidenceWriteResult(
                created_image_paths=tuple(created_image_paths),
                created_directory_paths=tuple(created_directory_paths),
            )
        )

        # 将文件操作错误转换为证据图片写入异常。
        if isinstance(error, OSError):
            raise EvidenceWriteError("证据图片写入失败") from error
        raise
    finally:
        # 每轮汇总保存格式、图片数量及各阶段耗时。
        logger.debug(
            "证据保存统计，格式：%s，图片：%s张，"
            + storage_result_format
            + "，编码：%.1fms，写盘：%.1fms，总耗时：%.1fms",
            evidence_image_format.upper(),
            len(evidence_frames),
            saved_image_count,
            encoding_duration_seconds * 1000,
            writing_duration_seconds * 1000,
            (time.perf_counter() - storage_started_at) * 1000,
            extra={
                "machine_id": machine_id,
                "cycle_id": cycle_id,
            },
        )
    return EvidenceWriteResult(
        created_image_paths=tuple(created_image_paths),
        created_directory_paths=tuple(created_directory_paths),
    )


def collect_missing_directories(directory_path: Path) -> tuple[Path, ...]:
    """收集保存前不存在的目录，顺序为从上级目录到目标目录。

    Args:
        directory_path: 需要保存证据图片的目录。

    Returns:
        返回示例：
            (
                Path("evidence"),  # 保存前不存在的上级目录
                Path("evidence/cycle"),  # 保存前不存在的目标目录
            )
    """
    missing_directories: list[Path] = []
    current_directory = directory_path
    while not current_directory.exists():
        missing_directories.append(current_directory)
        current_directory = current_directory.parent
    missing_directories.reverse()
    return tuple(missing_directories)


def cleanup_evidence_write(write_result: EvidenceWriteResult) -> None:
    """删除本次保存新建的证据图片和空目录。

    Args:
        write_result: 本次保存实际新建的文件和目录。

    Returns:
        返回示例：
            None  # 本次新建路径已尽量清理
    """
    # 先删除本次新建的图片，保留其他周期已有文件。
    for image_path in write_result.created_image_paths:
        try:
            image_path.unlink(missing_ok=True)
        except OSError:
            logger.exception("证据图片清理失败，文件：%s", image_path)

    # 再从目标目录向上删除本次新建的空目录。
    for directory_path in reversed(write_result.created_directory_paths):
        try:
            directory_path.rmdir()
        except OSError:
            pass


def save_evidence_image(image_data: bytes, image_path: Path) -> None:
    """将图片写入临时文件并同步到磁盘，再替换正式图片。

    Args:
        image_data: 完整图片文件字节。
        image_path: 本轮证据文件路径。

    Returns:
        返回示例：
            None  # 图片已保存，失败时抛出文件操作异常
    """
    # 为本帧生成临时文件路径。
    temporary_path = image_path.with_suffix(image_path.suffix + ".partial")
    try:
        # 创建证据图片目录。
        image_path.parent.mkdir(parents=True, exist_ok=True)

        # 将图片写入临时文件并同步到磁盘。
        with temporary_path.open("wb") as evidence_file:
            written_length = evidence_file.write(image_data)
            if written_length != len(image_data):
                raise OSError("证据图片未完整写入")
            evidence_file.flush()
            os.fsync(evidence_file.fileno())

        # Windows 共享占用时短暂等待，复用已经刷盘的临时图片。
        for retry_delay in (0.05, 0.05, None):
            try:
                os.replace(temporary_path, image_path)
            except OSError as error:
                if getattr(error, "winerror", None) != 32 or retry_delay is None:
                    raise
                time.sleep(retry_delay)
            else:
                break
    finally:
        # 临时文件可能仍被占用，清理失败只记日志，保留写入首因。
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            logger.exception("证据临时文件清理失败，文件：%s", temporary_path)
