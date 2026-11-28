"""用相对基准帧的相位相关结果筛除高度相似的重复帧。"""

from dataclasses import dataclass
import logging
from math import isfinite
from threading import Condition

import cv2
import numpy as np

from src.config_util import DEFAULT_CAMERA_REGION, MIN_MOTION_HEIGHT, DisplacementFilterConfig
from src.exceptions import OcrAbortedError


logger = logging.getLogger(__name__)

MOTION_SIZE = (320, MIN_MOTION_HEIGHT)
MAX_SHIFT_Y_SAMPLED_PX = 2.5

DECISION_KEEP_FIRST = "keep_first"
DECISION_KEEP_SHIFTED = "keep_shifted"
DECISION_KEEP_LOW_RESPONSE = "keep_low_response"
DECISION_KEEP_VERTICAL_MISMATCH = "keep_vertical_mismatch"
DECISION_DISCARD_INSUFFICIENT_SHIFT = "discard_insufficient_shift"


@dataclass(frozen=True)
class DisplacementFilterResult:
    """相对基准帧的相位测量和去重结果。"""

    excluded: bool
    decision: str
    shift_x: float | None
    shift_y: float | None
    response: float | None
    baseline_frame_index: int | None
    baseline_updated: bool
    baseline_after_frame_index: int | None
    motion_box: tuple[int, int, int, int]

    @property
    def is_primary(self) -> bool:
        """首张基准图和横移达标图计入停拍名额。"""
        return self.decision in (DECISION_KEEP_FIRST, DECISION_KEEP_SHIFTED)

    def to_dict(self) -> dict:
        """返回可序列化的单帧位移数据。"""
        return {
            "excluded": self.excluded,
            "decision": self.decision,
            "is_primary": self.is_primary,
            "shift_x": self.shift_x,
            "shift_y": self.shift_y,
            "response": self.response,
            "baseline_frame_index": self.baseline_frame_index,
            "baseline_updated": self.baseline_updated,
            "baseline_after_frame_index": self.baseline_after_frame_index,
            "motion_box": list(self.motion_box),
        }


class CycleDisplacementFilter:
    """按采集顺序将合格帧与基准帧做相位对比，仅筛除高相似且位移不足的帧。"""

    def __init__(self, config: DisplacementFilterConfig | None = None, *, ordered: bool = False) -> None:
        # 保存采集排序控制状态与周期取消标志。
        self.config = config or DisplacementFilterConfig()
        self._ordered = ordered
        self._condition = Condition()
        self._next_frame_index = 1
        self._skipped_frames: set[int] = set()
        self._cancelled = False
        self._auto_frame_index = 0

        # 记录当前基准帧条带、基准帧号和条带几何尺寸。
        self._window: np.ndarray | None = None
        self._baseline: np.ndarray | None = None
        self._baseline_frame_index: int | None = None
        self._geometry: tuple[int, int, int, int] | None = None

    def cancel(self) -> None:
        """唤醒等待前序帧的后台初筛线程。"""
        with self._condition:
            self._cancelled = True
            self._condition.notify_all()

    def skip_frame(self, frame_index: int) -> None:
        """登记已由前置初筛淘汰的帧号，释放后续合格帧的顺序等待。

        Args:
            frame_index: 从 1 开始的原始采集序号。

        Returns:
            None  # 不做相位计算，仅推进多线程采集序号屏障
        """
        if not self._ordered:
            return
        with self._condition:
            self._skipped_frames.add(frame_index)
            self._drain_skipped_locked()
            self._condition.notify_all()

    def _drain_skipped_locked(self) -> None:
        """在持锁状态下跳过所有已登记的前置淘汰帧号。"""
        while self._next_frame_index in self._skipped_frames:
            self._skipped_frames.remove(self._next_frame_index)
            self._next_frame_index += 1

    def evaluate_frame(
        self,
        image: np.ndarray,
        *,
        sensor_roi_y: int = DEFAULT_CAMERA_REGION[1],
        frame_index: int | None = None,
        cycle_id: str = "",
        frame_id: str = "",
    ) -> DisplacementFilterResult:
        """将已通过无字和边缘初筛的图片与基准帧做相位比对并判定去留。

        Args:
            image: 当前相机 ROI 的灰度或 BGR 图像。
            sensor_roi_y: 相机 ROI 首行在完整传感器中的坐标。
            frame_index: 从 1 开始的采集顺序号，未提供时按调用次数递增。
            cycle_id: 当前周期编号，用于日志。
            frame_id: 当前帧编号，用于日志。

        Returns:
            本帧去向、相对基准帧的相位测量及基准变更信息。
        """
        # 取相机实际采集区域内可用的传感器条带。
        if image.size == 0:
            raise ValueError("横向位移过滤不接受空图像")
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
        height, width = gray.shape
        top = max(0, self.config.motion_roi_top - sensor_roi_y)
        bottom = min(height, self.config.motion_roi_bottom - sensor_roi_y)
        if top >= bottom:
            top, bottom = 0, height

        # 将条带缩放到固定的相位计算尺寸。
        small = cv2.resize(gray[top:bottom, :], MOTION_SIZE, interpolation=cv2.INTER_AREA)
        geometry = (height, width, top, bottom)
        motion_box = (0, top, width, bottom)

        # 多线程后台初筛按真实采集序号依次与当前基准帧对比。
        with self._condition:
            if frame_index is None:
                self._auto_frame_index += 1
                resolved_frame_index = self._auto_frame_index
            else:
                resolved_frame_index = frame_index
            if self._ordered:
                self._condition.wait_for(lambda: self._cancelled or resolved_frame_index == self._next_frame_index)
            if self._cancelled:
                raise OcrAbortedError(f"位移过滤已取消 cycle_id={cycle_id}")

            # 对齐使用同一张汉宁窗并计算相对基准帧的位移判定。
            if self._window is None:
                self._window = cv2.createHanningWindow(MOTION_SIZE, cv2.CV_32F)
            current = small.astype(np.float32) * self._window
            result = self._advance(current, geometry, motion_box, resolved_frame_index)

            # 推进采集序号并跨过已提前完成的前置淘汰帧。
            if self._ordered:
                self._next_frame_index += 1
                self._drain_skipped_locked()
                self._condition.notify_all()

        # 记录本帧相对基准的测量和去重结果。
        logger.debug(
            "横向位移过滤：cycle_id=%s frame_id=%s baseline=#%s shift_x=%s shift_y=%s response=%s decision=%s",
            cycle_id,
            frame_id,
            result.baseline_frame_index,
            result.shift_x,
            result.shift_y,
            result.response,
            result.decision,
        )
        return result

    def _advance(
        self,
        current: np.ndarray,
        geometry: tuple[int, int, int, int],
        motion_box: tuple[int, int, int, int],
        frame_index: int,
    ) -> DisplacementFilterResult:
        """与当前基准帧比较相位相关结果，按宽进规则决定保留或筛除。

        Args:
            current: 当前条带的加窗计算图。
            geometry: 相机图像尺寸以及条带起止行。
            motion_box: 条带在原始 ROI 中的坐标。
            frame_index: 当前帧从 1 开始的采集序号。

        Returns:
            相对基准的实测位移、响应、判定结果与最新基准帧号。
        """
        # 首张合格帧或条带几何变化时直接保留并建立基准。
        if self._baseline is None or self._geometry != geometry:
            self._geometry = geometry
            self._baseline = current
            self._baseline_frame_index = frame_index
            return DisplacementFilterResult(
                excluded=False,
                decision=DECISION_KEEP_FIRST,
                shift_x=None,
                shift_y=None,
                response=None,
                baseline_frame_index=None,
                baseline_updated=True,
                baseline_after_frame_index=frame_index,
                motion_box=motion_box,
            )

        # 用当前帧与当前基准帧做相位相关，并换算横向净位移。
        baseline_frame_index = self._baseline_frame_index
        (sampled_x, sampled_y), measured_response = cv2.phaseCorrelate(self._baseline, current)
        shift_x = shift_y = response = None
        if all(isfinite(value) for value in (sampled_x, sampled_y, measured_response)):
            shift_x = sampled_x * geometry[1] / MOTION_SIZE[0]
            shift_y = sampled_y
            response = measured_response

        # 仅当高响应、纵移正常且横向净位移不足门槛时筛除，其余均保留并更新基准。
        if response is None or response < self.config.min_response:
            decision = DECISION_KEEP_LOW_RESPONSE
        elif abs(shift_y) > MAX_SHIFT_Y_SAMPLED_PX:
            decision = DECISION_KEEP_VERTICAL_MISMATCH
        elif abs(shift_x) < self.config.min_shift_px:
            decision = DECISION_DISCARD_INSUFFICIENT_SHIFT
        else:
            decision = DECISION_KEEP_SHIFTED

        excluded = decision == DECISION_DISCARD_INSUFFICIENT_SHIFT
        if not excluded:
            self._baseline = current
            self._baseline_frame_index = frame_index

        return DisplacementFilterResult(
            excluded=excluded,
            decision=decision,
            shift_x=shift_x,
            shift_y=shift_y,
            response=response,
            baseline_frame_index=baseline_frame_index,
            baseline_updated=not excluded,
            baseline_after_frame_index=self._baseline_frame_index,
            motion_box=motion_box,
        )
