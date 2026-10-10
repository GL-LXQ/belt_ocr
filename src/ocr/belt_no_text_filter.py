"""根据疑似文字连通域的局部聚集情况过滤无字帧。"""

from bisect import bisect_left
from dataclasses import dataclass

import cv2
import numpy as np

from src.ocr.belt_edge_filter import (
    BLUR_WIDTH_DIVISOR,
    MIN_BLUR_SIGMA,
    find_qualified_components,
    get_bright_pixel_mask,
)


# 无字帧聚集判断参数；窗口内至少 4 个连通域才保留，误检多调大，文字漏检调小。
MIN_CLUSTER_COMPONENT_COUNT = 4
# 聚集窗口宽度；文字分布较宽时调大，分散误检多时调小。
CLUSTER_WINDOW_WIDTH = 200
# 聚集窗口高度；文字行间距较大时调大，跨行误检多时调小。
CLUSTER_WINDOW_HEIGHT = 80


@dataclass(frozen=True)
class NoTextFilterResult:
    """保存无字帧检测的连通域和聚集统计结果。"""

    excluded: bool
    component_count: int
    max_cluster_count: int
    boxes: list[list[int]]
    cluster_window: tuple[int, int, int, int] | None

    def to_dict(self) -> dict:
        """将无字帧检测结果转换为可写入 JSON 的字典。

        Args:
            无外部参数。

        Returns:
            返回示例：
                {
                    "excluded": True,  # 是否应淘汰图片
                    "component_count": 0,  # 合格连通域数量
                    "max_cluster_count": 0,  # 最佳窗口内的连通域数量
                    "boxes": [],  # 合格连通域框列表
                    "cluster_window": None,  # 最佳聚集窗口
                }
        """
        return {
            "excluded": self.excluded,
            "component_count": self.component_count,
            "max_cluster_count": self.max_cluster_count,
            "boxes": [list(box) for box in self.boxes],
            "cluster_window": (
                list(self.cluster_window) if self.cluster_window else None
            ),
        }


def find_largest_component_cluster(
    boxes: list[list[int]],
    image_width: int,
    image_height: int,
) -> tuple[int, tuple[int, int, int, int] | None]:
    """寻找固定大小窗口内包含中心点数量最多的连通域聚集区域。

    Args:
        boxes: 合格连通域框列表，每项为 [x, y, width, height]。
        image_width: ROI 图像宽度。
        image_height: ROI 图像高度。

    Returns:
        返回示例：
            (
                4,  # 最佳窗口内的连通域数量
                (0, 10, 200, 80),  # 最佳窗口的 x、y、宽度和高度
            )
            无合格连通域时返回 (0, None)。
    """
    if not boxes:
        return 0, None

    window_width = min(CLUSTER_WINDOW_WIDTH, image_width)
    window_height = min(CLUSTER_WINDOW_HEIGHT, image_height)
    maximum_left = max(0, image_width - window_width)
    maximum_top = max(0, image_height - window_height)
    centers = [
        (box[0] + box[2] / 2.0, box[1] + box[3] / 2.0)
        for box in boxes
    ]

    # 只检查由中心点和窗口边界产生的候选位置，避免遍历 ROI 像素。
    horizontal_positions = {0, maximum_left}
    vertical_positions = {0, maximum_top}
    for center_x, center_y in centers:
        for candidate_x in (center_x, center_x - window_width):
            for offset in (-1, 0, 1):
                horizontal_positions.add(
                    int(max(0, min(maximum_left, candidate_x + offset)))
                )
        for candidate_y in (center_y, center_y - window_height):
            for offset in (-1, 0, 1):
                vertical_positions.add(
                    int(max(0, min(maximum_top, candidate_y + offset)))
                )

    sorted_vertical_positions = sorted(vertical_positions)
    maximum_count = 0
    best_window = None

    # 每次只提取当前横向窗口内的连通域 Y 坐标。
    for window_left in sorted(horizontal_positions):
        window_right = window_left + window_width
        y_coordinates = sorted(
            center_y
            for center_x, center_y in centers
            if window_left <= center_x < window_right
        )

        if not y_coordinates:
            continue

        # 利用已经排序的 Y 坐标快速统计纵向窗口内的数量。
        for window_top in sorted_vertical_positions:
            window_bottom = window_top + window_height
            start_index = bisect_left(y_coordinates, window_top)
            end_index = bisect_left(y_coordinates, window_bottom)
            count = end_index - start_index

            # 保存数量最多的窗口，数量相同时优先选择更靠上、再靠左的窗口。
            if count > maximum_count or (
                count == maximum_count
                and count > 0
                and best_window is not None
                and (window_top, window_left) < (best_window[1], best_window[0])
            ):
                maximum_count = count
                best_window = (
                    window_left,
                    window_top,
                    window_width,
                    window_height,
                )

    return maximum_count, best_window


def analyze_no_text_frame(image: np.ndarray) -> NoTextFilterResult:
    """分析增强后的 ROI 是否存在局部聚集的疑似文字连通域。

    Args:
        image: 已完成 ROI 裁剪和图像增强的灰度或 BGR 图像数组。

    Returns:
        NoTextFilterResult(
            excluded=True,  # 没有达到聚集数量要求时淘汰
            component_count=0,  # 合格连通域数量
            max_cluster_count=0,  # 最佳窗口内数量
            boxes=[],  # 合格连通域框
            cluster_window=None,  # 最佳聚集窗口
        )
    """
    if image.size == 0:
        raise ValueError("无字帧检测不接受空图像")
    if image.ndim == 3:
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    elif image.ndim == 2:
        gray = image
    else:
        raise ValueError("无字帧检测只支持灰度或 BGR 图像")

    width = gray.shape[1]
    sigma = max(MIN_BLUR_SIGMA, width / BLUR_WIDTH_DIVISOR)
    bright_mask = get_bright_pixel_mask(gray, sigma)
    boxes = find_qualified_components(bright_mask)
    max_cluster_count, cluster_window = find_largest_component_cluster(
        boxes,
        image_width=gray.shape[1],
        image_height=gray.shape[0],
    )
    return NoTextFilterResult(
        excluded=max_cluster_count < MIN_CLUSTER_COMPONENT_COUNT,
        component_count=len(boxes),
        max_cluster_count=max_cluster_count,
        boxes=boxes,
        cluster_window=cluster_window,
    )


def is_no_text_frame(image: np.ndarray) -> bool:
    """没有足够聚集的疑似文字时淘汰图片。

    Args:
        image: 已完成 ROI 裁剪和图像增强的灰度或 BGR 图像数组。

    Returns:
        bool  # 没有达到局部聚集数量要求时返回 True
    """
    return analyze_no_text_frame(image).excluded
