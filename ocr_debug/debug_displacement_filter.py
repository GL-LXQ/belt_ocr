"""按完整初筛流程回放图片，保存位移参考区域、匹配位置和基准变化。"""

import argparse
from collections import Counter
from dataclasses import asdict, replace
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

# 修改这里的图片或目录路径，不带 --input 参数时读取此路径。
DEFAULT_INPUT_PATH = Path(r"D:\develop\my_projects\belt_ocr\images\clean")

# 不带 --config 参数时读取此配置文件。
DEFAULT_CONFIGURATION_PATH = PROJECT_DIRECTORY / "config/config.yaml"

# 每次运行在此目录下创建独立的调试结果目录。
DEFAULT_OUTPUT_DIRECTORY = PROJECT_DIRECTORY / "ocr_debug/output"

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


def measure_frame_displacement(reference_image, current_image, reference_name, displacement_config) -> dict:
    """独立测算两张 ROI 的位移，不更新生产初筛基准。

    Args:
        reference_image: 用于观测的参考 ROI，尚无参考帧时为 None。
        current_image: 当前帧灰度 ROI。
        reference_name: 参考图片名称。
        displacement_config: 当前位移过滤参数。

    Returns:
        reference_name 为参考图片，result 为位移和分数，debug 为计算坐标，quality 标记匹配质量。
    """
    # 尚无参考图时保存空观测结果。
    measurement = {
        "reference_name": reference_name,
        "result": None,
        "debug": {},
        "quality": "no_reference",
    }
    if reference_image is None:
        return measurement

    # 独立观测时保留低对比度图的候选匹配数值。
    observation_config = replace(displacement_config, min_landmark_std=0)
    observation_filter = CycleDisplacementFilter(observation_config)
    observation_filter.evaluate_frame(reference_image)
    result = observation_filter.evaluate_frame(current_image, debug_details=measurement["debug"])
    measurement["result"] = result.to_dict()

    # 按生产阈值标记候选匹配的对比度和分数。
    details = measurement["debug"]
    if result.shift_x is None:
        measurement["quality"] = "size_changed"
    elif min(details["baseline_std"], details["current_std"]) < displacement_config.min_landmark_std:
        measurement["quality"] = "low_contrast"
    elif result.match_score < displacement_config.min_match_score:
        measurement["quality"] = "low_score"
    else:
        measurement["quality"] = "matched"
    return measurement


def render_frame_comparison(
    reference_image,
    current_image,
    frame,
    font,
    displacement_config,
    *,
    comparison_kind: str = "baseline",
) -> Image.Image:
    """绘制本帧与指定参考图的参考框、搜索框、匹配框和位移箭头。

    Args:
        reference_image: 保留基准或上一张原始 ROI，尚无参考图时为 None。
        current_image: 当前帧的灰度 ROI。
        frame: 本帧初筛结果和下采样坐标。
        font: 中文标注字体。
        displacement_config: 当前位移阈值配置。
        comparison_kind: baseline 表示保留基准，previous 表示上一张原始图。

    Returns:
        含两张 ROI、实际计算区域和保留原因的 RGB 对照图。
    """
    # 按两张原图的尺寸分配对照图和文字区域。
    reference_height = reference_image.shape[0] if reference_image is not None else current_image.shape[0]
    reference_width = reference_image.shape[1] if reference_image is not None else current_image.shape[1]
    canvas_width = max(1280, reference_width, current_image.shape[1]) + 40
    current_top = reference_height + 86
    footer_top = current_top + current_image.shape[0] + 16
    canvas = Image.new("RGB", (canvas_width, footer_top + 190), (245, 247, 250))
    draw = ImageDraw.Draw(canvas)
    measurement = frame[f"{comparison_kind}_measurement"]
    debug = measurement["debug"] or frame["debug"]
    reference_title = "当前保留基准" if comparison_kind == "baseline" else "上一张原始图"

    # 分别绘制基准图及当前图，并将实际下采样坐标映射回对应 ROI。
    panels = [
        (reference_image, 42, measurement["reference_name"], debug.get("baseline_box"), debug.get("baseline_size")),
        (current_image, current_top, frame["image_name"], debug.get("reference_box"), debug.get("downsampled_size")),
    ]
    for panel_index, (image, panel_top, image_name, reference_box, sampled_size) in enumerate(panels):
        panel_title = reference_title if panel_index == 0 else "当前帧"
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
    displacement = measurement["result"]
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
        shift_label = "候选位移" if measurement["quality"] in {"low_score", "low_contrast"} else "估计位移"
        shift_text = f"{displacement['shift_x']:+.1f} px"
        score_text = f"{displacement['match_score']:.4f}"
    else:
        shift_label, shift_text, score_text = "估计位移", "未计算", "未计算"

    # 标明阈值、保留原因和处理后的基准。
    draw.text(
        (20, footer_top + 30),
        f"相对{reference_title}的{shift_label}：{shift_text}；"
        f"相似度：{score_text} / 阈值 {displacement_config.min_match_score:g}",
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
    # 显示前置过滤状态，并保留框线说明。
    no_text_status = "是" if frame["no_text"]["excluded"] else "否"
    edge_status = "未执行" if frame["edge"] is None else "是" if frame["edge"]["excluded"] else "否"
    draw.text(
        (20, footer_top + 120),
        f"是否无字过滤：{no_text_status}；是否边缘过滤：{edge_status}；保留基准位移阈值：{displacement_config.min_shift_px:g} px",
        fill=(25, 35, 45),
        font=font,
    )
    draw.text((20, footer_top + 150), "蓝框：固定参考区域；黄框：最佳匹配区域；灰框：搜索范围", fill=(65, 75, 85), font=font)
    return canvas


def run_displacement_debug(
    input_paths: list[Path],
    output_directory: Path,
    *,
    configuration_path: Path = DEFAULT_CONFIGURATION_PATH,
    input_is_roi: bool = False,
    limit: int | None = None,
) -> dict:
    """按单个周期串联读图、完整初筛、基准维护和调试结果输出。

    Args:
        input_paths: 图片或目录；目录内按文件名排序，显式图片按传入顺序处理。
        output_directory: 保存逐帧对照图、ROI、JSON 和浏览页面的目录。
        configuration_path: 含 YAML 默认调试 ROI 的配置文件，不自动读取数据库单机区域。
        input_is_roi: 输入已经是相机 ROI 时跳过软件裁剪。
        limit: 只回放前若干张图片；None 表示回放全部。

    Returns:
        summary 为决策计数，frames 包含生产初筛及相对上一张、相对保留基准的独立位移观测。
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
    previous_image = None
    previous_name = None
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
        # 解码原图，并按 YAML 默认调试区域取得未经增强的灰度 ROI。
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
            "previous_comparison_image": f"frames/{image_stem}_previous.png",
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

        # 每张图都相对上一张原始图独立观测，不推进生产基准。
        frame["previous_measurement"] = measure_frame_displacement(
            previous_image,
            roi_image,
            previous_name,
            displacement_config,
        )

        # 复用生产匹配结果，并为前置淘汰帧补充相对保留基准的观测。
        displacement = frame["displacement"]
        if baseline_image is not None and displacement is not None and displacement["shift_x"] is not None:
            frame["baseline_measurement"] = {
                "reference_name": baseline_name,
                "result": displacement,
                "debug": frame["debug"],
                "quality": "low_score" if displacement["decision"] == "keep_low_score" else "matched",
            }
        else:
            frame["baseline_measurement"] = measure_frame_displacement(
                baseline_image,
                roi_image,
                baseline_name,
                displacement_config,
            )

        # 记录保留原因，并标记下一张将使用的基准。
        frame["decision"] = decision
        frame["reason"] = DECISION_REASONS[decision]
        frame["retained"] = decision.startswith("keep_")
        frame["baseline_updated"] = frame["retained"] and frame["displacement"] is not None
        if frame["baseline_updated"]:
            frame["baseline_after"] = image_path.name

        # 使用两种观测的实际坐标生成对照图，并保存原始 ROI。
        comparison = render_frame_comparison(baseline_image, roi_image, frame, font, displacement_config)
        comparison.save(output_directory / frame["comparison_image"])
        previous_comparison = render_frame_comparison(
            previous_image,
            roi_image,
            frame,
            font,
            displacement_config,
            comparison_kind="previous",
        )
        previous_comparison.save(output_directory / frame["previous_comparison_image"])
        Image.fromarray(roi_image).save(output_directory / frame["roi_image"])
        frames.append(frame)

        # 在完成本帧结果输出后，更新用于下一张对照的基准图像。
        if frame["baseline_updated"]:
            baseline_image = roi_image
            baseline_name = image_path.name
        previous_image = roi_image
        previous_name = image_path.name

        # 在终端同步输出两种观测的水平位移和相似度。
        observations = []
        for measurement_kind in ("previous", "baseline"):
            measurement = frame[f"{measurement_kind}_measurement"]
            displacement = measurement["result"]
            label = "相对上一张" if measurement_kind == "previous" else "相对保留基准"
            values = "无参考帧"
            if displacement is not None and displacement["shift_x"] is not None:
                quality_label = "（候选）" if measurement["quality"] != "matched" else ""
                values = f"{displacement['shift_x']:+.1f}px，相似度={displacement['match_score']:.4f}{quality_label}"
            elif displacement is not None:
                values = "尺寸变化，未计算"
            observations.append(f"{label}={values}")

        # 输出本帧决策和下一张将使用的生产基准。
        measurement_text = "；".join(observations)
        baseline_text = baseline_name or "无"
        print(f"[{frame_index:04d}] {image_path.name} {decision}；{measurement_text}；基准={baseline_text}")

    # 汇总全部决策，并生成无需服务器的逐帧浏览页面。
    report = {
        "configuration_path": str(configuration_path.resolve()),
        "input_is_roi": input_is_roi,
        "roi_config": configuration.roi.model_dump(),
        "displacement_config": asdict(displacement_config),
        "coordinate_format": "debug 中区域为下采样图的 [left, top, right, bottom)，位移为原始 ROI 像素",
        "replay_scope": "所有输入按一个周期连续回放，不在 24 张合格帧处提前停止",
        "measurement_scope": "两种位移观测均包含前置过滤淘汰帧，独立观测不参与生产保留与基准更新",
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
    parser.add_argument("--input", type=Path, nargs="+", default=[DEFAULT_INPUT_PATH], help="图片或目录")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIGURATION_PATH, help="含默认调试 ROI 的 YAML 配置")
    parser.add_argument("--output", type=Path, help="调试结果目录")
    parser.add_argument("--input-is-roi", action="store_true", help="输入已经是相机 ROI，跳过软件裁剪")
    parser.add_argument("--limit", type=int, help="只处理前若干张图片")
    arguments = parser.parse_args()

    # 使用独立目录执行完整回放，并报告输入或读图错误。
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

    # 输出汇总数量和可直接打开的浏览页面路径。
    print(f"完成：{report['summary']['image_count']} 张，保留 {report['summary']['retained_count']} 张")
    print(f"逐帧浏览：{(output_directory / 'index.html').resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
