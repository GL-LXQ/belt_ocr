"""供旧版 OCR 脚本单独判断皮带边缘是否有文字。"""

from pathlib import Path
import sys

import numpy as np

# 从 ocr 目录直接导入时加载项目共用过滤器。
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.ocr_pipeline.image_filters import EDGE_RATIO, analyze_edge_text


def should_exclude(
    image: np.ndarray,
    *,
    edge_ratio: float = EDGE_RATIO,
    belt_y: tuple[int, int] | None = None,
    debug_path: str | Path | None = None,
) -> bool:
    """返回完整字块是否进入左右边缘区。

    Args:
        image: 灰度图或 BGR 图。
        edge_ratio: 单侧边缘宽度占图像宽度的比例。
        belt_y: 可选的检测行带，包含上边界，不含下边界。
        debug_path: 可选的边缘标注图输出路径。

    Returns:
        任一边缘区有合格字块时返回 True。
    """
    return analyze_edge_text(image, edge_ratio=edge_ratio, belt_y=belt_y, debug_path=debug_path).excluded
