"""检查频率模板文件并提供表屏视觉接口。"""

import logging
from dataclasses import dataclass
from pathlib import Path

import numpy as np


LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class FrequencyFrameAnalysis:
    """保存单帧亮屏、波浪检测结果和主显示区二值图。"""

    has_yellow: bool
    is_wave: bool
    main_mask: np.ndarray


class FrequencyVision:
    """检查数字模板并提供待接入的表屏检测与认数接口。"""

    def __init__(
        self,
        template_directory: str | Path,
        minimum_frequency_hz: float,
        maximum_frequency_hz: float,
    ) -> None:
        """检查 0 至 9 的单字模板文件是否齐全。

        Args:
            template_directory: 数字模板目录，支持 PNG、JPG、JPEG。
            minimum_frequency_hz: 预留的有效频率下限。
            maximum_frequency_hz: 预留的有效频率上限。

        Returns:
            无。
        """
        # 检查每个数字是否都有一个模板文件。
        directory = Path(template_directory)
        missing_digits = [
            f"{digit}.png"
            for digit in range(10)
            if not any((directory / f"{digit}{suffix}").is_file() for suffix in (".png", ".jpg", ".jpeg"))
        ]
        if missing_digits:
            raise ValueError(f"频率数字模板目录 {directory} 缺少模板：{', '.join(missing_digits)}")

    def inspect(self, frame: np.ndarray) -> FrequencyFrameAnalysis:
        """记录表屏检测调用并返回空检测结果。

        Args:
            frame: 表屏 ROI 图像。

        Returns:
            无黄点、无波浪、主显示区为空的检测结果。
        """
        LOGGER.debug("频率表屏检测接口占位，画面尺寸=%s", frame.shape)
        return FrequencyFrameAnalysis(False, False, np.empty((0, 0), dtype=np.uint8))

    def recognize(self, analysis: FrequencyFrameAnalysis) -> float | None:
        """记录认数调用并返回空读数。

        Args:
            analysis: 表屏检测结果。

        Returns:
            无有效频率读数。
        """
        LOGGER.debug("频率数字识别接口占位，主显示区尺寸=%s", analysis.main_mask.shape)
        return None
