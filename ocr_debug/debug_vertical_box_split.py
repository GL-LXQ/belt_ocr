"""独立离线测试脚本：仅验证二检「上下粘连框黑缝拆分」效果。"""

from __future__ import annotations

import argparse
import html
import json
import os
import sys
from dataclasses import replace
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
from src.ocr_pipeline.config import SecondDetectionBoxSplitConfig as VerticalBoxSplitConfig
from src.ocr_pipeline.config import load_ocr_pipeline_config
from src.ocr_pipeline.group_orientation import determine_group_orientation
from src.ocr_pipeline.image_preprocess import ImagePreprocessor, prepare_roi
from src.ocr_pipeline.second_detection_box_split import (
    BoxSplitDetail,
    compute_masked_profile,
    convert_to_grayscale,
    split_vertical_merged_box as split_vertical_merged_box,
    split_vertical_merged_boxes,
)
from src.ocr_pipeline.second_detection_image import prepare_second_detection_image

DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "ocr_debug" / "output" / "vertical_box_split"
HEADER_HEIGHT = 72
PANEL_GAP = 12


def _save_split_profile_image(
    detail: BoxSplitDetail,
    output_path: Path,
    *,
    is_grayscale_fallback: bool = False,
) -> None:
    """绘制单个候选框的拉平蒙版小图与逐排投影曲线对照图。"""
    curve = (
        detail.smooth
        if is_grayscale_fallback
        else (detail.profile if detail.profile is not None else detail.smooth)
    )
    if detail.patch is None or curve is None or curve.size == 0:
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
    max_val = max(float(np.max(curve)), (detail.bg + 1.0) if is_grayscale_fallback else 30.0, 30.0)
    if is_grayscale_fallback:
        bg_x = int(round((detail.bg / max_val) * (chart_w - 20))) + 10
        cv2.line(chart, (bg_x, 0), (bg_x, zoom_h - 1), (80, 96, 120), 1)

    for cut in detail.valley_cuts:
        cut_y = (detail.row_offset + cut) * scale
        cv2.line(chart, (0, cut_y), (chart_w - 1, cut_y), (255, 98, 107), 1)

    points = []
    for row_idx, value in enumerate(curve):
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
    subtitle = (
        f"灰度输入曲线（未达拆分门槛）  黑底bg={detail.bg:.1f}"
        if is_grayscale_fallback
        else f"绿=保留行  黄=扔掉半截/细带  红线=黑缝切点  白点占比曲线  原图黑底bg={detail.bg:.1f}"
    )
    drawing.text((10, 8), title, font=title_font, fill="#f2f5fa")
    drawing.text((10, 32), subtitle, font=small_font, fill="#a3b0c2")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output_path)


def save_box_image_profile(input_path: Path, output_path: Path, config: VerticalBoxSplitConfig) -> int:
    """将裁好的图片作为一个框拆分，并保存亮度曲线图。

    Args:
        input_path: 单个文字框的裁剪图路径。
        output_path: 亮度曲线 PNG 路径。
        config: 拆分参数。

    Returns:
        拆分函数输出的文字框数量。
    """
    gray = convert_to_grayscale(debug.read_image(input_path))
    height, width = gray.shape
    box = np.array([[0, 0], [width - 1, 0], [width - 1, height - 1], [0, height - 1]], dtype=np.float32)
    boxes, _, (detail,) = split_vertical_merged_boxes(gray, [box], config)

    # 低于拆分门槛时，补算灰度曲线用于查看输入亮度。
    is_grayscale_fallback = detail.smooth is None
    if is_grayscale_fallback:
        valid_mask = np.ones_like(gray, dtype=bool)
        clip_value = float(np.percentile(gray, config.glare_clip_percentile))
        profile, smooth, row_offset, _ = compute_masked_profile(gray, valid_mask, clip_value)
        detail = replace(
            detail,
            bg=float(np.percentile(smooth, 5)),
            profile=profile,
            smooth=smooth,
            row_offset=row_offset,
            patch=gray,
            valid_mask=valid_mask,
        )

    _save_split_profile_image(detail, output_path, is_grayscale_fallback=is_grayscale_fallback)
    return len(boxes)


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
    <code>min_gap_height={summary['split_config']['min_gap_height']}</code>，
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
    split_overrides: dict[str, int | float] | None = None,
) -> dict[str, Any]:
    """对单张图片或目录执行两阶段 DET，并仅测试二检粘连框拆分效果。

    Args:
        input_path: 单张图片或图片目录路径。
        output_directory: 输出对比图、曲线图、summary.json 与 index.html 的目录。
        config_path: 可选 config.yaml 路径，默认沿用项目配置目录。
        input_is_roi: 输入已是相机裁剪 ROI 时设为 True。
        direction_mode: auto、0 或 180。
        device_override: 可选推理设备覆盖（例如 macOS 上使用 cpu）。
        split_config: 可选拆分配置，默认读取同一配置文件中的拆分块。
        split_overrides: 覆盖拆分配置的命令行参数。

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

    split_cfg = split_config or config.ocr.second_det_box_split
    if split_overrides:
        split_cfg = VerticalBoxSplitConfig.model_validate(split_cfg.model_dump() | split_overrides)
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
        "split_config": split_cfg.model_dump(),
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
    """解析命令行参数并运行粘连框拆分测试。"""
    parser = argparse.ArgumentParser(description="上下粘连框拆分独立测试脚本")
    input_group = parser.add_mutually_exclusive_group(required=True)
    input_group.add_argument("--input", type=Path, help="单张图片或图片目录，先执行两次 DET 获取文字框")
    input_group.add_argument("--box-image", type=Path, help="单个文字框的裁剪图，直接生成拆分亮度曲线")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT_DIR, help="输出目录")
    parser.add_argument("--config", type=Path, default=None, help="可选 config.yaml 路径")
    parser.add_argument("--input-is-roi", action="store_true", help="输入已是相机裁剪 ROI，跳过软件 ROI 裁剪")
    parser.add_argument("--direction", choices=("auto", "0", "180"), default="auto", help="文字方向，默认自动判向")
    parser.add_argument("--device", default=None, help="可选覆盖推理设备，例如 macOS 上可传 cpu")
    parser.add_argument("--min-split-box-height", type=int, help="触发拆分的最小框高度（px）")
    parser.add_argument("--max-skew-angle", type=float, help="微角搜索上限（±度）")
    parser.add_argument("--valley-ratio", type=float, help="暗排白点占比上限比例（相对邻近峰值）")
    parser.add_argument("--min-gap-height", type=int, help="认作行间黑缝的最小缝宽（px）")
    parser.add_argument("--min-line-height", type=int, help="完整行最小高度（px）")
    parser.add_argument("--min-height-ratio", type=float, help="留整扔半比例门槛")
    args = parser.parse_args()

    split_overrides = {
        name: value for name, value in vars(args).items()
        if name in VerticalBoxSplitConfig.model_fields and value is not None
    }
    if args.box_image is not None:
        split_cfg = (
            load_ocr_pipeline_config(args.config).ocr.second_det_box_split
            if args.config else VerticalBoxSplitConfig()
        )
        if split_overrides:
            split_cfg = VerticalBoxSplitConfig.model_validate(split_cfg.model_dump() | split_overrides)
        profile_path = args.output / f"{args.box_image.stem}_split_profile.png"
        box_count = save_box_image_profile(args.box_image, profile_path, split_cfg)
        print(f"测试完成 · 原框 1 → 拆后 {box_count}")
        print(f"亮度曲线图已保存到 {profile_path.resolve()}")
        return 0

    summary = run_split_debug(
        args.input,
        args.output,
        config_path=args.config,
        input_is_roi=args.input_is_roi,
        direction_mode=args.direction,
        device_override=args.device,
        split_overrides=split_overrides,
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
