from dataclasses import dataclass
from typing import List, Optional

import numpy as np

from src.models import CycleFrame


class TextOrientationUnknownError(Exception):
    """表示本周期文字方向无法可靠确定，需要保留原图人工复核。"""


@dataclass(frozen=True)
class RescanResult:
    """保存重扫胜出的正式文字及其在整轮原图中的去重索引。"""

    texts: tuple[str, ...]
    frame_indices: tuple[int, ...]


@dataclass(frozen=True)
class OCRLine:
    text: str
    bbox: List[int]
    confidence: float
    detection_confidence: Optional[float] = None


@dataclass
class OCRBlock:
    bbox: List[int]
    lines: List[OCRLine]


@dataclass(frozen=True)
class PreparedROIFrame:
    """保存通过初筛、尚未增强的相机区域图片。"""

    original_frame: CycleFrame
    roi_image: np.ndarray  # 与原始相机帧的 image_bytes 共享像素。
    roi_width: int
    roi_height: int
    off_x: int
    off_y: int
    output_scale_x: float
    output_scale_y: float
    is_primary: bool = True

    @property
    def frame_id(self) -> str:
        """返回原始帧编号。"""
        return self.original_frame.frame_id


@dataclass(frozen=True)
class PreparedOCRFrame:
    """保存原始周期帧、增强图片和坐标还原信息。"""

    original_frame: CycleFrame
    enhanced_image: np.ndarray
    roi_width: int
    roi_height: int
    off_x: int
    off_y: int
    scale_x: float
    scale_y: float
    output_scale_x: float
    output_scale_y: float

    @property
    def frame_id(self) -> str:
        """返回原始帧编号。"""
        return self.original_frame.frame_id

    @property
    def cycle_frame(self) -> CycleFrame:
        """返回关联的原始周期帧。"""
        return self.original_frame

    @property
    def frame(self) -> CycleFrame:
        """返回关联的原始周期帧。"""
        return self.original_frame
