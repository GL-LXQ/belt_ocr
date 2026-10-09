from dataclasses import dataclass
from typing import List, Optional

import numpy as np

from src.models import CycleFrame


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
class PreparedOCRFrame:
    """保存原始周期帧、已裁剪 ROI 和坐标还原信息。"""

    original_frame: CycleFrame
    roi_image: np.ndarray
    off_x: int
    off_y: int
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
