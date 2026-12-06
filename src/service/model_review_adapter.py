"""提供可取消的本地模型预审占位实现。"""

import asyncio
from threading import Event

from src.async_utils import run_blocking_operation
from src.exceptions import ValidationError
from src.service.cycle_record_service import ALPHANUMERIC_PATTERN
from src.service.evidence_service import EvidenceFile


def find_readable_image(files: list[EvidenceFile], cancel_event: Event) -> str | None:
    """从已有顺序的皮带证据图里选出首张可读取的文件。"""
    for image in files:
        if cancel_event.is_set():
            return None
        try:
            with image.path.open("rb") as image_file:
                if image_file.read(1):
                    return image.path.name
        except OSError:
            # 当前文件可能已移走或不可访问，继续找本周期的可用图片。
            continue
    return None


async def suggest_model_review(
    record: dict, files: list[EvidenceFile], cancel_event: Event,
) -> dict:
    """模拟模型推理，返回可直接用作人工预填的文字和首张可用图。

    Args:
        record: 已读取的周期记录，包含原始 OCR、周期编号和复核原因。
        files: 已按帧号排序的皮带证据图。
        cancel_event: 停止当前任务的信号。

    Returns:
        建议的文字、留图文件名和模拟模型标识。
    """
    # 模拟可被取消的在途推理，并等待实际的文件操作结束。
    await asyncio.sleep(0.25)
    filename = await run_blocking_operation(find_readable_image, files, cancel_event)
    if cancel_event.is_set():
        raise asyncio.CancelledError
    if filename is None:
        raise ValidationError("没有可读取的皮带证据图片。")

    # 保留原 OCR 中合法且可放入现有复核表单的文字。
    items = []
    for category, limit in (("long", 1), ("8", 10), ("3", 1), ("2", 1)):
        choices = [
            {"category": category, "text": item["text"]}
            for item in record["recognized_items"]
            if item["category"] == category and ALPHANUMERIC_PATTERN.fullmatch(item["text"])
        ]
        items.extend(choices[:limit])
    return {
        "items": items or [{"category": "long", "text": "MOCK00001"}],
        "retained_filenames": [filename],
        "model_id": "mock",
    }
