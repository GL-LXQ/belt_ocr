"""处理一轮 OCR，包括帧整理、帧筛选、文字识别和最终结果生成。"""

import logging
import math
import numpy as np
import re
import time
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cv2

from src.models import CycleFrame, OCRResult
from src.camera.hikrobot_sdk import CameraFrame, convert_mono8_frame_to_array
from src.logging_config import configure_ocr_frame_debug
from src.ocr_pipeline.image_filters import (
    MIN_CLUSTER_COMPONENT_COUNT,
    analyze_edge_text,
    analyze_no_text_frame,
)
from src.ocr_pipeline.config import load_config
from src.ocr_pipeline.ocr_subprocess import OcrProcess
from src.ocr_pipeline.image_preprocess import ImagePreprocessor
from src.ocr_pipeline.image_preprocess import prepare_roi
from src.ocr_pipeline.types import PreparedOCRFrame
from src.ocr_pipeline.ocr_worker_pool import OcrWorkerPool


logger = logging.getLogger(__name__)


class OCRProcessingError(Exception):
    """表示本轮 OCR 处理过程中发生了可识别的处理错误。"""


@dataclass
class FrameProcessingStats:
    """保存一个周期图片准备阶段的数量和耗时。"""

    raw_frame_count: int
    roi_frame_count: int = 0
    no_text_remaining_count: int = 0
    edge_remaining_count: int = 0
    enhanced_count: int = 0
    roi_elapsed_ms: float = 0.0
    no_text_elapsed_ms: float = 0.0
    edge_elapsed_ms: float = 0.0
    enhancement_elapsed_ms: float = 0.0
    preparation_elapsed_ms: float = 0.0


class PreparedFrameSelection(tuple):
    """保存原始合格帧和按相同顺序准备好的增强帧。"""

    def __new__(
        cls,
        frames: tuple[CycleFrame, ...],
        prepared_frames: tuple[PreparedOCRFrame, ...],
        stats: FrameProcessingStats | None = None,
    ) -> "PreparedFrameSelection":
        """创建同时保存原始帧和增强帧的选择结果。

        Args:
            frames: 按采集顺序排列的原始合格帧。
            prepared_frames: 与原始合格帧一一对应的增强帧。
            stats: 当前周期的图片准备统计，可选。

        Returns:
            PreparedFrameSelection(...)  # 带有原始帧和增强帧的选择结果
        """
        instance = super().__new__(cls, frames)
        instance.prepared_frames = tuple(prepared_frames)
        instance.stats = stats
        return instance


def _serial_number_of(candidate: dict) -> int:
    """返回 8 字符候选前 7 位数字对应的整数。

    Args:
        candidate: 包含 recognized_text 的 8 字符候选。

    Returns:
        返回示例：
            2926215  # 前七位数字组成的整数
    """
    return int(candidate["recognized_text"][:7])


class TextRecognizer:
    """管理 OCR 进程池的使用，并提供帧筛选、识别和结果整理流程。"""

    def __init__(self, ocr_config_path: Path | None = None, *, ocr_pool: OcrWorkerPool | None = None) -> None:
        """初始化 OCR 配置和独立 Worker 进程池。

        Args:
            ocr_config_path: 可选的独立 OCR 配置文件路径。
            ocr_pool: 测试可注入受控的 Worker 进程池。

        Returns:
            返回示例：
                None  # OCR 访问控制和进程引用已初始化
        """
        # 确定本次监测使用的 OCR 配置路径。
        self.ocr_config_path = ocr_config_path or Path(__file__).resolve().parent / "ocr_pipeline" / "config.yaml"
        config = load_config(self.ocr_config_path)
        self.roi_config = config.roi
        logging_config = getattr(config, "logging", None)
        self.frame_debug_enabled = bool(getattr(logging_config, "frame_debug", False))
        configure_ocr_frame_debug(self.frame_debug_enabled)

        # 复用图像增强器，不在本进程加载 OCR 模型。
        self.preprocessor = ImagePreprocessor(config.preprocess)

        # 按配置创建独立 Worker，暂不启动子进程。
        if ocr_pool is None:
            ocr_pool = OcrWorkerPool(
                self.ocr_config_path,
                worker_count=config.ocr.worker_count,
                image_batch_size=config.ocr.image_batch_size,
            )
        self.ocr_pool = ocr_pool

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
    ) -> OCRResult:
        """在 OCR 专属线程中识别并整理本轮文字和证据。

        Args:
            ocr_process: 本轮独占的 OCR Worker。
            cycle_id: 所属周期编号。
            cycle_frames: 本轮全部帧。
            qualified_frames: 已完成 ROI 准备且按原始顺序保存的合格帧选择结果。

        Returns:
            OCRResult(
                recognized_lines=(),  # 本轮识别文字
                selected_frames=(),  # 选中的证据帧
                line_frame_ids=(),  # 文字对应帧编号
                review_frames=(),  # 待复核原始帧
                review_reason=None,  # 待复核原因
            )
        """
        return await ocr_process.run_operation(
            self.recognize_qualified_frames,
            ocr_process,
            cycle_id,
            cycle_frames,
            qualified_frames,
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

    def prepare_frames_for_ocr(
        self,
        cycle_id: str,
        capture_id: str,
        camera_serial: str,
        frames: tuple[CameraFrame, ...],
    ) -> tuple[tuple[CycleFrame, ...], PreparedFrameSelection]:
        """为本轮相机帧补充周期信息，并筛选需要进入 OCR 的帧。

        Args:
            cycle_id: 当前周期的周期编号。
            capture_id: 本轮采集 ID。
            camera_serial: 相机序列号。
            frames: 本轮相机原始帧，按接收顺序排列。

        Returns:
            返回示例：
                cycle_frame = CycleFrame(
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
                )
                (
                    (cycle_frame,),  # 本轮整理后的全部周期帧
                    PreparedFrameSelection(
                        frames=(cycle_frame,),  # 按原顺序筛选出的原始帧
                        prepared_frames=(prepared_frame,),  # 对应的已准备增强帧
                    ),
                )
        """
        # 本轮没有采集到图片时直接报错。
        if not frames:
            raise ValueError(f"cycle_id={cycle_id} 本轮没有采集到任何帧。")
        preparation_started_at = time.perf_counter()

        # 逐帧补充周期、采集 ID 和时间信息。
        cycle_frames = []
        for frame in frames:
            # 根据单调接收时间换算这一帧的 UTC 接收时间。
            captured_at = datetime.now(timezone.utc) - timedelta(
                seconds=time.monotonic() - frame.received_monotonic
            )

            # 生成带有周期和采集信息的 CycleFrame。
            cycle_frames.append(CycleFrame(
                cycle_id=cycle_id,
                capture_id=capture_id,
                camera_serial=camera_serial,
                frame_id=f"{capture_id}-{frame.frame_number}",
                captured_at=captured_at.isoformat(),
                captured_monotonic=frame.received_monotonic,
                camera_frame=frame,
            ))

        # 筛选需要进入 OCR 的周期帧。
        cycle_frames = tuple(cycle_frames)
        qualified_frames = self.select_qualified_frames(cycle_frames)
        if qualified_frames.stats is not None:
            qualified_frames.stats.preparation_elapsed_ms = (
                time.perf_counter() - preparation_started_at
            ) * 1000
        return cycle_frames, qualified_frames

    def create_no_qualified_frames_result(
        self, cycle_frames: tuple[CycleFrame, ...]
    ) -> OCRResult:
        """没有合格帧时，生成需要人工复核的 OCR 结果。

        Args:
            cycle_frames: 本轮整理后的全部周期帧。

        Returns:
            返回示例：
                cycle_frame = CycleFrame(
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
                )
                OCRResult(
                    recognized_lines=(),  # 正式识别文字
                    selected_frames=(),  # 选中的证据帧
                    line_frame_ids=(),  # 文字对应的证据帧 ID
                    review_frames=(cycle_frame,),  # 待人工复核的周期帧
                    review_reason="初筛后没有合格图片",  # 复核原因
                )
        """
        # 将本轮全部周期帧留给人工复核。
        return OCRResult(
            recognized_lines=(),
            selected_frames=(),
            line_frame_ids=(),
            review_frames=cycle_frames,
            review_reason="初筛后没有合格图片",
        )

    def recognize_qualified_frames(
        self,
        ocr_process: OcrProcess,
        cycle_id: str,
        cycle_frames: tuple[CycleFrame, ...],
        qualified_frames: PreparedFrameSelection,
    ) -> OCRResult:
        """识别合格帧，并生成最终文字、原始置信度和证据图片。

        Args:
            ocr_process: 本轮独占的 OCR Worker。
            cycle_id: 当前周期的周期编号。
            cycle_frames: 本轮整理后的全部周期帧。
            qualified_frames: 已完成 ROI 准备且按原始顺序保存的合格帧选择结果。

        Returns:
            返回示例：
                selected_frame = CycleFrame(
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
                )
                OCRResult(
                    recognized_lines=("ABC",),  # 正式识别文字
                    selected_frames=(selected_frame,),  # 选中的证据帧
                    line_frame_ids=(("capture-1",),),  # 文字对应的证据帧 ID
                    review_frames=(),  # 正常结果没有待复核图片
                    review_reason=None,  # 正常结果没有复核原因
                    recognized_confidences=(0.95,),  # 与最终文字逐项对应的原始置信度
                )
        """

        # 只接受已经完成 ROI 准备和图像增强的合格帧选择结果。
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

        # 按输入顺序将 OCR 结果与对应的 frame_id 组合。
        frame_results = [
            {
                "frame_id": frame.frame_id,
                "blocks": image_result["blocks"],
            }
            for frame, image_result in zip(result_frames, image_results)
        ]

        # 根据全部 OCR 结果选出最终文字、置信度及证据关联。
        (
            recognized_lines,
            selected_frames,
            line_frame_ids,
            review_reason,
            recognized_confidences,
        ) = self.generate_final_text_and_images(frame_results, result_frames)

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

    def _prepare_frame_for_ocr(
        self,
        frame: CycleFrame,
        frame_index: int = 1,
        stats: FrameProcessingStats | None = None,
    ) -> PreparedOCRFrame | None:
        """转换一帧、裁剪 ROI、完成两项初筛后增强图片。

        Args:
            frame: 待处理的原始周期帧。
            frame_index: 本轮原始图片顺序编号。
            stats: 当前周期的图片处理统计对象。

        Returns:
            PreparedOCRFrame(
                original_frame=frame,  # 关联的原始周期帧
                enhanced_image=np.zeros((20, 40, 3), dtype=np.uint8),  # 增强图
                roi_width=20,  # 增强前 ROI 宽度
                roi_height=10,  # 增强前 ROI 高度
                off_x=0,  # ROI 横向偏移
                off_y=380,  # ROI 纵向偏移
                scale_x=2.0,  # 增强横向缩放比例
                scale_y=2.0,  # 增强纵向缩放比例
                output_scale_x=1.0,  # 参考图横向还原比例
                output_scale_y=1.0,  # 参考图纵向还原比例
            )
            None  # 图片被无字帧或边缘文字规则淘汰
        """
        stats = stats or FrameProcessingStats(raw_frame_count=1)
        debug_enabled = getattr(self, "frame_debug_enabled", False)
        debug_lines = [f"第{frame_index:03d}张图片 frame_id={frame.frame_id}"] if debug_enabled else None

        # 将原始 Mono8 帧转为灰度数组并裁剪一次 ROI。
        roi_started_at = time.perf_counter()
        try:
            image = convert_mono8_frame_to_array(frame.camera_frame)
            prepared_roi = prepare_roi(image, self.roi_config)
        except (ValueError, cv2.error) as error:
            logger.error(
                "图片准备失败 cycle_id=%s 图片：第%03d张 frame_id=%s 失败阶段：ROI裁剪 原因：%s",
                frame.cycle_id,
                frame_index,
                frame.frame_id,
                error,
            )
            raise
        roi_elapsed_ms = (time.perf_counter() - roi_started_at) * 1000
        stats.roi_frame_count += 1
        stats.roi_elapsed_ms += roi_elapsed_ms
        roi_image = prepared_roi.image
        if debug_enabled:
            debug_lines.append(
                f"ROI裁剪：完成，{roi_image.shape[1]}×{roi_image.shape[0]}，耗时 {roi_elapsed_ms:.2f} ms"
            )

        # 在未经增强的 ROI 上执行无字帧分析，并复用分析结果。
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
        if no_text_result.excluded:
            if debug_enabled:
                debug_lines.extend([
                    f"无字帧过滤：淘汰，耗时 {no_text_elapsed_ms:.2f} ms",
                    (
                        f"原因：合格连通域 {no_text_result.component_count} 个，最大聚集区域内疑似字符 "
                        f"{no_text_result.max_cluster_count} 个，要求至少 {MIN_CLUSTER_COMPONENT_COUNT} 个"
                    ),
                    "处理结果：已过滤，不进入OCR",
                ])
                logger.debug(
                    "\n".join(debug_lines),
                    extra={"frame_debug": True, "cycle_id": frame.cycle_id},
                )
            return None
        stats.no_text_remaining_count += 1
        if debug_enabled:
            debug_lines.append(
                f"无字帧过滤：通过，合格连通域 {no_text_result.component_count} 个，"
                f"疑似字符聚集 {no_text_result.max_cluster_count} 个，耗时 {no_text_elapsed_ms:.2f} ms"
            )

        # 在未经增强的 ROI 上执行边缘文字分析，并复用分析结果。
        edge_started_at = time.perf_counter()
        try:
            edge_result = analyze_edge_text(roi_image)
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
        if edge_result.excluded:
            if debug_enabled:
                side = "左侧" if edge_result.left_hits else "右侧"
                hit_count = edge_result.left_hits or edge_result.right_hits
                debug_lines.extend([
                    f"边缘文字过滤：淘汰，耗时 {edge_elapsed_ms:.2f} ms",
                    f"原因：{side}边缘发现 {hit_count} 处疑似文字，检测宽度 {edge_result.edge_width} 像素",
                    "处理结果：已过滤，不进入OCR",
                ])
                logger.debug(
                    "\n".join(debug_lines),
                    extra={"frame_debug": True, "cycle_id": frame.cycle_id},
                )
            return None
        stats.edge_remaining_count += 1
        if debug_enabled:
            debug_lines.append(
                f"边缘文字过滤：通过，左侧命中 {edge_result.left_hits} 处，右侧命中 "
                f"{edge_result.right_hits} 处，检测宽度 {edge_result.edge_width} 像素，耗时 {edge_elapsed_ms:.2f} ms"
            )

        # 只有通过两项初筛的 ROI 才执行一次图像增强。
        enhancement_started_at = time.perf_counter()
        try:
            processed = self.preprocessor.process(roi_image)
        except (ValueError, cv2.error) as error:
            logger.error(
                "图片准备失败 cycle_id=%s 图片：第%03d张 frame_id=%s 失败阶段：图像增强 原因：%s",
                frame.cycle_id,
                frame_index,
                frame.frame_id,
                error,
            )
            raise
        enhancement_elapsed_ms = (time.perf_counter() - enhancement_started_at) * 1000
        stats.enhanced_count += 1
        stats.enhancement_elapsed_ms += enhancement_elapsed_ms
        if debug_enabled:
            debug_lines.extend([
                f"图像增强：完成，耗时 {enhancement_elapsed_ms:.2f} ms",
                "处理结果：进入OCR",
            ])
            logger.debug(
                "\n".join(debug_lines),
                extra={"frame_debug": True, "cycle_id": frame.cycle_id},
            )
        enhanced_image = processed.image

        # 保存增强图片、原始帧和完整坐标还原信息。
        return PreparedOCRFrame(
            original_frame=frame,
            enhanced_image=enhanced_image,
            roi_width=int(roi_image.shape[1]),
            roi_height=int(roi_image.shape[0]),
            off_x=prepared_roi.off_x,
            off_y=prepared_roi.off_y,
            scale_x=processed.scale_x,
            scale_y=processed.scale_y,
            output_scale_x=prepared_roi.output_scale_x,
            output_scale_y=prepared_roi.output_scale_y,
        )

    def select_qualified_frames(
        self, frames: tuple[CycleFrame, ...]
    ) -> PreparedFrameSelection:
        """按顺序完成 ROI 准备、无字帧筛选、边缘文字筛选和图像增强。

        Args:
            frames: 按采集顺序排列的原始周期帧。

        Returns:
            PreparedFrameSelection(
                frames=(cycle_frame,),  # 按原始顺序排列的合格帧
                prepared_frames=(prepared_frame,),  # 与合格帧对应的增强帧
            )
        """
        stats = FrameProcessingStats(raw_frame_count=len(frames))
        preparation_started_at = time.perf_counter()
        qualified_frames: list[CycleFrame] = []
        prepared_frames: list[PreparedOCRFrame] = []
        for frame_index, frame in enumerate(frames, start=1):
            try:
                prepared_frame = self._prepare_frame_for_ocr(frame, frame_index, stats)
            except (ValueError, cv2.error) as error:
                raise OCRProcessingError(
                    f"图片准备失败 frame_id={frame.frame_id}：{error}"
                ) from error
            if prepared_frame is None:
                continue
            qualified_frames.append(frame)
            prepared_frames.append(prepared_frame)
        stats.preparation_elapsed_ms = (time.perf_counter() - preparation_started_at) * 1000
        return PreparedFrameSelection(tuple(qualified_frames), tuple(prepared_frames), stats)

    def recognize_images(
        self,
        ocr_process: OcrProcess,
        camera_frames: list[CameraFrame],
        *,
        frame_ids=None,
    ) -> list[dict]:
        """校验 CameraFrame 并向本轮 OCR Worker 提交原始图像字节。

        Args:
            ocr_process: 本轮独占的 OCR Worker。
            camera_frames: 按顺序排列、需要识别的 CameraFrame。
            frame_ids: 所属周期的帧编号，直接调用时使用 SDK 帧编号。

        Returns:
            返回示例：
                [
                    {
                        "image_path": None,  # 内存图片没有路径
                        "blocks": [  # 当前图片的文字块
                            {
                                "bbox": [1, 2, 10, 12],  # 文字块坐标
                                "lines": [  # 文字块中的文字行
                                    {
                                        "text": "123",  # 文字内容
                                        "bbox": [1, 2, 10, 12],  # 文字行坐标
                                        "confidence": 0.95,  # 识别置信度
                                    }
                                ],
                            }
                        ],
                    },
                ]
        """
        # 校验 Mono8 尺寸和像素格式，保留原始字节引用。
        images = []
        for frame_index, camera_frame in enumerate(camera_frames):
            try:
                convert_mono8_frame_to_array(camera_frame)
            except ValueError as error:
                raise OCRProcessingError(str(error)) from error
            frame_id = frame_ids[frame_index] if frame_ids is not None else str(camera_frame.frame_number)
            images.append((frame_id, camera_frame.width, camera_frame.height, camera_frame.image_bytes))

        # 子进程返回整轮原始结果，文字筛选仍由本进程完成。
        return ocr_process.recognize_images(images)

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

    def _serial_number_of(candidate: dict) -> int:
        """返回 8 字符编号前 7 位数字对应的整数。

        Args:
            candidate: 包含 recognized_text 的 8 字符候选。

        Returns:
            返回示例：
                2926215  # 前七位数字组成的整数
        """
        return int(candidate["recognized_text"][:7])

    def generate_final_text_and_images(
        self,
        frame_results: list[dict],
        frames: tuple[CycleFrame, ...],
    ) -> tuple[
        tuple[str, ...],
        tuple[CycleFrame, ...],
        tuple[tuple[str, ...], ...],
        str | None,
        tuple[float, ...],
    ]:
        """按 20、8、3、2 字符类别选出最终文字、原始置信度及证据图片。

        处理规则：先将文字统一转成大写，并去掉所有空白。
        20 字符不限制格式；3、2 字符必须全部是数字；8 字符必须是前 7 位数字加 1 位字母。
        20、3、2 字符各选置信度最高的一条；8 字符先去重并过滤低置信度候选，
        再按连续编号规则选择。
        8 字符最终使用其中置信度最高候选所在的图片作为共同证据。
        某类没有候选、格式不符合要求或置信度不足时，记录人工复核原因。

        Args:
            frame_results: 每张图片的 frame_id 和 OCR blocks。
            frames: 本轮经过筛选的 CycleFrame，保持原有采集顺序。

        Returns:
            返回示例：
                (
                    ("003",),  # 正式识别文字，按 20、8、3、2 类别排列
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
                    "没有可靠的 20 位文字",  # 合并后的人工复核原因
                    (0.95,),  # 与最终文字逐项对应的原始置信度
                )
        """
        # 低于该置信度的文字不进入最终结果。
        minimum_confidence = 0.8

        # 按 frame_id 建立 CycleFrame 索引。
        frames_by_id = {frame.frame_id: frame for frame in frames}
        cycle_id = frames[0].cycle_id if frames else None

        # 收集 OCR 文字，并按去空白后的字符数分为 20、8、3、2 四类。
        candidates_by_length: defaultdict[int, list[dict]] = defaultdict(list)
        for frame_result in frame_results:
            for block in frame_result["blocks"]:
                for line in block["lines"]:
                    # 将 OCR 文字转为大写并删除所有空白。
                    recognized_text = re.sub(r"\s+", "", line["text"].upper())
                    character_length = len(recognized_text)
                    if character_length not in (20, 8, 3, 2):
                        continue

                    # 保存正式识别候选、置信度和来源 frame_id。
                    candidates_by_length[character_length].append({
                        "recognized_text": recognized_text,
                        "confidence": line.get("confidence"),
                        "frame_id": frame_result["frame_id"],
                    })

        selected_candidates: list[dict] = []
        review_reasons: list[str] = []

        # 3 字符和 2 字符候选必须全部是数字。
        text_patterns = {
            3: r"[0-9]{3}",
            2: r"[0-9]{2}",
        }

        # 20、3、2 字符类别各选出一条最终文字。
        for character_length in (20, 3, 2):
            candidates = candidates_by_length.get(character_length, [])

            # 当前类别没有候选时记录复核原因。
            if not candidates:
                logger.debug(
                    "%s字符文字没有候选，人工复核",
                    character_length,
                    extra={"cycle_id": cycle_id},
                )
                review_reasons.append(f"没有可靠的 {character_length} 位文字")
                continue

            # 20 字符候选不限制格式；3、2 字符候选只保留纯数字。
            pattern = text_patterns.get(character_length)
            if pattern is not None:
                candidates = [
                    candidate
                    for candidate in candidates
                    if re.fullmatch(pattern, candidate["recognized_text"])
                ]

                # 候选均不符合格式时记录复核原因。
                if not candidates:
                    logger.debug(
                        "%s字符文字没有格式正确的候选，人工复核",
                        character_length,
                        extra={"cycle_id": cycle_id},
                    )
                    review_reasons.append(f"没有格式正确的 {character_length} 位文字")
                    continue

            # 检查当前类别所有候选的置信度是否有效。
            for candidate in candidates:
                confidence = candidate["confidence"]
                confidence_is_usable = (
                    not isinstance(confidence, bool)
                    and isinstance(confidence, (int, float))
                    and math.isfinite(confidence)
                )
                if not confidence_is_usable:
                    raise OCRProcessingError(f"{character_length} 位文字置信度不是有限数值")

            # 选出当前类别置信度最高的候选。
            best_candidate = max(
                candidates,
                key=lambda candidate: candidate["confidence"],
            )

            # 最高置信度仍不足时记录复核原因。
            if best_candidate["confidence"] < minimum_confidence:
                logger.debug(
                    "%s字符文字没有可靠候选，人工复核",
                    character_length,
                    extra={"cycle_id": cycle_id},
                )
                review_reasons.append(f"{character_length} 位文字最高置信度不足")
                continue

            best_candidate["evidence_frame_id"] = best_candidate["frame_id"]
            selected_candidates.append(best_candidate)

        # 8 字符候选必须是前 7 位数字加 1 位字母。
        eight_candidates = [
            candidate
            for candidate in candidates_by_length.get(8, [])
            if re.fullmatch(r"[0-9]{7}[A-Za-z]", candidate["recognized_text"])
        ]

        # 检查 8 字符候选的置信度是否有效。
        for candidate in eight_candidates:
            confidence = candidate["confidence"]
            confidence_is_usable = (
                not isinstance(confidence, bool)
                and isinstance(confidence, (int, float))
                and math.isfinite(confidence)
            )
            if not confidence_is_usable:
                raise OCRProcessingError("8 位文字置信度不是有限数值")

        # 相同 8 字符文字只保留置信度最高的一条，并过滤低置信度候选。
        reliable_eight_candidates = self._select_reliable_candidates(
            eight_candidates,
            minimum_confidence,
        )

        # 没有可靠的 8 字符候选时，记录人工复核原因。
        if not reliable_eight_candidates:
            logger.debug(
                "8字符文字没有可靠候选，人工复核",
                extra={"cycle_id": cycle_id},
            )
            review_reasons.append("没有可靠的 8 位文字")
        else:
            # 有可靠候选时，按连续编号规则选出最终 8 字符文字。
            eight_winners = self._select_eight_character_winners(
                reliable_eight_candidates
            )

            # 选择最高置信度的 8 字符结果图片作为本类别的共同证据。
            best_eight_candidate = max(
                eight_winners, key=lambda candidate: candidate["confidence"]
            )
            evidence_frame_id = best_eight_candidate["frame_id"]
            for candidate in eight_winners:
                candidate["evidence_frame_id"] = evidence_frame_id
            selected_candidates.extend(eight_winners)

        # 将最终结果按 20、8、3、2 字符类别排序。
        category_order = {
            20: 0,
            8: 1,
            3: 2,
            2: 3,
        }
        selected_candidates.sort(
            key=lambda candidate: category_order[len(candidate["recognized_text"])]
        )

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

        # 合并本轮需要人工复核的原因。
        review_reason = "；".join(review_reasons) or None

        # 返回最终文字、证据关联、复核原因及逐条置信度。
        return (
            recognized_lines,
            selected_frames,
            line_frame_ids,
            review_reason,
            recognized_confidences,
        )

    def _select_reliable_candidates(
        self,
        candidates: list[dict],
        minimum_confidence: float,
    ) -> list[dict]:
        """相同 8 字符文字只保留置信度最高的一条，并过滤低置信度候选。

        Args:
            candidates: 格式正确的 8 字符候选。
            minimum_confidence: 保留的最低置信度。

        Returns:
            返回示例：
                [{
                    "recognized_text": "2926215C",  # 大写且无空白的正式识别文字
                    "confidence": 0.95,  # 该行的识别置信度
                    "frame_id": "capture-1",  # 来源图片编号
                }]
        """
        # 相同文字只保留置信度最高的一条；置信度相同时保留先出现的候选。
        best_candidate_by_text: dict[str, dict] = {}
        for candidate in candidates:
            recognized_text = candidate["recognized_text"]
            current_candidate = best_candidate_by_text.get(recognized_text)
            if (
                current_candidate is None
                or candidate["confidence"] > current_candidate["confidence"]
            ):
                best_candidate_by_text[recognized_text] = candidate

        # 过滤低于最低置信度的候选。
        return [
            candidate
            for candidate in best_candidate_by_text.values()
            if candidate["confidence"] >= minimum_confidence
        ]

    def _select_eight_character_winners(self, candidates: list[dict]) -> list[dict]:
        """从可靠的 8 字符候选中选出最终结果。

        优先选择最长的连续编号组；没有连续编号时，选择置信度最高的前三条。

        Args:
            candidates: 已去重并过滤低置信度候选的 8 字符候选。

        Returns:
            返回示例：
                [{
                    "recognized_text": "2926215C",  # 大写且无空白的正式识别文字
                    "confidence": 0.95,  # 该行的识别置信度
                    "frame_id": "capture-1",  # 来源图片编号
                }]
        """
        # 按置信度从高到低排列，同分保留先出现的候选。
        ordered_candidates = sorted(
            candidates,
            key=lambda candidate: candidate["confidence"],
            reverse=True,
        )

        # 只在置信度最高的前 5 条候选中寻找连续编号。
        top_candidates = ordered_candidates[:5]

        # 按编号最后一位字母分组。
        candidates_by_suffix: defaultdict[str, list[dict]] = defaultdict(list)
        for candidate in top_candidates:
            suffix = candidate["recognized_text"][-1]
            candidates_by_suffix[suffix].append(candidate)

        # 收集所有长度至少为 2 的连续编号组。
        consecutive_groups: list[list[dict]] = []
        for suffix_candidates in candidates_by_suffix.values():
            ordered_suffix_candidates = sorted(suffix_candidates, key=_serial_number_of)
            current_group: list[dict] = []
            for candidate in ordered_suffix_candidates:
                # 当前编号与上一编号相差 1 时并入当前组。
                if (
                    current_group
                    and _serial_number_of(candidate)
                    == _serial_number_of(current_group[-1]) + 1
                ):
                    current_group.append(candidate)
                    continue

                # 连续关系中断时，保存当前连续组；至少包含 2 个编号才算有效。
                if len(current_group) >= 2:
                    consecutive_groups.append(current_group)

                # 从当前编号开始新的连续组。
                current_group = [candidate]

            # 保存当前字母分组末尾的连续编号组。
            if len(current_group) >= 2:
                consecutive_groups.append(current_group)

        # 没有找到连续编号时，返回置信度最高的前三条。
        if not consecutive_groups:
            return top_candidates[:3]

        # 优先选择包含编号最多的连续组；数量相同时，选择组内最低置信度更高的一组。
        winning_group = max(
            consecutive_groups,
            key=lambda group: (
                len(group),
                min(candidate["confidence"] for candidate in group),
            ),
        )

        # 最终连续编号按前 7 位数字从小到大排列。
        winning_group.sort(key=_serial_number_of)
        return winning_group

