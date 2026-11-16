"""回归固定输入和完整目录，并单独补测裁剪去重跳过的输入。"""

import argparse
import json
import sys
from pathlib import Path

import cv2
import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from ocr_debug import debug_ocr_image as debug
from src.ocr_pipeline.backends.paddle_ocr_backend import TextRegion
from src.ocr_pipeline.second_detection_box_merge import merge_second_detection_boxes
from src.ocr_pipeline.second_detection_image import prepare_second_detection_image
from src.text_recognizer import normalize_text


def recognize_case_polygons(backend, image, polygons, directory, prefix):
    """保存实际文字切图，并使用正式 REC 批处理入口识别。

    Args:
        backend: 已初始化的正式 OCR 后端。
        image: 实际第二次 DET 输入图片。
        polygons: 本轮需要裁剪识别的四边形。
        directory: 实际 REC 输入的保存目录。
        prefix: 切图文件名的前缀。

    Returns:
        与有效切图对应的框索引、文字、置信度及切图路径。
    """
    # 按正式裁剪逻辑生成 REC 输入。
    regions = []
    for index, polygon in enumerate(polygons):
        text_image = backend._crop_polygon(image, polygon)
        if text_image is not None:
            regions.append(TextRegion(0, index, polygon, text_image))
            debug.write_image(directory / f"{prefix}_{index:02d}.png", text_image)

    # 保留原始识别内容、清洗内容和置信度。
    recognized = backend._recognize_regions(regions)
    return [
        {
            "box_index": region.line_index,
            "text": text,
            "normalized_text": normalize_text(text),
            "confidence": float(confidence),
            "rec_input": str(directory / f"{prefix}_{region.line_index:02d}.png"),
        }
        for region, (text, confidence) in zip(regions, recognized)
    ]


def save_regression_case(backend, image, polygons, directory, name, compare_raw=False):
    """回放一份第二次 DET 输入，保存合并框、来源和 GPU 识别结果。

    Args:
        backend: 已初始化的正式 OCR 后端。
        image: 实际第二次 DET 输入图片。
        polygons: 对应的原始第二次 DET 框。
        directory: 本组结果保存目录。
        name: 本组输入的唯一名称。
        compare_raw: 是否同时识别原框以供对照。

    Returns:
        包含原框、最终框、来源索引、实际切图及识别结果的记录。
    """
    # 使用与正式流程相同的几何函数。
    directory.mkdir(parents=True, exist_ok=True)
    source_indices = []
    merged = merge_second_detection_boxes(polygons, backend._second_det_box_merge, source_indices)
    debug.write_image(directory / "second_det_input.png", image)

    # 分别保存原框图和最终框图。
    for boxes, filename in ((polygons, "second_det_raw_boxes.png"), (merged, "second_det_boxes.png")):
        canvas = image.copy()
        for index, polygon in enumerate(boxes):
            cv2.polylines(canvas, [polygon.astype(np.int32)], True, (0, 0, 255), 1)
            position = tuple(polygon[0].astype(int))
            cv2.putText(canvas, str(index), position, cv2.FONT_HERSHEY_SIMPLEX, 0.4, (0, 255, 255), 1)
        debug.write_image(directory / filename, canvas)

    # 固定样本同时识别原碎框，其他补测只识别最终框。
    recognition = recognize_case_polygons(backend, image, merged, directory, "rec_input")
    raw_recognition = []
    if compare_raw:
        raw_recognition = recognize_case_polygons(backend, image, polygons, directory, "raw_rec_input")
    record = {
        "name": name,
        "directory": str(directory),
        "input_image": str(directory / "second_det_input.png"),
        "second_det_raw_box_count": len(polygons),
        "second_det_merged_box_count": len(merged),
        "raw_polygons": [polygon.tolist() for polygon in polygons],
        "polygons": [polygon.tolist() for polygon in merged],
        "source_box_indices": source_indices,
        "recognition": recognition,
        "raw_recognition": raw_recognition,
    }
    (directory / "result.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return record


def collect_directory_cases(backend, directory, output_directory):
    """收集正式输出，并补测每个被裁剪去重跳过的组。

    Args:
        backend: 已初始化的正式 OCR 后端。
        directory: 完整目录正式回归的结果目录。
        output_directory: 去重跳过组的独立补测目录。

    Returns:
        已覆盖的裁剪组记录，以及未完成检查的输入或裁剪组清单。
    """
    # 每个结果都沿用正式保存的第一次 DET 和方向记录。
    cases = []
    uncovered = []
    for result_path in sorted(directory.glob("image_*/result.json")):
        result = json.loads(result_path.read_text(encoding="utf-8"))
        information = result["ocr"].get("two_stage_det", {})
        name = Path(result["input"]["path"]).stem
        direction = result["ocr"].get("orientation", {}).get("direction")
        if direction is None or not information.get("crops"):
            uncovered.append(str(result_path))
            continue

        # 区分已执行组和去重跳过组，补测结果单独保存。
        for crop in information["crops"]:
            case_name = f'{directory.name}_{name}_group_{crop["crop_index"]:02d}'
            if crop["status"] == "skipped_duplicate":
                enhanced = debug.read_image(result_path.parent / "model_input.png")
                first_polygons = [
                    np.asarray(information["first"]["boxes"][index], dtype=np.float32)
                    for index in crop["first_box_indices"]
                ]
                image, inverse, preprocessing = prepare_second_detection_image(
                    enhanced,
                    first_polygons,
                    crop["crop_x1"],
                    crop["crop_x2"],
                    direction,
                )
                polygons = backend._detect_polygons([image])[0]
                record = save_regression_case(backend, image, polygons, output_directory / case_name, case_name)
                record["origin"] = "supplemental_skipped_duplicate"
                record["preprocessing"] = preprocessing
            elif crop["status"] == "success":
                record = {
                    "name": case_name,
                    "origin": "formal",
                    "directory": str(result_path.parent),
                    "input_image": str(result_path.parent / crop["input_image"]),
                    "second_det_raw_box_count": crop["second_det_raw_box_count"],
                    "second_det_merged_box_count": crop["second_det_merged_box_count"],
                    "raw_polygons": crop["raw_boxes"],
                    "polygons": crop["boxes"],
                    "source_box_indices": crop["source_box_indices"],
                }
            else:
                uncovered.append(f'{result_path}:group_{crop["crop_index"]}:{crop["status"]}')
                continue
            cases.append(record)
    return (
        cases,
        uncovered,
    )


def save_review_sheets(cases, output_directory):
    """为全部合并对生成带上下文的核查图，并列出待核查项。

    Args:
        cases: 正式、补测和固定样本的合并记录。
        output_directory: 核查图保存目录。

    Returns:
        每个合并对的来源及待核查状态。
    """
    # 每个合并对保留原框、合并框及相邻文字上下文。
    reviews = []
    panels = []
    for case in cases:
        image = None
        for output_index, members in enumerate(case["source_box_indices"]):
            if len(members) != 2:
                continue
            if image is None:
                image = debug.read_image(Path(case["input_image"]))
            canvas = image.copy()
            for member in members:
                polygon = np.asarray(case["raw_polygons"][member], dtype=np.int32)
                cv2.polylines(canvas, [polygon], True, (0, 255, 255), 1)
            merged = np.asarray(case["polygons"][output_index], dtype=np.int32)
            cv2.polylines(canvas, [merged], True, (0, 255, 0), 1)

            # 保留合并框上下各四十像素及原有完整宽度。
            top = max(0, int(merged[:, 1].min()) - 40)
            bottom = min(image.shape[0], int(merged[:, 1].max()) + 40)
            cropped = canvas[top:bottom]
            scale = min(1.0, 900 / cropped.shape[1])
            cropped = cv2.resize(cropped, None, fx=scale, fy=scale)
            panel = np.zeros((cropped.shape[0] + 45, 940, 3), dtype=np.uint8)
            panel[45:, :cropped.shape[1]] = cropped
            review_index = len(reviews)
            label = f'{review_index:03d} {case["name"]} {members}'
            cv2.putText(panel, label, (5, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (255, 255, 255), 1)
            panels.append(panel)
            reviews.append({
                "review_index": review_index,
                "case": case["name"],
                "origin": case.get("origin", "fixed"),
                "source_box_indices": members,
                "output_box_index": output_index,
                "status": "pending",
            })

    # 每页放六对，保留可读的文字尺寸。
    for start in range(0, len(panels), 6):
        sheet = np.concatenate(panels[start:start + 6])
        debug.write_image(output_directory / f"review_{start // 6:02d}.png", sheet)
    return reviews


def run_gpu_regression(output_directory):
    """串联正式目录回归、去重补测、固定输入和核查资料保存。

    Args:
        output_directory: 尚不存在的独立回归输出目录。

    Returns:
        汇总全部覆盖情况、合并对及固定样本结果的 JSON 文件路径。
    """
    output_directory.mkdir(parents=True, exist_ok=False)
    engine = debug.create_engine()
    backend = engine.backend
    report = {
        "configuration": engine.config.ocr.model_dump(),
        "folders": [],
        "fixed_samples": [],
        "cases": [],
        "uncovered": [],
    }
    try:
        # 正式目录保留原有去重，补测结果单独归档。
        for folder_name in ("test_cls", "test_cls_rotated_180"):
            directory = output_directory / folder_name
            summary = debug.run_debug(PROJECT_ROOT / "images" / folder_name, directory, engine=engine)
            cases, uncovered = collect_directory_cases(backend, directory, output_directory / "supplemental")
            report["folders"].append({
                "name": folder_name,
                "total": summary["total"],
                "failed": summary["failed"],
                "formal_crop_count": sum(case["origin"] == "formal" for case in cases),
                "supplemental_crop_count": sum(case["origin"] != "formal" for case in cases),
            })
            report["cases"].extend(cases)
            report["uncovered"].extend(uncovered)
            print(json.dumps(report["folders"][-1], ensure_ascii=False), flush=True)

        # 固定输入直接使用已冻结框，不重新检测历史样本。
        fixture_path = PROJECT_ROOT / "tests/fixtures/second_detection_box_merge.json"
        for sample in json.loads(fixture_path.read_text(encoding="utf-8")):
            suffix = sample["name"].rsplit("_", 1)[1]
            if sample["name"].startswith("margin200"):
                source = PROJECT_ROOT / "ocr_debug/output/no_deskew_margin200_20261113_174150"
                image_path = source / f"Image_202610171507{suffix}/second_det_input.png"
            else:
                source = PROJECT_ROOT / "ocr_debug/output/orientation_check_20261113_105504/gpu_cu129"
                image_pattern = f"image_*_Image_202610171507{suffix}/det/second_det_groups/group_01/input.png"
                image_path = next((source / "test_cls_rotated_180").glob(image_pattern))
            image = debug.read_image(image_path)
            polygons = [np.asarray(polygon, dtype=np.float32) for polygon in sample["raw_polygons"]]
            directory = output_directory / "fixed" / sample["name"]
            record = save_regression_case(backend, image, polygons, directory, sample["name"], compare_raw=True)
            record["expected_sources"] = sample["expected_sources"]
            record["pairing_passed"] = record["source_box_indices"] == sample["expected_sources"]
            report["fixed_samples"].append(record)
            print(json.dumps({"fixed": sample["name"], "passed": record["pairing_passed"]}), flush=True)
    finally:
        # 保留已完成结果并释放两个 GPU 模型。
        report["reviews"] = save_review_sheets(report["cases"] + report["fixed_samples"], output_directory)
        report_path = output_directory / "regression.json"
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        backend._detection.close()
        backend._recognition.close()
    return report_path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="回归第二次 DET 碎框合并并补测去重跳过组")
    parser.add_argument("--output", type=Path, required=True, help="不存在的独立输出目录")
    arguments = parser.parse_args()
    print(run_gpu_regression(arguments.output.resolve()), flush=True)
