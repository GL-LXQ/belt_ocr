"""离线验证工业文字裁剪图的 0° / 180° 判向。"""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime
from pathlib import Path
from time import perf_counter
from typing import Any

import cv2
import numpy as np

PROJECT_DIRECTORY = Path(__file__).resolve().parents[1]
MODEL_CACHE_DIRECTORY = PROJECT_DIRECTORY / ".cache" / "paddlex"
DEFAULT_MODEL_NAME = "PP-LCNet_x1_0_textline_ori"
DEFAULT_OUTPUT_DIRECTORY = PROJECT_DIRECTORY / "ocr_debug" / "output"
SUPPORTED_SUFFIXES = {".bmp", ".png", ".jpg", ".jpeg", ".tif", ".tiff"}
DIRECTION_BY_LABEL = {"0_degree": 0, "180_degree": 180}
MODE_LABELS = {"original": "原色", "inverted": "反色"}


def collect_image_paths(input_path: Path) -> tuple[Path, list[Path]]:
    """整理单张图片或递归收集目录中的图片。

    Args:
        input_path: 单张图片或目录路径。

    Returns:
        用于计算相对路径的目录和按路径排序的图片列表。
    """
    if not input_path.exists():
        raise FileNotFoundError(f"输入路径不存在：{input_path}")
    if input_path.is_file():
        if input_path.suffix.lower() not in SUPPORTED_SUFFIXES:
            raise ValueError(f"不支持的图片格式：{input_path}")
        return input_path.parent, [input_path]
    if not input_path.is_dir():
        raise ValueError(f"输入路径不是图片或目录：{input_path}")

    image_paths = sorted(
        path for path in input_path.rglob("*")
        if path.suffix.lower() in SUPPORTED_SUFFIXES and path.is_file()
    )
    if not image_paths:
        raise ValueError(f"目录内没有支持的图片：{input_path}")
    return input_path, image_paths


def create_classifier(model_name: str, model_directory: Path | None, device: str) -> Any:
    """按仓库缓存约定初始化独立文字行方向分类器。

    Args:
        model_name: PaddleOCR 模型名。
        model_directory: 可选本地推理权重目录。
        device: PaddleOCR 推理设备。

    Returns:
        已加载的文本行方向分类器。
    """
    os.environ["PADDLE_PDX_CACHE_HOME"] = str(MODEL_CACHE_DIRECTORY)
    # 本地模型无需探测下载源，离线环境可直接从目录加载。
    if model_directory is not None:
        os.environ["PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK"] = "True"
    from paddleocr import TextLineOrientationClassification

    return TextLineOrientationClassification(
        model_name=model_name,
        model_dir=str(model_directory) if model_directory is not None else None,
        device=device,
        enable_mkldnn=False,
    )


def read_bgr_image(path: Path) -> np.ndarray:
    """读取支持中文路径的三通道 BGR 图片。

    Args:
        path: 裁好的文字图片路径。

    Returns:
        可直接交给分类器的 BGR 数组。
    """
    encoded = np.fromfile(path, dtype=np.uint8)
    try:
        image = cv2.imdecode(encoded, cv2.IMREAD_COLOR) if encoded.size else None
    except cv2.error as error:
        raise ValueError(f"图片解码失败：{path}") from error
    if image is None:
        raise ValueError(f"图片解码失败：{path}")
    return image


def read_top_prediction(result: Any, image_name: str) -> dict[str, int | float]:
    """提取单张模型输入的方向与置信度。"""
    # PaddleX 3.7.2 的 class_ids 可能带整批矩阵，标签和分数按单图返回。
    label = result["label_names"][0]
    confidence = float(result["scores"][0])
    if label not in DIRECTION_BY_LABEL or not 0 <= confidence <= 1:
        raise ValueError(f"方向模型返回无效标签或置信度：{image_name}，{label!r}，{confidence}")
    return {"direction": DIRECTION_BY_LABEL[label], "confidence": confidence}


def evaluate_image_pairs(
    image_paths: list[Path],
    input_directory: Path,
    classifier: Any,
    batch_size: int,
    include_inverted: bool,
) -> tuple[list[dict], list[dict]]:
    """逐批构造方向对照并测量推理时间。

    Args:
        image_paths: 待推理的图片路径。
        input_directory: 样本分组和相对路径的起点。
        classifier: 已初始化的文本行方向分类器。
        batch_size: 每批原图数量。
        include_inverted: 是否在同批推理反色对照。

    Returns:
        逐图结果列表和实际推理批次列表。
    """
    modes = ("original", "inverted") if include_inverted else ("original",)
    image_results = []
    batch_results = []
    for start in range(0, len(image_paths), batch_size):
        batch_images = []
        model_inputs = []
        for path in image_paths[start : start + batch_size]:
            image = read_bgr_image(path)
            rotated = cv2.rotate(image, cv2.ROTATE_180)
            model_inputs.extend((image, rotated))
            if include_inverted:
                model_inputs.extend((cv2.bitwise_not(image), cv2.bitwise_not(rotated)))

            relative_path = path.relative_to(input_directory)
            height, width = image.shape[:2]
            batch_images.append({
                "image": relative_path.as_posix(),
                "group": relative_path.parts[0] if len(relative_path.parts) > 1 else ".",
                "width": width,
                "height": height,
            })

        # 每次直接提交一批，计时仅覆盖分类器的预测调用。
        started_at = perf_counter()
        predictions = classifier.predict(input=model_inputs, batch_size=len(model_inputs), topk=1)
        elapsed_ms = (perf_counter() - started_at) * 1000
        if len(predictions) != len(model_inputs):
            raise RuntimeError(f"模型返回数量错误，输入 {len(model_inputs)} 张，返回 {len(predictions)} 张")

        batch_index = len(batch_results) + 1
        batch_results.append({
            "batch_index": batch_index,
            "image_count": len(batch_images),
            "prediction_count": len(model_inputs),
            "elapsed_ms": elapsed_ms,
        })
        prediction_iterator = iter(predictions)
        for record in batch_images:
            record["batch_index"] = batch_index
            record["amortized_ms"] = elapsed_ms / len(batch_images)
            for mode in modes:
                direction = read_top_prediction(next(prediction_iterator), record["image"])
                flipped = read_top_prediction(next(prediction_iterator), record["image"])
                record[mode] = {
                    "input": direction,
                    "rotated": flipped,
                    "consistent": flipped["direction"] == (direction["direction"] + 180) % 360,
                }
            image_results.append(record)
    return image_results, batch_results


def summarize_image_pairs(images: list[dict], known_direction: int | None) -> dict:
    """按原色和反色汇总双边一致率、分数分布及可选绝对准确率。"""
    summary = {
        "image_count": len(images),
        "average_image_ms": sum(image["amortized_ms"] for image in images) / len(images),
    }
    for mode in MODE_LABELS:
        if mode not in images[0]:
            continue
        pairs = [image[mode] for image in images]
        predictions = [pair[side] for pair in pairs for side in ("input", "rotated")]
        scores = [prediction["confidence"] for prediction in predictions]
        consistent_pairs = sum(pair["consistent"] for pair in pairs)
        confidence_percentiles = np.percentile(scores, [0, 10, 50, 90, 100]).tolist()
        mode_summary = {
            "consistent_pairs": consistent_pairs,
            "consistency_rate": consistent_pairs / len(pairs),
            "confidence": dict(zip(("min", "p10", "median", "p90", "max"), confidence_percentiles)),
            "direction_counts": {
                str(angle): sum(prediction["direction"] == angle for prediction in predictions)
                for angle in (0, 180)
            },
        }
        if known_direction is not None:
            flipped_direction = (known_direction + 180) % 360
            correct_count = sum(
                prediction["direction"] == expected
                for pair in pairs
                for prediction, expected in ((pair["input"], known_direction), (pair["rotated"], flipped_direction))
            )
            mode_summary["absolute_accuracy"] = correct_count / len(predictions)
        summary[mode] = mode_summary
    return summary


def print_summary(label: str, summary: dict) -> None:
    """打印一组图片的评估结果。"""
    image_count = summary["image_count"]
    print(f"{label} · {image_count} 张原图 · 推理均摊 {summary['average_image_ms']:.2f} ms/原图")
    for mode, mode_label in MODE_LABELS.items():
        if mode not in summary:
            continue
        result = summary[mode]
        distribution = result["confidence"]
        print(
            f"  {mode_label}双边一致 {result['consistent_pairs']}/{image_count}（{result['consistency_rate']:.1%}）"
            f" · 置信度 最低 {distribution['min']:.4f} / P10 {distribution['p10']:.4f}"
            f" / 中位 {distribution['median']:.4f} / P90 {distribution['p90']:.4f} / 最高 {distribution['max']:.4f}"
        )
        direction_counts = result["direction_counts"]
        accuracy_text = (
            f" · 绝对准确率 {result['absolute_accuracy']:.1%}" if "absolute_accuracy" in result else ""
        )
        print(f"  {mode_label}预测分布 0° {direction_counts['0']} 次 / 180° {direction_counts['180']} 次{accuracy_text}")


def main() -> int:
    """解析参数，完成评估并按需保存 JSON。"""
    parser = argparse.ArgumentParser(description="验证单行及粘连双行文字裁图的方向分类")
    parser.add_argument("--input", type=Path, required=True, help="已裁好的文字图片或目录，目录会递归读取")
    parser.add_argument("--model-name", default=DEFAULT_MODEL_NAME, help=f"模型名，默认 {DEFAULT_MODEL_NAME}")
    parser.add_argument("--model-dir", type=Path, help="本地推理模型目录，可离线运行")
    parser.add_argument("--device", default="cpu", help="推理设备，默认 cpu，可传 gpu:0")
    parser.add_argument("--batch-size", type=int, default=8, help="每批原图张数，每张生成 2 或 4 个推理输入")
    parser.add_argument("--no-invert", action="store_true", help="关闭反色对照")
    parser.add_argument("--known-direction", type=int, choices=(0, 180), help="本批所有原图的已知方向")
    parser.add_argument(
        "--output", type=Path, nargs="?", const=DEFAULT_OUTPUT_DIRECTORY,
        help="导出 JSON 的目录，省略目录时写入项目 ocr_debug/output",
    )
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("--batch-size 必须大于 0")

    input_path = args.input.expanduser().resolve()
    input_directory, image_paths = collect_image_paths(input_path)
    model_directory = args.model_dir.expanduser().resolve() if args.model_dir is not None else None
    if model_directory is not None and not model_directory.is_dir():
        raise FileNotFoundError(f"本地模型目录不存在：{model_directory}")
    classifier = create_classifier(args.model_name, model_directory, args.device)
    images, batches = evaluate_image_pairs(
        image_paths, input_directory, classifier, args.batch_size, not args.no_invert,
    )

    # 分组沿用输入目录的第一层子目录，逐图保留完整相对路径。
    grouped_images: dict[str, list[dict]] = {}
    for image in images:
        grouped_images.setdefault(image["group"], []).append(image)
    groups = {name: summarize_image_pairs(samples, args.known_direction) for name, samples in grouped_images.items()}
    summary = summarize_image_pairs(images, args.known_direction)

    print(f"模型 {args.model_name} · 设备 {args.device}")
    for image in images:
        batch = batches[image["batch_index"] - 1]
        print(
            f"{image['image']} · {image['width']}×{image['height']}"
            f" · 批次 {batch['batch_index']} 耗时 {batch['elapsed_ms']:.2f} ms"
            f" · 均摊 {image['amortized_ms']:.2f} ms/原图"
        )
        for mode, mode_label in MODE_LABELS.items():
            if mode not in image:
                continue
            pair = image[mode]
            original, rotated = pair["input"], pair["rotated"]
            status = "一致" if pair["consistent"] else "不一致"
            print(
                f"  {mode_label} 原图 {original['direction']}° ({original['confidence']:.4f})"
                f" / 旋转图 {rotated['direction']}° ({rotated['confidence']:.4f}) · {status}"
            )

    inference_ms = sum(batch["elapsed_ms"] for batch in batches)
    print(f"推理共 {len(batches)} 批，耗时 {inference_ms:.2f} ms")
    print_summary("总体", summary)
    for name, group_summary in groups.items():
        if name != "." or len(groups) > 1:
            print_summary(f"分组 {name}", group_summary)

    if args.output is not None:
        output_directory = args.output.expanduser().resolve()
        output_directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        output_path = output_directory / f"textline_orientation_{stamp}.json"
        report = {
            "input_path": str(input_path),
            "model_name": args.model_name,
            "model_dir": str(model_directory) if model_directory is not None else None,
            "device": args.device,
            "known_direction": args.known_direction,
            "include_inverted": not args.no_invert,
            "batch_size": args.batch_size,
            "inference_ms": inference_ms,
            "summary": summary,
            "groups": groups,
            "batches": batches,
            "images": images,
        }
        with output_path.open("x", encoding="utf-8") as output:
            json.dump(report, output, ensure_ascii=False, indent=2, allow_nan=False)
        print(f"报告已保存到 {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
