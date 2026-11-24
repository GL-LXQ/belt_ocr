"""处理一轮 OCR，包括帧整理、帧筛选、文字识别和最终结果生成。"""

import logging
import math
import numpy as np
import re
import threading
import time
from collections import Counter, defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import combinations
from pathlib import Path

import cv2

from src.models import CycleFrame, OCRResult
from src.config_util import (
    DEFAULT_CAMERA_REGION,
    DEFAULT_QUALIFIED_FRAME_COUNT,
    DisplacementFilterConfig,
    load_displacement_filter_config,
)
from src.exceptions import OCRProcessingError
from src.camera.hikrobot_sdk import CameraFrame, convert_mono8_frame_to_array
from src.ocr_pipeline.displacement_filter import CycleDisplacementFilter, DisplacementFilterResult
from src.ocr_pipeline.image_filters import (
    EDGE_RATIO,
    MIN_CLUSTER_COMPONENT_COUNT,
    analyze_edge_text,
    analyze_no_text_frame,
)
from src.ocr_pipeline.config import load_config
from src.ocr_pipeline.ocr_subprocess import OcrProcess
from src.ocr_pipeline.image_preprocess import ImagePreprocessor
from src.ocr_pipeline.types import PreparedOCRFrame, PreparedROIFrame
from src.ocr_pipeline.ocr_worker_pool import OcrWorkerPool


logger = logging.getLogger(__name__)

TEXT_CATEGORY_ORDER = {
    ">8 位": 1,
    "8 位": 2,
    "3 位": 3,
    "2 位": 4,
}


def normalize_text(text: str) -> str:
    """检查单行 REC 原文，合格后去除空白并转为大写。

    Args:
        text: OCR 模型返回的原始文字。

    Returns:
        规范化文字。含白名单外字符或没有有效文字时返回空串。
    """
    if re.search(r"[^A-Za-z0-9\s]", text):
        return ""
    return "".join(text.split()).upper()


@dataclass
class FrameProcessingStats:
    """保存一个周期图片准备阶段的数量和耗时。"""

    raw_frame_count: int
    roi_frame_count: int = 0
    no_text_remaining_count: int = 0
    edge_remaining_count: int = 0
    displacement_remaining_count: int = 0
    enhanced_count: int = 0
    roi_elapsed_ms: float = 0.0
    no_text_elapsed_ms: float = 0.0
    edge_elapsed_ms: float = 0.0
    enhancement_elapsed_ms: float = 0.0
    preparation_elapsed_ms: float = 0.0


class PreparedFrameSelection(tuple):
    """保存选中的合格原始帧和按相同顺序准备好的增强帧。"""

    def __new__(
        cls,
        frames: tuple[CycleFrame, ...],
        prepared_frames: tuple[PreparedOCRFrame, ...],
        stats: FrameProcessingStats | None = None,
    ) -> "PreparedFrameSelection":
        """创建同时保存原始帧和增强帧的选择结果。

        Args:
            frames: 按采集顺序保留的合格原始帧。
            prepared_frames: 与合格原始帧一一对应的增强帧。
            stats: 当前周期的图片准备统计，可选。

        Returns:
            PreparedFrameSelection(...)  # 带有原始帧和增强帧的选择结果
        """
        instance = super().__new__(cls, frames)
        instance.prepared_frames = tuple(prepared_frames)
        instance.stats = stats
        return instance


class TextRecognizer:
    """管理 OCR 进程池的使用，并提供帧筛选、识别和结果整理流程。"""

    def __init__(self, configuration_directory: Path, *, ocr_pool: OcrWorkerPool | None = None) -> None:
        """初始化 OCR 配置和独立 Worker 进程池。

        Args:
            configuration_directory: 当前运行使用的配置目录。
            ocr_pool: 测试可注入受控的 Worker 进程池。

        Returns:
            返回示例：
                None  # OCR 访问控制和进程引用已初始化
        """
        # 从当前配置目录读取统一配置文件。
        resolved_configuration_directory = configuration_directory.resolve()
        self.configuration_path = resolved_configuration_directory / "config.yaml"
        config = load_config(self.configuration_path)
        self.final_text_min_confidence = config.ocr.final_text_min_confidence
        self.cycle_debug_enabled = config.diagnostics.enabled
        self.cycle_debug_output_dir = (resolved_configuration_directory / config.diagnostics.output_dir).resolve()
        self.cycle_debug_max_cycles = config.diagnostics.max_cycles
        self.displacement_filter_config = load_displacement_filter_config(self.configuration_path)
        self._displacement_filters: dict[tuple[str, str], CycleDisplacementFilter] = {}
        self._active_screening_cycles: set[tuple[str, str]] = set()
        self._displacement_filter_lock = threading.Lock()

        # 复用图像增强器，不在本进程加载 OCR 模型。
        self.preprocessor = ImagePreprocessor(config.preprocess)

        # 按配置创建独立 Worker，暂不启动子进程。
        if ocr_pool is None:
            ocr_pool = OcrWorkerPool(
                self.configuration_path,
                worker_count=config.ocr.worker_count,
                image_batch_size=config.ocr.image_batch_size,
            )
        self.ocr_pool = ocr_pool

    # OCR Worker 初始化、访问和生命周期管理。

    @asynccontextmanager
    async def acquire_ocr_access(self) -> AsyncIterator[OcrProcess]:
        """等待空闲 OCR Worker，并在退出上下文时自动释放。

        Args:
            无外部参数。

        Returns:
            返回示例：
                OcrProcess(...)  # 进入上下文后独占该 Worker 的使用权
        """
        # 取得空闲 Worker，退出上下文时归还。
        async with self.ocr_pool.acquire() as ocr_process:
            yield ocr_process

    def initialize(self) -> None:
        """初始化本次监测使用的全部 OCR Worker。

        Args:
            无外部参数。

        Returns:
            None  # 子进程模型已就绪
        """
        self.ocr_pool.initialize()

    async def initialize_async(self) -> None:
        """依次在 OCR 专属线程中初始化，并等待全部模型就绪。

        Args:
            无外部参数。

        Returns:
            None  # 初始化完成或已报告中止
        """
        await self.ocr_pool.initialize_async()

    async def recognize_qualified_frames_async(
        self,
        ocr_process: OcrProcess,
        cycle_id: str,
        cycle_frames: tuple[CycleFrame, ...],
        qualified_frames: PreparedFrameSelection,
        *,
        ocr_debug: dict | None = None,
    ) -> OCRResult:
        """在 OCR 专属线程中识别并整理本轮文字和证据。

        Args:
            ocr_process: 本轮独占的 OCR Worker。
            cycle_id: 所属周期编号。
            cycle_frames: 本轮全部帧。
            qualified_frames: 按原始顺序抽取并完成增强的 OCR 输入帧。
            ocr_debug: 可选周期调试容器，开启调试报告时记录逐帧识别行和投票汇总。

        Returns:
            OCRResult(
                recognized_lines=(),  # 本轮识别文字
                selected_frames=(),  # 选中的证据帧
                line_frame_ids=(),  # 文字对应帧编号
                review_frames=(),  # 待复核原始帧
                review_reason=None,  # 待复核原因
            )
        """
        if ocr_debug is None:
            return await ocr_process.run_operation(
                self.recognize_qualified_frames,
                ocr_process,
                cycle_id,
                cycle_frames,
                qualified_frames,
            )
        return await ocr_process.run_operation(
            self.recognize_qualified_frames,
            ocr_process,
            cycle_id,
            cycle_frames,
            qualified_frames,
            ocr_debug=ocr_debug,
        )

    def has_pending_operation(self, machine_id, cycle_id):
        """查询所属周期是否仍有未结束的实际 OCR 调用。

        Args:
            machine_id: 所属机器编号。
            cycle_id: 所属周期编号。

        Returns:
            True  # 本轮仍占用实际 OCR 调用和载荷
        """
        return self.ocr_pool.has_pending_operation(machine_id, cycle_id)

    def detach_failed_operation(self, error):
        """在 OCR 清理失败后停止业务等待，实际线程继续保留到执行结束。

        Args:
            error: OCR 清理错误。

        Returns:
            None  # 后续请求已禁用，残留资源继续由 OCR 模块持有
        """
        self.ocr_pool.detach_failed_operation(error)

    def set_failure_handler(self, callback) -> None:
        """设置由进程管理器通知的线程安全故障入口。

        Args:
            callback: 负责向 Runtime 事件循环投递故障的函数。

        Returns:
            None  # 故障入口已设置
        """
        self.ocr_pool.set_failure_handler(callback)

    def request_ocr(self, ocr_process, machine_id, cycle_id, timeout_seconds):
        """为已取得 Worker 的周期登记整轮识别期限。

        Args:
            ocr_process: 本轮独占的 OCR Worker。
            machine_id: 所属机器编号。
            cycle_id: 所属周期编号。
            timeout_seconds: 整轮硬执行期限。

        Returns:
            contextmanager  # 包围实际识别调用的请求上下文
        """
        return ocr_process.request(machine_id, cycle_id, timeout_seconds)

    def request_abort(self) -> None:
        """请求中止本次监测的 OCR 初始化或识别。

        Args:
            无外部参数。

        Returns:
            None  # 不等待通信结束
        """
        self.ocr_pool.request_abort()

    def close(self) -> None:
        """回收本次监测的 OCR 资源。

        Args:
            无外部参数。

        Returns:
            None  # 进程和相关等待已结束
        """
        self.ocr_pool.close()

    async def close_async(self) -> None:
        """等待 OCR 自有资源回收，不占用保存和相机使用的执行器。

        Args:
            无外部参数。

        Returns:
            None  # OCR 已完成回收，否则报告清理失败
        """
        await self.ocr_pool.close_async()

    # 图片整理、初筛和增强。

    def _ensure_displacement_state(self) -> None:
        """兼容未执行 __init__ 的测试实例，按需补齐位移过滤状态容器。"""
        # 按需初始化位移过滤配置、周期字典、活动集合和线程锁。
        if not hasattr(self, "displacement_filter_config") or self.displacement_filter_config is None:
            self.displacement_filter_config = DisplacementFilterConfig()
        if not hasattr(self, "_displacement_filters"):
            self._displacement_filters = {}
        if not hasattr(self, "_active_screening_cycles"):
            self._active_screening_cycles = set()
        if not hasattr(self, "_displacement_filter_lock"):
            self._displacement_filter_lock = threading.Lock()

    def reset_displacement_filter(
        self,
        cycle_id: str,
        camera_serial: str | None = None,
        *,
        mark_active: bool = False,
    ) -> CycleDisplacementFilter | None:
        """在新周期启动时重置对应机器与周期的横向位移状态。

        Args:
            cycle_id: 待重置的周期编号。
            camera_serial: 所属机器的相机序列号，未传时重置该周期编号的全部项。
            mark_active: 是否标记为后台初筛活动周期。

        Returns:
            指定相机时返回本轮过滤器，未指定时清除对应周期的状态。
        """
        # 确保位移过滤状态容器已初始化。
        self._ensure_displacement_state()
        with self._displacement_filter_lock:
            # 指定相机序列号时重建对应机器周期的过滤器。
            if camera_serial is not None:
                key = (camera_serial, cycle_id)
                displacement_filter = CycleDisplacementFilter(self.displacement_filter_config, ordered=mark_active)
                self._displacement_filters[key] = displacement_filter
                if mark_active:
                    self._active_screening_cycles.add(key)
                return displacement_filter

            # 未指定相机序列号时移除匹配该周期编号的全部缓存项。
            matched_keys = [
                existing_key
                for existing_key in self._displacement_filters
                if existing_key[1] == cycle_id
            ]
            for existing_key in matched_keys:
                self._displacement_filters.pop(existing_key, None)

    def release_displacement_filter(self, cycle_id: str, camera_serial: str | None = None) -> None:
        """在周期回收时释放对应机器与周期的横向位移缓存。

        Args:
            cycle_id: 已结束的周期编号。
            camera_serial: 所属机器的相机序列号，未传时清理该周期编号的全部项。

        Returns:
            None  # 对应周期不再占用位移过滤缓存
        """
        # 确保位移过滤状态容器已初始化。
        self._ensure_displacement_state()
        with self._displacement_filter_lock:
            # 指定相机序列号时移除对应机器周期的缓存和活动标记。
            if camera_serial is not None:
                key = (camera_serial, cycle_id)
                self._displacement_filters.pop(key, None)
                self._active_screening_cycles.discard(key)
                return

            # 未指定相机序列号时清理匹配该周期编号的全部项。
            matched_keys = [
                existing_key
                for existing_key in self._displacement_filters
                if existing_key[1] == cycle_id
            ]
            for existing_key in matched_keys:
                self._displacement_filters.pop(existing_key, None)
                self._active_screening_cycles.discard(existing_key)

    def _get_displacement_filter(
        self,
        cycle_id: str,
        camera_serial: str,
        *,
        reset_if_unmanaged: bool = False,
    ) -> CycleDisplacementFilter:
        """获取或创建指定相机与周期的横向位移过滤器。"""
        # 确保位移过滤状态容器已初始化。
        self._ensure_displacement_state()
        key = (camera_serial, cycle_id)
        with self._displacement_filter_lock:
            # 未受后台工作器托管的首帧调用时重建过滤器。
            if reset_if_unmanaged and key not in self._active_screening_cycles:
                displacement_filter = CycleDisplacementFilter(self.displacement_filter_config)
                self._displacement_filters[key] = displacement_filter
                return displacement_filter

            # 读取或创建当前周期过滤器，并同步最新配置。
            displacement_filter = self._displacement_filters.get(key)
            if displacement_filter is None:
                displacement_filter = CycleDisplacementFilter(self.displacement_filter_config)
                self._displacement_filters[key] = displacement_filter
            elif displacement_filter.config != self.displacement_filter_config:
                displacement_filter.config = self.displacement_filter_config
            return displacement_filter

    def create_cycle_frame(
        self,
        cycle_id: str,
        capture_id: str,
        camera_serial: str,
        frame: CameraFrame,
        *,
        sensor_roi_y: int = DEFAULT_CAMERA_REGION[1],
    ) -> CycleFrame:
        """为一张相机帧补充所属周期、采集编号和接收时间。

        Args:
            cycle_id: 当前周期编号。
            capture_id: 本轮采集编号。
            camera_serial: 相机序列号。
            frame: 已复制为独立像素字节的相机帧。
            sensor_roi_y: 相机 ROI 的传感器起始行。

        Returns:
            包含原始相机帧和本轮身份信息的周期帧。
        """
        # 根据单调接收时间换算这一帧的 UTC 接收时间。
        captured_at = datetime.now(timezone.utc) - timedelta(
            seconds=time.monotonic() - frame.received_monotonic
        )

        # 生成带有周期和采集信息的 CycleFrame。
        return CycleFrame(
            cycle_id=cycle_id,
            capture_id=capture_id,
            camera_serial=camera_serial,
            frame_id=f"{capture_id}-{frame.frame_number}",
            captured_at=captured_at.isoformat(),
            captured_monotonic=frame.received_monotonic,
            camera_frame=frame,
            sensor_roi_y=sensor_roi_y,
        )

    def get_debug_thresholds(self) -> dict:
        """返回当前生效的初筛、相位位移和终选阈值，供周期调试报告展示。"""
        # 确保位移配置存在，兼容绕过 __init__ 构造的测试实例。
        self._ensure_displacement_state()
        displacement_config = self.displacement_filter_config
        return {
            "min_cluster_count": MIN_CLUSTER_COMPONENT_COUNT,
            "edge_ratio": EDGE_RATIO,
            "displacement_enabled": displacement_config.enabled,
            "min_shift_px": displacement_config.min_shift_px,
            "min_response": displacement_config.min_response,
            "motion_roi_top": displacement_config.motion_roi_top,
            "motion_roi_bottom": displacement_config.motion_roi_bottom,
            "final_text_min_confidence": self.final_text_min_confidence,
        }

    def prepare_frames_for_ocr(
        self,
        cycle_id: str,
        capture_id: str,
        camera_serial: str,
        frames: tuple[CameraFrame, ...],
        qualified_frame_count: int = DEFAULT_QUALIFIED_FRAME_COUNT,
        *,
        sensor_roi_y: int = DEFAULT_CAMERA_REGION[1],
        frame_debug_records: dict[int, dict] | None = None,
    ) -> tuple[tuple[CycleFrame, ...], PreparedFrameSelection]:
        """为本轮相机帧补充周期信息，并筛选需要进入 OCR 的帧。

        Args:
            cycle_id: 当前周期的周期编号。
            capture_id: 本轮采集 ID。
            camera_serial: 相机序列号。
            frames: 本轮相机原始帧，按接收顺序排列。
            qualified_frame_count: 本轮最多送入 OCR 的合格帧数。
            sensor_roi_y: 相机 ROI 的传感器起始行。
            frame_debug_records: 可选逐帧调试容器，按 1 起始序号写入初筛明细。

        Returns:
            tuple[tuple[CycleFrame, ...], PreparedFrameSelection]：
            第一项为补充周期信息后的全部帧，第二项为按原顺序保存的合格原始帧和增强帧。
        """
        # 本轮没有采集到图片时直接报错。
        if not frames:
            raise ValueError(f"cycle_id={cycle_id} 本轮没有采集到任何帧。")
        preparation_started_at = time.perf_counter()

        # 逐帧补充周期、采集 ID 和时间信息。
        cycle_frames = tuple(
            self.create_cycle_frame(cycle_id, capture_id, camera_serial, frame, sensor_roi_y=sensor_roi_y)
            for frame in frames
        )

        # 转换并初筛相机图片，按目标数量增强合格图片。
        if frame_debug_records is None:
            qualified_frames = self.select_qualified_frames(cycle_frames, qualified_frame_count)
        else:
            qualified_frames = self.select_qualified_frames(
                cycle_frames,
                qualified_frame_count,
                frame_debug_records=frame_debug_records,
            )
        if qualified_frames.stats is not None:
            qualified_frames.stats.preparation_elapsed_ms = (
                time.perf_counter() - preparation_started_at
            ) * 1000
        return (
            cycle_frames,
            qualified_frames,
        )

    def create_no_qualified_frames_result(
        self, cycle_frames: tuple[CycleFrame, ...]
    ) -> OCRResult:
        """没有合格帧时，生成需要人工复核的 OCR 结果。

        Args:
            cycle_frames: 本轮整理后的全部周期帧。

        Returns:
            OCRResult：全部原始周期帧进入人工复核，结果原因标记为“初筛后没有合格图片”。
        """
        # 将本轮全部周期帧留给人工复核。
        return OCRResult(
            recognized_lines=(),
            selected_frames=(),
            line_frame_ids=(),
            review_frames=cycle_frames,
            review_reason="初筛后没有合格图片",
        )

    # OCR 识别和结果整理。

    def recognize_qualified_frames(
        self,
        ocr_process: OcrProcess,
        cycle_id: str,
        cycle_frames: tuple[CycleFrame, ...],
        qualified_frames: PreparedFrameSelection,
        *,
        ocr_debug: dict | None = None,
    ) -> OCRResult:
        """识别合格帧，并生成最终文字、原始置信度和证据图片。

        Args:
            ocr_process: 本轮独占的 OCR Worker。
            cycle_id: 当前周期的周期编号。
            cycle_frames: 本轮整理后的全部周期帧。
            qualified_frames: 按原始顺序抽取并完成增强的 OCR 输入帧。
            ocr_debug: 可选周期调试容器，记录逐帧 OCR 行和各类投票结果。

        Returns:
            OCRResult：包含最终文字、证据帧和必要的人工复核信息。
        """

        # 只接受已经完成数量限制、ROI 准备和图像增强的 OCR 输入。
        if not isinstance(qualified_frames, PreparedFrameSelection):
            raise OCRProcessingError("合格帧缺少已准备的增强数据")
        prepared_frames = qualified_frames.prepared_frames
        if len(prepared_frames) != len(qualified_frames):
            raise OCRProcessingError("合格帧与增强图片数量不一致")

        # 将已准备好的增强图发送给 OCR Worker，避免重复裁剪或增强。
        image_results = self.recognize_prepared_images(ocr_process, prepared_frames)
        result_frames = tuple(qualified_frames)

        # 检查 OCR 返回结果的类型和数量。
        if not isinstance(image_results, list):
            raise OCRProcessingError("模型识别结果不是图片结果列表")
        if len(image_results) != len(result_frames):
            raise OCRProcessingError("模型识别结果数量与图片数量不一致")

        # 检查每张图片的 OCR 结果结构是否符合后续处理要求。
        for image_result in image_results:
            if not isinstance(image_result, dict) or not isinstance(
                image_result.get("blocks"), list
            ):
                raise OCRProcessingError("模型单图结果缺少 blocks 列表")
            for block in image_result["blocks"]:
                if not isinstance(block, dict) or not isinstance(
                    block.get("lines"), list
                ):
                    raise OCRProcessingError("模型文字块缺少 lines 列表")
                for line in block["lines"]:
                    if not isinstance(line, dict) or not isinstance(
                        line.get("text"), str
                    ):
                        raise OCRProcessingError("模型文字行缺少 text 字符串")

        # 方向无法确定时，跳过文字终选并保留本周期全部原始图片。
        direction_review_reason = "无法确定文字方向。"
        if any(
            image_result.get("review_reason") == direction_review_reason
            for image_result in image_results
        ):
            logger.debug("本轮文字方向未知，人工复核 cycle_id=%s", cycle_id)
            if ocr_debug is not None:
                ocr_debug.update({
                    "orientation_unknown": True,
                    "per_frame_lines": {frame.frame_id: [] for frame in result_frames},
                    "votes_by_category": {},
                })
            return OCRResult(
                recognized_lines=(),
                selected_frames=(),
                line_frame_ids=(),
                review_frames=cycle_frames,
                review_reason=direction_review_reason,
            )

        # 按输入顺序将 OCR 结果与对应的 frame_id 组合。
        frame_results = [
            {
                "frame_id": frame.frame_id,
                "blocks": image_result["blocks"],
            }
            for frame, image_result in zip(result_frames, image_results)
        ]

        # 根据全部 OCR 结果选出最终文字、置信度及证据关联。
        if ocr_debug is None:
            (
                recognized_lines,
                selected_frames,
                line_frame_ids,
                review_reason,
                recognized_confidences,
            ) = self.generate_final_text_and_images(frame_results, result_frames)
        else:
            (
                recognized_lines,
                selected_frames,
                line_frame_ids,
                review_reason,
                recognized_confidences,
            ) = self.generate_final_text_and_images(
                frame_results,
                result_frames,
                ocr_debug=ocr_debug,
            )

        # 没有选出最终文字时，将本轮全部周期帧留给人工复核。
        if not recognized_lines:
            logger.debug("本轮没有最终文字，人工复核 cycle_id=%s", cycle_id)
            review_reason = (
                f"{review_reason}；没有最终文字"
                if review_reason else "没有最终文字"
            )
            return OCRResult(
                recognized_lines=(),
                selected_frames=(),
                line_frame_ids=(),
                review_frames=cycle_frames,
                review_reason=review_reason,
            )

        # 返回最终文字及其证据，需要复核时保留全部原图。
        return OCRResult(
            recognized_lines=recognized_lines,
            selected_frames=selected_frames,
            line_frame_ids=line_frame_ids,
            review_frames=cycle_frames if review_reason else (),
            review_reason=review_reason,
            recognized_confidences=recognized_confidences,
        )

    @staticmethod
    def _build_displacement_debug(
        displacement_result: DisplacementFilterResult | None,
        frame_index: int,
        elapsed_ms: float,
    ) -> dict:
        """整理单帧相邻相位测量的调试字段。"""
        if displacement_result is None:
            return {
                "enabled": False,
                "excluded": False,
                "decision": "keep_disabled",
            }
        return {
            "enabled": True,
            **displacement_result.to_dict(),
            "previous_frame_index": frame_index - 1 if frame_index > 1 else None,
            "elapsed_ms": round(elapsed_ms, 2),
        }

    def _filter_frame_for_ocr(
        self,
        frame: CycleFrame,
        frame_index: int = 1,
        stats: FrameProcessingStats | None = None,
        *,
        debug_record: dict | None = None,
    ) -> PreparedROIFrame | None:
        """转换相机输出帧并完成基础初筛及相邻帧相位位移选帧。

        Args:
            frame: 待处理的原始周期帧。
            frame_index: 本轮原始图片顺序编号。
            stats: 当前周期的图片处理统计对象。
            debug_record: 可选单帧调试明细字典，未开启周期调试报告时为 None。

        Returns:
            通过所有筛选的 ROI 及坐标信息，淘汰时返回 None。
        """
        stats = stats or FrameProcessingStats(raw_frame_count=1)

        # 直接调用单帧初筛且处于首帧时，重置未托管周期的位移状态。
        if frame_index == 1:
            self._get_displacement_filter(
                frame.cycle_id,
                frame.camera_serial,
                reset_if_unmanaged=True,
            )

        # 直接使用相机输出区域，坐标以采集到的证据图片为准。
        roi_started_at = time.perf_counter()
        try:
            roi_image = convert_mono8_frame_to_array(frame.camera_frame)
        except (ValueError, cv2.error) as error:
            logger.error(
                "图片准备失败 cycle_id=%s 图片：第%03d张 frame_id=%s 失败阶段：相机图像转换 原因：%s",
                frame.cycle_id,
                frame_index,
                frame.frame_id,
                error,
            )
            raise
        roi_elapsed_ms = (time.perf_counter() - roi_started_at) * 1000
        stats.roi_frame_count += 1
        stats.roi_elapsed_ms += roi_elapsed_ms
        if debug_record is not None:
            debug_record["roi_size"] = [int(roi_image.shape[1]), int(roi_image.shape[0])]

        # 在未经增强的 ROI 上执行无字帧过滤。
        no_text_started_at = time.perf_counter()
        try:
            no_text_result = analyze_no_text_frame(roi_image)
        except (ValueError, cv2.error) as error:
            logger.error(
                "图片准备失败 cycle_id=%s 图片：第%03d张 frame_id=%s 失败阶段：无字帧过滤 原因：%s",
                frame.cycle_id,
                frame_index,
                frame.frame_id,
                error,
            )
            raise
        no_text_elapsed_ms = (time.perf_counter() - no_text_started_at) * 1000
        stats.no_text_elapsed_ms += no_text_elapsed_ms
        if debug_record is not None:
            debug_record["no_text"] = {
                **no_text_result.to_dict(),
                "min_cluster_count": MIN_CLUSTER_COMPONENT_COUNT,
                "elapsed_ms": round(no_text_elapsed_ms, 2),
            }

        if no_text_result.excluded:
            # 无字帧仍参与相邻相位位移测量，保持无字淘汰结论。
            displacement_started_at = time.perf_counter() if debug_record is not None else 0.0
            displacement_result = self._evaluate_frame_displacement(frame, frame_index, roi_image, eligible=False)
            if debug_record is not None:
                displacement_elapsed_ms = (time.perf_counter() - displacement_started_at) * 1000
                debug_record["displacement"] = self._build_displacement_debug(
                    displacement_result,
                    frame_index,
                    displacement_elapsed_ms,
                )
                debug_record["stage_outcome"] = "discard_no_text"
            return None
        stats.no_text_remaining_count += 1

        # 只有通过无字帧过滤，才继续执行边缘文字过滤。
        edge_started_at = time.perf_counter()
        try:
            edge_result = (
                analyze_edge_text(roi_image, collect_all_boxes=True)
                if debug_record is not None else analyze_edge_text(roi_image)
            )
        except (ValueError, cv2.error) as error:
            logger.error(
                "图片准备失败 cycle_id=%s 图片：第%03d张 frame_id=%s 失败阶段：边缘文字过滤 原因：%s",
                frame.cycle_id,
                frame_index,
                frame.frame_id,
                error,
            )
            raise
        edge_elapsed_ms = (time.perf_counter() - edge_started_at) * 1000
        stats.edge_elapsed_ms += edge_elapsed_ms
        if debug_record is not None:
            debug_record["edge"] = {
                **edge_result.to_dict(),
                "elapsed_ms": round(edge_elapsed_ms, 2),
            }

        if edge_result.excluded:
            # 贴边帧仍参与相邻相位位移测量，保持边缘淘汰结论。
            displacement_started_at = time.perf_counter() if debug_record is not None else 0.0
            displacement_result = self._evaluate_frame_displacement(frame, frame_index, roi_image, eligible=False)
            if debug_record is not None:
                displacement_elapsed_ms = (time.perf_counter() - displacement_started_at) * 1000
                debug_record["displacement"] = self._build_displacement_debug(
                    displacement_result,
                    frame_index,
                    displacement_elapsed_ms,
                )
                debug_record["stage_outcome"] = "discard_edge"
            return None
        stats.edge_remaining_count += 1

        # 基础初筛合格的帧按可信累计位移决定是否保留。
        displacement_started_at = time.perf_counter() if debug_record is not None else 0.0
        displacement_result = self._evaluate_frame_displacement(frame, frame_index, roi_image, eligible=True)
        if debug_record is not None:
            displacement_elapsed_ms = (time.perf_counter() - displacement_started_at) * 1000
            debug_record["displacement"] = self._build_displacement_debug(
                displacement_result,
                frame_index,
                displacement_elapsed_ms,
            )
        if displacement_result is not None and displacement_result.excluded:
            if debug_record is not None:
                debug_record["stage_outcome"] = "discard_displacement"
            return None

        # 统计通过全部初筛的图片数量并标记通过初筛。
        stats.displacement_remaining_count += 1
        if debug_record is not None:
            debug_record["stage_outcome"] = "passed_screening"

        # 保存 ROI 图片、原始帧和坐标还原信息。
        return PreparedROIFrame(
            original_frame=frame,
            roi_image=roi_image,
            roi_width=int(roi_image.shape[1]),
            roi_height=int(roi_image.shape[0]),
            off_x=0,
            off_y=0,
            output_scale_x=1.0,
            output_scale_y=1.0,
        )

    def _evaluate_frame_displacement(
        self,
        frame: CycleFrame,
        frame_index: int,
        roi_image: np.ndarray,
        eligible: bool,
    ) -> DisplacementFilterResult | None:
        """按采集顺序测量相邻帧位移并判定是否入选。"""
        # 跳过已停用的位移阶段。
        self._ensure_displacement_state()
        config = self.displacement_filter_config
        if not config.enabled:
            return None

        # 送入真实采集顺序和传感器行偏移。
        displacement_filter = self._get_displacement_filter(frame.cycle_id, frame.camera_serial)
        try:
            return displacement_filter.evaluate_frame(
                roi_image,
                sensor_roi_y=frame.sensor_roi_y,
                eligible=eligible,
                frame_index=frame_index,
                cycle_id=frame.cycle_id,
                frame_id=frame.frame_id,
            )
        except (ValueError, cv2.error) as error:
            logger.error(
                "图片准备失败 cycle_id=%s 图片：第%03d张 frame_id=%s 失败阶段：相邻帧相位相关 原因：%s",
                frame.cycle_id, frame_index, frame.frame_id, error,
            )
            raise

    def _enhance_frame_for_ocr(
        self,
        prepared_roi_frame: PreparedROIFrame,
        frame_index: int,
        stats: FrameProcessingStats,
    ) -> PreparedOCRFrame:
        """增强选中的合格 ROI，保留原始帧和坐标还原信息。

        Args:
            prepared_roi_frame: 通过初筛并被选中的 ROI 和原始帧。
            frame_index: 本轮原始图片顺序编号。
            stats: 当前周期的数量和耗时统计。

        Returns:
            可直接提交 OCR Worker 的增强帧。
        """
        # 对已裁剪的 ROI 执行图像增强。
        frame = prepared_roi_frame.original_frame
        enhancement_started_at = time.perf_counter()
        try:
            preprocess_result = self.preprocessor.process(prepared_roi_frame.roi_image)
        except (ValueError, cv2.error) as error:
            logger.error(
                "图片准备失败 cycle_id=%s 图片：第%03d张 frame_id=%s 失败阶段：图像增强 原因：%s",
                frame.cycle_id,
                frame_index,
                frame.frame_id,
                error,
            )
            raise
        # 累计增强数量和耗时。
        enhancement_elapsed_ms = (time.perf_counter() - enhancement_started_at) * 1000
        stats.enhanced_count += 1
        stats.enhancement_elapsed_ms += enhancement_elapsed_ms

        # 保存增强图片、原始帧和完整坐标还原信息。
        return PreparedOCRFrame(
            original_frame=frame,
            enhanced_image=preprocess_result.image,
            roi_width=prepared_roi_frame.roi_width,
            roi_height=prepared_roi_frame.roi_height,
            off_x=prepared_roi_frame.off_x,
            off_y=prepared_roi_frame.off_y,
            scale_x=preprocess_result.scale_x,
            scale_y=preprocess_result.scale_y,
            output_scale_x=prepared_roi_frame.output_scale_x,
            output_scale_y=prepared_roi_frame.output_scale_y,
        )

    def select_qualified_frames(
        self,
        frames: tuple[CycleFrame, ...],
        qualified_frame_count: int = DEFAULT_QUALIFIED_FRAME_COUNT,
        *,
        frame_debug_records: dict[int, dict] | None = None,
    ) -> PreparedFrameSelection:
        """按顺序完成 ROI 准备、三项初筛，并按目标数量增强合格帧。

        Args:
            frames: 按采集顺序排列的原始周期帧。
            qualified_frame_count: 本轮最多送入 OCR 的合格帧数。
            frame_debug_records: 可选逐帧调试容器，按 1 起始序号写入初筛明细。

        Returns:
            PreparedFrameSelection(
                frames=(cycle_frame,),  # 按原始顺序排列的合格帧
                prepared_frames=(prepared_frame,),  # 与合格帧对应的增强帧
            )
        """
        # 初始化本轮统计，重置所涉周期的位移状态并收集全部初筛合格帧。
        stats = FrameProcessingStats(raw_frame_count=len(frames))
        for camera_serial, cycle_id in {(frame.camera_serial, frame.cycle_id) for frame in frames}:
            self.reset_displacement_filter(cycle_id, camera_serial)
        preparation_started_at = time.perf_counter()
        qualified_roi_frames: list[tuple[int, PreparedROIFrame]] = []
        try:
            for frame_index, frame in enumerate(frames, start=1):
                debug_record = {} if frame_debug_records is not None else None
                try:
                    if debug_record is None:
                        prepared_roi_frame = self._filter_frame_for_ocr(frame, frame_index, stats)
                    else:
                        prepared_roi_frame = self._filter_frame_for_ocr(
                            frame,
                            frame_index,
                            stats,
                            debug_record=debug_record,
                        )
                except (ValueError, cv2.error) as error:
                    raise OCRProcessingError(
                        f"图片准备失败 frame_id={frame.frame_id}：{error}"
                    ) from error
                if frame_debug_records is not None:
                    frame_debug_records[frame_index] = debug_record
                if prepared_roi_frame is None:
                    continue
                qualified_roi_frames.append((frame_index, prepared_roi_frame))
        finally:
            for camera_serial, cycle_id in {(frame.camera_serial, frame.cycle_id) for frame in frames}:
                self.release_displacement_filter(cycle_id, camera_serial)

        # 按目标数量增强合格图片，并记录整个图片准备阶段的耗时。
        if frame_debug_records is None:
            selection = self.select_and_enhance_frames(
                qualified_roi_frames,
                stats,
                qualified_frame_count,
            )
        else:
            selection = self.select_and_enhance_frames(
                qualified_roi_frames,
                stats,
                qualified_frame_count,
                frame_debug_records=frame_debug_records,
            )
        stats.preparation_elapsed_ms = (
            time.perf_counter() - preparation_started_at
        ) * 1000
        return selection

    def select_and_enhance_frames(
        self,
        qualified_roi_frames: list[tuple[int, PreparedROIFrame]],
        stats: FrameProcessingStats,
        qualified_frame_count: int = DEFAULT_QUALIFIED_FRAME_COUNT,
        *,
        frame_debug_records: dict[int, dict] | None = None,
    ) -> PreparedFrameSelection:
        """按目标数量增强采集顺序最靠前的初筛合格帧。

        Args:
            qualified_roi_frames: 原始采集序号和合格 ROI，按采集顺序排列。
            stats: 本轮初筛统计，继续累计增强数量和耗时。
            qualified_frame_count: 本轮最多送入 OCR 的合格帧数。
            frame_debug_records: 可选逐帧调试容器，标记进入 OCR 和超上限截断的帧。

        Returns:
            按原始顺序保存的选中原始帧、增强帧和本轮统计。
        """
        # 按采集顺序和目标数量保留合格图片。
        selected_roi_frames = qualified_roi_frames[:qualified_frame_count]

        # 在调试明细中区分进入 OCR 与超出上限截断的合格帧。
        if frame_debug_records is not None:
            for frame_index, _ in selected_roi_frames:
                if frame_index in frame_debug_records:
                    frame_debug_records[frame_index]["stage_outcome"] = "ocr"
            for frame_index, _ in qualified_roi_frames[qualified_frame_count:]:
                if frame_index in frame_debug_records:
                    frame_debug_records[frame_index]["stage_outcome"] = "truncated"

        # 只对选中的合格 ROI 执行图像增强。
        prepared_frames: list[PreparedOCRFrame] = []
        for frame_index, prepared_roi_frame in selected_roi_frames:
            try:
                prepared_frames.append(
                    self._enhance_frame_for_ocr(prepared_roi_frame, frame_index, stats)
                )
            except (ValueError, cv2.error) as error:
                frame = prepared_roi_frame.original_frame
                raise OCRProcessingError(
                    f"图片准备失败 frame_id={frame.frame_id}：{error}"
                ) from error

        # 按相同顺序返回选中的原始帧、增强帧和本轮统计。
        qualified_frames = tuple(
            prepared_roi_frame.original_frame
            for _, prepared_roi_frame in selected_roi_frames
        )
        return PreparedFrameSelection(qualified_frames, tuple(prepared_frames), stats)

    def recognize_prepared_images(
        self,
        ocr_process: OcrProcess,
        prepared_frames: tuple[PreparedOCRFrame, ...],
    ) -> list[dict]:
        """将合格的增强图像和坐标信息提交给 OCR Worker。

        Args:
            ocr_process: 本轮独占的 OCR Worker。
            prepared_frames: 按采集顺序排列的合格增强帧。

        Returns:
            [
                {
                    "image_path": None,  # 内存图片没有源路径
                    "blocks": [],  # 当前图片的 OCR 文字块
                },
            ]
        """
        # 将每张增强图转为连续像素，并保留原始帧顺序。
        images = []
        for prepared_frame in prepared_frames:
            enhanced_image = np.ascontiguousarray(prepared_frame.enhanced_image)
            if enhanced_image.dtype != np.uint8 or enhanced_image.ndim not in (2, 3):
                raise OCRProcessingError("合格增强图片必须是 uint8 图像")
            channel_count = 1 if enhanced_image.ndim == 2 else int(enhanced_image.shape[2])
            if channel_count not in (1, 3, 4):
                raise OCRProcessingError("合格增强图片通道数不受支持")

            # 保存增强前 ROI 尺寸、偏移和两级缩放比例。
            metadata = {
                "roi_width": prepared_frame.roi_width,
                "roi_height": prepared_frame.roi_height,
                "off_x": prepared_frame.off_x,
                "off_y": prepared_frame.off_y,
                "scale_x": prepared_frame.scale_x,
                "scale_y": prepared_frame.scale_y,
                "output_scale_x": prepared_frame.output_scale_x,
                "output_scale_y": prepared_frame.output_scale_y,
            }

            # 发送增强图的宽、高、通道数、像素字节和坐标元数据。
            images.append(
                (
                    prepared_frame.frame_id,
                    int(enhanced_image.shape[1]),
                    int(enhanced_image.shape[0]),
                    channel_count,
                    enhanced_image.tobytes(),
                    metadata,
                )
            )
        return ocr_process.recognize_prepared_images(images)

    # 最终文字、置信度和证据帧整理。

    def generate_final_text_and_images(
        self,
        frame_results: list[dict],
        frames: tuple[CycleFrame, ...],
        *,
        ocr_debug: dict | None = None,
    ) -> tuple[
        tuple[str, ...],
        tuple[CycleFrame, ...],
        tuple[tuple[str, ...], ...],
        str | None,
        tuple[float, ...],
    ]:
        """按长文本、8、3、2 字符类别选出最终文字、原始置信度及证据图片。

        处理规则：将同图合格行按横向重叠归列，每列只保留行数唯一最多的类别。
        原文只允许 ASCII 英文字母、ASCII 数字和空白字符，合格行去除空白并转为大写。
        长文本长度必须大于 8 位；3、2 字符必须全部是数字。
        四类文字统一使用配置中的最低置信度，等于门槛时保留。
        长文本、3、2 字符按合格的完整文字计票，最高票数并列时人工复核；
        获胜文字使用最高置信度候选的实际来源作为证据，同分时保留先出现的一条。
        8 字符必须是前 7 位数字加 1 位字母，通过统一过滤后按完整编号计数，
        按次数降序、最高置信度降序、编号升序选取前 6 条，再按编号升序输出。
        每个编号使用自身最高置信度候选的实际来源作为证据，同分时保留先出现的一条。
        某类没有候选、格式不符合要求或置信度不足时，记录人工复核原因。

        Args:
            frame_results: 每张图片的 frame_id 和含文字框的 OCR blocks。
            frames: 本轮经过筛选的 CycleFrame，保持原有采集顺序。
            ocr_debug: 可选周期调试容器，记录每帧识别行状态和各类投票汇总。

        Returns:
            返回示例：
                (
                    ("LONGTEXT123",),  # 正式识别文字，按长文本、8、3、2 类别排列
                    (  # 最终证据帧，同一帧只保留一次
                        CycleFrame(
                            cycle_id="session",  # 周期编号
                            capture_id="capture",  # 采集编号
                            camera_serial="CAM01",  # 相机序列号
                            frame_id="capture-1",  # 帧 ID
                            captured_at="2026-09-19T00:00:00+00:00",  # UTC 接收时间
                            captured_monotonic=1.0,  # 单调接收时间
                            camera_frame=CameraFrame(
                                camera_serial="CAM01",  # 相机序列号
                                frame_number=1,  # SDK 帧编号
                                device_timestamp=100,  # 设备时间戳
                                host_timestamp=200,  # 主机时间戳
                                received_monotonic=1.0,  # 接收单调时间
                                width=2,  # 图像宽度
                                height=1,  # 图像高度
                                pixel_type=17301505,  # 像素格式编号
                                lost_packet_count=0,  # 丢包数
                                image_bytes=b"\x01\x02",  # 原始图像字节
                            ),
                        ),
                    ),
                    (("capture-1",),),  # 与文字逐项对应的证据帧 ID
                    "没有可靠的 3 位文字；没有可靠的 2 位文字；没有可靠的 8 位文字",  # 合并后的复核原因
                    (0.95,),  # 与最终文字逐项对应的原始置信度
                )
        """
        # 四类文字终选共用配置中的置信度门槛。
        minimum_confidence = self.final_text_min_confidence

        # 按 frame_id 建立 CycleFrame 索引。
        frames_by_id = {frame.frame_id: frame for frame in frames}
        cycle_id = frames[0].cycle_id if frames else None

        # 按原有复核顺序准备四类候选及格式规则。
        reliable_candidates_by_category: dict[str, list[dict]] = {
            ">8 位": [],
            "3 位": [],
            "2 位": [],
            "8 位": [],
        }
        text_patterns = {
            "3 位": r"[0-9]{3}",
            "2 位": r"[0-9]{2}",
            "8 位": r"[0-9]{7}[A-Z]",
        }

        # 记录各类文字通过长度、格式和置信度检查的情况。
        categories_by_length = set()
        categories_with_valid_format = set()
        categories_with_qualified_lines = set()
        per_frame_debug_lines: dict[str, list[dict]] | None = {} if ocr_debug is not None else None
        debug_entry_by_candidate: dict[int, dict] = {}

        for frame_result in frame_results:
            # 取出同一张图内所有文字块的识别行。
            frame_lines = (line for block in frame_result["blocks"] for line in block["lines"])
            qualified_lines = []
            frame_debug_entries = [] if per_frame_debug_lines is not None else None
            if per_frame_debug_lines is not None:
                per_frame_debug_lines[frame_result["frame_id"]] = frame_debug_entries

            for line in frame_lines:
                raw_text = line["text"]
                raw_confidence = line.get("confidence")
                safe_confidence = (
                    float(raw_confidence)
                    if (
                        not isinstance(raw_confidence, bool)
                        and isinstance(raw_confidence, (int, float))
                        and math.isfinite(raw_confidence)
                    )
                    else 0.0
                )
                debug_entry = None
                if frame_debug_entries is not None:
                    debug_entry = {
                        "raw_text": raw_text,
                        "normalized_text": "",
                        "confidence": round(safe_confidence, 4),
                        "bbox": list(line["bbox"]),
                        "category": None,
                        "status": "invalid_bbox",
                    }
                    frame_debug_entries.append(debug_entry)

                # 剔除宽度为零或负数的框。
                if line["bbox"][2] <= line["bbox"][0]:
                    continue

                # 清洗文字并检查类别格式。
                recognized_text = normalize_text(raw_text)
                if debug_entry is not None:
                    debug_entry["normalized_text"] = recognized_text
                character_length = len(recognized_text)
                if character_length <= 8 and character_length not in (8, 3, 2):
                    if debug_entry is not None:
                        debug_entry["status"] = "invalid_length"
                    continue
                category = ">8 位" if character_length > 8 else f"{character_length} 位"
                if debug_entry is not None:
                    debug_entry["category"] = category
                categories_by_length.add(category)
                if category in text_patterns and not re.fullmatch(text_patterns[category], recognized_text):
                    if debug_entry is not None:
                        debug_entry["status"] = "invalid_format"
                    continue
                categories_with_valid_format.add(category)

                # 检查识别置信度并应用配置门槛。
                confidence = raw_confidence
                confidence_is_usable = (
                    not isinstance(confidence, bool)
                    and isinstance(confidence, (int, float))
                    and math.isfinite(confidence)
                )
                if not confidence_is_usable:
                    error_category = "长文本" if category == ">8 位" else f"{category}文字"
                    raise OCRProcessingError(f"{error_category}置信度不是有限数值")
                if confidence < minimum_confidence:
                    if debug_entry is not None:
                        debug_entry["status"] = "low_confidence"
                    continue

                # 保存可参与归列的合格行和来源帧。
                categories_with_qualified_lines.add(category)
                candidate = {
                    "recognized_text": recognized_text,
                    "confidence": confidence,
                    "frame_id": frame_result["frame_id"],
                    "bbox": line["bbox"],
                    "category": category,
                }
                qualified_lines.append(candidate)
                if debug_entry is not None:
                    debug_entry["status"] = "column_filtered"
                    debug_entry_by_candidate[id(candidate)] = debug_entry

            # 将各列保留的行加入全周期候选，并同步调试状态。
            retained_candidates = self._select_frame_text_lines(qualified_lines)
            for candidate in retained_candidates:
                reliable_candidates_by_category[candidate["category"]].append(candidate)
                debug_entry = debug_entry_by_candidate.get(id(candidate))
                if debug_entry is not None:
                    debug_entry["status"] = "adopted"

        # 沿用原有复核文案，单图筛选后缺失的类别按没有可靠候选处理。
        review_reasons_by_category: dict[str, str] = {}
        for category, candidates in reliable_candidates_by_category.items():
            if candidates:
                continue

            category_description = "长文本" if category == ">8 位" else f" {category}文字"
            reason = f"没有可靠的{category_description}"
            if category in ("3 位", "2 位") and category in categories_by_length:
                if category not in categories_with_valid_format:
                    reason = f"没有格式正确的 {category}文字"
                elif category not in categories_with_qualified_lines:
                    reason = f"{category}文字最高置信度不足"
            review_reasons_by_category[category] = reason

        # 长文本、3 位、2 位分别按完整内容投票，并列类别不生成结果。
        selected_candidates: list[dict] = []
        for category in (">8 位", "3 位", "2 位"):
            reliable_candidates = reliable_candidates_by_category.get(category, [])
            if not reliable_candidates:
                continue
            best_candidate, conflict_reason = self._select_text_by_votes(reliable_candidates, category)
            if conflict_reason is not None:
                review_reasons_by_category[category] = conflict_reason
            else:
                selected_candidates.append(best_candidate)

        # 8 位按完整编号计数，选取排名前 6 条并按编号升序排列。
        reliable_eight_candidates = reliable_candidates_by_category.get("8 位", [])
        if reliable_eight_candidates:
            eight_winners = self._select_eight_character_winners(
                reliable_eight_candidates,
            )

            # 每个编号关联自身最高置信度候选的实际来源图片。
            for candidate in eight_winners:
                candidate["evidence_frame_id"] = candidate["frame_id"]
            selected_candidates.extend(eight_winners)

        # 将最终结果按长文本、8、3、2 字符类别排序。
        selected_candidates.sort(key=lambda candidate: TEXT_CATEGORY_ORDER[candidate["category"]])

        # 在开启调试报告时回填最终证据状态和各类投票汇总。
        if ocr_debug is not None:
            winning_keys = {
                (candidate["category"], candidate["recognized_text"])
                for candidate in selected_candidates
            }
            for candidate in selected_candidates:
                debug_entry = debug_entry_by_candidate.get(id(candidate))
                if debug_entry is not None:
                    debug_entry["status"] = "evidence"

            # 按类别统计各候选文字的得票数、最高置信度和去重来源帧。
            votes_by_category: dict[str, list[dict]] = {}
            for category in (">8 位", "8 位", "3 位", "2 位"):
                grouped: dict[str, list[dict]] = defaultdict(list)
                for candidate in reliable_candidates_by_category.get(category, []):
                    grouped[candidate["recognized_text"]].append(candidate)
                category_rows = []
                for text, supporters in grouped.items():
                    max_confidence = max(float(item["confidence"]) for item in supporters)
                    source_frame_ids = list(dict.fromkeys(item["frame_id"] for item in supporters))
                    category_rows.append({
                        "text": text,
                        "votes": len(supporters),
                        "max_confidence": round(max_confidence, 4),
                        "winner": (category, text) in winning_keys,
                        "frame_ids": source_frame_ids,
                    })
                category_rows.sort(key=lambda row: (-row["votes"], -row["max_confidence"], row["text"]))
                votes_by_category[category] = category_rows

            ocr_debug.update({
                "orientation_unknown": False,
                "per_frame_lines": per_frame_debug_lines,
                "votes_by_category": votes_by_category,
            })

        # 按已排序候选生成正式识别文字。
        recognized_lines = tuple(
            candidate["recognized_text"] for candidate in selected_candidates
        )

        # 按同一候选顺序保留每条文字的原始置信度。
        recognized_confidences = tuple(float(candidate["confidence"]) for candidate in selected_candidates)

        # 为每条最终文字记录对应的证据 frame_id。
        line_frame_ids = tuple(
            (candidate["evidence_frame_id"],) for candidate in selected_candidates
        )

        # 生成证据图片列表时，同一个 frame_id 只保留一次。
        selected_frame_ids = dict.fromkeys(
            candidate["evidence_frame_id"] for candidate in selected_candidates
        )
        selected_frames = tuple(
            frames_by_id[frame_id] for frame_id in selected_frame_ids
        )

        # 按原有类别顺序合并复核原因并记录日志。
        review_reasons = [
            review_reasons_by_category[category]
            for category in reliable_candidates_by_category
            if category in review_reasons_by_category
        ]
        review_reason = "；".join(review_reasons) or None
        if review_reason:
            logger.debug("文字终选需要人工复核：%s", review_reason, extra={"cycle_id": cycle_id})

        # 返回最终文字、证据关联、复核原因及逐条置信度。
        return (
            recognized_lines,
            selected_frames,
            line_frame_ids,
            review_reason,
            recognized_confidences,
        )

    @staticmethod
    def _select_frame_text_lines(qualified_lines: list[dict]) -> list[dict]:
        """将单图合格行按横向重叠归列，每列只保留行数唯一最多的类别。

        Args:
            qualified_lines: 已通过框宽、文字格式和置信度检查的同图识别行。

        Returns:
            可参与周期投票的识别行，最高行数并列的列不出票。
        """
        # 给每行分配初始列索引。
        horizontal_bounds = [line["bbox"][::2] for line in qualified_lines]
        column_roots = list(range(len(qualified_lines)))

        def find_column_root(line_index: int) -> int:
            """查找该行所属列并缩短查找路径。"""
            while column_roots[line_index] != line_index:
                column_roots[line_index] = column_roots[column_roots[line_index]]
                line_index = column_roots[line_index]
            return line_index

        # 两两比较横向重叠，达到较窄框半宽时连成同一列。
        for first_index, second_index in combinations(range(len(horizontal_bounds)), 2):
            first_left, first_right = horizontal_bounds[first_index]
            second_left, second_right = horizontal_bounds[second_index]
            overlap = min(first_right, second_right) - max(first_left, second_left)
            narrower_width = min(first_right - first_left, second_right - second_left)
            if overlap >= narrower_width * 0.50:
                column_roots[find_column_root(second_index)] = find_column_root(first_index)

        # 按最终列索引收集文字行。
        lines_by_column = defaultdict(list)
        for line_index, line in enumerate(qualified_lines):
            lines_by_column[find_column_root(line_index)].append(line)

        # 每列只保留唯一最高类别的行，票数并列时跳过该列。
        retained_lines = []
        for column in lines_by_column.values():
            category_counts = Counter(line["category"] for line in column).most_common(2)
            winning_category, winning_count = category_counts[0]
            if len(category_counts) == 2 and category_counts[1][1] == winning_count:
                continue
            retained_lines.extend(line for line in column if line["category"] == winning_category)
        return retained_lines

    def _select_text_by_votes(self, candidates: list[dict], category: str) -> tuple[dict | None, str | None]:
        """按完整内容计票，选出唯一获胜文字及其实际证据来源。

        Args:
            candidates: 已通过格式及置信度过滤的非空候选列表，每条代表一行。
            category: 用于复核原因的类别名称，如 >8 位、3 位或 2 位。

        Returns:
            获胜候选和复核原因；最高票数并列时候选为空。
        """
        # 每条合格文字行计一票，按完整内容收集支持候选。
        candidates_by_text: defaultdict[str, list[dict]] = defaultdict(list)
        for candidate in candidates:
            candidates_by_text[candidate["recognized_text"]].append(candidate)

        # 找出最高票数对应的全部内容，并按文字顺序固定输出。
        highest_vote_count = max(len(supporters) for supporters in candidates_by_text.values())
        winning_texts = sorted(
            text for text, supporters in candidates_by_text.items()
            if len(supporters) == highest_vote_count
        )

        # 最高票数并列时只列出并列内容，返回人工复核原因。
        if len(winning_texts) > 1:
            tied_candidates = "、".join(f"{text}（{highest_vote_count} 票）" for text in winning_texts)
            return (
                None,
                f"{category}文字存在冲突，最高票数并列：{tied_candidates}，无法确定最终结果。",
            )

        # 获胜内容选择最高置信度的实际来源，同分时保留先出现的一行。
        winner = max(candidates_by_text[winning_texts[0]], key=lambda candidate: candidate["confidence"])
        winner["evidence_frame_id"] = winner["frame_id"]
        return (
            winner,
            None,
        )

    def _select_eight_character_winners(self, candidates: list[dict]) -> list[dict]:
        """按完整编号计数排名，选取最多 6 条并按编号升序返回。

        Args:
            candidates: 已通过格式和统一置信度过滤的全部 8 位候选，每条代表一行。

        Returns:
            按编号升序排列的获胜候选，保留各自最高置信度及实际来源 frame_id。
        """
        # 每条合格 REC 行计一次，按完整编号累计出现次数。
        occurrence_counts: defaultdict[str, int] = defaultdict(int)
        best_candidate_by_text: dict[str, dict] = {}
        for candidate in candidates:
            recognized_text = candidate["recognized_text"]
            occurrence_counts[recognized_text] += 1

            # 保存最高置信度候选，置信度相同时保留先出现的一行。
            current_candidate = best_candidate_by_text.get(recognized_text)
            if (
                current_candidate is None
                or candidate["confidence"] > current_candidate["confidence"]
            ):
                best_candidate_by_text[recognized_text] = candidate

        # 按次数降序、最高置信度降序、完整编号升序排名。
        ranked_candidates = sorted(
            best_candidate_by_text.values(),
            key=lambda candidate: (
                -occurrence_counts[candidate["recognized_text"]],
                -candidate["confidence"],
                candidate["recognized_text"],
            ),
        )

        # 选取前 6 条后按固定七位数字及末尾字母升序排列，保留前导零。
        return sorted(
            ranked_candidates[:6],
            key=lambda candidate: candidate["recognized_text"],
        )

