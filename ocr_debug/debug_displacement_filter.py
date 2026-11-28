"""回放生产初筛，逐帧查看相对基准帧的相位位移去重。"""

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

DEFAULT_INPUT_PATH = Path(r"D:\develop\my_projects\belt_ocr\images\clean")
DEFAULT_CONFIGURATION_PATH = PROJECT_DIRECTORY / "config/config.yaml"
DEFAULT_OUTPUT_DIRECTORY = PROJECT_DIRECTORY / "ocr_debug/output"

from src.config_util import load_displacement_filter_config
from src.ocr_pipeline.config import load_ocr_pipeline_config
from src.ocr_pipeline.displacement_filter import CycleDisplacementFilter
from src.ocr_pipeline.image_filters import analyze_edge_text, analyze_no_text_frame, extract_text_components
from src.ocr_pipeline.image_preprocess import prepare_roi


DECISION_REASONS = {
    "discard_no_text": "疑似文字聚集数量不足",
    "discard_edge": "左右边缘存在疑似文字",
    "keep_first": "首张主力图，建立位移基准",
    "keep_shifted": "相对基准位移达标，作为主力图并更新基准",
    "keep_low_response": "相位响应不足，作为备用图并更新基准",
    "keep_vertical_mismatch": "纵向偏移超限，作为备用图并更新基准",
    "discard_insufficient_shift": "相对基准高度相似且位移不足",
}
IMAGE_SUFFIXES = {".bmp", ".jpg", ".jpeg", ".png", ".tif", ".tiff"}


def render_frame_comparison(
    baseline: dict | None,
    baseline_image,
    current: dict,
    current_image,
    font,
) -> Image.Image:
    """绘制基准帧与当前帧的相位计算条带及去重结果。"""
    # 根据是否存在对比基准帧安排对照画布。
    panels = [("当前帧", current, current_image)]
    if baseline is not None and baseline_image is not None:
        panels.insert(0, ("基准帧", baseline, baseline_image))
    width = max(1000, *(image.shape[1] for _, _, image in panels)) + 32
    height = sum(image.shape[0] + 45 for _, _, image in panels) + 78
    canvas = Image.new("RGB", (width, height), (245, 247, 250))
    draw = ImageDraw.Draw(canvas)

    # 按图像原尺寸画出实际相位计算条带。
    panel_top = 0
    for label, frame, image in panels:
        draw.text((16, panel_top + 6), f"{label} · {frame['image_name']}", fill=(25, 35, 45), font=font)
        image_top = panel_top + 36
        canvas.paste(Image.fromarray(image).convert("RGB"), (16, image_top))
        if frame["displacement"] is not None:
            left, top, right, bottom = frame["displacement"]["motion_box"]
            draw.rectangle((16 + left, image_top + top, 15 + right, image_top + bottom - 1), outline="#289bff", width=2)
        panel_top += image.shape[0] + 45

    # 标明本帧相对基准位移、相位响应和基准变更结果。
    measurement = current["displacement"]
    if measurement is not None:
        shift = measurement["shift_x"]
        response = measurement["response"]
        shift_text = "—" if shift is None else f"{shift:+.2f} px"
        response_text = "—" if response is None else f"{response:.3f}"
        base_before = measurement["baseline_frame_index"]
        base_after = measurement["baseline_after_frame_index"]
        before_text = "无" if base_before is None else f"#{base_before}"
        after_text = "无" if base_after is None else f"#{base_after}"
        baseline_text = f"{before_text}→{after_text}" if measurement["baseline_updated"] else f"保持 {before_text}"
        draw.text(
            (16, panel_top + 4),
            f"相对基准位移 {shift_text}  ·  相位响应 {response_text}  ·  基准 {baseline_text}",
            fill=(25, 35, 45),
            font=font,
        )
    draw.text((16, panel_top + 34), current["reason"], fill=(25, 35, 45), font=font)
    return canvas


def run_displacement_debug(
    input_paths: list[Path],
    output_directory: Path,
    *,
    configuration_path: Path,
    input_is_roi: bool = False,
    limit: int | None = None,
) -> dict:
    """用生产算法回放一轮初筛并生成独立浏览页面。

    Args:
        input_paths: 按传入顺序回放图片，目录内容按文件名排序。
        output_directory: 调试图片、结果和网页的输出目录。
        configuration_path: 包含默认 ROI 和位移参数的 YAML 路径。
        input_is_roi: 已裁剪的相机图保持原尺寸。
        limit: 回放帧数上限，未指定时回放全部。

    Returns:
        各帧基础筛选、相对基准帧相位测量和去重去向。
    """
    # 收集图片并检查回放范围。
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

    # 加载生产位移参数并准备调试产物的目录。
    configuration = load_ocr_pipeline_config(configuration_path)
    displacement_config = load_displacement_filter_config(configuration_path)
    displacement_filter = CycleDisplacementFilter(displacement_config)
    for directory_name in ("frames", "roi"):
        (output_directory / directory_name).mkdir(parents=True, exist_ok=True)

    # 选取用于静态对照图的字体。
    font_paths = (
        Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/msyh.ttc",
        Path("/System/Library/Fonts/PingFang.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
    )
    font_path = next((path for path in font_paths if path.is_file()), None)
    font = ImageFont.truetype(str(font_path), 20) if font_path else ImageFont.load_default(size=20)

    frames = []
    frames_by_index: dict[int, dict] = {}
    images_by_index: dict[int, np.ndarray] = {}
    for frame_index, image_path in enumerate(image_paths[:limit], start=1):
        # 读出与相机采集对应的灰度 ROI。
        image = cv2.imdecode(np.fromfile(image_path, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        if image is None:
            raise ValueError(f"图片无法解码：{image_path}")
        prepared_roi = prepare_roi(image, configuration.roi, input_is_roi=input_is_roi)
        roi_image = prepared_roi.image
        sensor_roi_y = configuration.roi.y if input_is_roi else prepared_roi.off_y

        # 从原始 ROI 提取字块，先检查是否有文字聚集。
        components = extract_text_components(roi_image)
        no_text = analyze_no_text_frame(roi_image, components=components)

        # 通过无字过滤的帧复用全图字块检查边缘。
        edge = None if no_text.excluded else analyze_edge_text(roi_image, components=components, collect_all_boxes=True)

        # 对通过初筛的每张图执行位移过滤。
        displacement = None
        if no_text.excluded:
            decision = "discard_no_text"
        elif edge.excluded:
            decision = "discard_edge"
        else:
            displacement = displacement_filter.evaluate_frame(
                roi_image,
                sensor_roi_y=sensor_roi_y,
                frame_index=frame_index,
            )
            decision = displacement.decision

        # 保存实际测量及去重结果。
        image_stem = f"{frame_index:04d}_{image_path.stem}"
        frame = {
            "index": frame_index,
            "image_name": image_path.name,
            "input_path": str(image_path.resolve()),
            "roi_size": [roi_image.shape[1], roi_image.shape[0]],
            "roi_offset": [prepared_roi.off_x, sensor_roi_y],
            "no_text": no_text.to_dict(),
            "edge": None if edge is None else edge.to_dict(),
            "displacement": None if displacement is None else displacement.to_dict(),
            "decision": decision,
            "reason": DECISION_REASONS[decision],
            "retained": decision.startswith("keep_"),
            "roi_image": f"roi/{image_stem}.png",
            "comparison_image": f"frames/{image_stem}.png",
        }

        # 输出基准帧与当前帧条带对照及原始 ROI。
        baseline_index = None if displacement is None else displacement.baseline_frame_index
        baseline_frame = frames_by_index.get(baseline_index) if baseline_index is not None else None
        baseline_image = images_by_index.get(baseline_index) if baseline_index is not None else None
        comparison = render_frame_comparison(baseline_frame, baseline_image, frame, roi_image, font)
        comparison.save(output_directory / frame["comparison_image"])
        Image.fromarray(roi_image).save(output_directory / frame["roi_image"])
        frames.append(frame)
        frames_by_index[frame_index] = frame
        if displacement is not None and displacement.baseline_updated:
            images_by_index = {frame_index: roi_image}
        print(f"[{frame_index:04d}] {image_path.name} {frame['reason']}")

    # 汇总各帧并生成可离线打开的报告。
    report = {
        "configuration_path": str(configuration_path.resolve()),
        "input_is_roi": input_is_roi,
        "roi_config": configuration.roi.model_dump(),
        "displacement_config": asdict(displacement_config),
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
    """读取命令行参数并执行位移回放。"""
    # 读取输入、配置和回放范围。
    parser = argparse.ArgumentParser(description="回放完整初筛并显示相对基准帧的相位位移")
    parser.add_argument("--input", type=Path, nargs="+", default=[DEFAULT_INPUT_PATH], help="图片或目录")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIGURATION_PATH, help="含默认调试 ROI 的 YAML 配置")
    parser.add_argument("--output", type=Path, help="调试结果目录")
    parser.add_argument("--input-is-roi", action="store_true", help="输入已经是相机 ROI，跳过软件裁剪")
    parser.add_argument("--limit", type=int, help="只处理前若干张图片")
    arguments = parser.parse_args()

    # 生成独立结果目录并执行一轮回放。
    output_name = datetime.now().strftime("displacement-%Y%m%d-%H%M%S-%f")
    output_directory = arguments.output or DEFAULT_OUTPUT_DIRECTORY / output_name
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

    # 打印保留数量和网页入口。
    print(f"完成：{report['summary']['image_count']} 张，保留 {report['summary']['retained_count']} 张")
    print(f"逐帧浏览：{(output_directory / 'index.html').resolve()}")
    return 0


if __name__ == "__main__":
    main()
