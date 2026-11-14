"""按完整初筛流程回放图片，保存位移参考区域、匹配位置和基准变化。"""

import argparse
from collections import Counter
from dataclasses import asdict
from datetime import datetime
import json
import os
from pathlib import Path
import sys

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

# 将项目目录加入脚本的模块搜索路径。
PROJECT_DIRECTORY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIRECTORY))

from src.config_util import load_displacement_filter_config
from src.ocr_pipeline.config import load_config
from src.ocr_pipeline.image_filters import CycleDisplacementFilter, analyze_edge_text, analyze_no_text_frame
from src.ocr_pipeline.image_preprocess import prepare_roi


DECISION_REASONS = {
    "discard_no_text": "疑似文字聚集数量不足，未执行边缘和位移过滤",
    "discard_edge": "左右边缘存在疑似文字，未执行位移过滤",
    "keep_disabled": "位移过滤未启用",
    "keep_first": "首次合格帧或图像尺寸变化，建立基准",
    "keep_shifted": "匹配分数达标，向右位移达到阈值",
    "keep_low_score": "匹配分数不足，直接放行；候选位移不作为有效移动距离",
    "keep_low_contrast": "基准或当前参考区对比度不足，未执行匹配，直接放行",
    "discard_insufficient_shift": "向右位移不足或出现负向位移，保持原基准",
}
IMAGE_SUFFIXES = {".bmp", ".jpg", ".jpeg", ".png", ".tif", ".tiff"}


def render_frame_comparison(baseline_image, current_image, frame, font, displacement_config) -> Image.Image:
    """绘制本帧使用的基准、实际参考框、搜索框、匹配框和位移箭头。

    Args:
        baseline_image: 处理本帧之前的基准 ROI，尚未建立时为 None。
        current_image: 当前帧的灰度 ROI。
        frame: 本帧初筛结果和下采样坐标。
        font: 中文标注字体。
        displacement_config: 当前位移阈值配置。

    Returns:
        含两张 ROI、实际计算区域和保留原因的 RGB 对照图。
    """
    # 按两张原图的尺寸分配对照图和文字区域。
    baseline_height = baseline_image.shape[0] if baseline_image is not None else current_image.shape[0]
    baseline_width = baseline_image.shape[1] if baseline_image is not None else current_image.shape[1]
    canvas_width = max(1280, baseline_width, current_image.shape[1]) + 40
    current_top = baseline_height + 86
    footer_top = current_top + current_image.shape[0] + 16
    canvas = Image.new("RGB", (canvas_width, footer_top + 160), (245, 247, 250))
    draw = ImageDraw.Draw(canvas)
    debug = frame["debug"]

    # 分别绘制基准图及当前图，并将实际下采样坐标映射回对应 ROI。
    panels = [
        (baseline_image, 42, frame["baseline_before"], debug.get("baseline_box"), debug.get("baseline_size")),
        (current_image, current_top, frame["image_name"], debug.get("reference_box"), debug.get("downsampled_size")),
    ]
    for panel_index, (image, panel_top, image_name, reference_box, sampled_size) in enumerate(panels):
        panel_title = "本次使用的基准" if panel_index == 0 else "当前帧"
        draw.text((20, panel_top - 30), f"{panel_title}：{image_name or '尚未建立'}", fill=(25, 35, 45), font=font)
        if image is None:
            continue
        canvas.paste(Image.fromarray(image).convert("RGB"), (20, panel_top))
        if sampled_size is None:
            continue
        scale_x = image.shape[1] / sampled_size[0]
        scale_y = image.shape[0] / sampled_size[1]

        # 在当前图中绘制搜索范围、固定参考区和最佳匹配位置。
        boxes = [(reference_box, (40, 155, 255), 3)]
        if panel_index == 1:
            boxes.insert(0, (debug.get("search_box"), (180, 185, 195), 1))
            boxes.append((debug.get("match_box"), (255, 178, 45), 3))
        for box, color, line_width in boxes:
            if box is None:
                continue
            left, top, right, bottom = box
            draw.rectangle(
                (
                    20 + left * scale_x,
                    panel_top + top * scale_y,
                    20 + right * scale_x - 1,
                    panel_top + bottom * scale_y - 1,
                ),
                outline=color,
                width=line_width,
            )

    # 用两个框的左边界绘制水平位移箭头。
    displacement = frame["displacement"]
    if debug.get("match_box") is not None:
        scale_x = current_image.shape[1] / debug["downsampled_size"][0]
        reference_left = 20 + debug["baseline_box"][0] * scale_x
        match_left = 20 + debug["match_box"][0] * scale_x
        arrow_top = footer_top + 10
        draw.line((reference_left, arrow_top, match_left, arrow_top), fill=(100, 105, 115), width=2)
        draw.line((reference_left, arrow_top - 7, reference_left, arrow_top + 7), fill=(40, 155, 255), width=3)
        direction = 1 if match_left >= reference_left else -1
        draw.polygon(
            [
                (match_left, arrow_top),
                (match_left - direction * 8, arrow_top - 5),
                (match_left - direction * 8, arrow_top + 5),
            ],
            fill=(255, 178, 45),
        )
        shift_label = "候选位移" if frame["decision"] == "keep_low_score" else "水平位移"
        shift_text = f"{displacement['shift_x']:+.1f} px"
        score_text = f"{displacement['match_score']:.4f}"
    else:
        shift_label, shift_text, score_text = "水平位移", "未计算", "未计算"

    # 标明阈值、保留原因和处理后的基准。
    draw.text(
        (20, footer_top + 30),
        f"{shift_label}：{shift_text} / 阈值 {displacement_config.min_shift_px:g} px；"
        f"匹配分数：{score_text} / 阈值 {displacement_config.min_match_score:g}",
        fill=(25, 35, 45),
        font=font,
    )
    decision_text = "保留" if frame["retained"] else "过滤"
    draw.text((20, footer_top + 60), f"结果：{decision_text}；{frame['reason']}", fill=(25, 35, 45), font=font)
    baseline_action = "已更新" if frame["baseline_updated"] else "保持不变"
    draw.text(
        (20, footer_top + 90),
        f"下一张基准：{frame['baseline_after'] or '尚未建立'}（{baseline_action}）",
        fill=(25, 35, 45),
        font=font,
    )
    draw.text((20, footer_top + 120), "蓝框：固定参考区域；黄框：最佳匹配区域；灰框：搜索范围", fill=(65, 75, 85), font=font)
    return canvas


def run_displacement_debug(
    input_paths: list[Path],
    output_directory: Path,
    *,
    configuration_path: Path = PROJECT_DIRECTORY / "config/config.yaml",
    input_is_roi: bool = False,
    limit: int | None = None,
) -> dict:
    """按单个周期串联读图、完整初筛、基准维护和调试结果输出。

    Args:
        input_paths: 图片或目录；目录内按文件名排序，显式图片按传入顺序处理。
        output_directory: 保存逐帧对照图、ROI、JSON 和浏览页面的目录。
        configuration_path: 当前生产配置文件。
        input_is_roi: 输入已经是相机 ROI 时跳过软件裁剪。
        limit: 只回放前若干张图片；None 表示回放全部。

    Returns:
        summary 为各类决策计数，frames 为逐帧初筛、匹配坐标及基准变化。
    """
    # 收集外部输入图片，并检查回放数量。
    image_paths = []
    for input_path in input_paths:
        if input_path.is_dir():
            image_paths.extend(sorted(path for path in input_path.iterdir() if path.suffix.lower() in IMAGE_SUFFIXES))
        elif input_path.is_file() and input_path.suffix.lower() in IMAGE_SUFFIXES:
            image_paths.append(input_path)
        else:
            raise ValueError(f"输入不是支持的图片或目录：{input_path}")
    if not image_paths:
        raise ValueError("没有可用的输入图片")
    if limit is not None and limit <= 0:
        raise ValueError("limit 必须大于零")
    image_paths = image_paths[:limit]

    # 初始化生产配置、周期基准和调试输出目录。
    configuration = load_config(configuration_path)
    displacement_config = load_displacement_filter_config(configuration_path)
    displacement_filter = CycleDisplacementFilter(displacement_config)
    for directory_name in ("frames", "roi"):
        (output_directory / directory_name).mkdir(parents=True, exist_ok=True)
    baseline_image = None
    baseline_name = None
    frames = []

    # 选择中文字体供静态对照图使用。
    font_paths = (
        Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/msyh.ttc",
        Path("/System/Library/Fonts/PingFang.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
    )
    font_path = next((path for path in font_paths if path.is_file()), None)
    font = ImageFont.truetype(str(font_path), 20) if font_path else ImageFont.load_default(size=20)

    for frame_index, image_path in enumerate(image_paths, start=1):
        # 解码原图，并按生产配置取得未经增强的灰度 ROI。
        image = cv2.imdecode(np.fromfile(image_path, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        if image is None:
            raise ValueError(f"图片无法解码：{image_path}")
        prepared_roi = prepare_roi(image, configuration.roi, input_is_roi=input_is_roi)
        roi_image = prepared_roi.image
        image_stem = f"{frame_index:04d}_{image_path.stem}"

        # 保存本帧处理前的基准身份和完整初筛记录。
        frame = {
            "index": frame_index,
            "image_name": image_path.name,
            "input_path": str(image_path.resolve()),
            "roi_size": [roi_image.shape[1], roi_image.shape[0]],
            "roi_offset": [prepared_roi.off_x, prepared_roi.off_y],
            "baseline_before": baseline_name,
            "baseline_after": baseline_name,
            "baseline_updated": False,
            "no_text": analyze_no_text_frame(roi_image).to_dict(),
            "edge": None,
            "displacement": None,
            "debug": {},
            "roi_image": f"roi/{image_stem}.png",
            "comparison_image": f"frames/{image_stem}.png",
        }

        # 只有通过无字初筛，才执行边缘初筛和位移初筛。
        decision = "discard_no_text"
        if not frame["no_text"]["excluded"]:
            frame["edge"] = analyze_edge_text(roi_image).to_dict()
            decision = "discard_edge"
            if not frame["edge"]["excluded"]:
                decision = "keep_disabled"
                if displacement_config.enabled:
                    result = displacement_filter.evaluate_frame(
                        roi_image,
                        frame_id=image_path.name,
                        debug_details=frame["debug"],
                    )
                    frame["displacement"] = result.to_dict()
                    decision = result.decision

        # 记录保留原因，并标记下一张将使用的基准。
        frame["decision"] = decision
        frame["reason"] = DECISION_REASONS[decision]
        frame["retained"] = decision.startswith("keep_")
        frame["baseline_updated"] = frame["retained"] and frame["displacement"] is not None
        if frame["baseline_updated"]:
            frame["baseline_after"] = image_path.name

        # 使用本次实际计算坐标生成对照图，并保存原始 ROI。
        comparison = render_frame_comparison(baseline_image, roi_image, frame, font, displacement_config)
        comparison.save(output_directory / frame["comparison_image"])
        Image.fromarray(roi_image).save(output_directory / frame["roi_image"])
        frames.append(frame)

        # 在完成本帧结果输出后，更新用于下一张对照的基准图像。
        if frame["baseline_updated"]:
            baseline_image = roi_image
            baseline_name = image_path.name
        displacement = frame["displacement"]
        shift_text = "未计算"
        if displacement is not None and displacement["shift_x"] is not None:
            shift_text = f"{displacement['shift_x']:+.1f}px"
        shift_label = "候选位移" if decision == "keep_low_score" else "位移"
        baseline_text = baseline_name or "无"
        print(f"[{frame_index:04d}] {image_path.name} {decision} {shift_label}={shift_text} 下一张基准={baseline_text}")

    # 汇总全部决策，并生成无需服务器的逐帧浏览页面。
    report = {
        "configuration_path": str(configuration_path.resolve()),
        "input_is_roi": input_is_roi,
        "roi_config": configuration.roi.model_dump(),
        "displacement_config": asdict(displacement_config),
        "coordinate_format": "debug 中区域为下采样图的 [left, top, right, bottom)，位移为原始 ROI 像素",
        "replay_scope": "所有输入按一个周期连续回放，不在 24 张合格帧处提前停止",
        "summary": {
            "image_count": len(frames),
            "retained_count": sum(frame["retained"] for frame in frames),
            "decisions": dict(Counter(frame["decision"] for frame in frames)),
        },
        "frames": frames,
    }
    (output_directory / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    template = Path(__file__).with_name("displacement_report.html").read_text(encoding="utf-8")
    report_json = json.dumps(report, ensure_ascii=False).replace("<", "\\u003c")
    (output_directory / "index.html").write_text(template.replace("__REPORT_DATA__", report_json), encoding="utf-8")
    return report


def main() -> int:
    """解析回放参数并输出结果浏览入口。"""
    # 定义图片输入、配置、输出目录和回放范围。
    parser = argparse.ArgumentParser(description="回放完整初筛并展示位移过滤中间过程")
    parser.add_argument("--input", type=Path, nargs="+", default=[PROJECT_DIRECTORY / "images/clean"], help="图片或目录")
    parser.add_argument("--config", type=Path, default=PROJECT_DIRECTORY / "config/config.yaml", help="生产配置文件")
    parser.add_argument("--output", type=Path, help="调试结果目录")
    parser.add_argument("--input-is-roi", action="store_true", help="输入已经是相机 ROI，跳过软件裁剪")
    parser.add_argument("--limit", type=int, help="只处理前若干张图片")
    arguments = parser.parse_args()

    # 使用独立目录执行完整回放，并报告输入或读图错误。
    output_name = datetime.now().strftime("displacement-%Y%m%d-%H%M%S-%f")
    output_directory = arguments.output or PROJECT_DIRECTORY / "ocr_debug/output" / output_name
    try:
        report = run_displacement_debug(
            arguments.input,
            output_directory,
            configuration_path=arguments.config,
            input_is_roi=arguments.input_is_roi,
            limit=arguments.limit,
        )
    except (ValueError, OSError, cv2.error) as error:
        parser.exit(1, f"回放失败：{error}\n")

    # 输出汇总数量和可直接打开的浏览页面路径。
    print(f"完成：{report['summary']['image_count']} 张，保留 {report['summary']['retained_count']} 张")
    print(f"逐帧浏览：{(output_directory / 'index.html').resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
