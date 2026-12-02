"""验证 ocr_debug/debug_vertical_box_split.py 的上下粘连框拆分与防误拆边界。"""

from __future__ import annotations

import cv2
import numpy as np
import pytest

from ocr_debug.debug_vertical_box_split import (
    VerticalBoxSplitConfig,
    split_vertical_merged_box,
    split_vertical_merged_boxes,
)


def _create_rect(left: float, top: float, right: float, bottom: float, dtype=np.float32) -> np.ndarray:
    """生成顺时针轴对齐四点框。"""
    return np.array(
        [[left, top], [right, top], [right, bottom], [left, bottom]],
        dtype=dtype,
    )


def _rotate_quad(quad: np.ndarray, angle_deg: float) -> np.ndarray:
    """绕四点框中心旋转指定角度（正值与 OpenCV 屏幕坐标系一致）。"""
    pts = quad.astype(np.float64)
    cx, cy = float(pts[:, 0].mean()), float(pts[:, 1].mean())
    matrix = cv2.getRotationMatrix2D((cx, cy), angle_deg, 1.0)
    return (pts @ matrix[:, :2].T + matrix[:, 2]).astype(quad.dtype)


def _draw_text_band(
    canvas: np.ndarray,
    x0: int,
    x1: int,
    y0: int,
    y1: int,
    intensity: int,
    *,
    char_gap: int = 3,
    char_width: int = 8,
) -> None:
    """在黑底画布上绘制模拟字符亮带，保留真实竖向笔画结构。"""
    x = x0
    while x < x1:
        end_x = min(x1, x + char_width)
        canvas[y0:y1, x:end_x] = intensity
        # 在字符中段留一点内部空腔，模拟 0/8/E 等字母的真实亮度起伏。
        if (end_x - x) >= 6 and (y1 - y0) >= 12:
            mid_y0 = y0 + (y1 - y0) // 3
            mid_y1 = y1 - (y1 - y0) // 3
            canvas[mid_y0:mid_y1, x + 2 : end_x - 2] = max(0, intensity // 4)
        x += char_width + char_gap


def test_single_line_wide_box_never_splits_even_with_close_neighbor_line():
    """紧凑单行宽框紧邻另一行正常字时，原框蒙版应完全隔离隔壁行、绝不误拆。"""
    gray = np.zeros((120, 260), dtype=np.uint8)
    _draw_text_band(gray, 20, 230, 22, 48, 170)
    _draw_text_band(gray, 20, 230, 52, 78, 170)
    single_box = _create_rect(18, 20, 232, 50)

    boxes, detail = split_vertical_merged_box(gray, single_box, VerticalBoxSplitConfig())
    assert len(boxes) == 1
    assert detail.status == "single_band"
    np.testing.assert_array_equal(boxes[0], single_box)


def test_five_stacked_short_digits_split_into_five_lines_including_dim_bottom_row():
    """类似实拍 062 的 5 行 14 竖向粘连（含底边极暗行），应拆出全部 5 行并保住暗行。"""
    gray = np.zeros((160, 100), dtype=np.uint8)
    intensities = [165, 160, 130, 75, 28]
    row_top = 15
    for intensity in intensities:
        _draw_text_band(gray, 20, 50, row_top, row_top + 16, intensity, char_width=10, char_gap=4)
        row_top += 20

    merged_box = _create_rect(18, 13, 52, 114)
    boxes, detail = split_vertical_merged_box(gray, merged_box, VerticalBoxSplitConfig())

    assert detail.status == "split"
    assert len(boxes) == 5
    for box in boxes:
        width = float(box[:, 0].max() - box[:, 0].min())
        height = float(box[:, 1].max() - box[:, 1].min())
        assert height / width < 1.5


def test_unsplit_double_height_band_outlier_does_not_discard_normal_single_rows():
    """多行中若混入个别未拆开的倍高段，不应把其余正常单行当成半截废字全部扔掉。"""
    gray = np.zeros((140, 100), dtype=np.uint8)
    _draw_text_band(gray, 20, 60, 10, 24, 150)
    _draw_text_band(gray, 20, 60, 28, 42, 150)
    _draw_text_band(gray, 20, 60, 46, 78, 150)

    box = _create_rect(18, 8, 62, 80)
    boxes, detail = split_vertical_merged_box(gray, box, VerticalBoxSplitConfig())
    assert detail.status == "split"
    assert len(boxes) == 3


def test_tilted_two_line_wide_box_splits_even_when_det_box_tilts_opposite():
    """两行宽字往右下斜 +3.5°，即使 DET 框反着歪 -3.5°，围绕照片水平 0° 搜角也应精准切开。"""
    base = np.zeros((160, 320), dtype=np.uint8)
    _draw_text_band(base, 60, 260, 54, 72, 160)
    _draw_text_band(base, 60, 260, 76, 94, 155)

    rot = cv2.getRotationMatrix2D((160.0, 74.0), -3.5, 1.0)
    tilted_gray = cv2.warpAffine(base, rot, (320, 160), flags=cv2.INTER_LINEAR)

    opposite_quad = _rotate_quad(_create_rect(54, 42, 266, 106), 3.5)
    boxes, detail = split_vertical_merged_box(tilted_gray, opposite_quad, VerticalBoxSplitConfig())

    assert detail.status == "split"
    assert len(boxes) == 2
    assert 2.0 <= detail.angle_deg <= 5.0


def test_full_line_plus_cut_half_line_keeps_full_and_drops_half():
    """完整行粘着切皮带留下的半截废字时，应保留完整行并扔掉半截字。"""
    gray = np.zeros((100, 140), dtype=np.uint8)
    _draw_text_band(gray, 20, 90, 14, 22, 145)
    _draw_text_band(gray, 20, 90, 26, 44, 155)
    glued_box = _create_rect(18, 12, 92, 46)

    boxes, detail = split_vertical_merged_box(gray, glued_box, VerticalBoxSplitConfig())
    assert detail.status == "trimmed"
    assert len(boxes) == 1
    assert len(detail.dropped_bands) == 1
    assert boxes[0][:, 1].min() >= 22
    assert boxes[0][:, 1].max() <= 46


def test_glare_spot_inside_black_gap_does_not_block_splitting():
    """黑缝中落入局部强反光点（亮度 255）时，高位截断应抑制反光并正常切开。"""
    gray = np.zeros((100, 160), dtype=np.uint8)
    _draw_text_band(gray, 20, 140, 18, 34, 110)
    _draw_text_band(gray, 20, 140, 39, 55, 110)
    gray[35:39, 75:82] = 255

    glued_box = _create_rect(18, 16, 142, 57)
    boxes, detail = split_vertical_merged_box(gray, glued_box, VerticalBoxSplitConfig())
    assert detail.status == "split"
    assert len(boxes) == 2


@pytest.mark.parametrize("enabled", [True, False])
def test_batch_handles_bgr_and_degenerate_boxes_and_bypass(enabled):
    """批量接口应兼容 3 通道 BGR、安全退回退化框与禁用旁路。"""
    bgr = np.zeros((100, 120, 3), dtype=np.uint8)
    _draw_text_band(bgr[:, :, 0], 15, 95, 16, 32, 150)
    _draw_text_band(bgr[:, :, 0], 15, 95, 37, 53, 150)
    bgr[:, :, 1] = bgr[:, :, 0]
    bgr[:, :, 2] = bgr[:, :, 0]

    glued = _create_rect(12, 14, 98, 55)
    degenerate = _create_rect(10, 10, 10, 40)
    boxes, sources, _ = split_vertical_merged_boxes(
        bgr,
        [glued, degenerate],
        VerticalBoxSplitConfig(enabled=enabled),
    )
    if enabled:
        assert len(boxes) == 3
        assert sources == [0, 0, 1]
        np.testing.assert_array_equal(boxes[2], degenerate)
    else:
        assert len(boxes) == 2
        assert sources == [0, 1]
