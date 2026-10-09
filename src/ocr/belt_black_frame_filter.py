"""检测灰度 ROI 是否属于近乎全黑的图片。"""

import numpy as np


MAX_AVERAGE_BRIGHTNESS = 8.0
BRIGHT_PIXEL_THRESHOLD = 25
MAX_BRIGHT_PIXEL_RATIO = 0.001


def is_black_frame(
    image: np.ndarray,
    *,
    max_average_brightness: float = MAX_AVERAGE_BRIGHTNESS,
    bright_pixel_threshold: int = BRIGHT_PIXEL_THRESHOLD,
    max_bright_pixel_ratio: float = MAX_BRIGHT_PIXEL_RATIO,
) -> bool:
    """判断灰度 ROI 是否为近乎全黑图片。

    Args:
        image: 待检测的原始灰度 ROI 数组。
        max_average_brightness: 判定黑帧允许的最高平均亮度。
        bright_pixel_threshold: 亮点像素的最低亮度阈值。
        max_bright_pixel_ratio: 判定黑帧允许的最高亮点占比。

    Returns:
        True  # 平均亮度和亮点占比均满足黑帧条件
        False  # 图片不是黑帧，或输入形状不适合该检测
    """
    # 非二维、空数组和非八位灰度图不作为黑帧处理。
    if not isinstance(image, np.ndarray) or image.ndim != 2 or image.size == 0:
        return False
    if image.dtype != np.uint8:
        return False

    # 同时检查平均亮度和亮点占比，避免误删整体偏暗的有效图片。
    average_brightness = float(np.mean(image))
    bright_pixel_ratio = float(np.count_nonzero(image > bright_pixel_threshold)) / image.size
    return (
        average_brightness <= max_average_brightness
        and bright_pixel_ratio <= max_bright_pixel_ratio
    )


def is_black_roi(image: np.ndarray, **kwargs) -> bool:
    """使用默认参数判断原始灰度 ROI 是否为近乎全黑图片。

    Args:
        image: 待检测的原始灰度 ROI 数组。
        kwargs: 传给 is_black_frame 的可选阈值参数。

    Returns:
        True  # 图片满足黑帧条件
        False  # 图片不满足黑帧条件
    """
    return is_black_frame(image, **kwargs)
