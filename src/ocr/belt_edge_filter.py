"""检测图像左右边缘是否存在疑似文字。"""

from math import ceil
from pathlib import Path

import cv2
import numpy as np


def should_exclude(
    image: np.ndarray,
    *,
    edge_ratio: float = 0.03,
    belt_y: tuple[int, int] | None = None,
    debug_path: str | Path | None = None,
) -> bool:
    """判断图像左右边缘是否存在需要过滤的疑似文字。

    Args:
        image: 待检测的灰度或 BGR 图像数组。
        edge_ratio: 左右边缘检测区域占图像宽度的比例。
        belt_y: 检测区域的上、下边界，不传时使用完整图像高度。
        debug_path: 可选的调试图片输出路径。

    Returns:
        返回示例：
            True  # 左右边缘存在符合规则的疑似字符
    """
    # 将输入图像转换为灰度图，并检查检测参数。
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    if not 0 < edge_ratio < 0.5:
        raise ValueError("edge_ratio 必须大于 0 且小于 0.5")
    height, width = gray.shape
    if belt_y is None:
        belt_y = (0, height)
    top, bottom = belt_y
    if not 0 <= top < bottom <= height:
        raise ValueError("belt_y 必须是有效的 (上边, 下边) 像素行范围")

    # 按图像尺寸计算边缘文字检测参数。
    band = gray[top:bottom]
    sigma = max(2.0, width / 160)
    edge_width = max(4, round(width * edge_ratio))
    min_height = max(4, round(height * 0.006))
    min_area = max(6, round(20 * (width / 1280) ** 2))
    halo = ceil(5 * sigma)
    if height < min_height and debug_path is None:
        return False
    debug = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR) if debug_path is not None else None
    hits = []

    # 分别提取左右边缘的亮度差异，并通过连通域判断疑似字符。
    for left in (True, False):
        region = band[:, :edge_width + halo] if left else band[:, -edge_width - halo:]
        blurred = cv2.GaussianBlur(region, (0, 0), sigma)
        contrast = cv2.subtract(region, blurred)
        edge = contrast[:, :edge_width] if left else contrast[:, -edge_width:]
        side = np.uint8(edge > 35)
        offset = 0 if left else width - edge_width
        if debug is not None:
            debug_side = debug[top:bottom, offset:offset + edge_width]
            debug_side[side != 0] = (255, 255, 0)
        _, _, stats, _ = cv2.connectedComponentsWithStats(side)
        for component_x, component_y, component_width, component_height, component_area in stats[1:]:
            if (
                component_area >= min_area
                and component_height >= min_height
                and component_width <= 2 * component_height
            ):
                if debug is None:
                    return True
                hits.append((offset + component_x, top + component_y, component_width, component_height))

    # 需要调试输出时保存标记后的图像。
    if debug is not None:
        green = (0, 255, 0)
        for edge_line_x in (edge_width, width - edge_width):
            cv2.line(debug, (edge_line_x, top), (edge_line_x, bottom - 1), green, 1)
        for edge_line_y in (top, bottom - 1):
            cv2.line(debug, (0, edge_line_y), (width - 1, edge_line_y), green, 1)
        for hit_x, hit_y, box_width, box_height in hits:
            cv2.rectangle(
                debug,
                (hit_x, hit_y),
                (hit_x + box_width - 1, hit_y + box_height - 1),
                (0, 0, 255),
                2,
            )
        _write_debug(debug_path, debug)
    return bool(hits)


def _write_debug(path: str | Path, image: np.ndarray) -> None:
    """保存边缘检测调试图像。

    Args:
        path: 调试图像输出路径。
        image: 待保存的 BGR 图像数组。

    Returns:
        None  # 调试图像已写入指定路径
    """
    suffix = Path(path).suffix.lower()
    ok, encoded = cv2.imencode(suffix, image)

    if not ok:
        raise ValueError(f"调试图编码失败：{path}")

    encoded.tofile(str(path))
