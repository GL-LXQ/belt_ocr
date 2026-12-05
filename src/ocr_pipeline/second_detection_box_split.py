"""沿二检框中的行间黑缝拆分上下粘连的文字。"""

from __future__ import annotations

from dataclasses import dataclass, replace

import cv2
import numpy as np

from .config import SecondDetectionBoxSplitConfig


@dataclass(frozen=True)
class BoxSplitDetail:
    """记录单个二检框的拆分过程与白点占比曲线信息。"""

    source_box_index: int
    status: str
    angle_deg: float
    box_size: tuple[float, float]
    bg: float
    raw_bands: list[tuple[int, int]]
    kept_bands: list[tuple[int, int]]
    dropped_bands: list[tuple[int, int]]
    valley_cuts: list[int]
    profile: np.ndarray | None
    smooth: np.ndarray | None
    row_offset: int
    patch: np.ndarray | None
    valid_mask: np.ndarray | None
    sub_boxes: list[np.ndarray]


@dataclass
class _Projection:
    score: float
    angle: float
    matrix: np.ndarray
    patch: np.ndarray
    valid: np.ndarray
    profile: np.ndarray
    smooth: np.ndarray


def convert_to_grayscale(image: np.ndarray) -> np.ndarray:
    """将二检增强图统一转为 2D uint8 灰度图。

    Args:
        image: 2D 灰度图或 1/3/4 通道图像。

    Returns:
        单通道 uint8 灰度图。
    """
    if image is None or not image.size:
        raise ValueError("输入图片为空")
    if image.ndim == 2:
        gray = image
    elif image.ndim == 3 and image.shape[2] == 1:
        gray = image[:, :, 0]
    elif image.ndim == 3 and image.shape[2] == 3:
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    elif image.ndim == 3 and image.shape[2] == 4:
        gray = cv2.cvtColor(image, cv2.COLOR_BGRA2GRAY)
    else:
        raise ValueError(f"不支持的图像形状: {image.shape}")

    if gray.dtype != np.uint8:
        gray = cv2.normalize(gray, None, 0, 255, cv2.NORM_MINMAX, dtype=cv2.CV_8U)
    return gray


def _is_valid_convex_box(points: np.ndarray) -> bool:
    """判断四点框是否坐标有限且为非退化凸四边形。"""
    return points.shape == (4, 2) and bool(np.isfinite(points).all()) and bool(cv2.isContourConvex(points))


def compute_masked_profile(
    patch: np.ndarray,
    valid_mask: np.ndarray,
    clip_val: float = 255.0,
) -> tuple[np.ndarray, np.ndarray, int, float]:
    """只统计框内有效像素的逐排均值、平滑曲线与主体方差。

    二值输入下每排均值等于白点占比乘以 255；灰度回退绘图时返回截断后的行平均亮度。

    Args:
        patch: 局部二值图或灰度图。
        valid_mask: 框内有效像素布尔蒙版。
        clip_val: 像素高位截断上限。

    Returns:
        (profile, smooth, row_offset, core_variance)。
    """
    counts = valid_mask.sum(axis=1)
    max_count = int(counts.max()) if counts.size else 0
    if max_count == 0:
        empty = np.zeros(0, dtype=np.float32)
        return empty, empty, 0, 0.0

    totals = (np.minimum(patch, clip_val) * valid_mask).sum(axis=1)
    # 旋转后的尖角可能只剩少数有效像素，按半框宽衰减避免尖角噪点抬高投影。
    half_width = max_count * 0.5
    profile = (totals / np.maximum(counts, max(1.0, half_width))).astype(np.float32)
    smooth = cv2.GaussianBlur(profile[:, None], (1, 3), 0).ravel()
    score = float(smooth[counts >= half_width].var())
    return profile, smooth, 0, score


def _find_bright_bands(profile: np.ndarray, cfg: SecondDetectionBoxSplitConfig) -> list[tuple[int, int]]:
    """找出有字排并按连续暗排数切分候选行带。"""
    nearby = cv2.dilate(profile[:, None], np.ones((13, 1), np.uint8)).ravel()
    rows = np.flatnonzero(profile > np.maximum(5, nearby * cfg.valley_ratio))
    breaks = np.flatnonzero(np.diff(rows) > max(1, cfg.min_gap_height)) + 1
    return [
        (int(part[0]), int(part[-1]) + 1)
        for part in np.split(rows, breaks)
        if part.size and part[-1] - part[0] + 1 >= cfg.min_band_height
    ]


def _choose_best_angle(
    binary: np.ndarray,
    mask: np.ndarray,
    width: float,
    cfg: SecondDetectionBoxSplitConfig,
) -> tuple[_Projection, list[tuple[int, int]]]:
    """先测水平 0°，试转搜角阶段只算方差分，最后仅对最高分角度找行。"""
    height, image_width = binary.shape
    source = np.dstack((binary, mask))

    def project(angle_deg: float) -> _Projection:
        # 扩大画布同步旋转二值图和有效掩码，避免转动裁掉四角。
        matrix = cv2.getRotationMatrix2D(((image_width - 1) / 2, (height - 1) / 2), angle_deg, 1)
        size = np.ceil(np.abs(matrix[:, :2]) @ [image_width, height]).astype(int)
        matrix[:, 2] += (size - [image_width, height]) / 2
        rotated = cv2.warpAffine(source, matrix, tuple(size), flags=cv2.INTER_NEAREST)
        patch, valid = rotated[:, :, 0], rotated[:, :, 1].astype(bool)
        profile, smooth, _, score = compute_masked_profile(patch, valid)
        return _Projection(score, angle_deg, matrix, patch, valid, profile, smooth)

    base = best = project(0.0)
    bands = _find_bright_bands(base.profile, cfg)
    should_search = width >= cfg.deskew_min_width or (len(bands) < 2 and width >= cfg.narrow_deskew_min_width)
    if not should_search or cfg.max_skew_angle <= 0:
        return base, bands

    limit = cfg.max_skew_angle
    tested = {0.0}
    for radius, step in ((limit, cfg.coarse_angle_step), (cfg.coarse_angle_step, cfg.fine_angle_step)):
        center = best.angle
        for angle in np.arange(max(-limit, center - radius), min(limit, center + radius) + 1e-6, step):
            angle_key = round(float(angle), 4)
            if angle_key in tested:
                continue
            tested.add(angle_key)
            candidate = project(angle_key)
            if candidate.score > best.score:
                best = candidate

    # 水平图已能拆开时，仅方差提升超过 15% 且行数不减少才采用旋转结果。
    if best is base or (len(bands) >= 2 and best.score <= base.score * 1.15):
        return base, bands
    tilted_bands = _find_bright_bands(best.profile, cfg)
    if len(tilted_bands) >= max(2, len(bands)):
        return best, tilted_bands
    return base, bands


def split_vertical_merged_box(
    gray: np.ndarray,
    polygon: np.ndarray,
    cfg: SecondDetectionBoxSplitConfig,
    source_box_index: int = 0,
) -> tuple[list[np.ndarray], BoxSplitDetail]:
    """对单个二检四点框执行局部二值黑缝拆分；异常或单行一律原样退回。

    Args:
        gray: 单通道二检增强灰度图（也兼容 1/3/4 通道输入）。
        polygon: 原始二检四点框。
        cfg: 拆分配置。
        source_box_index: 原框索引，仅用于诊断追踪。

    Returns:
        (输出四点框列表, 单框拆分诊断明细)。
    """
    gray = convert_to_grayscale(gray)
    image_height, image_width = gray.shape
    original = [polygon]
    points = np.asarray(polygon, dtype=np.float32)
    detail = BoxSplitDetail(
        source_box_index, "skipped_invalid", 0.0, (0.0, 0.0), 0.0,
        [], [], [], [], None, None, 0, None, None, original,
    )
    if not cfg.enabled or not _is_valid_convex_box(points):
        return original, detail

    # 1. 裁出原框包围盒，并构造框内像素掩码。
    box_width, box_height = np.ptp(points, axis=0)
    detail = replace(detail, box_size=(float(box_width), float(box_height)))
    if box_width < 1.0 or box_height < cfg.min_split_box_height:
        return original, replace(detail, status="skipped_short")
    left, top, rect_width, rect_height = cv2.boundingRect(points)
    x, y = max(0, left), max(0, top)
    if x >= image_width or y >= image_height or left + rect_width <= x or top + rect_height <= y:
        return original, detail
    crop = gray[y : top + rect_height, x : left + rect_width]
    mask = np.zeros_like(crop)
    cv2.fillConvexPoly(mask, np.rint(points - [x, y]).astype(np.int32), 1)
    if not mask.any():
        return original, detail

    # 2. 压低局部强反光，按邻近笔画峰值做局部自适应二值化。
    bg, limit = np.percentile(crop[mask != 0], [5, cfg.glare_clip_percentile])
    contrast = limit - bg
    detail = replace(detail, bg=float(bg))
    if contrast < cfg.min_contrast or contrast <= 5:
        return original, replace(detail, status="low_contrast")
    light = np.clip(crop.astype(np.float32) - bg, 0, contrast) * mask
    local_peak = cv2.dilate(light, np.ones((13, 21), np.uint8))
    binary = (light > np.maximum(5, local_peak * 0.30)).astype(np.uint8) * 255

    # 3. 按逐排白点占比方差选角度，切点取相邻行带中点。
    chosen, bands = _choose_best_angle(binary, mask, float(box_width), cfg)
    cuts = [(first[1] + second[0]) // 2 for first, second in zip(bands, bands[1:])]
    detail = replace(
        detail,
        status="single_band",
        angle_deg=chosen.angle,
        patch=chosen.patch,
        valid_mask=chosen.valid,
        profile=chosen.profile,
        smooth=chosen.smooth,
        raw_bands=bands,
        valley_cuts=cuts,
    )
    if len(bands) < 2:
        return original, replace(detail, kept_bands=bands)

    # 4. 留整扔半：中位数沿用候选行带跨度，过滤用旋转后的有效宽度行数（该口径差异可挡住斜置残字）。
    typical = float(np.median([end - start for start, end in bands]))
    minimum = max(cfg.min_line_height, typical * cfg.min_height_ratio)
    bounds = [0, *cuts, len(chosen.profile)]
    inverse = cv2.invertAffineTransform(chosen.matrix)
    inverse[:, 2] += [x, y]
    row_widths = chosen.valid.sum(axis=1)
    full_rows = row_widths >= row_widths.max() * 0.5

    boxes: list[np.ndarray] = []
    kept: list[tuple[int, int]] = []
    for index, (start, end) in enumerate(bands):
        if full_rows[start:end].sum() < minimum:
            continue
        y0 = max(bounds[index], start - cfg.pad_px)
        y1 = min(bounds[index + 1], end + cfg.pad_px) - 1
        if y1 <= y0:
            continue
        cols = np.flatnonzero(chosen.valid[y0 : y1 + 1].any(axis=0))
        if cols.size < 2:
            continue
        x0, x1 = int(cols[0]), int(cols[-1])
        corners = np.float32([[x0, y0], [x1, y0], [x1, y1], [x0, y1]])
        box = cv2.transform(corners[None], inverse)[0]
        # 限制在原框外接矩形与画幅交集内，避免斜框外伸把邻行像素带入下游 REC 裁图。
        np.clip(box, [x, y], [x + crop.shape[1] - 1, y + crop.shape[0] - 1], out=box)
        if np.issubdtype(polygon.dtype, np.integer):
            box = np.rint(box)
        box = box.astype(polygon.dtype, copy=False)
        if cv2.isContourConvex(np.float32(box)):
            kept.append((start, end))
            boxes.append(box)

    dropped = [band for band in bands if band not in kept]
    if not boxes:
        return original, replace(detail, status="kept_original", dropped_bands=dropped)
    status = "split" if len(boxes) > 1 else "trimmed"
    return boxes, replace(detail, status=status, kept_bands=kept, dropped_bands=dropped, sub_boxes=boxes)


def split_vertical_merged_boxes(
    image: np.ndarray,
    polygons: list[np.ndarray],
    cfg: SecondDetectionBoxSplitConfig,
    *,
    collect_details: bool = True,
) -> tuple[list[np.ndarray], list[int], list[BoxSplitDetail]]:
    """批量拆分单张二检图的所有粘连框。

    Args:
        image: 二检增强输入图（支持单通道灰度或 BGR/BGRA）。
        polygons: 第二次 DET 返回的原始四点框列表。
        cfg: 拆分配置。
        collect_details: 是否保留每个原框的白点占比曲线与拆分明细。

    Returns:
        (拆分后框列表, 每个输出框对应的原始二检框索引, 逐原框诊断明细)。
    """
    if not cfg.enabled or not polygons:
        if not collect_details:
            return polygons, list(range(len(polygons))), []
        details = [
            BoxSplitDetail(
                index, "bypass", 0.0, (0.0, 0.0), 0.0,
                [], [], [], [], None, None, 0, None, None, [polygon],
            )
            for index, polygon in enumerate(polygons)
        ]
        return polygons, list(range(len(polygons))), details

    gray = convert_to_grayscale(image)
    output_boxes: list[np.ndarray] = []
    source_indices: list[int] = []
    details: list[BoxSplitDetail] = []
    for index, polygon in enumerate(polygons):
        sub_boxes, detail = split_vertical_merged_box(gray, polygon, cfg, source_box_index=index)
        output_boxes.extend(sub_boxes)
        source_indices.extend([index] * len(sub_boxes))
        if collect_details:
            details.append(detail)
    return output_boxes, source_indices, details
