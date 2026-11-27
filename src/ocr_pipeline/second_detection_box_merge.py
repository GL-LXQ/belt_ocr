"""仅根据第二次 DET 框的几何关系合并左右碎片。"""

from itertools import combinations

import numpy as np

from .config import SecondDetectionBoxMergeConfig


def is_valid_detection_box(polygon: np.ndarray) -> bool:
    """判断四边形是否坐标有限、无零长边且面积非零。

    Args:
        polygon: 第二次 DET 的四边形坐标。

    Returns:
        有效检测框返回 True。
    """
    # 跳过非法坐标和相邻顶点重合的框。
    if not np.isfinite(polygon).all() or (polygon == np.roll(polygon, -1, axis=0)).all(axis=1).any():
        return False

    # 两条对角线的叉积等于两倍有向面积，可拦截斜向共线框。
    points = polygon.astype(np.float64)
    first_diagonal = points[2] - points[0]
    second_diagonal = points[3] - points[1]
    double_area = first_diagonal[0] * second_diagonal[1] - first_diagonal[1] * second_diagonal[0]
    return bool(np.isfinite(double_area) and double_area != 0)


def calculate_reading_direction(polygon: np.ndarray) -> np.ndarray | None:
    """选取近水平的两条对边，计算按边长加权的向右方向。

    Args:
        polygon: 第二次 DET 的四边形坐标。

    Returns:
        阅读方向向量；退化框返回 None。
    """
    if not is_valid_detection_box(polygon):
        return None

    # 将四条边统一指向右侧。
    points = polygon.astype(np.float64)
    edges = np.roll(points, -1, axis=0) - points
    edges[edges[:, 0] < 0] *= -1

    # 比较两组对边与水平线的夹角，避免用不可归一化的边长做除法。
    edge_lengths = np.linalg.norm(edges, axis=1)
    if not np.isfinite(edge_lengths).all() or (edge_lengths <= 0).any():
        return None
    horizontal_offsets = np.abs(edges[:, 1]) / edge_lengths
    first_pair = horizontal_offsets[[0, 2]].mean()
    second_pair = horizontal_offsets[[1, 3]].mean()
    edge_indices = [0, 2] if first_pair <= second_pair else [1, 3]
    return edges[edge_indices].sum(axis=0)


def match_detection_fragments(
    first_polygon: np.ndarray,
    second_polygon: np.ndarray,
    configuration: SecondDetectionBoxMergeConfig,
) -> np.ndarray | None:
    """检查两个框的几何门槛，匹配时返回阅读坐标轴。

    Args:
        first_polygon: 第一个原始四边形。
        second_polygon: 第二个原始四边形。
        configuration: 上下重叠、左右间距及左右重叠门槛。

    Returns:
        匹配时返回按行排列的阅读方向和向下垂直方向；不匹配时返回 None。
    """
    # 按两框上下边长度合成统一阅读方向。
    first_direction = calculate_reading_direction(first_polygon)
    second_direction = calculate_reading_direction(second_polygon)
    if first_direction is None or second_direction is None:
        return None
    direction = first_direction + second_direction
    direction_length = np.linalg.norm(direction)
    if not np.isfinite(direction_length) or direction_length <= 0:
        return None
    direction /= direction_length
    axes = np.array([direction, [-direction[1], direction[0]]])

    # 将两个框投影到同一坐标系。
    projected = np.stack([first_polygon, second_polygon]).astype(np.float64) @ axes.T
    lower_bounds = projected.min(axis=1)
    upper_bounds = projected.max(axis=1)
    sizes = upper_bounds - lower_bounds
    if not np.isfinite(sizes).all() or (sizes <= 0).any():
        return None

    # 用投影中心确定左右顺序。
    centers = (lower_bounds[:, 0] + upper_bounds[:, 0]) / 2
    if centers[0] == centers[1]:
        return None
    left_index, right_index = (0, 1) if centers[0] < centers[1] else (1, 0)

    # 检查上下重叠比例。
    vertical_overlap = max(0.0, upper_bounds[:, 1].min() - lower_bounds[:, 1].max())
    if vertical_overlap < configuration.min_vertical_overlap_ratio * sizes[:, 1].min():
        return None

    # 分别检查左右空隙和边缘重叠。
    gap = lower_bounds[right_index, 0] - upper_bounds[left_index, 0]
    if gap >= 0 and gap > configuration.max_horizontal_gap_ratio * sizes[:, 1].max():
        return None
    if gap < 0 and -gap > configuration.max_horizontal_overlap_ratio * sizes[:, 0].min():
        return None
    return axes


def merge_second_detection_boxes(
    polygons: list[np.ndarray],
    configuration: SecondDetectionBoxMergeConfig,
    source_indices: list[list[int]] | None = None,
) -> list[np.ndarray]:
    """单次合并互为唯一候选的两个框，不串联或反复扩框。

    Args:
        polygons: 同一张第二次 DET 输入中的原始四边形列表。
        configuration: 合并开关及三个几何门槛。
        source_indices: 可选空列表，接收每个输出框对应的原框索引。

    Returns:
        合并后的四边形列表；旁路时返回输入列表，未合并框保持原样。
    """
    # 旁路时保留输入列表及每个原框。
    if not configuration.enabled or len(polygons) < 2:
        if source_indices is not None:
            source_indices.extend([[index] for index in range(len(polygons))])
        return polygons

    # 基于全部原始框一次计算候选关系。
    candidates = [[] for polygon in polygons]
    pair_axes = {}
    for first_index, second_index in combinations(range(len(polygons)), 2):
        axes = match_detection_fragments(polygons[first_index], polygons[second_index], configuration)
        if axes is not None:
            candidates[first_index].append(second_index)
            candidates[second_index].append(first_index)
            pair_axes[first_index, second_index] = axes

    # 每个框只接受互为唯一候选的搭档。
    merged_polygons = []
    consumed_indices = set()
    for index, polygon in enumerate(polygons):
        if index in consumed_indices:
            continue
        members = [index]
        if len(candidates[index]) == 1:
            neighbor_index = candidates[index][0]
            if len(candidates[neighbor_index]) == 1:
                members.append(neighbor_index)

        # 沿配对方向包住八个顶点。
        if len(members) == 2:
            axes = pair_axes[index, neighbor_index]
            projected = np.concatenate([polygons[member] for member in members]).astype(np.float64) @ axes.T
            left, top = projected.min(axis=0)
            right, bottom = projected.max(axis=0)
            corners = np.array([[left, top], [right, top], [right, bottom], [left, bottom]])
            polygon = (corners @ axes).astype(polygon.dtype)
            consumed_indices.add(neighbor_index)

        # 保留输出框与全部原框索引的对应关系。
        merged_polygons.append(polygon)
        if source_indices is not None:
            source_indices.append(members)
    return merged_polygons
