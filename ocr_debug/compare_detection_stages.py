"""回放两个测试目录，输出同一底图上的三阶段 DET 对比。"""

import argparse
import html
import json
import shutil
import sys
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from ocr_debug import debug_ocr_image as debug
from ocr_debug.verify_second_detection_box_merge import collect_directory_cases

HEADER_HEIGHT = 76
PANEL_GAP = 12


def save_stage_images(image, first_boxes, second_boxes, merged_boxes, source_indices, directory):
    """把三个阶段绘制到同一显示区域，并保存独立图和并排图。

    Args:
        image: 实际第二次 DET 输入图片。
        first_boxes: 已映射到当前输入的第一次 DET 框。
        second_boxes: 第二次 DET 合并前的原框。
        merged_boxes: 实际送入裁剪的最终框。
        source_indices: 最终框对应的第二次 DET 原框索引。
        directory: 当前裁剪组的输出目录。

    Returns:
        三栏共同的显示边界，坐标属于实际第二次 DET 输入。
    """
    # 用三个阶段的整体范围确定统一显示区域。
    all_boxes = first_boxes + second_boxes + merged_boxes
    height, width = image.shape[:2]
    left, top, right, bottom = 0, 0, width, height
    if all_boxes:
        points = np.concatenate(all_boxes)
        left, top = np.maximum(0, np.floor(points.min(axis=0)).astype(int) - 32)
        right, bottom = np.minimum([width, height], np.ceil(points.max(axis=0)).astype(int) + 33)
    view = Image.fromarray(cv2.cvtColor(image[top:bottom, left:right], cv2.COLOR_BGR2RGB))

    # 三栏共用同一份文字区域和字号。
    panel_width = max(360, view.width)
    title_font = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 22)
    label_font = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 14)
    panels = []
    stages = (
        ("第一次 DET", "当前区域的原始框", first_boxes, "first_det.png"),
        ("第二次 DET", "合并前的原始框", second_boxes, "second_det.png"),
        ("碎框合并后", "实际送入 REC 的最终框", merged_boxes, "merged.png"),
    )
    for stage_index, (title, description, boxes, filename) in enumerate(stages):
        panel = Image.new("RGB", (panel_width, view.height + HEADER_HEIGHT), "#10151e")
        offset_left = (panel_width - view.width) // 2
        panel.paste(view, (offset_left, HEADER_HEIGHT))
        drawing = ImageDraw.Draw(panel)
        drawing.text((14, 10), f"{title} · {len(boxes)} 框", font=title_font, fill="#f2f5fa")
        drawing.text((14, 46), description, font=label_font, fill="#a3b0c2")

        # 普通框用红色，只将新合并框标绿。
        for box_index, polygon in enumerate(boxes):
            points = np.asarray(polygon, dtype=np.float64) - [left, top] + [offset_left, HEADER_HEIGHT]
            coordinates = [tuple(point) for point in points]
            is_merged = stage_index == 2 and len(source_indices[box_index]) == 2
            color = "#36e58c" if is_merged else "#ff626b"
            drawing.line(coordinates + [coordinates[0]], fill=color, width=2)
            label_position = (float(points[:, 0].max()) + 3, float(points[:, 1].min()))
            drawing.text(label_position, str(box_index), font=label_font, fill=color)
        panel.save(directory / filename)
        panels.append(panel)

    # 保存并排结果和实际完整输入。
    comparison_width = panel_width * 3 + PANEL_GAP * 2
    comparison = Image.new("RGB", (comparison_width, panels[0].height + 40), "#10151e")
    for index, panel in enumerate(panels):
        comparison.paste(panel, (index * (panel_width + PANEL_GAP), 0))
    drawing = ImageDraw.Draw(comparison)
    merge_count = sum(len(indices) == 2 for indices in source_indices)
    caption = f"红框：普通检测框    绿框：新合并框    第二次 DET {len(second_boxes)} → {len(merged_boxes)} 框"
    drawing.text((14, panels[0].height + 10), f"{caption}    合并 {merge_count} 对", font=label_font, fill="#ced8e5")
    comparison.save(directory / "compare.png")
    debug.write_image(directory / "input.png", image)
    return [int(left), int(top), int(right), int(bottom)]


def export_image_comparison(result_path, cases_by_name, output_directory):
    """保存一张原图各裁剪组的三栏对比及实际 REC 输入。

    Args:
        result_path: 本轮正式调试结果的 JSON 路径。
        cases_by_name: 正式与去重补测的裁剪组记录。
        output_directory: 当前原图的独立输出目录。

    Returns:
        包含图片名、各组图像、框坐标和合并来源的可核查记录。
    """
    # 读取第一次原框和周期方向，保留正式 REC 文件对应关系。
    result = json.loads(result_path.read_text(encoding="utf-8"))
    information = result["ocr"]["two_stage_det"]
    dataset = result_path.parent.parent.name
    name = Path(result["input"]["path"]).stem
    rec_records = {}
    for box, filename, line in zip(
        information["second"].get("final_boxes", []),
        result["ocr"]["det_crops"],
        result["ocr"]["raw_lines"],
    ):
        rec_records.setdefault(box["crop_index"], []).append({
            "box_index": box["box_index"],
            "rec_input": str(result_path.parent / filename),
            "text": line["text"],
            "confidence": line["confidence"],
        })

    # 每个裁剪组独立映射第一次 DET，不重算任何检测框。
    output_directory.mkdir(parents=True, exist_ok=True)
    groups = []
    unavailable_groups = []
    for crop in information["crops"]:
        case_name = f'{dataset}_{name}_group_{crop["crop_index"]:02d}'
        if case_name not in cases_by_name:
            unavailable_groups.append(crop["crop_index"])
            continue
        case = cases_by_name[case_name]
        supplemental = case["origin"] == "supplemental_skipped_duplicate"
        preprocessing = case["preprocessing"] if supplemental else crop["preprocessing"]
        inverse_transform = np.asarray(preprocessing["inverse_transform"], dtype=np.float64)
        forward_transform = cv2.invertAffineTransform(inverse_transform)
        first_original = [
            np.asarray(information["first"]["boxes"][index], dtype=np.float32)
            for index in crop["first_box_indices"]
        ]
        first_boxes = [cv2.transform(polygon[None], forward_transform)[0] for polygon in first_original]

        # 在同一份实际输入上绘制三个阶段。
        group_directory = output_directory / f'group_{crop["crop_index"] + 1:02d}'
        group_directory.mkdir()
        image = debug.read_image(Path(case["input_image"]))
        second_boxes = [np.asarray(polygon, dtype=np.float32) for polygon in case["raw_polygons"]]
        merged_boxes = [np.asarray(polygon, dtype=np.float32) for polygon in case["polygons"]]
        view_bounds = save_stage_images(
            image,
            first_boxes,
            second_boxes,
            merged_boxes,
            case["source_box_indices"],
            group_directory,
        )

        # 直接复制实际 REC 文件，不重新裁剪或识别。
        recognition = case["recognition"] if supplemental else rec_records.get(crop["crop_index"], [])
        copied_recognition = []
        for line in recognition:
            target = group_directory / f'rec_input_{line["box_index"]:02d}.png'
            shutil.copyfile(line["rec_input"], target)
            copied_recognition.append({
                "box_index": line["box_index"],
                "image": target.relative_to(output_directory.parent.parent).as_posix(),
                "text": line["text"],
                "confidence": line["confidence"],
            })

        # 保存原始坐标、显示坐标和原框来源。
        groups.append({
            "crop_index": crop["crop_index"],
            "origin": case["origin"],
            "first_box_indices": crop["first_box_indices"],
            "first_original_boxes": [polygon.tolist() for polygon in first_original],
            "first_boxes": [polygon.tolist() for polygon in first_boxes],
            "second_boxes": case["raw_polygons"],
            "merged_boxes": case["polygons"],
            "source_box_indices": case["source_box_indices"],
            "preprocessing": preprocessing,
            "view_bounds": view_bounds,
            "directory": group_directory.relative_to(output_directory.parent.parent).as_posix(),
            "recognition": copied_recognition,
        })

    # 每张原图只生成一份索引，包含其全部裁剪组。
    record = {
        "dataset": dataset,
        "name": name,
        "filename": Path(result["input"]["path"]).name,
        "source_image": result["input"]["path"],
        "direction": result["ocr"]["orientation"]["direction"],
        "excluded_by_screening": result["excluded"],
        "merged_pair_count": sum(len(indices) == 2 for group in groups for indices in group["source_box_indices"]),
        "groups": groups,
        "unavailable_groups": unavailable_groups,
        "result_file": (output_directory / "result.json").relative_to(output_directory.parent.parent).as_posix(),
    }
    (output_directory / "result.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return record


def write_comparison_index(images, output_directory):
    """生成可按目录、文件名和是否合并筛选的总览页。

    Args:
        images: 已输出的全部图片记录。
        output_directory: 总览页及图片结果的共同根目录。

    Returns:
        本地总览 HTML 路径。
    """
    # 将发生合并的图片排到前面，其余保持目录和文件名顺序。
    ordered_images = sorted(images, key=lambda image: (-image["merged_pair_count"], image["dataset"], image["name"]))
    cards = []
    for record in ordered_images:
        name = html.escape(record["name"])
        dataset = html.escape(record["dataset"])
        merged = record["merged_pair_count"]
        groups = []
        for group in record["groups"]:
            directory = html.escape(group["directory"], quote=True)
            counts = f'{len(group["first_boxes"])} → {len(group["second_boxes"])} → {len(group["merged_boxes"])} 框'
            origin = "去重跳过组的独立补测" if group["origin"] != "formal" else "本轮常规回放"
            pairs = [
                f'原框 {" + ".join(map(str, indices))} → 结果框 {index}'
                for index, indices in enumerate(group["source_box_indices"]) if len(indices) == 2
            ]
            pair_text = "；".join(pairs) or "未触发合并，原框保持不变"

            # 实际 REC 文件默认折叠，需要时展开逐行检查。
            rec_images = []
            for line in group["recognition"]:
                image_path = html.escape(line["image"], quote=True)
                text = html.escape(line["text"])
                rec_images.append(
                    f'<figure><figcaption>框 {line["box_index"]} · {text} · {line["confidence"]:.3f}</figcaption>'
                    f'<a href="{image_path}" target="_blank"><img src="{image_path}" loading="lazy" alt="实际REC输入"></a>'
                    '</figure>'
                )
            groups.append(
                f'<div class="group"><div class="group-meta"><strong>区域 {group["crop_index"] + 1} · {counts}</strong>'
                f'<span>{origin}</span></div><a href="{directory}/compare.png" target="_blank">'
                f'<img class="comparison" src="{directory}/compare.png" loading="lazy" alt="三阶段并排对比"></a>'
                f'<p class="pair-text">{pair_text}</p><div class="links">'
                f'<a href="{directory}/first_det.png" target="_blank">第一次DET</a>'
                f'<a href="{directory}/second_det.png" target="_blank">第二次DET原框</a>'
                f'<a href="{directory}/merged.png" target="_blank">合并结果</a>'
                f'<a href="{directory}/input.png" target="_blank">实际完整输入</a></div>'
                f'<details><summary>查看实际 REC 切图（{len(rec_images)} 张）</summary>{"".join(rec_images)}</details></div>'
            )

        # 未完成的输入在总览中明确显示。
        unavailable = ""
        if record["unavailable_groups"]:
            unavailable = '<p class="warning">部分区域未执行第二次DET，详见本图JSON。</p>'
        badge = f'合并 {merged} 对' if merged else '未触发合并'
        screening = " · 初筛淘汰样本的调试回放" if record["excluded_by_screening"] else ""
        cards.append(
            f'<article class="sample" data-folder="{dataset}" data-name="{name.lower()}" data-merged="{merged}">'
            f'<header><div><span class="dataset">{dataset}{screening}</span>'
            f'<h2>{html.escape(record["filename"])}</h2></div>'
            f'<span class="badge {"changed" if merged else ""}">{badge}</span></header>'
            f'{unavailable}{"".join(groups)}<a class="json" href="{html.escape(record["result_file"])}">本图框坐标及对应关系</a>'
            '</article>'
        )

    # 模板不加载外部资源，直接打开本地文件即可查看。
    template = Path(__file__).with_name("detection_comparison.html").read_text(encoding="utf-8")
    dataset_names = sorted({record["dataset"] for record in images})
    folder_options = [
        f'<option value="{html.escape(dataset, quote=True)}">{html.escape(dataset)}</option>'
        for dataset in dataset_names
    ]
    template = template.replace("__FOLDER_OPTIONS__", "\n".join(folder_options))
    template = template.replace("__CARDS__", "\n".join(cards))
    template = template.replace("__IMAGE_COUNT__", str(len(images)))
    template = template.replace("__GROUP_COUNT__", str(sum(len(record["groups"]) for record in images)))
    template = template.replace("__PAIR_COUNT__", str(sum(record["merged_pair_count"] for record in images)))
    index_path = output_directory / "index.html"
    index_path.write_text(template, encoding="utf-8")
    return index_path


def run_detection_comparison(output_directory, input_directory=None):
    """完成 GPU 回放、去重补测、三栏图导出和总览生成。

    Args:
        output_directory: 尚不存在的本轮独立输出目录。
        input_directory: 可选图片目录；未填写时回放两个固定测试目录。

    Returns:
        可直接打开的总览页面路径。
    """
    # 创建独立输出并加载现有正式模型。
    output_directory.mkdir(parents=True, exist_ok=False)
    engine = debug.create_engine()
    report = {
        "configuration": engine.config.ocr.model_dump(),
        "datasets": [],
        "images": [],
        "uncovered": [],
    }
    # 指定目录时只回放该目录，保留原有默认入口。
    if input_directory is None:
        input_directories = [PROJECT_ROOT / "images/test_cls", PROJECT_ROOT / "images/test_cls_rotated_180"]
    else:
        input_directories = [input_directory.resolve()]
    try:
        for source_directory in input_directories:
            # 正式回放保留原有去重，跳过组单独补测。
            dataset = source_directory.name
            raw_directory = output_directory / "raw" / dataset
            summary = debug.run_debug(source_directory, raw_directory, engine=engine)
            cases, uncovered = collect_directory_cases(
                engine.backend,
                raw_directory,
                output_directory / "raw/supplemental",
            )
            cases_by_name = {case["name"]: case for case in cases}
            report["uncovered"].extend(uncovered)

            # 导出本目录每张原图的所有裁剪区域。
            for result_path in sorted(raw_directory.glob("image_*/result.json")):
                source = json.loads(result_path.read_text(encoding="utf-8"))
                name = Path(source["input"]["path"]).stem
                image_directory = output_directory / dataset / name
                report["images"].append(export_image_comparison(result_path, cases_by_name, image_directory))
            report["datasets"].append({
                "name": dataset,
                "image_count": summary["total"],
                "failed_count": summary["failed"],
                "main_group_count": sum(case["origin"] == "formal" for case in cases),
                "supplemental_group_count": sum(case["origin"] != "formal" for case in cases),
            })
            print(json.dumps(report["datasets"][-1], ensure_ascii=False), flush=True)
    finally:
        # 释放 GPU 模型并保留本轮已完成记录。
        engine.backend._detection.close()
        engine.backend._recognition.close()
        report_path = output_directory / "summary.json"
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return write_comparison_index(report["images"], output_directory)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="输出指定图片目录的三阶段 DET 同图对比")
    parser.add_argument("--input", type=Path, help="指定图片目录；未填写时回放两个固定测试目录")
    parser.add_argument("--output", type=Path, required=True, help="本轮独立输出目录，必须尚不存在")
    arguments = parser.parse_args()
    print(run_detection_comparison(arguments.output.resolve(), arguments.input), flush=True)
