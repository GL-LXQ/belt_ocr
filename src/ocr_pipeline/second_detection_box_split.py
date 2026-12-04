"""沿二检框中的行间黑缝拆分上下粘连的文字。"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import cv2
import numpy as np

from .config import SecondDetectionBoxSplitConfig
from .second_detection_box_merge import is_valid_detection_box


@dataclass(frozen=True)
class BoxSplitDetail:
    """记录单个二检框的拆分过程与亮度曲线信息。"""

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


def convert_to_grayscale(image: np.ndarray) -> np.ndarray:
    """将二检增强图统一转为 2D uint8 灰度图。

    Args:
        image: 2D 灰度图或 3/4 通道 BGR/BGRA 图像。

    Returns:
        单通道 uint8 灰度图。
    """
    if image.ndim == 2:
        return image
    if image.ndim == 3 and image.shape[2] == 1:
        return image[:, :, 0]
    if image.ndim == 3 and image.shape[2] == 3:
        return cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    if image.ndim == 3 and image.shape[2] == 4:
        return cv2.cvtColor(image, cv2.COLOR_BGRA2GRAY)
    raise ValueError(f"不支持的图像形状: {image.shape}")


def extract_masked_patch(
    gray: np.ndarray,
    polygon: np.ndarray,
    angle_deg: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """以照片水平 0° 为基准按指定角度采样原框局部图，并生成框内有效像素蒙版。

    Args:
        gray: 单通道二检增强灰度图。
        polygon: 原始四点框坐标。
        angle_deg: 相对照片水平线的旋转角度（度）。

    Returns:
        (patch, valid_mask, forward_matrix)，分别为局部灰度图、框内有效掩码、原图到局部图的 2x3 仿射矩阵。
    """
    image_height, image_width = gray.shape[:2]
    pts = polygon.astype(np.float64)
    center_x = float(pts[:, 0].mean())
    center_y = float(pts[:, 1].mean())

    # 围绕框中心旋转，并把旋转后四点的紧密包围框平移到局部图原点。
    rotation = cv2.getRotationMatrix2D((center_x, center_y), angle_deg, 1.0)
    rotated_pts = pts @ rotation[:, :2].T + rotation[:, 2]
    x_min = math.floor(float(rotated_pts[:, 0].min()))
    y_min = math.floor(float(rotated_pts[:, 1].min()))
    x_max = math.ceil(float(rotated_pts[:, 0].max()))
    y_max = math.ceil(float(rotated_pts[:, 1].max()))
    patch_width = max(1, x_max - x_min + 1)
    patch_height = max(1, y_max - y_min + 1)

    forward_matrix = rotation.copy()
    forward_matrix[0, 2] -= x_min
    forward_matrix[1, 2] -= y_min
    local_pts = rotated_pts - np.array([x_min, y_min], dtype=np.float64)

    # 构造原框多边形蒙版，并与原图有效边界求交，防止越界黑边或隔壁行混入统计。
    poly_mask = np.zeros((patch_height, patch_width), dtype=np.uint8)
    cv2.fillPoly(poly_mask, [np.round(local_pts).astype(np.int32)], 1)
    image_corners = np.array(
        [[0, 0], [image_width - 1, 0], [image_width - 1, image_height - 1], [0, image_height - 1]],
        dtype=np.float64,
    )
    local_bounds = image_corners @ forward_matrix[:, :2].T + forward_matrix[:, 2]
    bounds_mask = np.zeros((patch_height, patch_width), dtype=np.uint8)
    cv2.fillPoly(bounds_mask, [np.round(local_bounds).astype(np.int32)], 1)
    valid_mask = (poly_mask > 0) & (bounds_mask > 0)

    # 0° 直接切片零插值；非零角度仅裁取原框邻域做小图仿射变换。
    if angle_deg == 0.0:
        patch = np.zeros((patch_height, patch_width), dtype=gray.dtype)
        src_x0 = max(0, x_min)
        src_y0 = max(0, y_min)
        src_x1 = min(image_width, x_min + patch_width)
        src_y1 = min(image_height, y_min + patch_height)
        if src_x1 > src_x0 and src_y1 > src_y0:
            dst_x0 = src_x0 - x_min
            dst_y0 = src_y0 - y_min
            patch[dst_y0 : dst_y0 + (src_y1 - src_y0), dst_x0 : dst_x0 + (src_x1 - src_x0)] = gray[
                src_y0:src_y1, src_x0:src_x1
            ]
        return patch, valid_mask, forward_matrix

    margin = math.ceil(math.hypot(patch_width, patch_height) * 0.5) + 4
    roi_x0 = max(0, math.floor(center_x) - margin)
    roi_y0 = max(0, math.floor(center_y) - margin)
    roi_x1 = min(image_width, math.ceil(center_x) + margin + 1)
    roi_y1 = min(image_height, math.ceil(center_y) + margin + 1)
    if roi_x1 <= roi_x0 or roi_y1 <= roi_y0:
        return np.zeros((patch_height, patch_width), dtype=gray.dtype), valid_mask, forward_matrix

    sub_gray = gray[roi_y0:roi_y1, roi_x0:roi_x1]
    sub_matrix = forward_matrix.copy()
    sub_matrix[:, 2] += forward_matrix[:, :2] @ np.array([roi_x0, roi_y0], dtype=np.float64)
    patch = cv2.warpAffine(
        sub_gray,
        sub_matrix,
        (patch_width, patch_height),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=0,
    )
    return patch, valid_mask, forward_matrix


def compute_masked_profile(
    patch: np.ndarray,
    valid_mask: np.ndarray,
    clip_val: float,
) -> tuple[np.ndarray, np.ndarray, int, float]:
    """只统计原框蒙版内像素的逐行平均亮度、3 点平滑曲线与主体方差。

    Args:
        patch: 采样得到的局部灰度图。
        valid_mask: 原框有效像素布尔蒙版。
        clip_val: 抗局部反光的高位截断上限。

    Returns:
        (profile, smooth, row_offset, core_variance)。
    """
    row_counts = valid_mask.sum(axis=1).astype(np.float32)
    valid_rows = np.flatnonzero(row_counts > 0)
    if valid_rows.size == 0:
        empty = np.zeros(0, dtype=np.float32)
        return empty, empty, 0, 0.0

    row_start = int(valid_rows[0])
    row_end = int(valid_rows[-1])
    sub_mask = valid_mask[row_start : row_end + 1]
    sub_counts = row_counts[row_start : row_end + 1]
    clipped = np.minimum(patch[row_start : row_end + 1].astype(np.float32), clip_val)
    row_sums = (clipped * sub_mask).sum(axis=1, dtype=np.float32)

    # 对斜框尖角处极窄行做柔和衰减，防止 1～2 像素噪点制造假亮峰。
    max_count = float(sub_counts.max())
    damped_counts = np.maximum(sub_counts, max(1.0, max_count * 0.2))
    profile = np.where(sub_counts > 0, row_sums / damped_counts, 0.0).astype(np.float32)

    padded = np.pad(profile, (1, 1), mode="edge")
    smooth = (0.25 * padded[:-2] + 0.5 * padded[1:-1] + 0.25 * padded[2:]).astype(np.float32)

    # 仅在宽度至少达到原框一半的主体行上算方差，避免旋转补黑角虚增单行方差。
    core_rows = sub_counts >= max(1.0, max_count * 0.5)
    core_values = profile[core_rows] if int(core_rows.sum()) >= 2 else profile
    core_variance = float(core_values.var()) if core_values.size >= 2 else 0.0
    return profile, smooth, row_start, core_variance


def _find_local_peak_indices(smooth: np.ndarray, min_value: float) -> list[int]:
    """在 1D 曲线上找出所有不低于门槛的局部波峰（兼容平顶波峰）。"""
    length = smooth.size
    if length == 0:
        return []

    plateaus: list[tuple[int, int, float]] = []
    start = 0
    while start < length:
        end = start + 1
        while end < length and smooth[end] == smooth[start]:
            end += 1
        plateaus.append((start, end - 1, float(smooth[start])))
        start = end

    peaks: list[int] = []
    for index, (left, right, value) in enumerate(plateaus):
        if value < min_value:
            continue
        higher_than_left = index == 0 or value > plateaus[index - 1][2]
        higher_than_right = index == len(plateaus) - 1 or value > plateaus[index + 1][2]
        if higher_than_left and higher_than_right:
            peaks.append((left + right) // 2)
    return peaks


def detect_bright_bands(
    profile: np.ndarray,
    smooth: np.ndarray,
    cfg: SecondDetectionBoxSplitConfig,
) -> tuple[float, list[tuple[int, int]], list[int]]:
    """通过波峰-波谷深度迭代合并找出多行亮带，并按各段自身峰高量取边界以保护底部暗行。

    Args:
        profile: 用于量黑缝真实宽度的原始行亮度曲线。
        smooth: 平滑后的 1D 行亮度曲线。
        cfg: 拆分配置。

    Returns:
        (bg, bands, valley_cuts)，bands 为局部坐标下的 [(start, end_exclusive), ...]。
    """
    if smooth.size < 2:
        return 0.0, [], []

    bg = float(np.percentile(smooth, 5))
    global_peak = float(np.max(smooth))
    if global_peak - bg < cfg.min_contrast:
        return bg, [], []

    # 整框对比度达标后，允许皮带底边偏暗行以较低局部峰参与寻峰，避免被顶部亮行吞并。
    dim_peak_contrast = min(cfg.min_contrast, max(6.0, 0.10 * (global_peak - bg)))
    peaks = _find_local_peak_indices(smooth, bg + dim_peak_contrast)
    if len(peaks) < 2:
        return bg, [], []

    # 反复合并最浅的相邻谷底，直到剩余谷底全部深于较暗侧峰高的 valley_ratio。
    while len(peaks) >= 2:
        shallowest_pair = -1
        shallowest_ratio = -1.0
        for index in range(len(peaks) - 1):
            left_peak = peaks[index]
            right_peak = peaks[index + 1]
            valley_min = float(np.min(smooth[left_peak : right_peak + 1]))
            local_ref = min(float(smooth[left_peak]), float(smooth[right_peak]))
            ratio = (valley_min - bg) / max(local_ref - bg, 1e-6)
            if ratio > shallowest_ratio:
                shallowest_ratio = ratio
                shallowest_pair = index
        if shallowest_ratio <= cfg.valley_ratio:
            break
        left_idx = peaks[shallowest_pair]
        right_idx = peaks[shallowest_pair + 1]
        if smooth[left_idx] >= smooth[right_idx]:
            peaks.pop(shallowest_pair + 1)
        else:
            peaks.pop(shallowest_pair)

    if len(peaks) < 2:
        return bg, [], []

    # 按相邻两峰间的最暗谷底中点切分区间。
    valley_cuts: list[int] = []
    for index in range(len(peaks) - 1):
        left_peak = peaks[index]
        right_peak = peaks[index + 1]
        segment = smooth[left_peak : right_peak + 1]
        min_value = float(np.min(segment))
        min_positions = np.flatnonzero(segment <= min_value + 1e-5)
        cut_offset = int(min_positions[len(min_positions) // 2])
        valley_cuts.append(left_peak + cut_offset)

    # 每段从首尾向中间收缩量取亮带边界，确保未切开的合并暗行不被静默裁丢，且绝不跨过黑缝切点。
    segment_bounds = [0, *valley_cuts, smooth.size]
    raw_bands: list[tuple[int, int]] = []
    raw_left_cuts: list[int | None] = []
    raw_peak_positions: list[int] = []
    raw_peak_values: list[float] = []
    for seg_index, (seg_start, seg_end) in enumerate(zip(segment_bounds[:-1], segment_bounds[1:])):
        if seg_end <= seg_start:
            continue
        segment = smooth[seg_start:seg_end]
        local_peak_offset = int(np.argmax(segment))
        local_peak = float(segment[local_peak_offset])
        if local_peak - bg < dim_peak_contrast:
            continue
        local_threshold = bg + cfg.valley_ratio * (local_peak - bg)
        above = np.flatnonzero(segment > local_threshold)
        if above.size == 0:
            continue
        raw_bands.append((seg_start + int(above[0]), seg_start + int(above[-1]) + 1))
        raw_left_cuts.append(None if seg_index == 0 else valley_cuts[seg_index - 1])
        raw_peak_positions.append(seg_start + local_peak_offset)
        raw_peak_values.append(local_peak)

    if len(raw_bands) < 2:
        return bg, [], []

    # 在原始曲线上量连续黑缝宽度，避免 3 点平滑把斜框真黑缝压窄。
    bands: list[tuple[int, int]] = [raw_bands[0]]
    kept_cuts: list[int] = []
    for index in range(1, len(raw_bands)):
        band = raw_bands[index]
        left_cut = raw_left_cuts[index]
        if cfg.min_gap_height > 0:
            between = profile[raw_peak_positions[index - 1] : raw_peak_positions[index] + 1]
            gap_threshold = bg + cfg.valley_ratio * (
                min(raw_peak_values[index - 1], raw_peak_values[index]) - bg
            )
            min_offset = int(np.argmin(between))
            if float(between[min_offset]) <= gap_threshold:
                gap_left = min_offset
                while gap_left > 0 and float(between[gap_left - 1]) <= gap_threshold:
                    gap_left -= 1
                gap_right = min_offset
                while gap_right + 1 < between.size and float(between[gap_right + 1]) <= gap_threshold:
                    gap_right += 1
                gap_width = gap_right - gap_left + 1
            else:
                gap_width = 0
            if gap_width < cfg.min_gap_height:
                bands[-1] = (bands[-1][0], band[1])
                continue
        bands.append(band)
        if left_cut is not None:
            kept_cuts.append(left_cut)

    if len(bands) < 2:
        return bg, [], []

    return bg, bands, kept_cuts


def _evaluate_angle(
    patch_data: tuple[np.ndarray, np.ndarray, np.ndarray],
    angle_deg: float,
    clip_val: float,
    cfg: SecondDetectionBoxSplitConfig,
) -> dict[str, Any]:
    """从指定角度的局部采样计算亮度曲线并检测亮带。"""
    patch, valid_mask, forward_matrix = patch_data
    profile, smooth, row_offset, core_variance = compute_masked_profile(patch, valid_mask, clip_val)
    bg, raw_bands, valley_cuts = detect_bright_bands(profile, smooth, cfg)
    valid_bands = [(start, end) for start, end in raw_bands if (end - start) >= cfg.min_band_height]
    return {
        "angle_deg": angle_deg,
        "patch": patch,
        "valid_mask": valid_mask,
        "forward_matrix": forward_matrix,
        "profile": profile,
        "smooth": smooth,
        "row_offset": row_offset,
        "core_variance": core_variance,
        "bg": bg,
        "raw_bands": raw_bands,
        "valid_bands": valid_bands,
        "valley_cuts": valley_cuts,
    }


def _search_best_skew_angle(
    gray: np.ndarray,
    polygon: np.ndarray,
    clip_val: float,
    zero_eval: dict[str, Any],
    cfg: SecondDetectionBoxSplitConfig,
) -> dict[str, Any]:
    """围绕照片水平 0° 做粗精两步搜角，返回方差最高角度的评估结果。"""
    coarse_angles = np.arange(-cfg.max_skew_angle, cfg.max_skew_angle + 1e-6, cfg.coarse_angle_step)
    best_angle = 0.0
    best_variance = zero_eval["core_variance"]
    best_eval = zero_eval

    for angle in coarse_angles:
        angle_float = round(float(angle), 4)
        if abs(angle_float) < 1e-6:
            continue
        patch_data = extract_masked_patch(gray, polygon, angle_float)
        candidate = _evaluate_angle(patch_data, angle_float, clip_val, cfg)
        if candidate["core_variance"] > best_variance:
            best_variance = candidate["core_variance"]
            best_angle = angle_float
            best_eval = candidate

    fine_min = max(-cfg.max_skew_angle, best_angle - cfg.coarse_angle_step)
    fine_max = min(cfg.max_skew_angle, best_angle + cfg.coarse_angle_step)
    fine_angles = np.arange(fine_min, fine_max + 1e-6, cfg.fine_angle_step)
    for angle in fine_angles:
        angle_float = round(float(angle), 4)
        if abs(angle_float - best_angle) < 1e-6 or abs(angle_float) < 1e-6:
            continue
        patch_data = extract_masked_patch(gray, polygon, angle_float)
        candidate = _evaluate_angle(patch_data, angle_float, clip_val, cfg)
        if candidate["core_variance"] > best_variance:
            best_variance = candidate["core_variance"]
            best_eval = candidate

    return best_eval


def split_vertical_merged_box(
    gray: np.ndarray,
    polygon: np.ndarray,
    cfg: SecondDetectionBoxSplitConfig,
    source_box_index: int = 0,
) -> tuple[list[np.ndarray], BoxSplitDetail]:
    """对单个二检四点框执行水平黑缝拆分；异常或单行一律原样退回。

    Args:
        gray: 单通道二检增强灰度图。
        polygon: 原始二检四点框。
        cfg: 拆分配置。
        source_box_index: 原框索引，仅用于诊断追踪。

    Returns:
        (输出四点框列表, 单框拆分诊断明细)。
    """
    if not cfg.enabled or not is_valid_detection_box(polygon):
        return [polygon], BoxSplitDetail(
            source_box_index, "skipped_invalid", 0.0, (0.0, 0.0), 0.0,
            [], [], [], [], None, None, 0, None, None, [polygon],
        )

    pts = np.asarray(polygon, dtype=np.float32)
    box_width = float(pts[:, 0].max() - pts[:, 0].min())
    box_height = float(pts[:, 1].max() - pts[:, 1].min())
    if box_width < 1.0 or box_height < cfg.min_split_box_height:
        return [polygon], BoxSplitDetail(
            source_box_index, "skipped_short", 0.0, (box_width, box_height), 0.0,
            [], [], [], [], None, None, 0, None, None, [polygon],
        )

    # 先按照片水平 0° 采样，并统计原框内抗反光封顶亮度。
    zero_patch_data = extract_masked_patch(gray, pts, 0.0)
    zero_patch, zero_mask, _ = zero_patch_data
    if not zero_mask.any():
        return [polygon], BoxSplitDetail(
            source_box_index, "skipped_invalid", 0.0, (box_width, box_height), 0.0,
            [], [], [], [], None, None, 0, None, None, [polygon],
        )
    clip_val = float(np.percentile(zero_patch[zero_mask], cfg.glare_clip_percentile))
    if clip_val < cfg.min_contrast:
        return [polygon], BoxSplitDetail(
            source_box_index, "low_contrast", 0.0, (box_width, box_height), 0.0,
            [], [], [], [], None, None, 0, zero_patch, zero_mask, [polygon],
        )

    zero_eval = _evaluate_angle(zero_patch_data, 0.0, clip_val, cfg)
    chosen = zero_eval

    # 宽框常规试转 ±max_skew_angle；窄框仅在 0° 未切开时补搜微角，避免正常直立框多余开销。
    zero_count = len(zero_eval["valid_bands"])
    should_search_skew = cfg.max_skew_angle > 0 and (
        box_width >= cfg.deskew_min_width
        or (zero_count < 2 and box_width >= cfg.narrow_deskew_min_width)
    )
    if should_search_skew:
        best_skew = _search_best_skew_angle(gray, pts, clip_val, zero_eval, cfg)
        skew_count = len(best_skew["valid_bands"])
        variance_jumped = best_skew["core_variance"] > zero_eval["core_variance"] * 1.15
        if (zero_count < 2 <= skew_count) or (variance_jumped and skew_count >= max(2, zero_count)):
            chosen = best_skew

    bands = chosen["valid_bands"]
    if len(bands) < 2:
        return [polygon], BoxSplitDetail(
            source_box_index, "single_band", chosen["angle_deg"], (box_width, box_height),
            chosen["bg"], chosen["raw_bands"], [], [], chosen["valley_cuts"],
            chosen["profile"], chosen["smooth"], chosen["row_offset"],
            chosen["patch"], chosen["valid_mask"], [polygon],
        )

    # 留整扔半：拿本框单行标尺高度筛除半截废字；若含未拆开的倍高异常段（≥2 段且超次高 1.8 倍），防其误杀正常单行。
    band_heights = sorted((end - start for start, end in bands), reverse=True)
    reference_height = band_heights[0]
    if (
        len(band_heights) >= 2
        and band_heights[1] >= cfg.min_line_height
        and band_heights[0] > band_heights[1] * 1.8
    ):
        reference_height = band_heights[1]
    if reference_height < cfg.min_line_height:
        return [polygon], BoxSplitDetail(
            source_box_index, "kept_original", chosen["angle_deg"], (box_width, box_height),
            chosen["bg"], bands, [], bands, chosen["valley_cuts"],
            chosen["profile"], chosen["smooth"], chosen["row_offset"],
            chosen["patch"], chosen["valid_mask"], [polygon],
        )

    keep_min_height = max(float(cfg.min_line_height), reference_height * cfg.min_height_ratio)
    kept_bands: list[tuple[int, int]] = []
    dropped_bands: list[tuple[int, int]] = []
    sub_boxes: list[np.ndarray] = []

    patch_height = chosen["patch"].shape[0]
    row_offset = chosen["row_offset"]
    valid_mask = chosen["valid_mask"]
    inverse_matrix = cv2.invertAffineTransform(chosen["forward_matrix"])

    for index, (start, end) in enumerate(bands):
        if (end - start) < keep_min_height:
            dropped_bands.append((start, end))
            continue

        # 在摆正后的局部坐标内限制上下留边，左右取行带内有效列的并集。
        top_limit = 0 if index == 0 else row_offset + (bands[index - 1][1] + start) // 2
        bot_limit = patch_height if index == len(bands) - 1 else row_offset + (end + bands[index + 1][0]) // 2
        y0 = min(patch_height - 2, max(top_limit, row_offset + start - cfg.pad_px))
        y1 = min(patch_height - 1, max(y0 + 1, min(bot_limit, row_offset + end + cfg.pad_px) - 1))
        band_cols = np.flatnonzero(valid_mask[y0 : y1 + 1].any(axis=0))
        if band_cols.size < 2:
            dropped_bands.append((start, end))
            continue

        x0 = int(band_cols[0])
        x1 = int(band_cols[-1])
        local_quad = np.array([[x0, y0], [x1, y0], [x1, y1], [x0, y1]], dtype=np.float64)
        restored = (local_quad @ inverse_matrix[:, :2].T + inverse_matrix[:, 2]).astype(polygon.dtype)
        if not is_valid_detection_box(restored):
            dropped_bands.append((start, end))
            continue

        kept_bands.append((start, end))
        sub_boxes.append(restored)

    if not sub_boxes:
        return [polygon], BoxSplitDetail(
            source_box_index, "kept_original", chosen["angle_deg"], (box_width, box_height),
            chosen["bg"], bands, [], dropped_bands, chosen["valley_cuts"],
            chosen["profile"], chosen["smooth"], chosen["row_offset"],
            chosen["patch"], chosen["valid_mask"], [polygon],
        )

    status = "split" if len(sub_boxes) >= 2 else "trimmed"
    return sub_boxes, BoxSplitDetail(
        source_box_index, status, chosen["angle_deg"], (box_width, box_height),
        chosen["bg"], bands, kept_bands, dropped_bands, chosen["valley_cuts"],
        chosen["profile"], chosen["smooth"], chosen["row_offset"],
        chosen["patch"], chosen["valid_mask"], sub_boxes,
    )


def split_vertical_merged_boxes(
    image: np.ndarray,
    polygons: list[np.ndarray],
    cfg: SecondDetectionBoxSplitConfig,
    *,
    collect_details: bool = True,
) -> tuple[list[np.ndarray], list[int], list[BoxSplitDetail]]:
    """批量拆分单张二检图的所有粘连框。

    Args:
        image: 二检增强输入图（支持单通道灰度或 BGR）。
        polygons: 第二次 DET 返回的原始四点框列表。
        cfg: 拆分配置。
        collect_details: 是否保留每个原框的亮度曲线与拆分明细。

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
