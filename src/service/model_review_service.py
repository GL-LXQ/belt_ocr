"""生成模型复核建议，并按操作员确认的建议版本逐条结案。"""

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from threading import Event
from typing import Literal
from uuid import uuid4

from src.async_utils import run_blocking_operation
from src.exceptions import AppError, ConflictError, ModelReviewCleanupError, ValidationError
from src.repo.sqlite_config import DATABASE_WRITE_LOCK
from src.service.cycle_record_service import CycleRecordService, prepare_reviewed_items
from src.service.evidence_service import EvidenceService
from src.service.model_review_adapter import suggest_model_review

logger = logging.getLogger(__name__)

MODEL_REVIEW_REASONS = frozenset({
    "初筛无合格图片", "无法确定文字方向", "未识别出有效文字",
    "缺少 8位", "相机采集中途断帧",
})

ReviewOutcome = Literal["succeeded", "failed", "skipped", "cancelled"]


class ModelReviewService:
    """协调历史记录、证据图片与模拟模型适配器。"""

    def __init__(self, cycle_record_service: CycleRecordService) -> None:
        self.records = cycle_record_service
        self.evidence = EvidenceService(cycle_record_service)
        self.repository = cycle_record_service.cycle_record_repo

    def list_candidates(self, cancel_event: Event | None = None) -> list[str]:
        """读取过去 30 天内未尝试、含文字或采集原因的周期编号。"""
        end_time = datetime.now(timezone.utc)
        start_time = end_time - timedelta(days=30)
        return [
            cycle_id for cycle_id, reason in self.repository.iter_model_review_candidates(
                start_time.isoformat(), end_time.isoformat(), cancel_event,
            )
            if MODEL_REVIEW_REASONS.intersection(reason.split("；"))
        ]

    async def review_cycle(self, cycle_id: str, cancel_event: Event, *, automatic: bool = False) -> ReviewOutcome:
        """对一个未结案周期执行适配器并条件写回建议或失败原因。

        Args:
            cycle_id: 计划处理的周期编号。
            cancel_event: 停止信号，写入前在工作线程内再次确认。
            automatic: 定时扫描后可能已有手动预审结论，只处理从未尝试的周期。

        Returns:
            成功、失败、已结案跳过或取消。
        """
        record = (await run_blocking_operation(self.records.get_record, cycle_id))["record"]
        if record is None or not record["needs_review"] or record["reviewed_at"] is not None:
            return "skipped"
        if automatic and (record["model_review_suggestion"] is not None or record["model_review_error"] is not None):
            return "skipped"

        async def write_outcome(
            *, suggestion_json: str | None = None, error_message: str | None = None,
        ) -> ReviewOutcome:
            """写回当前周期的建议或失败原因，并返回任务统计结果。"""
            saved = await run_blocking_operation(
                self._save_result, cycle_id, suggestion_json, error_message, cancel_event,
            )
            if saved:
                return "succeeded" if error_message is None else "failed"
            return "cancelled" if cancel_event.is_set() else "skipped"

        try:
            files, _ = await run_blocking_operation(self.evidence.list_files, cycle_id, record)
        except AppError as error:
            return await write_outcome(error_message=str(error))

        # 适配器是外部执行边界，单周期异常保存为该周期的失败。
        try:
            suggestion = await suggest_model_review(record, files, cancel_event)
        except ModelReviewCleanupError:
            raise
        except AppError as error:
            return await write_outcome(error_message=str(error))
        except Exception as error:
            logger.warning("模型预审执行失败：%s", cycle_id, exc_info=True)
            return await write_outcome(error_message=str(error) or "模型预审执行失败。")

        try:
            items = prepare_reviewed_items(suggestion["items"])
            if not items:
                raise ValidationError("模型建议至少需要一条有效文字。")
            selected_ids = [
                EvidenceService.build_image_id(cycle_id, filename) for filename in suggestion["retained_filenames"]
            ]
            retained = await run_blocking_operation(self.evidence.validate_selected_images, cycle_id, selected_ids)
        except AppError as error:
            return await write_outcome(error_message=str(error))

        suggestion_json = json.dumps({
            "revision": uuid4().hex,
            "items": items,
            "retained_filenames": retained,
            "model_id": suggestion["model_id"],
        }, ensure_ascii=False)
        return await write_outcome(suggestion_json=suggestion_json)

    def _save_result(
        self, cycle_id: str, suggestion: str | None, error: str | None, cancel_event: Event,
    ) -> bool:
        """按可取消的短间隔等待写锁，再尝试提交单条预审结果。"""
        while not cancel_event.is_set():
            if DATABASE_WRITE_LOCK.acquire(timeout=0.05):
                try:
                    return self.repository.save_model_review(cycle_id, suggestion, error, cancel_event)
                finally:
                    DATABASE_WRITE_LOCK.release()
        return False

    def confirmation_preview(self, cycle_ids: list[str]) -> dict:
        """读取批量结案的建议版本、预计留删数量和缺项提示。"""
        preview = {
            "entries": [],
            "skipped": [],
            "retained_count": 0,
            "delete_count": 0,
            "missing_eight_count": 0,
            "missing_frequency_count": 0,
        }
        for cycle_id in cycle_ids:
            record = self.records.get_record(cycle_id)["record"]
            if record is None or not record["needs_review"] or record["reviewed_at"] is not None:
                preview["skipped"].append({"cycle_id": cycle_id, "reason": "记录不存在或已结案。"})
                continue
            suggestion = record["model_review_suggestion"]
            if suggestion is None:
                reason = record["model_review_error"] or "尚无模型预审建议。"
                preview["skipped"].append({"cycle_id": cycle_id, "reason": reason})
                continue

            # 只统计周期的皮带图，提交时仍由人工复核流程校验当前文件。
            try:
                files, state = self.evidence.list_files(cycle_id, record)
            except AppError as error:
                preview["skipped"].append({"cycle_id": cycle_id, "reason": str(error)})
                continue
            retained_names = set(suggestion["retained_filenames"])
            if state != "available" or not retained_names.issubset(image.path.name for image in files):
                preview["skipped"].append({
                    "cycle_id": cycle_id, "reason": "模型推荐的证据图片已不可用。",
                })
                continue
            preview["entries"].append({"cycle_id": cycle_id, "revision": suggestion["revision"]})
            preview["retained_count"] += len(retained_names)
            preview["delete_count"] += len(files) - len(retained_names)
            if not any(item["category"] == "8" and len(item["text"]) == 8 for item in suggestion["items"]):
                preview["missing_eight_count"] += 1
            if record["final_frequency_hz"] is None:
                preview["missing_frequency_count"] += 1
        return preview

    def confirm(self, entries: list[dict[str, str]]) -> dict:
        """逐条提交操作员确认的建议，汇总结案及实际清理结果。"""
        outcomes = []
        for entry in entries:
            cycle_id = entry["cycle_id"]
            try:
                result = self.records.complete_review(cycle_id, expected_model_review_revision=entry["revision"])
            except AppError as error:
                status = "skipped" if isinstance(error, ConflictError) and error.data is True else "failed"
                outcomes.append({"cycle_id": cycle_id, "status": status, "reason": str(error)})
            except (OSError, sqlite3.OperationalError) as error:
                logger.warning("批量复核保存失败：%s", cycle_id, exc_info=True)
                outcomes.append({"cycle_id": cycle_id, "status": "failed", "reason": str(error)})
            else:
                outcomes.append({"cycle_id": cycle_id, "status": "succeeded", **result})
        return {"entries": outcomes}
