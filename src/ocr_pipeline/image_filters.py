"""筛选包含疑似文字的图片。"""

from bisect import bisect_left
from dataclasses import dataclass
from math import ceil
from pathlib import Path

import cv2
import numpy as np


# 边缘文字过滤


# 边缘检测范围
EDGE_RATIO = 0.03  # 左右各检测图片宽度的 3%
MIN_EDGE_WIDTH = 4  # 单侧至少检测 4 像素宽；一般不用调

# 亮度检测
CONTRAST_THRESHOLD = 40  # 像素比周围亮多少才算有效；误检多调大，漏检文字调小，原值 35

# 连通域筛选
MIN_COMPONENT_HEIGHT = 10  # 连通域至少 10 像素高；小噪点误检多调大，小文字漏检调小
MIN_COMPONENT_AREA = 20  # 连通域最小面积（像素）；噪点误检调大，小文字漏检调小
MAX_WIDTH_HEIGHT_RATIO = 1.3  # 连通域宽度最多是高度的 1.3 倍；横向条纹误检成文字时调小，较宽文字漏检时调大

# 背景模糊
MIN_BLUR_SIGMA = 2.0  # 最小高斯模糊强度；主要影响窄图，通常不调整
BLUR_WIDTH_DIVISOR = 160  # 模糊强度计算系数；调大减弱模糊，调小增强模糊
HALO_SIGMA_MULTIPLIER = 5  # 模糊额外取样宽度倍数；取样不足时调大，通常不调整


def get_bright_pixel_mask(gray: np.ndarray, sigma: float) -> np.ndarray:
    """找出明显比周围更亮的像素。

    Args:
        gray: 输入的灰度图像数组。
        sigma: 高斯模糊的标准差。

    Returns:
        np.ndarray  # 亮度差超过阈值的位置为 1，其余位置为 0 的二值图
    """
    blurred = cv2.GaussianBlur(gray, (0, 0), sigma)
    contrast = cv2.subtract(gray, blurred)
    return np.uint8(contrast > CONTRAST_THRESHOLD)


def find_qualified_components(binary_image: np.ndarray) -> list[list[int]]:
    """找出高度、面积和宽高比符合要求的连通域。

    Args:
        binary_image: 亮度差二值图。

    Returns:
        list[list[int]]  # 每项为 [x, y, width, height] 的合格连通域框
    """
    _, _, stats, _ = cv2.connectedComponentsWithStats(binary_image)
    boxes = []
    for (
        component_x,
        component_y,
        component_width,
        component_height,
        component_area,
    ) in stats[1:]:
        if (
            component_area >= MIN_COMPONENT_AREA
            and component_height >= MIN_COMPONENT_HEIGHT
            and component_width <= MAX_WIDTH_HEIGHT_RATIO * component_height
        ):
            boxes.append([
                int(component_x),
                int(component_y),
                int(component_width),
                int(component_height),
            ])
    return boxes


@dataclass
class EdgeFilterResult:
    """保存边缘文字检测的实际参数和结果。"""

    excluded: bool
    belt_y: tuple[int, int]
    image_width: int
    image_height: int
    edge_ratio: float
    edge_width: int
    sigma: float
    min_height: int
    min_area: int
    halo: int
    contrast_threshold: int
    left_hits: int
    right_hits: int
    boxes: list[list[int]]

    def to_dict(self) -> dict:
        """将检测结果转换为可写入 JSON 的字典。

        Args:
            无外部参数。

        Returns:
            返回示例：
                {
                    "excluded": False,  # 是否应淘汰图片
                    "belt_y": [0, 100],  # 实际检测行范围
                    "image_width": 100,  # 图片宽度
                    "image_height": 100,  # 图片高度
                    "edge_ratio": 0.03,  # 边缘区域比例
                    "edge_width": 4,  # 单侧边缘宽度
                    "sigma": 2.0,  # 高斯模糊参数
                    "min_height": 6,  # 最小字符高度
                    "min_area": 6,  # 最小连通域面积
                    "halo": 10,  # 边缘扩展宽度
                    "contrast_threshold": 35,  # 亮度差阈值
                    "left_hits": 0,  # 左侧命中数量
                    "right_hits": 0,  # 右侧命中数量
                    "boxes": [],  # 命中框列表
                }
        """
        return {
            "excluded": self.excluded,
            "belt_y": list(self.belt_y),
            "image_width": self.image_width,
            "image_height": self.image_height,
            "edge_ratio": self.edge_ratio,
            "edge_width": self.edge_width,
            "sigma": self.sigma,
            "min_height": self.min_height,
            "min_area": self.min_area,
            "halo": self.halo,
            "contrast_threshold": self.contrast_threshold,
            "left_hits": self.left_hits,
            "right_hits": self.right_hits,
            "boxes": [list(box) for box in self.boxes],
        }


def analyze_edge_text(
    image: np.ndarray,
    *,
    edge_ratio: float = EDGE_RATIO,
    belt_y: tuple[int, int] | None = None,
    debug_path: str | Path | None = None,
) -> EdgeFilterResult:
    """执行边缘文字检测并返回详细结果。

    Args:
        image: 待检测的灰度或 BGR 图像数组。
        edge_ratio: 左右边缘检测区域占图像宽度的比例。
        belt_y: 检测区域的上、下边界，不传时使用完整图像高度。
        debug_path: 可选的调试图片输出路径。

    Returns:
        返回示例：
            EdgeFilterResult(
                excluded=False,  # 是否应淘汰图片
                belt_y=(0, 100),  # 实际检测行范围
                image_width=100,  # 图片宽度
                image_height=100,  # 图片高度
                edge_ratio=0.03,  # 边缘区域比例
                edge_width=4,  # 单侧边缘宽度
                sigma=2.0,  # 高斯模糊参数
                min_height=6,  # 最小字符高度
                min_area=6,  # 最小连通域面积
                halo=10,  # 边缘扩展宽度
                left_hits=0,  # 左侧命中数量
                right_hits=0,  # 右侧命中数量
                boxes=[],  # 命中框列表
            )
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
    sigma = max(MIN_BLUR_SIGMA, width / BLUR_WIDTH_DIVISOR)
    edge_width = max(MIN_EDGE_WIDTH, round(width * edge_ratio))
    min_height = MIN_COMPONENT_HEIGHT
    min_area = MIN_COMPONENT_AREA

    halo = ceil(HALO_SIGMA_MULTIPLIER * sigma)
    if height < min_height and debug_path is None:
        return EdgeFilterResult(
            excluded=False,
            belt_y=(top, bottom),
            image_width=width,
            image_height=height,
            edge_ratio=edge_ratio,
            edge_width=edge_width,
            sigma=sigma,
            min_height=min_height,
            min_area=min_area,
            halo=halo,
            contrast_threshold=CONTRAST_THRESHOLD,
            left_hits=0,
            right_hits=0,
            boxes=[],
        )
    debug = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR) if debug_path is not None else None
    boxes: list[list[int]] = []
    left_hits = 0
    right_hits = 0

    # 分别提取左右边缘的亮度差异，并通过连通域判断疑似字符。
    for left in (True, False):
        region = band[:, :edge_width + halo] if left else band[:, -edge_width - halo:]
        bright_mask = get_bright_pixel_mask(region, sigma)
        side = bright_mask[:, :edge_width] if left else bright_mask[:, -edge_width:]
        offset = 0 if left else width - edge_width
        if debug is not None:
            debug_side = debug[top:bottom, offset:offset + edge_width]
            debug_side[side != 0] = (255, 255, 0)
        side_boxes = [
            [
                offset + component_x,
                top + component_y,
                component_width,
                component_height,
            ]
            for component_x, component_y, component_width, component_height
            in find_qualified_components(side)
        ]
        if debug_path is None and side_boxes:
            return EdgeFilterResult(
                excluded=True,
                belt_y=(top, bottom),
                image_width=width,
                image_height=height,
                edge_ratio=edge_ratio,
                edge_width=edge_width,
                sigma=sigma,
                min_height=min_height,
                min_area=min_area,
                halo=halo,
                contrast_threshold=CONTRAST_THRESHOLD,
                left_hits=len(side_boxes) if left else 0,
                right_hits=len(side_boxes) if not left else 0,
                boxes=[side_boxes[0]],
            )
        if left:
            left_hits = len(side_boxes)
        else:
            right_hits = len(side_boxes)
        boxes.extend(side_boxes)

    # 需要调试输出时保存标记后的图像。
    if debug is not None:
        green = (0, 255, 0)
        for edge_line_x in (edge_width, width - edge_width):
            cv2.line(debug, (edge_line_x, top), (edge_line_x, bottom - 1), green, 1)
        for edge_line_y in (top, bottom - 1):
            cv2.line(debug, (0, edge_line_y), (width - 1, edge_line_y), green, 1)
        for hit_x, hit_y, box_width, box_height in boxes:
            cv2.rectangle(
                debug,
                (hit_x, hit_y),
                (hit_x + box_width - 1, hit_y + box_height - 1),
                (0, 0, 255),
                2,
            )
        _write_debug(debug_path, debug)

    return EdgeFilterResult(
        excluded=bool(boxes),
        belt_y=(top, bottom),
        image_width=width,
        image_height=height,
        edge_ratio=edge_ratio,
        edge_width=edge_width,
        sigma=sigma,
        min_height=min_height,
        min_area=min_area,
        halo=halo,
        contrast_threshold=CONTRAST_THRESHOLD,
        left_hits=left_hits,
        right_hits=right_hits,
        boxes=boxes,
    )


def should_exclude_edge_text(
    image: np.ndarray,
    *,
    edge_ratio: float = EDGE_RATIO,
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
    return analyze_edge_text(
        image,
        edge_ratio=edge_ratio,
        belt_y=belt_y,
        debug_path=debug_path,
    ).excluded


def _write_debug(path: str | Path, image: np.ndarray) -> None:
    """保存边缘检测调试图像。

    Args:
        path: 调试图片输出路径。
        image: 待保存的 BGR 图像数组。

    Returns:
        None  # 调试图片已写入指定路径
    """
    suffix = Path(path).suffix.lower()
    ok, encoded = cv2.imencode(suffix, image)

    if not ok:
        raise ValueError(f"调试图编码失败：{path}")

    encoded.tofile(str(path))


# 无字帧过滤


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
    """分析 ROI 是否存在局部聚集的疑似文字连通域。

    Args:
        image: 已完成 ROI 裁剪的灰度或 BGR 图像数组。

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
        image: 已完成 ROI 裁剪的灰度或 BGR 图像数组。

    Returns:
        bool  # 没有达到局部聚集数量要求时返回 True
    """
    return analyze_no_text_frame(image).excluded
