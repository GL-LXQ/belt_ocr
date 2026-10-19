"""运行独立的 OCR 全流程调试工具。"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import sys
from pathlib import Path
from time import perf_counter
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

# 修改这里的图片路径，不带 --input 参数运行时使用此路径。  uv run python ocr_debug/debug_ocr_image.py
DEFAULT_INPUT_PATH = Path(
    r"D:\develop\my-projects\belt_ocr\images\scene\Image_20261017150708103.bmp"
)

# 从脚本位置确定项目根目录，保证从任意工作目录启动都能导入项目代码。
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.ocr_pipeline.image_filters import (
    CLUSTER_WINDOW_HEIGHT,
    CLUSTER_WINDOW_WIDTH,
    EdgeFilterResult,
    MIN_CLUSTER_COMPONENT_COUNT,
    NoTextFilterResult,
    analyze_edge_text,
    analyze_no_text_frame,
)
from src.ocr_pipeline.config import load_config
from src.ocr_pipeline.ocr_engine import BeltOCREngine
from src.ocr_pipeline.image_preprocess import prepare_roi
from src.ocr_pipeline.types import OCRLine


SUPPORTED_SUFFIXES = {".bmp", ".png", ".jpg", ".jpeg", ".tif", ".tiff"}
logger = logging.getLogger("ocr_debug")


def read_image(image_path: Path) -> np.ndarray:
    """使用支持 Windows 中文路径的方式读取原始图片。

    Args:
        image_path: 待读取的图片路径。

    Returns:
        返回示例：
            np.zeros((720, 1280), dtype=np.uint8)  # 保留原始通道和像素类型的图片数组

    Raises:
        ValueError: 图片文件无法被 OpenCV 解码时抛出。
    """
    # 先读取原始字节，再交给 OpenCV 解码，避免 cv2.imread 的中文路径问题。
    encoded = np.fromfile(str(image_path), dtype=np.uint8)
    image = cv2.imdecode(encoded, cv2.IMREAD_UNCHANGED)
    if image is None:
        raise ValueError(f"OpenCV 无法读取图片: {image_path}")
    return image


def write_image(image_path: Path, image: np.ndarray) -> None:
    """将图片写入支持 Windows 中文路径的目标文件。

    Args:
        image_path: 图片输出路径。
        image: 待保存的图片数组。

    Returns:
        None  # 图片已写入目标路径

    Raises:
        ValueError: 图片编码失败时抛出。
    """
    # 按目标后缀编码后使用原始字节写入，保证中文输出路径可用。
    suffix = image_path.suffix.lower() or ".png"
    success, encoded = cv2.imencode(suffix, image)
    if not success:
        raise ValueError(f"图片编码失败: {image_path}")
    image_path.parent.mkdir(parents=True, exist_ok=True)
    encoded.tofile(str(image_path))


def image_statistics(image: np.ndarray) -> dict[str, Any]:
    """计算图片尺寸、通道、像素类型和灰度统计数据。

    Args:
        image: 待统计的图片数组。

    Returns:
        返回示例：
            {
                "width": 1280,  # 图片宽度
                "height": 720,  # 图片高度
                "channels": 1,  # 通道数量
                "dtype": "uint8",  # 像素类型
                "min_gray": 0.0,  # 最小灰度
                "max_gray": 255.0,  # 最大灰度
                "mean_gray": 128.0,  # 平均灰度
                "std_gray": 20.0,  # 灰度标准差
            }
    """
    # 将统计对象统一为灰度图，保持原图数据本身不被修改。
    if image.ndim == 2:
        gray = image
        channels = 1
    else:
        gray = cv2.cvtColor(image, cv2.COLOR_BGRA2GRAY if image.shape[2] == 4 else cv2.COLOR_BGR2GRAY)
        channels = int(image.shape[2])

    # 记录尺寸和基础灰度分布，空数组由读取流程提前拒绝。
    return {
        "width": int(image.shape[1]),
        "height": int(image.shape[0]),
        "channels": channels,
        "dtype": str(image.dtype),
        "min_gray": float(np.min(gray)),
        "max_gray": float(np.max(gray)),
        "mean_gray": float(np.mean(gray)),
        "std_gray": float(np.std(gray)),
    }


def json_parameters(value: Any) -> dict[str, Any]:
    """将预处理步骤配置转换为 JSON 参数字典。

    Args:
        value: Pydantic 步骤配置对象。

    Returns:
        返回示例：
            {"type": "tophat", "enabled": True, "kernel_size": 21}  # 步骤参数
    """
    return value.model_dump(mode="json", exclude_none=True)


def create_engine(
    config_path: Path | None = None,
    backend: Any | None = None,
) -> BeltOCREngine:
    """加载现有 OCR 配置并创建可复用的 OCR 引擎。

    Args:
        config_path: 可选统一配置文件路径，默认使用 config/config.yaml。
        backend: 可选 OCR 后端替身，测试时用于避免加载真实模型。

    Returns:
        返回示例：
            BeltOCREngine(...)  # 已加载配置且可处理多张图片的引擎
    """
    # 配置路径固定从项目根目录解析，避免受到当前工作目录影响。
    configured_directory = Path(os.environ.get("BELTVISION_CONFIG_DIR", PROJECT_ROOT / "config"))
    path = config_path or configured_directory / "config.yaml"
    config = load_config(path)
    return BeltOCREngine(config, backend=backend)


def collect_input_paths(input_path: Path) -> list[Path]:
    """将单张图片或当前目录图片转换为稳定排序的路径列表。

    Args:
        input_path: 单张图片路径或图片文件夹路径。

    Returns:
        返回示例：
            [Path("/images/a.bmp"), Path("/images/b.png")]  # 按文件名排序的图片路径

    Raises:
        FileNotFoundError: 输入路径不存在时抛出。
        ValueError: 输入文件后缀不受支持或目录中没有图片时抛出。
    """
    # 检查输入路径并区分单张图片和当前目录模式。
    input_path = input_path.expanduser().resolve()
    if not input_path.exists():
        raise FileNotFoundError(f"输入路径不存在: {input_path}")
    if input_path.is_file():
        if input_path.suffix.lower() not in SUPPORTED_SUFFIXES:
            raise ValueError(f"不支持的图片格式: {input_path.suffix}")
        return [input_path]
    if not input_path.is_dir():
        raise ValueError(f"输入路径不是文件或文件夹: {input_path}")

    # 只读取当前目录并按文件名排序，不递归子目录。
    paths = [
        path for path in input_path.iterdir()
        if path.is_file() and path.suffix.lower() in SUPPORTED_SUFFIXES
    ]
    paths.sort(key=lambda path: path.name.casefold())
    if not paths:
        raise ValueError(f"文件夹中没有支持的图片: {input_path}")
    return paths


def safe_output_name(name: str) -> str:
    """清理输入文件名以便作为 Windows 输出目录名称。

    Args:
        name: 输入文件名主干。

    Returns:
        返回示例：
            "sample_image"  # 可用于目录名称的文件名主干
    """
    # 保留中文和常见字符，只替换 Windows 文件名中的控制字符。
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return cleaned or "image"


def build_belt_range(engine: BeltOCREngine, image: np.ndarray) -> tuple[int, int]:
    """按正式业务规则计算边缘筛选的检测行范围。

    Args:
        engine: 已加载 OCR 配置的引擎。
        image: 原始图片数组。

    Returns:
        返回示例：
            (380, 604)  # 实际传给边缘筛选的行范围
    """
    # 正式业务从 ROI 配置得到皮带行范围，范围无效时回退为整幅图片。
    roi = engine.config.roi
    belt_y = (roi.y, roi.y + roi.h) if roi.enabled else None
    if belt_y is None or not 0 <= belt_y[0] < belt_y[1] <= image.shape[0]:
        return (0, int(image.shape[0]))
    return belt_y


def flatten_result_lines(blocks: list[dict]) -> list[dict]:
    """将现有 OCR 分组结果展开为文字行列表。

    Args:
        blocks: OCR 引擎完成后处理的文字块列表。

    Returns:
        返回示例：
            [{"text": "ABC", "confidence": 0.9, "bbox": [1, 2, 30, 12]}]  # 文字行
    """
    # 保留引擎后处理后的文字、置信度和原图坐标。
    return [line for block in blocks for line in block.get("lines", [])]


def predict_single_image(engine: BeltOCREngine, image: np.ndarray) -> list[OCRLine]:
    """通过正式批量入口识别一张已经准备好的图片。

    Args:
        engine: 已初始化且带有 OCR 后端的引擎。
        image: 实际交给 OCR 的 BGR 图片数组。

    Returns:
        返回示例：
            [OCRLine("ABC", [1, 2, 30, 12], 0.95)]  # 后端返回的原始文字行

    Raises:
        RuntimeError: 后端缺少批量预测接口或返回数量不一致时抛出。
    """
    # 调试工具按正式 Worker 的批量入口传入单张图片列表。
    predict_batch = getattr(engine.backend, "predict_batch", None)
    if not callable(predict_batch):
        raise RuntimeError("OCR 后端缺少 predict_batch 接口")
    results = list(predict_batch([image]))
    if len(results) != 1:
        raise RuntimeError(f"OCR 后端返回图片数量不一致: {len(results)}")
    return list(results[0])


def clear_result_directory(output_directory: Path) -> None:
    """清理当前图片结果目录中的旧调试文件。

    Args:
        output_directory: 当前图片的调试结果目录。

    Returns:
        None  # 旧结果已清理
    """
    # 当前目录只用于保存一张图片的调试结果，清除其中所有旧文件和子目录。
    if not output_directory.exists():
        return
    for child in output_directory.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        elif child.is_file() or child.is_symlink():
            child.unlink()


def clear_previous_outputs(output_directory: Path) -> None:
    """清理输出根目录中本工具生成的旧图片目录和汇总文件。

    Args:
        output_directory: 调试结果根目录。

    Returns:
        None  # 旧的工具结果已清理
    """
    # 只删除标准图片结果目录，保留其他用户文件。
    if not output_directory.exists():
        return
    for child in output_directory.iterdir():
        is_result_directory = (
            child.is_dir()
            and not child.is_symlink()
            and re.fullmatch(r"image_\d+_.+", child.name) is not None
        )
        if is_result_directory:
            shutil.rmtree(child)
    summary_path = output_directory / "summary.json"
    if summary_path.is_file():
        summary_path.unlink()


def draw_ocr_result(image: np.ndarray, lines: list[dict], output_path: Path) -> None:
    """在原始图片上绘制 OCR 文字框、文字和置信度。

    Args:
        image: 原始图片数组。
        lines: 已还原到原图坐标的 OCR 文字行。
        output_path: 标注图片输出路径。

    Returns:
        None  # OCR 标注图片已写入输出路径
    """
    # 将原始灰度或带透明通道图片转换为可绘制的 BGR 副本。
    if image.ndim == 2:
        canvas = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
    elif image.shape[2] == 4:
        canvas = cv2.cvtColor(image, cv2.COLOR_BGRA2BGR)
    else:
        canvas = image.copy()

    # 优先使用 Windows 中文字体，保证中文识别结果可以显示在标注图上。
    font = None
    for font_path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/simsun.ttc")):
        if font_path.is_file():
            font = ImageFont.truetype(str(font_path), 18)
            break

    # 按原图坐标绘制每条识别文字，超出边界的框只在绘制时限制。
    height, width = canvas.shape[:2]
    if font is not None:
        # 使用 Pillow 绘制中文文字，再转换回 OpenCV 的 BGR 格式。
        pil_image = Image.fromarray(cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB))
        draw = ImageDraw.Draw(pil_image)
        for line in lines:
            x1, y1, x2, y2 = [int(value) for value in line["bbox"]]
            x1, x2 = max(0, min(width - 1, x1)), max(0, min(width - 1, x2))
            y1, y2 = max(0, min(height - 1, y1)), max(0, min(height - 1, y2))
            label = f'{line["text"]} ({float(line["confidence"]):.3f})'
            draw.rectangle((x1, y1, x2, y2), outline=(255, 0, 0), width=2)
            draw.text((x1, max(0, y1 - 22)), label, fill=(255, 0, 0), font=font)
        canvas = cv2.cvtColor(np.asarray(pil_image), cv2.COLOR_RGB2BGR)
    else:
        # 没有系统字体时仍绘制框和 ASCII 标签，保留位置核对能力。
        for line in lines:
            x1, y1, x2, y2 = [int(value) for value in line["bbox"]]
            x1, x2 = max(0, min(width - 1, x1)), max(0, min(width - 1, x2))
            y1, y2 = max(0, min(height - 1, y1)), max(0, min(height - 1, y2))
            cv2.rectangle(canvas, (x1, y1), (x2, y2), (0, 0, 255), 2)
            label = f'{line["text"]} ({float(line["confidence"]):.3f})'
            cv2.putText(canvas, label, (x1, max(15, y1 - 5)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 255), 1)
    write_image(output_path, canvas)


def save_step(
    steps: list[dict],
    image: np.ndarray | None,
    output_directory: Path,
    *,
    index: int,
    file_index: int | None = None,
    name: str,
    parameters: dict[str, Any],
    elapsed_ms: float,
    result: dict[str, Any] | None = None,
) -> None:
    """保存一个流程步骤的图片和 JSON 元数据。

    Args:
        steps: 当前图片的步骤列表，会被原地追加。
        image: 步骤输出图片；没有图片的步骤传 None。
        output_directory: 当前图片结果目录。
        index: 流程步骤序号。
        file_index: 图片文件序号；未指定时使用流程步骤序号。
        name: 流程步骤名称。
        parameters: 实际使用的步骤参数。
        elapsed_ms: 步骤耗时毫秒数。
        result: 可选的步骤结果明细。

    Returns:
        None  # 步骤图片和元数据已追加
    """
    # 图片步骤按执行顺序编号，重复的算法名称也不会覆盖文件。
    image_name = None
    file_index = index if file_index is None else file_index
    step_data: dict[str, Any] = {
        "index": index,
        "name": name,
        "image": image_name,
        "parameters": parameters,
        "elapsed_ms": float(elapsed_ms),
    }
    if image is not None:
        image_name = f"{file_index:02d}_{name}.png"
        write_image(output_directory / image_name, image)
        step_data["image"] = image_name
        step_data.update(image_statistics(image))
    if result is not None:
        step_data["result"] = result
    steps.append(step_data)
    logger.debug(
        "%s | 步骤=%s | 参数=%s | 结果=%s | 步骤耗时%.3fms%s",
        output_directory.name,
        name,
        parameters,
        result,
        elapsed_ms,
        "（含过滤标记图片保存）" if name == "edge_filter" else "",
    )


def debug_single_image(
    image_path: Path,
    engine: BeltOCREngine,
    output_directory: Path,
    image_index: int,
    *,
    defer_ocr: bool = False,
) -> dict[str, Any]:
    """执行单张图片的完整调试流程并保存 result.json。

    Args:
        image_path: 待处理图片路径。
        engine: 已初始化且可复用的 OCR 引擎。
        output_directory: 当前图片的结果目录。
        image_index: 当前图片在输入列表中的稳定序号。
        defer_ocr: 是否只完成预处理并把 OCR 留给批量阶段。

    Returns:
        返回示例：
            {
                "success": True,  # 是否处理成功
                "result_directory": "image_001_sample",  # 结果目录
                "excluded": False,  # 正式边缘筛选是否会淘汰
                "error": None,  # 失败时的错误信息
            }
    """
    started_at = perf_counter()
    output_directory.mkdir(parents=True, exist_ok=True)
    clear_result_directory(output_directory)
    result: dict[str, Any] = {
        "input": {"path": image_path.as_posix()},
        "steps": [],
        "ocr": {"executed": False, "lines": [], "blocks": []},
    }
    excluded = False
    error_message = None
    failure_stage = "读取图片"

    try:
        # 读取并保存原始图片，同时记录原始像素统计。
        image = read_image(image_path)
        original_statistics = image_statistics(image)
        result["input"].update(original_statistics)
        write_image(output_directory / "00_original.png", image)
        result["steps"].append({
            "index": 0,
            "name": "original",
            "image": "00_original.png",
            "parameters": {},
            **original_statistics,
            "elapsed_ms": 0.0,
        })

        # 先按统一规则准备 ROI。
        failure_stage = "ROI裁剪"
        prepare_started_at = perf_counter()
        prepared_roi = prepare_roi(image, engine.config.roi)
        roi_image = prepared_roi.image
        prepare_elapsed_ms = (perf_counter() - prepare_started_at) * 1000
        save_step(
            result["steps"],
            roi_image,
            output_directory,
            index=1,
            file_index=1,
            name="roi",
            parameters={
                "enabled": engine.config.roi.enabled,
                "configured": {
                    "x": engine.config.roi.x,
                    "y": engine.config.roi.y,
                    "w": engine.config.roi.w,
                    "h": engine.config.roi.h,
                },
                "actual": {
                    "x": prepared_roi.off_x,
                    "y": prepared_roi.off_y,
                    "width": int(roi_image.shape[1]),
                    "height": int(roi_image.shape[0]),
                },
                "output_scale_x": prepared_roi.output_scale_x,
                "output_scale_y": prepared_roi.output_scale_y,
            },
            elapsed_ms=prepare_elapsed_ms,
        )

        # 初始化调试步骤和阶段图片的连续编号。
        next_step_index = 1
        stage_file_index = 1

        # 分析原始 ROI 中的疑似文字连通域。
        failure_stage = "无字帧过滤"
        no_text_started_at = perf_counter()
        no_text_result: NoTextFilterResult = analyze_no_text_frame(roi_image)
        no_text_elapsed_ms = (perf_counter() - no_text_started_at) * 1000

        # 在原始 ROI 副本上绘制红色连通域框。
        no_text_debug_image = (
            cv2.cvtColor(roi_image, cv2.COLOR_GRAY2BGR)
            if roi_image.ndim == 2
            else roi_image.copy()
        )
        for box_x, box_y, box_width, box_height in no_text_result.boxes:
            cv2.rectangle(
                no_text_debug_image,
                (box_x, box_y),
                (box_x + box_width - 1, box_y + box_height - 1),
                (0, 0, 255),
                2,
            )

        # 绘制数量最多的连通域聚集窗口。
        if no_text_result.cluster_window is not None:
            window_x, window_y, window_width, window_height = (
                no_text_result.cluster_window
            )
            cv2.rectangle(
                no_text_debug_image,
                (window_x, window_y),
                (window_x + window_width - 1, window_y + window_height - 1),
                (0, 255, 0),
                2,
            )

        # 保存无字帧调试图片及真实检测统计。
        next_step_index += 1
        stage_file_index += 1
        save_step(
            result["steps"],
            no_text_debug_image,
            output_directory,
            index=next_step_index,
            file_index=stage_file_index,
            name="no_text_filter",
            parameters={
                "min_cluster_component_count": MIN_CLUSTER_COMPONENT_COUNT,
                "cluster_window_width": CLUSTER_WINDOW_WIDTH,
                "cluster_window_height": CLUSTER_WINDOW_HEIGHT,
            },
            elapsed_ms=no_text_elapsed_ms,
            result={
                "implemented": True,
                **no_text_result.to_dict(),
            },
        )

        # 分析原始 ROI 的左右边缘并生成调试图片。
        failure_stage = "边缘文字过滤"
        edge_started_at = perf_counter()
        next_step_index += 1
        stage_file_index += 1
        edge_debug_path = output_directory / f"{stage_file_index:02d}_edge_filter.png"
        edge_result: EdgeFilterResult = analyze_edge_text(roi_image, debug_path=edge_debug_path)
        edge_elapsed_ms = (perf_counter() - edge_started_at) * 1000
        excluded = no_text_result.excluded or edge_result.excluded

        # 保存边缘过滤步骤及真实检测结果。
        if edge_debug_path.is_file():
            edge_image = cv2.imdecode(
                np.fromfile(str(edge_debug_path), dtype=np.uint8),
                cv2.IMREAD_UNCHANGED,
            )
        else:
            edge_image = roi_image.copy()
            write_image(edge_debug_path, edge_image)
        save_step(
            result["steps"],
            edge_image,
            output_directory,
            index=next_step_index,
            file_index=stage_file_index,
            name="edge_filter",
            parameters={
                "edge_ratio": edge_result.edge_ratio,
                "belt_y": list(edge_result.belt_y),
                "edge_width": edge_result.edge_width,
                "sigma": edge_result.sigma,
                "min_height": edge_result.min_height,
                "min_area": edge_result.min_area,
                "halo": edge_result.halo,
                "contrast_threshold": edge_result.contrast_threshold,
            },
            elapsed_ms=edge_elapsed_ms,
            result=edge_result.to_dict(),
        )

        def save_preprocess(step_index, step, stage_image, elapsed_ms):
            """保存一个预处理阶段及其真实耗时。

            Args:
                step_index: 配置中的步骤序号。
                step: 当前预处理步骤配置。
                stage_image: 当前步骤输出图片。
                elapsed_ms: 当前步骤耗时。

            Returns:
                None  # 预处理步骤已写入结果列表
            """
            nonlocal next_step_index, stage_file_index
            next_step_index += 1
            stage_file_index += 1
            save_step(
                result["steps"],
                stage_image,
                output_directory,
                index=next_step_index,
                file_index=stage_file_index,
                name=step.type,
                parameters=json_parameters(step),
                elapsed_ms=elapsed_ms,
            )

        # 两道过滤完成后继续增强所有调试图片并保存增强阶段。
        failure_stage = "图像增强"
        processed = engine.preprocessor.process(
            roi_image,
            stage_callback=save_preprocess,
        )
        enhanced_image = processed.image

        # 保存增强前 ROI 尺寸和完整坐标还原信息。
        metadata = {
            "roi_width": int(roi_image.shape[1]),
            "roi_height": int(roi_image.shape[0]),
            "off_x": prepared_roi.off_x,
            "off_y": prepared_roi.off_y,
            "scale_x": processed.scale_x,
            "scale_y": processed.scale_y,
            "output_scale_x": prepared_roi.output_scale_x,
            "output_scale_y": prepared_roi.output_scale_y,
            "source_path": None,
        }
        result["prepare"] = {
            "elapsed_ms": prepare_elapsed_ms,
            "metadata": metadata,
        }

        # 保存即将传给后端的实际图片，调试路径继续执行 OCR 便于观察效果。
        failure_stage = "模型输入保存"
        model_input = enhanced_image
        write_image(output_directory / "model_input.png", model_input)
        result["model_input"] = {
            "image": "model_input.png",
            **image_statistics(model_input),
        }

        if defer_ocr:
            result["_ocr_context"] = {
                "image": image,
                "model_input": model_input,
                "metadata": metadata,
            }
            logger.debug("图片%03d预处理完成，等待批量 OCR", image_index)
        else:
            failure_stage = "OCR"
            ocr_started_at = perf_counter()
            with engine._lock:
                raw_lines = predict_single_image(engine, model_input)
            ocr_result = engine._build_result(raw_lines, metadata)
            ocr_elapsed_ms = (perf_counter() - ocr_started_at) * 1000
            lines = flatten_result_lines(ocr_result["blocks"])
            draw_ocr_result(image, lines, output_directory / "ocr_result.png")
            result["ocr"] = {
                "executed": True,
                "elapsed_ms": ocr_elapsed_ms,
                "model_input": "model_input.png",
                "result_image": "ocr_result.png",
                "raw_lines": [
                    {
                        "text": line.text,
                        "confidence": float(line.confidence),
                        "bbox": list(line.bbox),
                    }
                    for line in raw_lines
                ],
                "lines": lines,
                "blocks": ocr_result["blocks"],
                "line_count": len(lines),
            }
    except Exception as error:
        # 保存已经完成的步骤和错误信息，单张失败不会阻断文件夹处理。
        error_message = f"{type(error).__name__}: {error}"
        result["error"] = error_message
        result["failure_stage"] = failure_stage

    result["no_text_filter"] = (
        {"implemented": True, **no_text_result.to_dict()}
        if "no_text_result" in locals()
        else {"implemented": True, "excluded": False}
    )
    result["edge_filter"] = {"excluded": edge_result.excluded if "edge_result" in locals() else False}
    excluded = result["no_text_filter"]["excluded"] or result["edge_filter"]["excluded"]
    result["excluded"] = excluded
    result["status"] = "failed" if error_message else "prepared"
    result["elapsed_ms"] = (perf_counter() - started_at) * 1000
    ocr_context = result.pop("_ocr_context", None)
    (output_directory / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    return {
        "success": error_message is None,
        "status": result["status"],
        "failure_stage": result.get("failure_stage"),
        "result_directory": output_directory.name,
        "excluded": excluded,
        "no_text_excluded": bool(result["no_text_filter"].get("excluded", False)),
        "edge_excluded": bool(result["edge_filter"].get("excluded", False)),
        "error": error_message,
        "elapsed_ms": result["elapsed_ms"],
        "image_index": image_index,
        "_result_data": result,
        "_ocr_context": ocr_context,
    }


def save_batch_results(items, batch_results, raw_results, record, output_directory):
    """保存当前批次每张图片的识别结果和标记图片。

    Args:
        items: 当前批次的图片记录。
        batch_results: 引擎整理后的结果。
        raw_results: 后端原始识别行。
        record: 当前批次的编号、类别和耗时。
        output_directory: 本次运行输出目录。

    Returns:
        None  # 图片结果已保存，保存耗时已写入批次记录
    """
    save_started_at = perf_counter()
    for item, batch_result, raw_lines in zip(items, batch_results, raw_results):
        # 保存原图坐标结果和模型输入坐标结果。
        result = item["_result_data"]
        lines = flatten_result_lines(batch_result["blocks"])
        directory = output_directory / item["result_directory"]
        result["ocr"] = {
            "executed": True,
            "status": "success",
            "elapsed_ms": None,
            "batch_elapsed_ms": record["elapsed_ms"],
            "batch_number": record["batch_number"],
            "batch_kind": record["kind"],
            "model_input": "model_input.png",
            "result_image": "ocr_result.png",
            "raw_lines": [
                {
                    "text": line.text,
                    "confidence": float(line.confidence),
                    "bbox": list(line.bbox),
                }
                for line in raw_lines
            ],
            "lines": lines,
            "blocks": batch_result["blocks"],
            "line_count": len(lines),
        }
        # 保存失败只影响当前图片，保留已经返回的识别内容。
        try:
            draw_ocr_result(item["_ocr_context"]["image"], lines, directory / "ocr_result.png")
            item["status"] = result["status"] = "success"
        except Exception as error:
            item["success"] = False
            item["status"] = result["status"] = "failed"
            item["failure_stage"] = result["failure_stage"] = "OCR结果保存"
            item["error"] = result["error"] = f"{type(error).__name__}: {error}"
            logger.exception("图片%03d | OCR结果保存失败", item["image_index"])
        (directory / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

        # 按输入顺序显示文字，并在详细日志中保留完整精度和坐标。
        logger.info(
            "图片%03d：%s", item["image_index"],
            "、".join(f'{line["text"]} ({line["confidence"]:.2f})' for line in lines) or "未识别到文字",
        )
        logger.debug("图片%03d | OCR实际结果=%s", item["image_index"], result["ocr"])
    record["result_save_elapsed_ms"] = (perf_counter() - save_started_at) * 1000
    logger.debug("Batch结果保存耗时%.3fms（不计入Batch处理耗时）", record["result_save_elapsed_ms"])


def execute_debug_batches(items, batch_kind, engine, output_directory, batch_records):
    """逐批识别当前类别图片，失败后停止该类别后续批次。

    Args:
        items: 按原始顺序排列的已准备图片。
        batch_kind: 正式或仅调试类别。
        engine: 项目现有批量引擎。
        output_directory: 结果根目录。
        batch_records: 本次运行批次记录列表，原地追加。

    Returns:
        None  # 图片状态和批次记录已更新
    """
    batch_size = engine.config.ocr.image_batch_size
    stop_reason = None
    for start_index in range(0, len(items), batch_size):
        # 当前编号独立于引擎内部的单次调用编号。
        batch_items = items[start_index:start_index + batch_size]
        batch_number = start_index // batch_size + 1
        record = {
            "kind": batch_kind,
            "batch_number": batch_number,
            "image_indices": [item["image_index"] for item in batch_items],
            "image_count": len(batch_items),
            "status": "not_executed",
            "elapsed_ms": None,
            "error": None,
        }
        batch_records.append(record)
        if stop_reason is None:
            # 只在实际调用前输出当前批次开始日志。
            prepared = [(item["_ocr_context"]["model_input"], item["_ocr_context"]["metadata"]) for item in batch_items]
            logger.info(
                "[%s Batch %02d] 开始识别 | 输入%d张 | 图片%s",
                batch_kind, batch_number, len(batch_items), record["image_indices"],
            )
            raw_results = []

            def collect_raw_results(local_number, local_start, results, elapsed_ms, raw_lines):
                """接收引擎本次执行已经生成的原始行。

                Args:
                    local_number: 引擎内部批次编号。
                    local_start: 引擎内部输入起点。
                    results: 引擎整理后的结果。
                    elapsed_ms: 引擎内部耗时。
                    raw_lines: 每张图片的原始行。

                Returns:
                    None  # 原始行已保留，不重复执行识别
                """
                raw_results.extend(raw_lines)

            # 计时包含尺寸补齐和结果整理，不包含调试图片保存。
            batch_started_at = perf_counter()
            try:
                batch_results = engine.process_preprocessed_images(prepared, batch_callback=collect_raw_results)
            except Exception as error:
                record["elapsed_ms"] = (perf_counter() - batch_started_at) * 1000
                record["status"] = "failed"
                record["error"] = f"{type(error).__name__}: {error}"
                stop_reason = f"Batch {batch_number:02d} 失败：{record['error']}"
                logger.exception(
                    "[%s Batch %02d] 识别失败 | 图片%s | Batch处理耗时%.3fms",
                    batch_kind, batch_number, record["image_indices"], record["elapsed_ms"],
                )
            else:
                record["elapsed_ms"] = (perf_counter() - batch_started_at) * 1000
                record["status"] = "success"
                logger.info(
                    "[%s Batch %02d] 识别完成 | Batch处理耗时%.3fms | 共识别%d行",
                    batch_kind, batch_number, record["elapsed_ms"],
                    sum(len(flatten_result_lines(result["blocks"])) for result in batch_results),
                )
                save_batch_results(batch_items, batch_results, raw_results, record, output_directory)
                continue

        # 失败和未执行分别落盘，不触碰此前成功批次。
        record["error"] = record["error"] or stop_reason
        logger.info("[%s Batch %02d] 状态=%s | %s", batch_kind, batch_number, record["status"], record["error"])
        for item in batch_items:
            result = item["_result_data"]
            item["success"] = False
            item["status"] = result["status"] = record["status"]
            item["error"] = result["error"] = record["error"]
            item["failure_stage"] = result["failure_stage"] = "OCR" if record["status"] == "failed" else None
            result["ocr"].update({
                "executed": record["status"] == "failed",
                "status": record["status"],
                "batch_number": batch_number,
                "batch_kind": batch_kind,
                "batch_elapsed_ms": record["elapsed_ms"],
            })
            (output_directory / item["result_directory"] / "result.json").write_text(
                json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8",
            )


def run_debug(
    input_path: str | Path,
    output_root: str | Path | None = None,
    *,
    engine: BeltOCREngine | None = None,
    verbose: bool = False,
) -> dict[str, Any]:
    """处理单张图片或图片文件夹并生成调试汇总。

    Args:
        input_path: 单张图片路径或图片文件夹路径。
        output_root: 结果根目录，默认使用 ocr_debug/output。
        engine: 可选已初始化引擎，未传入时只创建一次并复用。
        verbose: 是否输出并保存详细 DEBUG 日志。

    Returns:
        返回示例：
            {
                "total": 1,  # 输入图片总数
                "success": 1,  # 成功数量
                "failed": 0,  # 失败数量
                "excluded": 0,  # 边缘筛选淘汰数量
                "elapsed_ms": 10.0,  # 总耗时
                "images": [],  # 每张图片处理结果
            }
    """
    # 先稳定收集输入图片，再初始化一次模型供所有图片复用。
    input_path = Path(input_path)
    paths = collect_input_paths(input_path)
    engine = engine or create_engine()
    output_directory = Path(output_root) if output_root is not None else Path(__file__).resolve().parent / "output"
    output_directory.mkdir(parents=True, exist_ok=True)
    clear_previous_outputs(output_directory)

    # 每次运行重新建立文件处理器，避免重复注册导致日志重复输出。
    log_path = output_directory / "debug.log"
    for handler in logger.handlers[:]:
        handler.close()
        logger.removeHandler(handler)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.addHandler(console_handler)
    file_handler = logging.FileHandler(log_path, mode="w", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    logger.addHandler(file_handler)

    # 逐张生成独立目录，序号避免不同后缀的同名文件相互覆盖。
    started_at = perf_counter()
    image_results = []
    for image_index, path in enumerate(paths, start=1):
        directory_name = f"image_{image_index:03d}_{safe_output_name(path.stem)}"
        item = debug_single_image(
            path,
            engine,
            output_directory / directory_name,
            image_index,
            defer_ocr=True,
        )
        image_results.append(item)
        if not item["success"]:
            logger.error(
                "[%03d/%03d] %s | 图片处理失败：%s | 原因：%s | 未进入OCR",
                image_index, len(paths), path.name, item["failure_stage"], item["error"],
            )
            continue
        steps = item["_result_data"].get("steps", [])
        roi_step = next((step for step in steps if step["name"] == "roi"), {})
        no_text_step = next((step for step in steps if step["name"] == "no_text_filter"), {})
        edge_step = next((step for step in steps if step["name"] == "edge_filter"), {})
        preprocess_elapsed = sum(
            step.get("elapsed_ms", 0.0)
            for step in steps
            if step["name"] not in {"original", "roi", "no_text_filter", "edge_filter"}
        )
        logger.info(
            "[%03d/%03d] %s | ROI %sx%s %.1fms | 无字%s | 边缘%s | 增强%.1fms | %s",
            image_index,
            len(paths),
            path.name,
            roi_step.get("width", 0),
            roi_step.get("height", 0),
            roi_step.get("elapsed_ms", 0.0),
            "淘汰" if item["no_text_excluded"] else "通过",
            "仅诊断" if item["no_text_excluded"] else ("淘汰" if item["edge_excluded"] else "通过"),
            preprocess_elapsed,
            "正式流程不进入OCR" if item["excluded"] else "等待OCR",
        )
    formal_items = [item for item in image_results if item["success"] and not item["excluded"]]
    diagnostic_items = [item for item in image_results if item["success"] and item["excluded"]]
    batch_records: list[dict[str, Any]] = []

    execute_debug_batches(formal_items, "正式", engine, output_directory, batch_records)
    execute_debug_batches(diagnostic_items, "仅调试", engine, output_directory, batch_records)
    formal_records = [record for record in batch_records if record["kind"] == "正式"]
    diagnostic_records = [record for record in batch_records if record["kind"] == "仅调试"]

    # 汇总成功、失败、淘汰数量，并在文件夹模式保存 summary.json。
    public_image_results = [
        {key: value for key, value in item.items() if not key.startswith("_")}
        for item in image_results
    ]
    summary = {
        "total": len(paths),
        "success": sum(item["success"] for item in image_results),
        "failed": sum(item["status"] == "failed" for item in image_results),
        "not_executed": sum(item["status"] == "not_executed" for item in image_results),
        "excluded": sum(item["excluded"] for item in image_results),
        "no_text_excluded_count": sum(item["no_text_excluded"] for item in image_results),
        "edge_excluded_count": sum(item["edge_excluded"] and not item["no_text_excluded"] for item in image_results),
        "elapsed_ms": (perf_counter() - started_at) * 1000,
        "images": public_image_results,
        "formal_qualified_count": len(formal_items),
        "formal_ocr_batch_count": sum(record["status"] == "success" for record in formal_records),
        "formal_failed_batch_count": sum(record["status"] == "failed" for record in formal_records),
        "formal_not_executed_batch_count": sum(record["status"] == "not_executed" for record in formal_records),
        "formal_ocr_input_count": sum(
            record["image_count"] for record in formal_records if record["status"] != "not_executed"
        ),
        "formal_ocr_elapsed_ms": sum(record["elapsed_ms"] or 0 for record in formal_records),
        "formal_ocr_line_count": sum(
            item["_result_data"].get("ocr", {}).get("line_count", 0) for item in formal_items
        ),
        "diagnostic_image_count": len(diagnostic_items),
        "diagnostic_ocr_batch_count": sum(record["status"] == "success" for record in diagnostic_records),
        "diagnostic_failed_batch_count": sum(record["status"] == "failed" for record in diagnostic_records),
        "diagnostic_not_executed_batch_count": sum(
            record["status"] == "not_executed" for record in diagnostic_records
        ),
        "batches": batch_records,
        "debug_log": log_path.name,
    }
    summary.update({
        "total_images": summary["total"],
        "success_count": summary["success"],
        "succeeded_count": summary["success"],
        "failed_count": summary["failed"],
        "excluded_count": summary["excluded"],
        "total_elapsed_ms": summary["elapsed_ms"],
    })
    (output_directory / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    for handler in logger.handlers[:]:
        handler.close()
        logger.removeHandler(handler)
    return summary


def main() -> int:
    """解析命令行参数并运行 OCR 调试流程。

    Args:
        无外部参数，命令行参数由 argparse 从 sys.argv 读取。

    Returns:
        返回示例：
            0  # 所有图片处理成功
            1  # 至少一张图片处理失败
    """
    # 读取命令行参数，未指定输入时使用顶部配置的图片路径。
    parser = argparse.ArgumentParser(description="运行独立 OCR 全流程调试工具")
    parser.add_argument(
        "--input",
        default=DEFAULT_INPUT_PATH,
        help="单张图片或图片文件夹路径，默认使用脚本顶部的 DEFAULT_INPUT_PATH",
    )
    parser.add_argument("--verbose", action="store_true", help="输出 DEBUG 级别现场调试日志")
    args = parser.parse_args()

    # 执行 OCR 调试并输出汇总结果。
    summary = run_debug(args.input, verbose=args.verbose)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 1 if summary["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())

