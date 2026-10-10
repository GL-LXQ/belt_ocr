"""提供无字帧过滤占位逻辑。"""

import numpy as np


def is_no_text_frame(image: np.ndarray) -> bool:
    """判断图片是否没有疑似文字，目前所有图片都通过。

    Args:
        image: 已完成 ROI 裁剪和图像增强的图片数组。

    Returns:
        False  # 当前占位阶段不淘汰任何图片
    """
    return False
