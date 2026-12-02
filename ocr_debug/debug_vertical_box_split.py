"""独立离线测试脚本：仅验证二检「上下粘连框黑缝拆分」效果。"""

from __future__ import annotations

import argparse
import html
import json
import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

# 从脚本位置定位项目根目录，保证任意工作目录均可导入项目代码。
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from ocr_debug import debug_ocr_image as debug
from src.ocr_pipeline.backends.paddle_ocr_backend import PaddleOCRBackend
from src.ocr_pipeline.config import load_ocr_pipeline_config
from src.ocr_pipeline.group_orientation import determine_group_orientation
from src.ocr_pipeline.image_preprocess import ImagePreprocessor, prepare_roi
from src.ocr_pipeline.second_detection_box_merge import is_valid_detection_box
from src.ocr_pipeline.second_detection_image import prepare_second_detection_image

DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "ocr_debug" / "output" / "vertical_box_split"
HEADER_HEIGHT = 72
PANEL_GAP = 12


@dataclass(frozen=True)
class VerticalBoxSplitConfig:
    """二检上下粘连框拆分参数。"""

    enabled: bool = True
    # 低于该高度不可能装下两行字，直接跳过。
    min_split_box_height: int = 24
    # 宽框 0° 切不开时，围绕照片水平 0° 搜角的最大角度范围（±度）。
    max_skew_angle: float = 6.0
    # 黑缝相对相邻较暗峰值的深度比例上限。
    valley_ratio: float = 0.25
    # 完整有效行的最小像素高度。
    min_line_height: int = 12
    # 留整扔半比例：低于本框单行标尺高度该比例视为半截废字丢弃。
    min_height_ratio: float = 0.68
    # 宽度达到该值才启用 ±max_skew_angle 微角搜索。
    deskew_min_width: int = 45
    coarse_angle_step: float = 2.0
    fine_angle_step: float = 0.5
    glare_clip_percentile: float = 95.0
    min_contrast: float = 15.0
    min_band_height: int = 6
    pad_px: int = 3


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
    smooth: np.ndarray,
    cfg: VerticalBoxSplitConfig,
) -> tuple[float, list[tuple[int, int]], list[int]]:
    """通过波峰-波谷深度迭代合并找出多行亮带，并按各段自身峰高量取边界以保护底部暗行。

    Args:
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

    # 每段从自身局部主峰向两侧连续扩张量取边界，绝不跨越低于阈值的黑缝把两行重新连在一起。
    segment_bounds = [0, *valley_cuts, smooth.size]
    bands: list[tuple[int, int]] = []
    for seg_start, seg_end in zip(segment_bounds[:-1], segment_bounds[1:]):
        if seg_end <= seg_start:
            continue
        segment = smooth[seg_start:seg_end]
        local_peak_offset = int(np.argmax(segment))
        local_peak = float(segment[local_peak_offset])
        if local_peak - bg < dim_peak_contrast:
            continue
        local_threshold = bg + cfg.valley_ratio * (local_peak - bg)
        left = local_peak_offset
        while left > 0 and segment[left - 1] > local_threshold:
            left -= 1
        right = local_peak_offset
        while right + 1 < segment.size and segment[right + 1] > local_threshold:
            right += 1
        bands.append((seg_start + left, seg_start + right + 1))

    return bg, bands, valley_cuts


def _evaluate_angle(
    gray: np.ndarray,
    polygon: np.ndarray,
    angle_deg: float,
    clip_val: float,
    cfg: VerticalBoxSplitConfig,
) -> dict[str, Any]:
    """在指定角度下提取蒙版图、计算亮度曲线并检测亮带。"""
    patch, valid_mask, forward_matrix = extract_masked_patch(gray, polygon, angle_deg)
    profile, smooth, row_offset, core_variance = compute_masked_profile(patch, valid_mask, clip_val)
    bg, raw_bands, valley_cuts = detect_bright_bands(smooth, cfg)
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
    cfg: VerticalBoxSplitConfig,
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
        candidate = _evaluate_angle(gray, polygon, angle_float, clip_val, cfg)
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
        candidate = _evaluate_angle(gray, polygon, angle_float, clip_val, cfg)
        if candidate["core_variance"] > best_variance:
            best_variance = candidate["core_variance"]
            best_eval = candidate

    return best_eval


def split_vertical_merged_box(
    gray: np.ndarray,
    polygon: np.ndarray,
    cfg: VerticalBoxSplitConfig,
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
    zero_patch, zero_mask, _ = extract_masked_patch(gray, pts, 0.0)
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

    zero_eval = _evaluate_angle(gray, pts, 0.0, clip_val, cfg)
    chosen = zero_eval

    # 宽框围绕照片水平 0° 试转 ±max_skew_angle；仅在救出黑缝或方差显著提升时采用。
    if box_width >= cfg.deskew_min_width and cfg.max_skew_angle > 0:
        best_skew = _search_best_skew_angle(gray, pts, clip_val, zero_eval, cfg)
        zero_count = len(zero_eval["valid_bands"])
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

    # 留整扔半：拿本框单行标尺高度筛除半截废字；若多段中混入个别未拆开的倍高异常段，防其误杀正常单行。
    band_heights = sorted((end - start for start, end in bands), reverse=True)
    reference_height = band_heights[0]
    if (
        len(band_heights) >= 3
        and band_heights[1] >= cfg.min_line_height
        and band_heights[0] > band_heights[1] * 1.6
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

        # 上下留黑边但不超过相邻黑缝中点，左右贴紧原框在该行带内的有效范围。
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
    cfg: VerticalBoxSplitConfig,
) -> tuple[list[np.ndarray], list[int], list[BoxSplitDetail]]:
    """批量拆分单张二检图的所有粘连框。

    Args:
        image: 二检增强输入图（支持单通道灰度或 BGR）。
        polygons: 第二次 DET 返回的原始四点框列表。
        cfg: 拆分配置。

    Returns:
        (拆分后框列表, 每个输出框对应的原始二检框索引, 逐原框诊断明细)。
    """
    if not cfg.enabled or not polygons:
        details = [
            BoxSplitDetail(
                index, "bypass", 0.0, (0.0, 0.0), 0.0,
                [], [], [], [], None, None, 0, None, None, [polygon],
            )
            for index, polygon in enumerate(polygons)
        ]
        return list(polygons), list(range(len(polygons))), details

    gray = convert_to_grayscale(image)
    output_boxes: list[np.ndarray] = []
    source_indices: list[int] = []
    details: list[BoxSplitDetail] = []
    for index, polygon in enumerate(polygons):
        sub_boxes, detail = split_vertical_merged_box(gray, polygon, cfg, source_box_index=index)
        output_boxes.extend(sub_boxes)
        source_indices.extend([index] * len(sub_boxes))
        details.append(detail)
    return output_boxes, source_indices, details


def _save_split_profile_image(detail: BoxSplitDetail, output_path: Path) -> None:
    """绘制单个候选框的拉平蒙版小图与左右拍扁亮度曲线对照图。"""
    if detail.patch is None or detail.smooth is None or detail.smooth.size == 0:
        return

    patch = detail.patch
    scale = max(2, min(5, 220 // max(1, patch.shape[0])))
    zoom_w = patch.shape[1] * scale
    zoom_h = patch.shape[0] * scale
    left_rgb = cv2.cvtColor(patch, cv2.COLOR_GRAY2RGB)
    if detail.valid_mask is not None:
        left_rgb[~detail.valid_mask] = (18, 24, 34)
    left_img = cv2.resize(left_rgb, (zoom_w, zoom_h), interpolation=cv2.INTER_NEAREST)

    kept_set = set(detail.kept_bands)
    for start, end in detail.raw_bands:
        y0 = (detail.row_offset + start) * scale
        y1 = (detail.row_offset + end) * scale - 1
        color = (54, 229, 140) if (start, end) in kept_set else (255, 196, 61)
        cv2.rectangle(left_img, (0, y0), (zoom_w - 1, max(y0, y1)), color, 1)
    for cut in detail.valley_cuts:
        cut_y = (detail.row_offset + cut) * scale
        cv2.line(left_img, (0, cut_y), (zoom_w - 1, cut_y), (255, 98, 107), 1)

    chart_w = 240
    chart = np.full((zoom_h, chart_w, 3), (16, 21, 30), dtype=np.uint8)
    max_val = max(float(np.max(detail.smooth)), detail.bg + 1.0, 30.0)
    bg_x = int(round((detail.bg / max_val) * (chart_w - 20))) + 10
    cv2.line(chart, (bg_x, 0), (bg_x, zoom_h - 1), (80, 96, 120), 1)

    for cut in detail.valley_cuts:
        cut_y = (detail.row_offset + cut) * scale
        cv2.line(chart, (0, cut_y), (chart_w - 1, cut_y), (255, 98, 107), 1)

    points = []
    for row_idx, value in enumerate(detail.smooth):
        px = int(round((float(value) / max_val) * (chart_w - 20))) + 10
        py = int(round((detail.row_offset + row_idx + 0.5) * scale))
        points.append((px, py))
    if len(points) >= 2:
        cv2.polylines(chart, [np.array(points, dtype=np.int32)], False, (90, 200, 255), 2)

    header_h = 56
    canvas_w = max(560, zoom_w + chart_w + 24)
    canvas = Image.new("RGB", (canvas_w, zoom_h + header_h + 16), "#10151e")
    canvas.paste(Image.fromarray(left_img), (8, header_h))
    canvas.paste(Image.fromarray(chart), (zoom_w + 16, header_h))
    drawing = ImageDraw.Draw(canvas)
    title_font = debug.load_chinese_font(15) or ImageFont.load_default(size=15)
    small_font = debug.load_chinese_font(12) or ImageFont.load_default(size=12)
    kept_heights = [end - start for start, end in detail.kept_bands]
    dropped_heights = [end - start for start, end in detail.dropped_bands]
    title = (
        f"原框 #{detail.source_box_index} · {detail.status} · 角度 {detail.angle_deg:+.1f}° "
        f"· 留 {len(kept_heights)} 行 {kept_heights} / 扔 {len(dropped_heights)} 行 {dropped_heights}"
    )
    drawing.text((10, 8), title, font=title_font, fill="#f2f5fa")
    drawing.text(
        (10, 32),
        f"绿=保留行  黄=扔掉半截/细带  红线=黑缝切点  黑底bg={detail.bg:.1f}",
        font=small_font,
        fill="#a3b0c2",
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output_path)


def _save_split_comparison(
    image: np.ndarray,
    raw_polygons: list[np.ndarray],
    split_polygons: list[np.ndarray],
    split_details: list[BoxSplitDetail],
    split_source_indices: list[int],
    output_path: Path,
) -> None:
    """将拆分前（二检原框）与拆分后并排绘制到同一文字视野中。"""
    all_boxes = raw_polygons + split_polygons
    height, width = image.shape[:2]
    left, top, right, bottom = 0, 0, width, height
    if all_boxes:
        valid_points = [box for box in all_boxes if np.isfinite(box).all()]
        if valid_points:
            points = np.concatenate(valid_points)
            left, top = np.maximum(0, np.floor(points.min(axis=0)).astype(int) - 28)
            right, bottom = np.minimum([width, height], np.ceil(points.max(axis=0)).astype(int) + 29)

    view = Image.fromarray(cv2.cvtColor(image[top:bottom, left:right], cv2.COLOR_BGR2RGB))
    panel_width = max(360, view.width)
    title_font = debug.load_chinese_font(18) or ImageFont.load_default(size=18)
    label_font = debug.load_chinese_font(13) or ImageFont.load_default(size=13)
    status_by_raw = {detail.source_box_index: detail.status for detail in split_details}

    def render_panel(title: str, subtitle: str, boxes: list[np.ndarray], colors: list[str]) -> Image.Image:
        panel = Image.new("RGB", (panel_width, view.height + HEADER_HEIGHT), "#10151e")
        offset_left = (panel_width - view.width) // 2
        panel.paste(view, (offset_left, HEADER_HEIGHT))
        drawing = ImageDraw.Draw(panel)
        drawing.text((12, 10), title, font=title_font, fill="#f2f5fa")
        drawing.text((12, 42), subtitle, font=label_font, fill="#a3b0c2")
        for index, (polygon, color) in enumerate(zip(boxes, colors)):
            pts = np.asarray(polygon, dtype=np.float64) - [left, top] + [offset_left, HEADER_HEIGHT]
            coords = [tuple(point) for point in pts]
            drawing.line(coords + [coords[0]], fill=color, width=2)
            label_pos = (float(pts[:, 0].max()) + 2, float(pts[:, 1].min()))
            drawing.text(label_pos, str(index), font=label_font, fill=color)
        return panel

    raw_colors = ["#ff626b"] * len(raw_polygons)
    split_colors = [
        "#36e58c" if status_by_raw.get(src) == "split"
        else "#4cc9f0" if status_by_raw.get(src) == "trimmed"
        else "#ff626b"
        for src in split_source_indices
    ]

    panels = [
        render_panel(f"1. 拆分前（二检原框） · {len(raw_polygons)} 框", "第二次 DET 原始输出", raw_polygons, raw_colors),
        render_panel(
            f"2. 粘连框拆分后 · {len(split_polygons)} 框",
            "绿=拆出多行  蓝=扔半截字  红=原样保留",
            split_polygons,
            split_colors,
        ),
    ]

    comparison = Image.new("RGB", (panel_width * 2 + PANEL_GAP, panels[0].height + 34), "#10151e")
    for idx, panel in enumerate(panels):
        comparison.paste(panel, (idx * (panel_width + PANEL_GAP), 0))
    drawing = ImageDraw.Draw(comparison)
    drawing.text(
        (12, panels[0].height + 8),
        "红=未拆分原框  绿=黑缝拆出的单行框  蓝=留整扔半瘦身框",
        font=label_font,
        fill="#ced8e5",
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    comparison.save(output_path)


def _render_html_report(summary: dict[str, Any], output_directory: Path) -> None:
    """生成离线 HTML 总览报告，仅展示粘连框拆分前后对比与亮度曲线。"""
    cards: list[str] = []
    for group in summary["groups"]:
        changed_badge = (
            '<span class="badge changed">发生拆分/扔半截</span>'
            if group["has_change"]
            else '<span class="badge same">全部原样保留</span>'
        )
        profile_links = "".join(
            f'<div class="profile-item"><img src="{html.escape(item["path"])}" alt="profile"></div>'
            for item in group["profile_images"]
        )
        profiles_section = (
            f'<div class="profiles"><h3>拆分亮度曲线明细</h3><div class="profile-grid">{profile_links}</div></div>'
            if profile_links
            else ""
        )
        cards.append(
            f"""
            <section class="card {'is-changed' if group['has_change'] else ''}">
              <div class="card-head">
                <h2>{html.escape(group['image_name'])} · Group {group['crop_index'] + 1}</h2>
                {changed_badge}
                <span class="meta">
                  原框 {group['raw_count']} → 拆后 {group['split_output_count']}
                  （拆开 {group['split_box_count']} 框 / 扔半截 {group['trimmed_box_count']} 框）
                </span>
              </div>
              <div class="compare-wrap">
                <img src="{html.escape(group['compare_image'])}" alt="compare">
              </div>
              {profiles_section}
            </section>
            """
        )

    page = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>二检粘连框拆分测试报告</title>
<style>
  body {{ margin: 0; padding: 20px; background: #0b0f17; color: #e8eef7; font-family: -apple-system, sans-serif; }}
  h1 {{ margin: 0 0 8px; font-size: 22px; }}
  .summary {{ margin-bottom: 20px; padding: 14px 16px; background: #141b26; border-radius: 8px; line-height: 1.7; }}
  .card {{
    margin-bottom: 20px; padding: 14px 16px; background: #141b26;
    border: 1px solid #243044; border-radius: 8px;
  }}
  .card.is-changed {{ border-color: #36e58c; }}
  .card-head {{ display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-bottom: 10px; }}
  .card-head h2 {{ margin: 0; font-size: 16px; }}
  .badge {{ padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 600; }}
  .badge.changed {{ background: #143d2b; color: #36e58c; }}
  .badge.same {{ background: #222b3a; color: #94a3b8; }}
  .meta {{ color: #9fb0c7; font-size: 13px; }}
  .compare-wrap img {{ max-width: 100%; border-radius: 6px; border: 1px solid #243044; }}
  .profiles h3 {{ margin: 12px 0 8px; font-size: 14px; color: #c7d4e6; }}
  .profile-grid {{ display: flex; flex-wrap: wrap; gap: 10px; }}
  .profile-item img {{ max-height: 280px; border-radius: 4px; border: 1px solid #243044; }}
</style>
</head>
<body>
  <h1>二检上下粘连框拆分测试</h1>
  <div class="summary">
    输入图片：<strong>{summary['image_count']}</strong> 张 ｜ 裁剪组：<strong>{len(summary['groups'])}</strong> 组
    ｜ 判定方向：<strong>{summary['direction']}°</strong>（{html.escape(summary['direction_note'])}）<br>
    原框总数：<strong>{summary['total_raw_boxes']}</strong> → 拆后总数：<strong>{summary['total_split_output_boxes']}</strong>
    ｜ 发生拆分原框：<strong>{summary['total_split_boxes']}</strong> 个
    ｜ 扔半截瘦身：<strong>{summary['total_trimmed_boxes']}</strong> 个<br>
    参数：<code>min_split_box_height={summary['split_config']['min_split_box_height']}</code>，
    <code>max_skew_angle=±{summary['split_config']['max_skew_angle']}°</code>，
    <code>valley_ratio={summary['split_config']['valley_ratio']}</code>，
    <code>min_line_height={summary['split_config']['min_line_height']}</code>，
    <code>min_height_ratio={summary['split_config']['min_height_ratio']}</code>
  </div>
  {''.join(cards)}
</body>
</html>
"""
    (output_directory / "index.html").write_text(page, encoding="utf-8")


def run_split_debug(
    input_path: Path,
    output_directory: Path,
    *,
    config_path: Path | None = None,
    input_is_roi: bool = False,
    direction_mode: str = "auto",
    device_override: str | None = None,
    split_config: VerticalBoxSplitConfig | None = None,
) -> dict[str, Any]:
    """对单张图片或目录执行两阶段 DET，并仅测试二检粘连框拆分效果。

    Args:
        input_path: 单张图片或图片目录路径。
        output_directory: 输出对比图、曲线图、summary.json 与 index.html 的目录。
        config_path: 可选 config.yaml 路径，默认沿用项目配置目录。
        input_is_roi: 输入已是相机裁剪 ROI 时设为 True。
        direction_mode: auto、0 或 180。
        device_override: 可选推理设备覆盖（例如 macOS 上使用 cpu）。
        split_config: 粘连框拆分配置。

    Returns:
        包含逐组拆分前后统计与输出路径的汇总字典。
    """
    image_paths = debug.collect_input_paths(input_path)
    if not image_paths:
        raise ValueError(f"未在输入路径找到支持的图片: {input_path}")

    configured_dir = Path(os.environ.get("BELTVISION_CONFIG_DIR", PROJECT_ROOT / "config"))
    resolved_config_path = config_path or configured_dir / "config.yaml"
    config = load_ocr_pipeline_config(resolved_config_path)
    if device_override:
        config.ocr.device = device_override

    split_cfg = split_config or VerticalBoxSplitConfig()
    preprocessor = ImagePreprocessor(config.preprocess)
    backend = PaddleOCRBackend(config.ocr)

    # 1. 准备 ROI 与正式增强图。
    enhanced_images: list[np.ndarray] = []
    for path in image_paths:
        raw_image = debug.read_image(path)
        prepared_roi = prepare_roi(raw_image, config.roi, input_is_roi=input_is_roi)
        enhanced_images.append(preprocessor.process(prepared_roi.image).image)

    # 2. 执行第一次 DET 并确定方向。
    prepared_batches: list[dict[str, Any]] = []
    batch_size = config.ocr.image_batch_size
    for batch_start in range(0, len(enhanced_images), batch_size):
        batch = enhanced_images[batch_start : batch_start + batch_size]
        prepared = backend._prepare_detection_batch(batch, batch_start, diagnostic_callback=None)
        prepared["batch_start"] = batch_start
        prepared_batches.append(prepared)

    if direction_mode in ("0", "180"):
        direction = int(direction_mode)
        direction_note = "命令行手工指定"
    else:
        report = determine_group_orientation([plan for b in prepared_batches for plan in b["plans"]])
        if report["direction"] is not None:
            direction = int(report["direction"])
            direction_note = f"文字组判向自动确定（{report['status']}）"
        else:
            direction = 0
            direction_note = f"文字组判向未确定（{report['reason']}），测试脚本自动按 0° 继续"

    output_directory.mkdir(parents=True, exist_ok=True)
    groups_summary: list[dict[str, Any]] = []

    # 3. 逐图逐裁剪组执行第二次 DET，并仅对原始二检框做粘连框拆分。
    for prepared in prepared_batches:
        batch_start = prepared["batch_start"]
        for local_index, plan in enumerate(prepared["plans"]):
            image_index = batch_start + local_index
            image = enhanced_images[image_index]
            image_path = image_paths[image_index]
            image_slug = f"image_{image_index + 1:03d}_{debug.safe_output_name(image_path.stem)}"

            for crop in plan["crops"]:
                crop_index = crop["crop_index"]
                first_polygons = [
                    prepared["polygons_by_image"][local_index][box_idx]
                    for box_idx in crop["first_box_indices"]
                ]
                detection_image, _, _ = prepare_second_detection_image(
                    image, first_polygons, crop["crop_x1"], crop["crop_x2"], direction
                )
                raw_polygons = backend._detect_polygons(
                    [detection_image],
                    detection_context={"pass_name": "second"},
                )[0]

                split_polygons, split_raw_sources, split_details = split_vertical_merged_boxes(
                    detection_image, raw_polygons, split_cfg
                )

                group_dir = output_directory / image_slug / f"group_{crop_index + 1:02d}"
                compare_path = group_dir / "compare.png"
                _save_split_comparison(
                    detection_image,
                    raw_polygons,
                    split_polygons,
                    split_details,
                    split_raw_sources,
                    compare_path,
                )

                profile_images: list[dict[str, Any]] = []
                for detail in split_details:
                    if detail.status in {"split", "trimmed"}:
                        profile_path = group_dir / "profiles" / f"raw_box_{detail.source_box_index:02d}.png"
                        _save_split_profile_image(detail, profile_path)
                        profile_images.append({
                            "source_box_index": detail.source_box_index,
                            "status": detail.status,
                            "angle_deg": detail.angle_deg,
                            "path": profile_path.relative_to(output_directory).as_posix(),
                        })

                split_box_count = sum(detail.status == "split" for detail in split_details)
                trimmed_box_count = sum(detail.status == "trimmed" for detail in split_details)
                groups_summary.append({
                    "image_name": image_path.name,
                    "image_path": str(image_path),
                    "crop_index": crop_index,
                    "raw_count": len(raw_polygons),
                    "split_output_count": len(split_polygons),
                    "split_box_count": split_box_count,
                    "trimmed_box_count": trimmed_box_count,
                    "has_change": split_box_count > 0 or trimmed_box_count > 0,
                    "compare_image": compare_path.relative_to(output_directory).as_posix(),
                    "profile_images": profile_images,
                })

    groups_summary.sort(key=lambda item: (not item["has_change"], item["image_name"], item["crop_index"]))
    summary = {
        "input_path": str(input_path.resolve()),
        "image_count": len(image_paths),
        "direction": direction,
        "direction_note": direction_note,
        "split_config": {
            "enabled": split_cfg.enabled,
            "min_split_box_height": split_cfg.min_split_box_height,
            "max_skew_angle": split_cfg.max_skew_angle,
            "valley_ratio": split_cfg.valley_ratio,
            "min_line_height": split_cfg.min_line_height,
            "min_height_ratio": split_cfg.min_height_ratio,
            "deskew_min_width": split_cfg.deskew_min_width,
        },
        "total_raw_boxes": sum(g["raw_count"] for g in groups_summary),
        "total_split_output_boxes": sum(g["split_output_count"] for g in groups_summary),
        "total_split_boxes": sum(g["split_box_count"] for g in groups_summary),
        "total_trimmed_boxes": sum(g["trimmed_box_count"] for g in groups_summary),
        "groups": groups_summary,
    }
    (output_directory / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    _render_html_report(summary, output_directory)
    return summary


def main() -> int:
    """解析命令行参数并运行二检粘连框拆分测试。"""
    parser = argparse.ArgumentParser(description="二检上下粘连框拆分独立测试脚本")
    parser.add_argument("--input", required=True, type=Path, help="单张图片或图片文件夹路径")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT_DIR, help="输出目录")
    parser.add_argument("--config", type=Path, default=None, help="可选 config.yaml 路径")
    parser.add_argument("--input-is-roi", action="store_true", help="输入已是相机裁剪 ROI，跳过软件 ROI 裁剪")
    parser.add_argument("--direction", choices=("auto", "0", "180"), default="auto", help="文字方向，默认自动判向")
    parser.add_argument("--device", default=None, help="可选覆盖推理设备，例如 macOS 上可传 cpu")
    parser.add_argument("--min-split-box-height", type=int, default=24, help="触发拆分的最小框高度（px）")
    parser.add_argument("--max-skew-angle", type=float, default=6.0, help="宽框微角搜索上限（±度）")
    parser.add_argument("--valley-ratio", type=float, default=0.25, help="黑缝深度门槛比例")
    parser.add_argument("--min-line-height", type=int, default=12, help="完整行最小高度（px）")
    parser.add_argument("--min-height-ratio", type=float, default=0.68, help="留整扔半比例门槛")
    args = parser.parse_args()

    split_cfg = VerticalBoxSplitConfig(
        min_split_box_height=args.min_split_box_height,
        max_skew_angle=args.max_skew_angle,
        valley_ratio=args.valley_ratio,
        min_line_height=args.min_line_height,
        min_height_ratio=args.min_height_ratio,
    )
    summary = run_split_debug(
        args.input,
        args.output,
        config_path=args.config,
        input_is_roi=args.input_is_roi,
        direction_mode=args.direction,
        device_override=args.device,
        split_config=split_cfg,
    )
    print(
        f"测试完成：{summary['image_count']} 张图 / {len(summary['groups'])} 组 | "
        f"原框 {summary['total_raw_boxes']} → 拆后 {summary['total_split_output_boxes']} | "
        f"拆分 {summary['total_split_boxes']} 框 / 扔半截 {summary['total_trimmed_boxes']} 框"
    )
    print(f"报告已生成：{(args.output / 'index.html').resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
