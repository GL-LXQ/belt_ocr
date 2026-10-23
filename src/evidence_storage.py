"""逐帧编码并保存证据图片，记录并清理本次新建的文件和目录。"""

from collections.abc import Callable
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import time

from src.camera.hikrobot_sdk import CameraFrame
from src.exceptions import EvidenceWriteError, ImageEncodingError, MvsError
from src.models import CycleFrame


logger = logging.getLogger(__name__)


def save_cls_diagnostics(evidence_directory: Path, diagnostics: dict, machine_id: str, cycle_id: str) -> None:
    """保存实际 CLS 输入和完整结果，失败时记录错误并清理本次文件。

    Args:
        evidence_directory: 已确定归属的周期证据目录。
        diagnostics: 当前周期的 CLS 轮次、输入像素和模型结果。
        machine_id: 证据所属机器编号。
        cycle_id: 证据所属周期编号。

    Returns:
        None，诊断保存失败不向业务流程抛出异常。
    """
    created_paths = []
    created_directories = []
    try:
        # 核对证据目录对应的机器和周期身份。
        if (diagnostics["machine_id"], diagnostics["cycle_id"]) != (machine_id, cycle_id):
            raise ValueError("CLS 诊断与证据目录的机器或周期身份不匹配")

        # 独占创建诊断目录，保留已有文件。
        directory = evidence_directory / "cls"
        missing_directories = collect_missing_directories(directory)
        directory.mkdir(parents=True, exist_ok=False)
        created_directories.extend(missing_directories)

        # 逐轮无损编码实际输入像素，JSON 中仅保留相对文件路径。
        import cv2

        report = {name: value for name, value in diagnostics.items() if name != "rounds"}
        report["rounds"] = []
        for round_record in diagnostics["rounds"]:
            candidates = []
            for candidate in round_record["candidates"]:
                image_path = directory / candidate["input_path"]
                encoded, image_bytes = cv2.imencode(".png", candidate["image"])
                if not encoded:
                    raise ValueError("CLS 输入图片 PNG 编码失败")

                # 登记本次新建的候选图片和目录。
                created_directories.extend(collect_missing_directories(image_path.parent))
                created_paths.append(image_path)

                # 原子写入候选图片，并从 JSON 记录中移除像素数组。
                save_evidence_image(image_bytes.tobytes(), image_path)
                candidates.append({
                    name: value for name, value in candidate.items() if name != "image"
                })
            report["rounds"].append({
                **round_record,
                "candidates": candidates,
            })

        # 保留原始浮点精度，原子写入当前周期的诊断汇总。
        report_path = directory / "results.json"
        report_bytes = json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8")
        created_paths.append(report_path)
        save_evidence_image(report_bytes, report_path)
    except Exception:
        logger.exception(
            "CLS 诊断保存失败 machine_id=%s cycle_id=%s", machine_id, cycle_id
        )
        cleanup_evidence_write(EvidenceWriteResult(
            created_image_paths=tuple(created_paths),
            created_directory_paths=tuple(created_directories),
        ))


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
) -> EvidenceWriteResult:
    """逐帧编码并保存证据图片，失败时清理本次新建的图片。

    Args:
        evidence_directory: 本轮证据图片的保存目录。
        evidence_frames: 按保存顺序排列的本轮证据帧。
        encode_image: 将原始相机帧编码为指定格式字节的同步函数。
        evidence_image_format: 本轮监测确定的保存格式，接受 jpg 或 bmp。
        machine_id: 本轮证据所属的机器编号。
        cycle_id: 本轮证据所属的完整周期编号。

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

        # 将完整写入的临时文件替换为正式证据图片。
        os.replace(temporary_path, image_path)
    finally:
        # 删除写入失败后可能留下的临时文件。
        if temporary_path.exists():
            temporary_path.unlink()
