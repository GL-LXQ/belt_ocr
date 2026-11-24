"""用相邻采集帧的相位相关结果累计皮带位移。"""

from dataclasses import dataclass
import logging
from math import isfinite
from threading import Condition

import cv2
import numpy as np

from src.config_util import DEFAULT_CAMERA_REGION, DisplacementFilterConfig
from src.exceptions import OcrAbortedError


logger = logging.getLogger(__name__)

MOTION_SIZE = (320, 32)
MIN_STEP_X_PX = -5.0
MAX_STEP_X_PX = 190.0
MAX_STEP_Y_SAMPLED_PX = 2.5

DECISION_KEEP_FIRST = "keep_first"
DECISION_KEEP_SHIFTED = "keep_shifted"
DECISION_DISCARD_INSUFFICIENT_SHIFT = "discard_insufficient_shift"
DECISION_DISCARD_LOW_RESPONSE = "discard_low_response"
DECISION_DISCARD_STEP_OUT_OF_RANGE = "discard_step_out_of_range"
DECISION_DISCARD_INELIGIBLE = "discard_ineligible"


@dataclass(frozen=True)
class DisplacementFilterResult:
    """单步相位测量和本帧选帧结果。"""

    excluded: bool
    decision: str
    shift_x: float | None
    shift_y: float | None
    response: float | None
    measurement_valid: bool
    accumulated_shift_px: float
    motion_box: tuple[int, int, int, int]

    def to_dict(self) -> dict:
        """返回可序列化的单帧位移数据。"""
        return {
            "excluded": self.excluded,
            "decision": self.decision,
            "shift_x": self.shift_x,
            "shift_y": self.shift_y,
            "response": self.response,
            "measurement_valid": self.measurement_valid,
            "accumulated_shift_px": self.accumulated_shift_px,
            "motion_box": list(self.motion_box),
        }


class CycleDisplacementFilter:
    """按采集顺序累计可信单步位移，选中一帧后清零。"""

    def __init__(self, config: DisplacementFilterConfig | None = None, *, ordered: bool = False) -> None:
        # 保存采集顺序和周期退出状态。
        self.config = config or DisplacementFilterConfig()
        self._ordered = ordered
        self._condition = Condition()
        self._next_frame_index = 1
        self._cancelled = False

        # 记录相邻帧的条带和累计距离。
        self._window: np.ndarray | None = None
        self._previous: np.ndarray | None = None
        self._geometry: tuple[int, int, int, int] | None = None
        self._distance = 0.0
        self._has_selected = False

    def cancel(self) -> None:
        """唤醒等待前序帧的后台初筛线程。"""
        with self._condition:
            self._cancelled = True
            self._condition.notify_all()

    def evaluate_frame(
        self,
        image: np.ndarray,
        *,
        sensor_roi_y: int = DEFAULT_CAMERA_REGION[1],
        eligible: bool = True,
        frame_index: int = 1,
        cycle_id: str = "",
        frame_id: str = "",
    ) -> DisplacementFilterResult:
        """记录相邻帧位移，并为通过基础初筛的图片做选帧判定。

        Args:
            image: 当前相机 ROI 的灰度或 BGR 图像。
            sensor_roi_y: 相机 ROI 首行在完整传感器中的坐标。
            eligible: 当前图片是否通过无字和边缘筛选。
            frame_index: 从 1 开始的采集顺序号。
            cycle_id: 当前周期编号，用于日志。
            frame_id: 当前帧编号，用于日志。

        Returns:
            本帧去向、单步相位测量及选帧前的累计距离。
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

        # 后台初筛的多个线程按采集序号更新位移状态。
        with self._condition:
            if self._ordered:
                self._condition.wait_for(lambda: self._cancelled or frame_index == self._next_frame_index)
            if self._cancelled:
                raise OcrAbortedError(f"位移过滤已取消 cycle_id={cycle_id}")

            # 给相邻帧使用同一张汉宁窗。
            if self._window is None:
                self._window = cv2.createHanningWindow(MOTION_SIZE, cv2.CV_32F)
            current = small.astype(np.float32) * self._window
            result = self._advance(current, geometry, motion_box, eligible)

            # 唤醒等待下一帧的线程。
            if self._ordered:
                self._next_frame_index += 1
                self._condition.notify_all()

        # 记录本帧单步测量及累计选帧结果。
        logger.debug(
            "横向位移过滤：cycle_id=%s frame_id=%s shift_x=%s shift_y=%s response=%s accumulated=%.2f decision=%s",
            cycle_id, frame_id, result.shift_x, result.shift_y, result.response,
            result.accumulated_shift_px, result.decision,
        )
        return result

    def _advance(
        self,
        current: np.ndarray,
        geometry: tuple[int, int, int, int],
        motion_box: tuple[int, int, int, int],
        eligible: bool,
    ) -> DisplacementFilterResult:
        """比较相邻两帧，累计有效位移并更新选帧状态。

        Args:
            current: 当前条带的加窗计算图。
            geometry: 相机图像尺寸以及条带起止行。
            motion_box: 条带在原始 ROI 中的坐标。
            eligible: 当前帧是否具备选帧资格。

        Returns:
            实际测量及该帧选帧去向。
        """
        # 首帧或条带几何变化时初始化位移状态。
        if self._geometry != geometry:
            self._geometry = geometry
            self._previous = None
            self._distance = 0.0
            self._has_selected = False

        # 每张原始帧都替换相邻比较图，含初筛淘汰帧。
        previous = self._previous
        self._previous = current
        shift_x = shift_y = response = None
        rejection = DECISION_DISCARD_LOW_RESPONSE
        if previous is not None:
            (sampled_x, sampled_y), measured_response = cv2.phaseCorrelate(previous, current)
            if all(isfinite(value) for value in (sampled_x, sampled_y, measured_response)):
                shift_x = sampled_x * geometry[1] / MOTION_SIZE[0]
                shift_y = sampled_y
                response = measured_response

        # 只累计相位响应和单步偏移均达标的水平位移。
        if response is not None and response >= self.config.min_response:
            rejection = DECISION_DISCARD_STEP_OUT_OF_RANGE
            if MIN_STEP_X_PX <= shift_x <= MAX_STEP_X_PX and abs(shift_y) <= MAX_STEP_Y_SAMPLED_PX:
                self._distance += shift_x
                rejection = None
        accumulated = self._distance

        # 首张合格帧或累计达标帧入选，入选后清零。
        if not eligible:
            decision = DECISION_DISCARD_INELIGIBLE
        elif not self._has_selected:
            decision = DECISION_KEEP_FIRST
            self._has_selected = True
        elif rejection is not None:
            decision = rejection
        elif accumulated >= self.config.min_shift_px:
            decision = DECISION_KEEP_SHIFTED
        else:
            decision = DECISION_DISCARD_INSUFFICIENT_SHIFT
        excluded = decision not in (DECISION_KEEP_FIRST, DECISION_KEEP_SHIFTED)
        if not excluded:
            self._distance = 0.0

        # 返回清零之前的累计距离，供报告显示实际判定值。
        return DisplacementFilterResult(
            excluded=excluded,
            decision=decision,
            shift_x=shift_x,
            shift_y=shift_y,
            response=response,
            measurement_valid=rejection is None,
            accumulated_shift_px=accumulated,
            motion_box=motion_box,
        )
