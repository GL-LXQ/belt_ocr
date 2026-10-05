from __future__ import annotations

from typing import Iterable, List

from .types import OCRBlock, OCRLine


def _width(b):
    return max(1, b[2] - b[0])


def _height(b):
    return max(1, b[3] - b[1])


def _x_overlap_ratio(a, b) -> float:
    overlap = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    return overlap / max(1, min(_width(a), _width(b)))


def _center_x(b) -> float:
    return (b[0] + b[2]) / 2.0


def _vertical_gap(a, b) -> int:
    if a[3] < b[1]:
        return b[1] - a[3]
    if b[3] < a[1]:
        return a[1] - b[3]
    return 0


def _same_block(
    a: OCRLine,
    b: OCRLine,
    horizontal_overlap_ratio: float,
    center_x_tolerance_ratio: float,
    max_vertical_gap_ratio: float,
) -> bool:
    """按水平位置和垂直间隔判断两行文字是否属于同一块。

    Args:
        a: 第一行文字及其坐标。
        b: 第二行文字及其坐标。
        horizontal_overlap_ratio: 水平方向的最小重叠比例。
        center_x_tolerance_ratio: 水平中心偏差相对行宽的上限。
        max_vertical_gap_ratio: 垂直间隔相对行高的上限。

    Returns:
        返回示例：
            True  # 两行满足同块的位置条件
            False  # 两行间距或水平位置不满足条件
    """
    # 检查水平重叠或中心对齐是否满足要求。
    ba, bb = a.bbox, b.bbox
    h_ok = _x_overlap_ratio(ba, bb) >= horizontal_overlap_ratio
    center_tol = max(_width(ba), _width(bb)) * center_x_tolerance_ratio
    c_ok = abs(_center_x(ba) - _center_x(bb)) <= center_tol
    if not (h_ok or c_ok):
        return False

    # 按较大行高检查两行之间的垂直间隔。
    gap = _vertical_gap(ba, bb)
    height_ref = max(_height(ba), _height(bb))
    return gap <= height_ref * max_vertical_gap_ratio


def group_lines_into_blocks(
    lines: Iterable[OCRLine],
    horizontal_overlap_ratio: float = 0.30,
    center_x_tolerance_ratio: float = 0.45,
    max_vertical_gap_ratio: float = 1.8,
    min_lines_per_block: int = 1,
) -> List[OCRBlock]:
    """将位置相邻的文字行合并成文字块，并按位置排序。

    Args:
        lines: 待分组的文字行。
        horizontal_overlap_ratio: 同块文字行的最小水平重叠比例。
        center_x_tolerance_ratio: 水平中心偏差相对行宽的上限。
        max_vertical_gap_ratio: 垂直间隔相对行高的上限。
        min_lines_per_block: 保留文字块所需的最少行数。

    Returns:
        返回示例：
            [
                OCRBlock(
                    bbox=[0, 0, 100, 20],  # 文字块在原图中的边界
                    lines=[
                        OCRLine(
                            text="ABC",  # 文字内容
                            bbox=[0, 0, 100, 20],  # 文字行边界
                            confidence=0.9,  # 识别置信度
                        ),
                    ],  # 按上下位置排列的文字行
                ),
            ]
    """
    # 准备文字行列表，空输入直接返回。
    items = list(lines)
    n = len(items)
    if n == 0:
        return []

    # 为每行建立初始分组编号。
    parent = list(range(n))

    def find(x):
        """查找文字行的最终分组编号并缩短查找路径。

        Args:
            x: 文字行编号。

        Returns:
            返回示例：
                0  # 该文字行所在分组的编号
        """
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        """合并两行文字所在的分组。

        Args:
            a: 第一行文字的编号。
            b: 第二行文字的编号。

        Returns:
            返回示例：
                None  # 两行所在的分组已合并
        """
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    # 两两比较文字行，将相邻行合并到同一组。
    for i in range(n):
        for j in range(i + 1, n):
            if _same_block(
                items[i], items[j], horizontal_overlap_ratio,
                center_x_tolerance_ratio, max_vertical_gap_ratio
            ):
                union(i, j)

    # 按最终分组编号收集文字行。
    groups: dict[int, list[OCRLine]] = {}
    for i, item in enumerate(items):
        groups.setdefault(find(i), []).append(item)

    # 丢弃行数不足的分组，并按从上到下的顺序排列组内文字。
    blocks: list[OCRBlock] = []
    for group in groups.values():
        if len(group) < min_lines_per_block:
            continue
        group.sort(key=lambda x: ((x.bbox[1] + x.bbox[3]) / 2.0, x.bbox[0]))

        # 计算覆盖组内全部文字行的边界。
        x1 = min(x.bbox[0] for x in group)
        y1 = min(x.bbox[1] for x in group)
        x2 = max(x.bbox[2] for x in group)
        y2 = max(x.bbox[3] for x in group)
        blocks.append(OCRBlock(bbox=[x1, y1, x2, y2], lines=group))

    # 按从左到右、从上到下的顺序返回文字块。
    blocks.sort(key=lambda b: (b.bbox[0], b.bbox[1]))
    return blocks
