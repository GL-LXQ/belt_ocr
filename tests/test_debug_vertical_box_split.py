"""验证正式竖框拆分算法与离线命令行入口。"""

from __future__ import annotations

import sys

import cv2
import numpy as np
import pytest
from PIL import Image

from ocr_debug import debug_vertical_box_split as split_debug
from src.ocr_pipeline.config import SecondDetectionBoxSplitConfig as VerticalBoxSplitConfig
from src.ocr_pipeline.second_detection_box_split import (
    extract_masked_patch,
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

    # 将子框映回摆正后的采样坐标，验证竖向留边和黑缝中点约束。
    patch, _, transform = extract_masked_patch(tilted_gray, opposite_quad, detail.angle_deg)
    local_boxes = [cv2.transform(box[None], transform)[0] for box in boxes]
    first_band, second_band = detail.kept_bands
    midpoint = detail.row_offset + (first_band[1] + second_band[0]) // 2
    assert local_boxes[0][:, 1].max() < midpoint
    assert local_boxes[1][:, 1].min() >= midpoint - 1e-5
    for box, (start, end) in zip(local_boxes, detail.kept_bands):
        padded_top = max(0, detail.row_offset + start - 3)
        padded_bottom = min(patch.shape[0] - 1, detail.row_offset + end - 1 + 3)
        assert box[:, 1].min() >= padded_top - 1e-5
        assert box[:, 1].max() <= padded_bottom + 1e-5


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


def test_disabled_split_bypasses_image_and_reports_sources():
    """禁用时透传原框，诊断来源仍和输入一一对应。"""
    image = np.zeros((60, 40, 2), dtype=np.uint8)
    polygons = [_create_rect(0, 0, 38, 58)]
    settings = VerticalBoxSplitConfig(enabled=False)

    boxes, sources, (detail,) = split_vertical_merged_boxes(image, polygons, settings)
    assert boxes is polygons
    assert sources == [0]
    assert detail.status == "bypass"

    boxes, sources, details = split_vertical_merged_boxes(image, polygons, settings, collect_details=False)
    assert boxes is polygons
    assert sources == [0]
    assert details == []


def test_thin_horizontal_scratch_merges_back_instead_of_chopping_line():
    """2 px 细划痕/去横线黑道不应把单行字削头，也不应把粘连框里被划中的整行拆废。"""
    # 单行大字（高 22 px）在偏上位置被划开 2 px 黑道，应合回同一行、原样保留。
    single_gray = np.zeros((60, 200), dtype=np.uint8)
    _draw_text_band(single_gray, 20, 180, 14, 36, 160)
    single_gray[21:23, 20:180] = 0
    single_box = _create_rect(18, 10, 182, 40)

    boxes, detail = split_vertical_merged_box(single_gray, single_box, VerticalBoxSplitConfig())
    assert detail.status == "single_band"
    assert len(boxes) == 1
    np.testing.assert_array_equal(boxes[0], single_box)

    # 两行粘连里第 1 行正中被划开 2 px 黑道，第 1 行应先合回完整行再与第 2 行正常拆开。
    merged_gray = np.zeros((100, 200), dtype=np.uint8)
    _draw_text_band(merged_gray, 20, 180, 12, 34, 160)
    merged_gray[22:24, 20:180] = 0
    _draw_text_band(merged_gray, 20, 180, 44, 66, 160)
    merged_box = _create_rect(18, 8, 182, 70)

    boxes, detail = split_vertical_merged_box(merged_gray, merged_box, VerticalBoxSplitConfig())
    assert detail.status == "split"
    assert len(boxes) == 2
    assert boxes[0][:, 1].min() <= 14
    assert boxes[0][:, 1].max() >= 32


def test_unsplit_dim_row_inside_merged_segment_is_not_silently_dropped():
    """三行中后两行因灰缝未切开而合并时，量边界应从段头尾向内收缩，绝不裁丢暗行。"""
    gray = np.zeros((110, 120), dtype=np.uint8)
    _draw_text_band(gray, 20, 100, 16, 32, 160)
    _draw_text_band(gray, 20, 100, 38, 54, 150)
    # 第 2、3 行间留灰底使谷深比例 > 0.25 触发峰合并，同时框上下保留纯黑区拉低 bg。
    gray[54:60, 20:100] = 28
    _draw_text_band(gray, 20, 100, 60, 76, 85)

    box = _create_rect(18, 4, 102, 92)
    boxes, detail = split_vertical_merged_box(gray, box, VerticalBoxSplitConfig())
    assert detail.status == "split"
    assert len(boxes) == 2
    # 合并后的第 2 个子框必须包住最底部的第 3 行暗字，而不是在灰缝处截断丢行。
    assert boxes[1][:, 1].min() <= 40
    assert boxes[1][:, 1].max() >= 74


def test_two_band_split_with_double_height_outlier_preserves_normal_single_row():
    """仅切出 2 段（倍高粘连段 + 正常单行）时应保住正常单行，同时不误保较胖半截字。"""
    # 36 px 未拆开两行 + 16 px 正常单行：高比 > 1.8，应保住两段。
    gray = np.zeros((100, 100), dtype=np.uint8)
    _draw_text_band(gray, 20, 80, 10, 46, 150)
    _draw_text_band(gray, 20, 80, 52, 68, 150)
    box = _create_rect(18, 8, 82, 72)

    boxes, detail = split_vertical_merged_box(gray, box, VerticalBoxSplitConfig())
    assert detail.status == "split"
    assert len(boxes) == 2

    # 22 px 完整大字 + 13 px 偏胖半截字（22 / 13 < 1.8）：仍应扔掉半截字。
    half_gray = np.zeros((80, 120), dtype=np.uint8)
    _draw_text_band(half_gray, 20, 100, 10, 23, 150)
    _draw_text_band(half_gray, 20, 100, 30, 52, 150)
    half_box = _create_rect(18, 8, 102, 56)

    half_boxes, half_detail = split_vertical_merged_box(half_gray, half_box, VerticalBoxSplitConfig())
    assert half_detail.status == "trimmed"
    assert len(half_boxes) == 1


def test_narrow_tilted_box_falls_back_to_skew_search_when_zero_deg_fails():
    """宽 < 45 px 的窄框在 0° 被倾斜糊死黑缝时，应触发窄框补搜角成功拆开。"""
    base = np.zeros((100, 100), dtype=np.uint8)
    _draw_text_band(base, 31, 69, 28, 44, 155, char_width=10, char_gap=4)
    _draw_text_band(base, 31, 69, 48, 64, 155, char_width=10, char_gap=4)

    rot = cv2.getRotationMatrix2D((50.0, 46.0), -5.5, 1.0)
    tilted = cv2.warpAffine(base, rot, (100, 100), flags=cv2.INTER_LINEAR)
    narrow_box = _create_rect(29, 22, 71, 70)

    # 先确认 0° 不搜角时因倾角收窄缝宽而无法拆开。
    zero_only_boxes, zero_only_detail = split_vertical_merged_box(
        tilted,
        narrow_box,
        VerticalBoxSplitConfig(max_skew_angle=0.0),
    )
    assert zero_only_detail.status == "single_band"
    assert len(zero_only_boxes) == 1

    # 默认配置下宽 42 px（< 45 且 ≥ 20）应自动触发窄框补搜角并拆成 2 行。
    boxes, detail = split_vertical_merged_box(tilted, narrow_box, VerticalBoxSplitConfig())
    assert detail.status == "split"
    assert len(boxes) == 2
    assert 3.0 <= detail.angle_deg <= 6.0


@pytest.mark.parametrize(("height", "expected_boxes"), [(80, 2), (20, 1)])
def test_box_image_cli_saves_profile(monkeypatch, tmp_path, capsys, height, expected_boxes):
    """裁剪图直接出亮度曲线，框太矮时也保留诊断图。"""
    gray = np.zeros((height, 60), dtype=np.uint8)
    _draw_text_band(gray, 10, 50, 4, 20, 150)
    if expected_boxes == 2:
        _draw_text_band(gray, 10, 50, 36, 54, 160)
    image_path = tmp_path / "文字框.png"
    Image.fromarray(gray).save(image_path)
    output_directory = tmp_path / "曲线图"
    monkeypatch.setattr(
        sys,
        "argv",
        ["debug_vertical_box_split.py", "--box-image", str(image_path), "--output", str(output_directory)],
    )

    assert split_debug.main() == 0
    profile_path = output_directory / "文字框_split_profile.png"
    console = capsys.readouterr().out
    assert f"原框 1 → 拆后 {expected_boxes}" in console
    assert str(profile_path) in console
    with Image.open(profile_path) as profile:
        pixels = np.asarray(profile)
    assert np.any(np.all(pixels == (90, 200, 255), axis=2))
