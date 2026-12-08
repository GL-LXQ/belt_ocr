"""按待复核周期编排离线重扫，全批复用一个独立 OCR 进程。"""

import asyncio
import logging
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from threading import Event
from typing import Literal

from src.async_utils import run_blocking_operation
from src.config_util import load_config
from src.exceptions import ConflictError, ForbiddenError, NotFoundError, OcrAbortedError
from src.ocr_pipeline.config import load_ocr_pipeline_config
from src.ocr_pipeline.ocr_subprocess import OcrProcess, RescanImageError
from src.service.cycle_record_service import CycleRecordService
from src.service.evidence_service import EvidenceService


logger = logging.getLogger(__name__)
RescanOutcome = Literal["updated", "unchanged", "skipped", "failed"]


class RescanCleanupError(RuntimeError):
    """重扫未能确认 OCR 子进程及其资源已释放。"""


class RescanEvidenceError(RuntimeError):
    """当前周期没有可读取的皮带证据。"""


class CycleRescanService:
    """重扫近期 OCR 待复核记录，按单条事务写回有效结果。"""

    def __init__(self, configuration_directory: Path, cycle_record_service: CycleRecordService) -> None:
        self.configuration_directory = configuration_directory
        self.records = cycle_record_service
        self.evidence = EvidenceService(cycle_record_service)

    async def run(
        self,
        stop_requested: Event,
        *,
        on_started: Callable[[int], None],
        on_result: Callable[[RescanOutcome], None],
        scheduled: bool = False,
    ) -> str:
        """扫描最近的待复核周期，再逐条推理和结算。

        Args:
            stop_requested: 宿主设置的停止信号。
            on_started: 全部月库扫描完成后接收候选数。
            on_result: 每条已结算记录的结果。
            scheduled: 定时重扫回看 48 小时，手动重扫回看 30 天。

        Returns:
            批次结束后可供用户查看的说明。
        """
        rescan_name = "定时重扫" if scheduled else "重扫"
        scan_options = {"lookback": timedelta(hours=48)} if scheduled else {}
        candidates = await run_blocking_operation(self.records.list_rescan_candidates, stop_requested, **scan_options)
        if stop_requested.is_set():
            return f"{rescan_name}已停止。"
        on_started(len(candidates))
        if not candidates:
            if scheduled:
                return "定时重扫已完成，近 48 小时没有待重扫记录。"
            return "近 30 天没有需要重扫的记录。"

        # 候选扫描和配置读取成功后才启动专属进程。
        config = await run_blocking_operation(load_config, self.configuration_directory)
        config_path = self.configuration_directory / "config.yaml"
        ocr_config = await run_blocking_operation(load_ocr_pipeline_config, config_path)
        if stop_requested.is_set():
            return f"{rescan_name}已停止。"
        process = OcrProcess(config_path, image_batch_size=ocr_config.ocr.image_batch_size)
        timeout_seconds = config.ocr_result_timeout_ms / 1000

        async def abort_on_stop() -> None:
            # 监督线程需要收到停止信号才能打断阻塞的推理通信。
            while not stop_requested.is_set():
                await asyncio.sleep(0.05)
            process.request_abort()

        abort_task = asyncio.create_task(abort_on_stop())
        try:
            await process.run_operation(process.initialize)
            for month_path, cycle_id in candidates:
                if stop_requested.is_set():
                    break
                outcome = await self._rescan_record(
                    process, month_path, cycle_id, timeout_seconds, stop_requested, rescan_name,
                )
                if outcome is not None:
                    on_result(outcome)
        except OcrAbortedError:
            if not stop_requested.is_set():
                raise
        finally:
            abort_task.cancel()
            await asyncio.gather(abort_task, return_exceptions=True)
            try:
                await process.close_async()
            except RuntimeError as error:
                raise RescanCleanupError(f"重扫 OCR 资源清理失败：{error}") from error

        return f"{rescan_name}已停止。" if stop_requested.is_set() else f"{rescan_name}已完成。"

    async def _rescan_record(
        self,
        process: OcrProcess,
        month_path: Path,
        cycle_id: str,
        timeout_seconds: float,
        stop_requested: Event,
        rescan_name: str,
    ) -> RescanOutcome | None:
        """处理一个候选周期，允许目录读取期间人工完成复核。"""
        current = await run_blocking_operation(self.records.get_record, cycle_id, month_path=month_path)
        record = current["record"]
        if not _is_pending_rescan(record):
            return "skipped"

        try:
            files, state = await run_blocking_operation(self.evidence.list_all_files, cycle_id, record)
            if state != "available":
                raise RescanEvidenceError(_EVIDENCE_STATE_MESSAGES[state])
            directory = self.evidence.read_saved_directory(cycle_id, record)

            # 按采集顺序读取证据，每帧交给 OCR 子进程一次。
            def read_frame(index: int) -> bytes:
                if stop_requested.is_set():
                    raise OcrAbortedError("重扫已停止。")
                return self.evidence.read_listed_image(files[index], directory)

            result = await process.run_operation(
                process.rescan_cycle, str(record["machine_id"]), cycle_id, len(files), read_frame, timeout_seconds,
            )
        except (NotFoundError, ForbiddenError, ConflictError, OSError, RescanEvidenceError, RescanImageError) as error:
            if stop_requested.is_set():
                return None
            # 人工结案可能同时删除未选择的图片，只将仍待复核周期计为读图失败。
            current = await run_blocking_operation(self.records.get_record, cycle_id, month_path=month_path)
            if not _is_pending_rescan(current["record"]):
                return "skipped"
            logger.warning("%s读取证据失败 cycle_id=%s，原因：%s", rescan_name, cycle_id, error)
            return "failed"

        if stop_requested.is_set():
            return None
        if result is None:
            return "unchanged"
        items = [{"category": "long" if len(text) > 8 else str(len(text)), "text": text} for text in result.texts]
        retained_names = [files[index].path.name for index in result.frame_indices]
        outcome = await run_blocking_operation(
            self.records.save_rescan_result, cycle_id, month_path, items, retained_names, stop_requested,
        )
        if outcome != "not_updated":
            return "updated"
        return None if stop_requested.is_set() else "skipped"


_EVIDENCE_STATE_MESSAGES = {
    "missing_directory": "证据目录不存在。",
    "access_denied": "没有证据目录访问权限。",
    "read_error": "证据目录读取失败。",
    "no_images": "周期没有可用的皮带图片。",
}


def _is_pending_rescan(record: dict | None) -> bool:
    """判断已扫描候选在推理或错误结算前是否仍可重扫。"""
    return (
        record is not None
        and record["needs_review"]
        and record["reviewed_at"] is None
        and record["reviewed_lines"] is None
    )
