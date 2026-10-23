"""运行独立的 OCR 全流程调试工具。"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import shutil
import sys
import tempfile
from copy import copy, deepcopy
from numbers import Real
from pathlib import Path
from time import perf_counter
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

# 修改这里的图片路径，不带 --input 参数运行时使用此路径。  uv run python ocr_debug/debug_ocr_image.py
DEFAULT_INPUT_PATH = Path(
    # r"D:\develop\my-projects\belt_ocr\images\miss4_rotated_180\1.bmp"
    # r"D:\develop\my-projects\belt_ocr\images\miss4\1.bmp"
    # r"D:\develop\my-projects\belt_ocr\images\clean\Image_20261017150705353.bmp"    #2位粘连
    # r"D:\develop\my-projects\belt_ocr\images\clean\Image_20261017150706972.bmp"    #2位粘连
    # r"D:\develop\my-projects\belt_ocr\images\clean\Image_20261017150708075.bmp"    #2位被截断
    # r"D:\develop\my-projects\belt_ocr\images\crop_without_left_code\Image_20261017150708075_x_only.bmp"
    r"D:\develop\my-projects\belt_ocr\images\test"
)

# DET 检测分辨率倍率；1.0 保持原始配置
DEFAULT_DET_SCALE = 1.0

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
from src.ocr_pipeline.backends.paddle_ocr_backend import PaddleOCRBackend
from src.ocr_pipeline.ocr_engine import BeltOCREngine
from src.ocr_pipeline.image_preprocess import prepare_roi


SUPPORTED_SUFFIXES = {".bmp", ".png", ".jpg", ".jpeg", ".tif", ".tiff"}
PREPROCESS_STEP_NAMES = {
    "grayscale": "灰度转换",
    "resize": "尺寸调整",
    "gamma": "Gamma校正",
    "gaussian_blur": "高斯滤波",
    "median_blur": "中值滤波",
    "bilateral_filter": "双边滤波",
    "contrast_stretch": "对比度拉伸",
    "clahe": "CLAHE",
    "sharpen": "锐化",
    "threshold": "二值化",
    "tophat": "顶帽变换",
    "remove_horizontal_lines": "横线去除",
    "morphology": "形态学处理",
    "invert": "像素反色",
}
logger = logging.getLogger("ocr_debug")


class DebugTextDetection:
    """为本次调试覆盖 DET 尺寸参数并记录调用耗时。"""

    def __init__(self, detection: Any, scale: float):
        """保留现有检测模型和本次实验倍率。"""
        self.detection = detection
        self.scale = scale
        self.last_prediction = None
        self.last_resized_images = []
        # 两阶段诊断按原图和检测阶段指定概率图归属。
        self.probability_targets = []
        self.probability_directory = None
        self.last_probability_paths = []
        self.last_unmapped_probability_paths = []

    def predict(self, *, input, batch_size, **kwargs):
        """使用 PaddleOCR 内部缩放完成一次原有 DET 批次。

        Args:
            input: 后端已补齐到统一尺寸的增强图批次。
            batch_size: 原有 DET 批大小。
            **kwargs: 原有检测尺寸和阈值参数。

        Returns:
            原始检测结果列表，文字框保持 PaddleOCR 还原后的增强图坐标。
        """
        # 读取已加载模型的尺寸默认值。
        predictor = getattr(self.detection, "paddlex_predictor", None)
        resize = getattr(predictor, "pre_tfs", {}).get("Resize")
        max_side_limit = kwargs.get(
            "max_side_limit", getattr(predictor, "max_side_limit", None)
        )

        # 按本批实际补边尺寸计算目标短边，保留所有检测阈值。
        input_height = max(image.shape[0] for image in input)
        input_width = max(image.shape[1] for image in input)
        if self.scale > 1.0:
            short_side_length = min(input_height, input_width)
            kwargs["limit_type"] = "min"
            kwargs["limit_side_len"] = round(short_side_length * self.scale)

            # 目标长边超过现有上限时，仅提高本次调用的尺寸上限。
            target_long_side = math.ceil(
                max(input_height, input_width)
                * kwargs["limit_side_len"] / short_side_length
            )
            if max_side_limit is not None and target_long_side > max_side_limit:
                max_side_limit = kwargs["max_side_limit"] = target_long_side

        # 记录配置目标，将未采集的模型内部尺寸明确留空。
        resolution = {
            "det_scale": self.scale,
            "padded_input_width": input_width,
            "padded_input_height": input_height,
            "limit_type": kwargs.get("limit_type", getattr(resize, "limit_type", None)),
            "limit_side_len": kwargs.get(
                "limit_side_len", getattr(resize, "limit_side_len", None)
            ),
            "max_side_limit": max_side_limit,
            "internal_input_size": None,
            "input_size_note": (
                "模型内部实际输入尺寸未采集；记录值为配置目标，"
                "实际尺寸由 PaddleX 缩放、最大边限制和 32 像素对齐决定"
            ),
        }
        self.last_prediction = resolution
        logger.debug(
            "DET分辨率实验：倍率%g，补边输入%d×%d，limit_type=%s，"
            "limit_side_len=%s，max_side_limit=%s",
            self.scale, input_width, input_height,
            resolution["limit_type"], resolution["limit_side_len"],
            resolution["max_side_limit"],
        )

        # 临时观察 PaddleX 实际缩放输出，保留归一化之前的 RGB 图片。
        # 调试结束后立即恢复原处理器，不修改生产模型。
        pre_tfs = getattr(predictor, "pre_tfs", None)
        original_resize = pre_tfs.get("Resize") if isinstance(pre_tfs, dict) else None
        self.last_resized_images = []

        if original_resize is not None:
            def capture_resize(*args, **resize_kwargs):
                resized_images, image_shapes = original_resize(*args, **resize_kwargs)
                self.last_resized_images.extend(image.copy() for image in resized_images)
                return resized_images, image_shapes

            pre_tfs["Resize"] = capture_resize

        # 为两阶段调用建立独立的真实概率图导出目录。
        previous_directory = os.environ.get("BELTVISION_DET_PROBABILITY_DIR")
        export_directory = None
        self.last_probability_paths = []
        self.last_unmapped_probability_paths = []
        if self.probability_targets:
            self.probability_directory.mkdir(parents=True, exist_ok=True)
            export_directory = Path(tempfile.mkdtemp(dir=self.probability_directory))
            os.environ["BELTVISION_DET_PROBABILITY_DIR"] = str(export_directory)

        # 原样执行一次 DET，结束后恢复 PaddleX 原处理器。
        started_at = perf_counter()
        try:
            return list(
                self.detection.predict(input=input, batch_size=batch_size, **kwargs)
            )
        finally:
            if original_resize is not None:
                pre_tfs["Resize"] = original_resize
            if export_directory is not None:
                if previous_directory is None:
                    os.environ.pop("BELTVISION_DET_PROBABILITY_DIR", None)
                else:
                    os.environ["BELTVISION_DET_PROBABILITY_DIR"] = previous_directory

                # 按真实后处理的递增图片编号归档本次概率文件。
                exported_directories = sorted(export_directory.glob("image_*"))
                if len(exported_directories) == len(self.probability_targets):
                    for source, target in zip(
                        exported_directories, self.probability_targets
                    ):
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(source), str(target))
                        self.last_probability_paths.append(sorted(target.iterdir()))
                    export_directory.rmdir()
                elif exported_directories:
                    self.last_unmapped_probability_paths = sorted(
                        export_directory.rglob("*.*")
                    )
                    logger.warning("概率图数量与输入不一致，保留原文件，不分配图片归属：%s", export_directory)
                else:
                    export_directory.rmdir()
            if len(self.last_resized_images) == len(input) and self.last_resized_images:
                width = int(self.last_resized_images[0].shape[1])
                height = int(self.last_resized_images[0].shape[0])
                if all(
                    image.shape[:2] == (height, width)
                    for image in self.last_resized_images
                ):
                    resolution["internal_input_size"] = {"width": width, "height": height}
                    resolution["input_size_note"] = (
                        "PaddleX Resize 阶段实际输出，位于归一化之前"
                    )
            resolution["prediction_elapsed_ms"] = (perf_counter() - started_at) * 1000
            logger.debug("DET模型调用耗时：%.3fms", resolution["prediction_elapsed_ms"])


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
        ValueError: 输入文件后缀不受支持时抛出。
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

    # 详细模式逐项显示配置，检测结果由对应阶段单独展示。
    for parameter_name, parameter_value in parameters.items():
        if isinstance(parameter_value, dict):
            for field_name, field_value in parameter_value.items():
                logger.debug("   %s 配置 %s.%s=%s", name, parameter_name, field_name, field_value)
        else:
            logger.debug("   %s 配置 %s=%s", name, parameter_name, parameter_value)


def prepare_debug_image(
    image_path: Path,
    engine: BeltOCREngine,
    output_directory: Path,
    image_index: int,
) -> dict[str, Any]:
    """准备单张调试图片并保存预处理步骤及 result.json。

    Args:
        image_path: 待处理图片路径。
        engine: 已初始化且可复用的 OCR 引擎。
        output_directory: 当前图片的结果目录。
        image_index: 当前图片在输入列表中的稳定序号。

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
    logger.debug("\n【图片%03d】%s", image_index, image_path.name)

    try:
        # 读取图片并记录读取耗时及实际尺寸。
        read_started_at = perf_counter()
        image = read_image(image_path)
        read_elapsed_ms = (perf_counter() - read_started_at) * 1000
        original_statistics = image_statistics(image)
        result["input"].update(original_statistics)
        logger.debug(
            "01 读取图片：成功，%d×%d，%d通道，耗时%.3fms",
            original_statistics["width"], original_statistics["height"],
            original_statistics["channels"], read_elapsed_ms,
        )

        # 保存原始图片和像素统计。
        failure_stage = "原图诊断保存"
        write_image(output_directory / "00_original.png", image)
        result["steps"].append({
            "index": 0,
            "name": "original",
            "image": "00_original.png",
            "parameters": {},
            **original_statistics,
            "elapsed_ms": read_elapsed_ms,
        })

        # 先按统一规则准备 ROI。
        failure_stage = "ROI裁剪"
        prepare_started_at = perf_counter()
        prepared_roi = prepare_roi(image, engine.config.roi)
        roi_image = prepared_roi.image
        prepare_elapsed_ms = (perf_counter() - prepare_started_at) * 1000
        logger.debug(
            "02 ROI裁剪：%s，%d×%d，耗时%.3fms",
            "完成" if engine.config.roi.enabled else "未启用，使用原图",
            roi_image.shape[1], roi_image.shape[0], prepare_elapsed_ms,
        )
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
        logger.debug(
            "03 无字帧过滤：%s，疑似文字连通域%d个，最大聚集%d个，耗时%.3fms",
            "淘汰" if no_text_result.excluded else "通过",
            no_text_result.component_count, no_text_result.max_cluster_count,
            no_text_elapsed_ms,
        )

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
        edge_result: EdgeFilterResult = analyze_edge_text(
            roi_image, debug_path=edge_debug_path
        )
        edge_elapsed_ms = (perf_counter() - edge_started_at) * 1000
        excluded = no_text_result.excluded or edge_result.excluded
        logger.debug(
            "04 边缘文字过滤：%s，左侧%d个，右侧%d个，耗时%.3fms（含过滤标注保存）",
            "淘汰" if edge_result.excluded else "通过",
            edge_result.left_hits, edge_result.right_hits, edge_elapsed_ms,
        )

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
            logger.debug(
                "   %s：完成，%d×%d，耗时%.3fms",
                PREPROCESS_STEP_NAMES[step.type],
                stage_image.shape[1], stage_image.shape[0], elapsed_ms,
            )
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
        logger.debug("05 图像增强")
        if not engine.config.preprocess.enabled:
            logger.debug("   未启用增强，仅转换模型输入格式")
        elif not any(step.enabled for step in engine.config.preprocess.steps):
            logger.debug("   无启用的增强步骤，仅转换模型输入格式")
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

        # 将已准备图片和坐标信息交给后续周期推理。
        result["_ocr_context"] = {
            "image": image,
            "model_input": model_input,
            "metadata": metadata,
        }
        logger.debug(
            "06 模型输入：准备完成，%d×%d，%d通道，model_input.png保存成功，"
            "准备总耗时%.3fms（含阶段图片保存）",
            model_input.shape[1], model_input.shape[0],
            result["model_input"]["channels"], (perf_counter() - started_at) * 1000,
        )
        if excluded:
            logger.debug("图片初筛淘汰，单独执行调试OCR。")
        else:
            logger.debug("图片通过初筛，等待OCR。")
    except Exception as error:
        # 保存已经完成的步骤和错误信息，单张失败不会阻断文件夹处理。
        error_message = f"{type(error).__name__}: {error}"
        result["error"] = error_message
        result["failure_stage"] = failure_stage
        logger.error(
            "图片%03d（%s）·%s：失败，%s；未进入OCR。",
            image_index, image_path.name, failure_stage, error_message,
        )

    result["no_text_filter"] = (
        {"implemented": True, **no_text_result.to_dict()}
        if "no_text_result" in locals()
        else {"implemented": True, "excluded": False}
    )
    result["edge_filter"] = {"excluded": edge_result.excluded if "edge_result" in locals() else False}
    excluded = result["no_text_filter"]["excluded"] or result["edge_filter"]["excluded"]
    result["excluded"] = excluded
    result["status"] = "failed" if error_message else "prepared"
    result["preparation_elapsed_ms"] = (perf_counter() - started_at) * 1000
    ocr_context = result.pop("_ocr_context", None)
    (output_directory / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    if error_message:
        logger.debug("【图片%03d·结果保存】", image_index)
        logger.debug("已完成阶段的诊断图片及result.json已保存：%s", output_directory)
    return {
        "success": error_message is None,
        "status": result["status"],
        "failure_stage": result.get("failure_stage"),
        "result_directory": output_directory.name,
        "excluded": excluded,
        "no_text_excluded": bool(result["no_text_filter"].get("excluded", False)),
        "edge_excluded": bool(result["edge_filter"].get("excluded", False)),
        "error": error_message,
        "preparation_elapsed_ms": result["preparation_elapsed_ms"],
        "image_index": image_index,
        "_result_data": result,
        "_ocr_context": ocr_context,
    }


def format_image_numbers(image_numbers):
    """将连续三个及以上的图片编号合并为区间。"""
    # 按输入顺序划分连续编号。
    number_groups = []
    for number in image_numbers:
        if number_groups and number == number_groups[-1][-1] + 1:
            number_groups[-1].append(number)
        else:
            number_groups.append([number])

    # 短序列逐个显示，长序列显示首尾编号。
    labels = []
    for group in number_groups:
        if len(group) >= 3:
            labels.append(f"{group[0]:03d}～{group[-1]:03d}")
        else:
            labels.extend(f"{number:03d}" for number in group)
    return "、".join(labels) or "无"


def format_crop_selections(items, diagnostics):
    """按原图顺序显示保留及去重跳过的裁剪区域。

    Args:
        items: 当前批次的原图记录。
        diagnostics: 与原图对应的已完成检测诊断。

    Returns:
        list[str]: 保留区域和跳过区域的编号说明。
    """
    # 分别收集保留及跳过区域，单区域图片使用原图编号。
    selections = []
    for skipped in (False, True):
        labels = []
        single_numbers = []
        for item, diagnostic in zip(items, diagnostics):
            crops = diagnostic["two_stage_det"]["crops"]
            for crop_index, crop in enumerate(crops, start=1):
                if (crop["status"] == "skipped_duplicate") != skipped:
                    continue
                if len(crops) == 1:
                    single_numbers.append(item["image_index"])
                    continue

                # 多区域图片保留裁剪编号，并结束前面的连续图片区间。
                if single_numbers:
                    labels.append(format_image_numbers(single_numbers))
                    single_numbers = []
                labels.append(f'{item["image_index"]:03d}/区域{crop_index}')
        if single_numbers:
            labels.append(format_image_numbers(single_numbers))
        selections.append("、".join(labels) or "无")
    return selections


def report_crop_deduplication(summary, items, diagnostics):
    """显示被去重区域的原文件名及同类最终保留区域。

    Args:
        summary: 当前批次的去重诊断。
        items: 当前周期按原始顺序排列的图片记录。
        diagnostics: 当前周期逐图检测诊断。

    Returns:
        None: 去重对应关系已写入控制台及日志。
    """
    # 仅输出存在淘汰候选的类别，保留项沿用实际选优结果。
    for similar_class in summary["classes"]:
        candidates = similar_class["candidates"]
        if all(candidate["retained"] for candidate in candidates):
            continue
        retained_labels = []
        skipped_labels = []
        for candidate in candidates:
            item = items[candidate["image_index"]]
            filename = Path(item["_result_data"]["input"]["path"]).name
            label = f'{item["image_index"]:03d}（{filename}）'

            # 多裁剪图片附加原始区域编号。
            crops = diagnostics[candidate["image_index"]]["two_stage_det"]["crops"]
            if len(crops) > 1:
                label += f'/区域{candidate["crop_index"] + 1}'
            if candidate["retained"]:
                retained_labels.append(label)
            else:
                skipped_labels.append(label)

        # 每类合并为一行，先列出保留参照，再列出去重跳过区域。
        logger.info(
            "  参照：%s → 去重跳过：%s",
            "、".join(retained_labels), "、".join(skipped_labels),
        )


def report_detection_summary(cycle, records, diagnostics):
    """汇总当前周期已执行的检测调用和候选裁剪数量。

    Args:
        cycle: 当前周期的分组和检测调用记录。
        records: 当前周期已完成的检测批次。
        diagnostics: 各原图已完成的检测诊断。

    Returns:
        None: 摘要已写入控制台及日志。
    """
    # 正常组显示独立标题，单次检测直接汇总批次记录。
    formal = cycle["kind"] == "正式"
    if formal:
        logger.info("\n【DET汇总】")
    calls = cycle["detection_calls"]
    if not calls:
        logger.info(
            "单次DET：%d张，%d次调用，%d框，%.0fms",
            sum(record["image_count"] for record in records), len(records),
            sum(record["region_count"] for record in records),
            sum(
                record.get("first_detection_elapsed_ms", record["elapsed_ms"])
                for record in records
            ),
        )
        return

    # 第一次检测按实际调用累计，第二次按完整候选计划统计。
    first_calls = [call for call in calls if call["pass_name"] == "first"]
    second_calls = [call for call in calls if call["pass_name"] == "second"]
    candidate_count = sum(
        len(diagnostic.get("two_stage_det", {}).get("crops", []))
        for diagnostic in diagnostics
    )
    discarded_count = sum(
        crop["status"] == "skipped_duplicate"
        for diagnostic in diagnostics
        for crop in diagnostic.get("two_stage_det", {}).get("crops", [])
    )
    if formal:
        logger.info(
            "第一次：%d张，%d次调用，%d框，%.0fms",
            sum(len(call["image_indices"]) for call in first_calls),
            len(first_calls), sum(call.get("box_count", 0) for call in first_calls),
            sum(call["elapsed_ms"] for call in first_calls),
        )
        logger.info(
            "第二次：%d个候选 → %d次调用，%d框，%.0fms",
            candidate_count, len(second_calls),
            sum(call.get("box_count", 0) for call in second_calls),
            sum(call["elapsed_ms"] for call in second_calls),
        )
    else:
        logger.info(
            "第一次DET：%d框，%.0fms",
            sum(call.get("box_count", 0) for call in first_calls),
            sum(call["elapsed_ms"] for call in first_calls),
        )
        logger.info(
            "裁剪%d→%d（去重%d），第二次DET：%d框，%.0fms",
            candidate_count, candidate_count - discarded_count, discarded_count,
            sum(call.get("box_count", 0) for call in second_calls),
            sum(call["elapsed_ms"] for call in second_calls),
        )

    # 调用失败时保留已完成统计并明确失败次数。
    failed_calls = sum(call["status"] == "failed" for call in calls)
    if failed_calls:
        logger.info("DET执行失败：%d次，以上框数仅统计已完成调用", failed_calls)


def save_cycle_results(items, results, diagnostics, cycle, output_directory):
    """保存周期逐图结果、已完成的 DET 信息和真实识别行。

    Args:
        items: 当前周期已准备的图片记录。
        results: 统一核心返回的结果，执行故障时为空列表。
        diagnostics: 每张图片已完成的检测和识别诊断。
        cycle: 当前周期的方向、状态和真实耗时。
        output_directory: 本次调试输出目录。

    Returns:
        None: 逐图 JSON 和标注图已保存。
    """
    save_started_at = perf_counter()
    for image_index, (item, diagnostic) in enumerate(zip(items, diagnostics)):
        # 组合本图结果、原始识别行和周期状态。
        result = item["_result_data"]
        blocks = results[image_index]["blocks"] if results else []
        lines = flatten_result_lines(blocks)
        directory = output_directory / item["result_directory"]
        item["status"] = result["status"] = cycle["status"]
        item["success"] = cycle["status"] != "failed"
        item["error"] = result["error"] = cycle["error"]
        item["failure_stage"] = result["failure_stage"] = (
            cycle.get("failure_stage") or "OCR" if cycle["status"] == "failed" else None
        )
        review_reason = cycle.get("review_reason")
        item["review_reason"] = result["review_reason"] = review_reason

        # 区分整图去重、第二次检测零框和识别后无有效文字。
        crops = diagnostic.get("two_stage_det", {}).get("crops", [])
        skipped_count = sum(crop["status"] == "skipped_duplicate" for crop in crops)
        item["deduplication_skipped"] = bool(crops) and skipped_count == len(crops)
        item["has_text_result"] = bool(lines)
        filename = Path(result["input"]["path"]).name
        description = ""
        if item["deduplication_skipped"]:
            description = "去重跳过"
        elif lines:
            description = (
                f'{len(lines)}条｜{len(blocks)}组｜'
                + "、".join(line["text"] for line in lines)
            )
        elif diagnostic["batch_number"] is not None:
            if crops and not diagnostic["detection_regions"]:
                if all(
                    crop["status"] == "skipped_duplicate"
                    or (crop["status"] == "success" and crop["box_count"] == 0)
                    for crop in crops
                ):
                    description = "第二次 DET 未检测到文字"
                else:
                    description = "第二次 DET 无有效文字裁剪"
            elif not diagnostic["detection_regions"]:
                description = "DET 未检测到文字"
            elif diagnostic["recognition_completed"]:
                description = "识别后无有效文字"

        # 在逐图结果中补充部分去重及周期复核、执行失败状态。
        if skipped_count and not item["deduplication_skipped"]:
            description += f"｜部分去重：跳过{skipped_count}/{len(crops)}个区域"
        if cycle["status"] == "failed":
            description += f'｜执行失败：{cycle["error"]}'
        elif review_reason:
            description += f"｜待复核：{review_reason}"
        logger.info(
            "图片%03d（%s）｜%s", item["image_index"], filename,
            description.lstrip("｜"),
        )

        # 将逐图结果及原始坐标继续写入详细日志。
        logger.debug("\n【图片%03d·后处理】", item["image_index"])
        if cycle["status"] == "failed":
            logger.debug("未取得完整后处理结果：OCR执行失败，%s", cycle["error"])
        elif review_reason:
            logger.debug("%s REC已跳过，无正式识别文字。", review_reason)
        else:
            logger.debug("有效文字：%d条，Block：%d组", len(lines), len(blocks))
            logger.debug("最终文字：%s", "、".join(line["text"] for line in lines) or "无")
            if not diagnostic["detection_regions"]:
                logger.debug("本图状态：%s，本图未执行REC。", description)
            elif not lines:
                logger.debug("REC原始结果经现有过滤后无有效文字。")
        for line in lines:
            logger.debug(
                "   原图文字框：%s，文字：%s，置信度%.5f",
                line["bbox"], line["text"], line["confidence"],
            )

        # 保留逐图原始识别行、周期状态和共享批次耗时。
        result["ocr"] = {
            "executed": True,
            "deduplication_skipped": item["deduplication_skipped"],
            "has_text_result": item["has_text_result"],
            "recognition_executed": diagnostic["recognition_completed"],
            "status": cycle["status"],
            "cycle_kind": cycle["kind"],
            "cycle_elapsed_ms": cycle["elapsed_ms"],
            "direction": cycle["direction"],
            "cls_calls": cycle["cls_calls"],
            "classification_elapsed_ms": cycle["classification_elapsed_ms"],
            "detection_batch_number": diagnostic["batch_number"],
            "detection_batch_elapsed_ms": diagnostic["detection_elapsed_ms"],
            "det_resolution": diagnostic["det_resolution"],
            "det_resized_input": diagnostic["det_resized_input"],
            "recognition_batch_elapsed_ms": diagnostic["recognition_elapsed_ms"],
            "model_input": "model_input.png",
            "detection_regions": diagnostic["detection_regions"],
            "detection_image": diagnostic["detection_image"],
            "det_crops": diagnostic["det_crops"],
            "cls_inputs": diagnostic["cls_inputs"],
            "result_image": None,
            "review_reason": review_reason,
            "raw_lines": [
                {
                    "text": line.text,
                    "confidence": float(line.confidence),
                    "bbox": list(line.bbox),
                }
                for line in diagnostic["raw_lines"]
            ],
            "lines": lines,
            "blocks": blocks,
            "line_count": len(lines),
        }
        if "two_stage_det" in diagnostic:
            result["ocr"]["two_stage_det"] = diagnostic["two_stage_det"]

        # 记录逐图结果保存阶段和耗时。
        logger.debug("【图片%03d·结果保存】", item["image_index"])
        image_save_started_at = perf_counter()
        try:
            # 在原图上保存核心已返回的文字框，未知方向时保持空文字。
            draw_ocr_result(
                item["_ocr_context"]["image"], lines, directory / "ocr_result.png"
            )
            result["ocr"]["result_image"] = "ocr_result.png"
        except Exception as error:
            item["success"] = False
            item["status"] = result["status"] = "failed"
            item["failure_stage"] = result["failure_stage"] = "OCR结果保存"
            item["error"] = result["error"] = f"{type(error).__name__}: {error}"
            logger.exception("图片%03d | OCR结果保存失败", item["image_index"])

        # 写入逐图结果并显示实际生成的诊断文件。
        (directory / "result.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        saved_images = [step["image"] for step in result["steps"] if step["image"]]
        saved_images.append("model_input.png")
        saved_images.extend(
            result["ocr"][field_name]
            for field_name in ("det_resized_input", "detection_image", "result_image")
            if result["ocr"][field_name]
        )
        logger.debug("诊断图片：%s", "、".join(saved_images))
        logger.debug("result.json：保存成功，目录：%s", directory)
        logger.debug(
            "结果：%s，结果保存耗时%.3fms（不含模型推理）",
            {"success": "成功", "review_required": "待复核", "failed": "失败"}[
                item["status"]
            ],
            (perf_counter() - image_save_started_at) * 1000,
        )
    cycle["result_save_elapsed_ms"] = (perf_counter() - save_started_at) * 1000


def save_two_stage_diagnostics(
    event,
    items,
    diagnostics,
    detection,
    output_directory,
):
    """保存生产核心交付的两阶段坐标、图片及真实模型诊断。

    Args:
        event: 检测输入、检测结果、裁剪计划或最终结果事件。
        items: 当前周期的逐图记录。
        diagnostics: 接收已完成诊断的逐图字典。
        detection: 本次调试使用的检测模型包装器。
        output_directory: 本次调试输出目录。

    Returns:
        None: 已更新逐图诊断并保存对应文件。
    """
    # 在模型调用前设置本批概率文件的目标目录。
    if event["stage"] == "detection_pass_input":
        targets = []
        for position, image_index in enumerate(event["image_indices"]):
            item = items[image_index]
            directory = output_directory / item["result_directory"]
            information = diagnostics[image_index].setdefault("two_stage_det", {})
            if event["pass_name"] == "first":
                probability_directory = directory / "det" / "probability" / "first_det"
                information["first"] = {"status": "running"}
                information["second"] = {"status": "not_started"}
            else:
                prefix = f'group_{event["crop_index"] + 1:02d}'
                probability_directory = (
                    directory / "det" / "probability" / "second_det" / prefix
                )
                crop = information["crops"][event["crop_index"]]
                crop["status"] = "running"
                crop["input_image"] = f"det/second_det_groups/{prefix}/input.png"
                write_image(directory / crop["input_image"], event["images"][position])
                logger.debug(
                    "图片%03d·裁剪%d：%d×%d，已保存 %s",
                    item["image_index"], event["crop_index"] + 1,
                    crop["width"], crop["height"], crop["input_image"],
                )
                information["second"]["status"] = "running"
            targets.append(probability_directory)
        detection.probability_targets = targets
        detection.probability_directory = output_directory / "det_probability"
        return

    # 将每次模型调用的真实结果和耗时归属到对应原图。
    if event["stage"] == "detection_pass":
        for position, image_index in enumerate(event["image_indices"]):
            item = items[image_index]
            directory = output_directory / item["result_directory"]
            information = diagnostics[image_index]["two_stage_det"]
            if event["pass_name"] == "first":
                record = information["first"]
                prefix = "first"
                canvas = item["_ocr_context"]["model_input"].copy()
            else:
                record = information["crops"][event["crop_index"]]
                prefix = f'group_{event["crop_index"] + 1:02d}'
                enhanced = item["_ocr_context"]["model_input"]
                canvas = enhanced[:, record["crop_x1"]:record["crop_x2"]].copy()
                information["second"]["status"] = event["status"]

            # 保留共享批次时间，未将第一次批次耗时分摊到单图。
            record.update({
                "status": event["status"],
                "elapsed_ms": event["elapsed_ms"],
                "timing_scope": "batch" if prefix == "first" else "crop",
                "batch_number": event["batch_number"],
                "resolution": detection.last_prediction,
                "probability_files": [],
            })
            if detection.last_probability_paths:
                record["probability_files"] = [
                    path.relative_to(directory).as_posix()
                    for path in detection.last_probability_paths[position]
                ]
            if detection.last_unmapped_probability_paths:
                record["unmapped_probability_files"] = [
                    os.path.relpath(path, directory).replace("\\", "/")
                    for path in detection.last_unmapped_probability_paths
                ]

            # 保存 PaddleX 实际缩放图，不生成替代图片。
            if len(detection.last_resized_images) == len(event["image_indices"]):
                resized_path = (
                    "det/first_det_resized_input.png" if event["pass_name"] == "first"
                    else f"det/second_det_groups/{prefix}/resized_input.png"
                )
                write_image(
                    directory / resized_path,
                    cv2.cvtColor(
                        detection.last_resized_images[position], cv2.COLOR_RGB2BGR
                    ),
                )
                record["resized_input"] = resized_path
                logger.debug("PaddleX 实际缩放图：%s", directory / resized_path)
            logger.debug("概率图文件：%s", record["probability_files"])
            if event["status"] == "failed":
                record["error"] = event["error"]
                continue

            # 绘制本次检测原始框并保留未裁剪、未排序的坐标。
            polygons = event["polygons_by_image"][position]
            record["boxes"] = [polygon.tolist() for polygon in polygons]
            record["box_count"] = len(polygons)
            logger.debug(
                "图片%03d：%s DET完成，%d框，调用耗时%.3fms（%s）",
                item["image_index"], prefix, len(polygons),
                event["elapsed_ms"], record["timing_scope"],
            )
            logger.debug("   原始检测框坐标：%s", record["boxes"])
            for polygon in polygons:
                cv2.polylines(canvas, [polygon.astype(np.int32)], True, (0, 0, 255), 1)
            record["detection_image"] = (
                "det/first_det_result.png" if event["pass_name"] == "first"
                else f"det/second_det_groups/{prefix}/det_result.png"
            )
            write_image(directory / record["detection_image"], canvas)
            if prefix == "first":
                record["boxes_file"] = "det/first_det_boxes.json"
                (directory / record["boxes_file"]).write_text(
                    json.dumps(record["boxes"], ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
        return

    # 将批内去重汇总和各候选的选择依据保存到对应原图。
    if event["stage"] == "detection_crop_deduplication":
        summary = {
            name: value for name, value in event.items() if name != "stage"
        }
        for similar_class in event["classes"]:
            for candidate in similar_class["candidates"]:
                information = diagnostics[candidate["image_index"]]["two_stage_det"]
                information["crop_deduplication"] = summary
                crop = information["crops"][candidate["crop_index"]]
                crop["deduplication"] = candidate
                if not candidate["retained"]:
                    crop["status"] = "skipped_duplicate"
        logger.debug(
            "DET第%d批裁剪去重：候选%d个，保留%d个，淘汰%d个；详情：%s",
            event["batch_number"], event["candidate_count"],
            event["retained_count"], event["discarded_count"], event["classes"],
        )
        return

    # 接收生产核心生成的裁剪计划及最终检测结果。
    image_index = event["image_index"]
    item = items[image_index]
    directory = output_directory / item["result_directory"]
    information = diagnostics[image_index]["two_stage_det"]
    enhanced = item["_ocr_context"]["model_input"]
    if event["stage"] == "detection_crop_plan":
        information.update(deepcopy(event["plan"]))
        information["source_image_index"] = item["image_index"]
        information["cycle_image_index"] = image_index
        logger.debug(
            "图片%03d：初步文字组%d个，第二次DET输入%d张，完整图兜底：%s",
            item["image_index"], len(information["initial_groups"]),
            len(information["crops"]), information["fallback_reason"] or "否",
        )
        logger.debug("   初步聚合组：%s", information["initial_groups"])
        logger.debug(
            "   裁剪组：%s，裁剪区域：%s",
            information["crop_groups"], information["crops"],
        )

        # 在不同高度绘制初步组和裁剪组的横向范围。
        canvas = enhanced.copy()
        for groups, height, color in (
            (information["initial_groups"], enhanced.shape[0] // 3, (0, 180, 0)),
            (information["crop_groups"], enhanced.shape[0] * 2 // 3, (0, 128, 255)),
        ):
            for number, group in enumerate(groups, start=1):
                left, right = math.floor(group["x_min"]), math.ceil(group["x_max"])
                cv2.line(canvas, (left, height), (right, height), color, 3)
                cv2.putText(canvas, str(number), (left, height - 3), 0, 0.5, color, 1)
        information["groups_image"] = "det/group_result.png"
        write_image(directory / information["groups_image"], canvas)

        # 按生产核心给出的边界绘制实际裁剪计划。
        canvas = enhanced.copy()
        for crop in information["crops"]:
            crop["source_image_index"] = item["image_index"]
            crop["status"] = "not_started"
            cv2.rectangle(
                canvas,
                (crop["crop_x1"], 0),
                (crop["crop_x2"] - 1, enhanced.shape[0] - 1),
                (0, 128, 255),
                2,
            )
        information["crop_plan_image"] = "det/second_det_crop_bounds.png"
        write_image(directory / information["crop_plan_image"], canvas)
        return

    # 保存还原坐标及最终有效框来源。
    information["second"].update(event["summary"])
    diagnostics[image_index]["detection_regions"] = [
        {
            "polygon": record["polygon"],
            "line_index": record["line_index"],
        }
        for record in event["summary"]["final_boxes"]
    ]
    information["second"]["elapsed_ms"] = sum(
        crop["elapsed_ms"] for crop in information["crops"]
        if crop["status"] != "skipped_duplicate"
    )
    information["second"]["timing_scope"] = "image_crop_calls"
    information["final_boxes_file"] = "det/second_det_mapped_boxes.json"
    (directory / information["final_boxes_file"]).write_text(
        json.dumps(
            {
                "source_image_index": item["image_index"],
                "cycle_image_index": image_index,
                **information["second"],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    canvas = enhanced.copy()
    for record in event["summary"]["final_boxes"]:
        polygon = np.asarray(record["polygon"], dtype=np.int32)
        cv2.polylines(canvas, [polygon], True, (0, 0, 255), 1)
    information["final_image"] = "det/second_det_mapped_result.png"
    write_image(directory / information["final_image"], canvas)
    diagnostics[image_index]["detection_image"] = information["final_image"]


def execute_debug_cycle(
    items, cycle_kind, engine, output_directory, batch_records, cycle_records
):
    """将同一类别的图片作为一次独立请求提交统一周期核心。

    Args:
        items: 按原始顺序排列的已准备图片。
        cycle_kind: 正式或仅调试类别。
        engine: 生产和调试共用的 OCR 引擎。
        output_directory: 结果根目录。
        batch_records: 按实际完成阶段追加的 DET 和 REC 批次信息。
        cycle_records: 本次调试已执行的独立周期信息。

    Returns:
        None: 该组周期状态和图片诊断已保存。
    """
    if not items:
        return

    # 建立本组独立的周期统计和逐图诊断。
    cycle = {
        "kind": cycle_kind,
        "image_indices": [item["image_index"] for item in items],
        "image_count": len(items),
        "status": "running",
        "direction": None,
        "cls_calls": 0,
        "classification_elapsed_ms": 0.0,
        "elapsed_ms": None,
        "error": None,
        "detection_calls": [],
    }
    cycle_records.append(cycle)
    diagnostics = [
        {
            "detection_regions": [],
            "detection_image": None,
            "det_crops": [],
            "cls_inputs": [],
            "raw_lines": [],
            "batch_number": None,
            "detection_elapsed_ms": None,
            "det_resolution": None,
            "det_resized_input": None,
            "recognition_elapsed_ms": None,
            "recognition_completed": False,
        }
        for item in items
    ]
    group_prefix = "" if cycle_kind == "正式" else "初筛淘汰图片 · "
    batch_count = math.ceil(len(items) / engine.config.ocr.image_batch_size)
    detection_summary_reported = False

    def collect_diagnostics(event):
        """保留核心已完成阶段的数据，不重新执行模型。"""
        nonlocal detection_summary_reported
        if event["stage"] == "cycle_timing":
            cycle.update({
                name: value for name, value in event.items() if name != "stage"
            })
            return

        # 每次 DET 调用只记录一次，失败调用也保留真实状态。
        if event["stage"] == "detection_pass":
            cycle["detection_calls"].append({
                name: event[name]
                for name in (
                    "pass_name", "batch_number", "image_indices", "status", "elapsed_ms"
                )
            })
            if event["status"] == "success":
                cycle["detection_calls"][-1]["box_count"] = sum(
                    len(polygons) for polygons in event["polygons_by_image"]
                )
            else:
                logger.error(
                    "%sDET第%d批：%s DET失败：%s",
                    group_prefix,
                    event["batch_number"],
                    "第一次" if event["pass_name"] == "first" else "第二次",
                    event["error"],
                )

        if event["stage"] in {
            "detection_pass_input", "detection_pass",
            "detection_crop_plan", "detection_final",
            "detection_crop_deduplication",
        }:
            save_two_stage_diagnostics(
                event, items, diagnostics, engine.backend._detection, output_directory
            )
            return

        # 在首次方向判断前汇总已完成的检测批次。
        if (
            event["stage"] in {"classification_input", "orientation"}
            and not detection_summary_reported
        ):
            detection_summary_reported = True
            detection_records = [
                record for record in batch_records
                if record["kind"] == cycle_kind and record["stage"] == "detection"
            ]
            report_detection_summary(cycle, detection_records, diagnostics)
            logger.debug("\n【%sDET 检测汇总】", group_prefix)
            logger.debug(
                "  完成：%d/%d批，最终有效文字框：%d个",
                len(detection_records), batch_count,
                sum(len(diagnostic["detection_regions"]) for diagnostic in diagnostics),
            )
            for pass_name, label in (("first", "第一次 DET"), ("second", "第二次 DET")):
                calls = [
                    call for call in cycle["detection_calls"]
                    if call["pass_name"] == pass_name
                ]
                if calls:
                    logger.debug(
                        "  %s：%d张输入，完成%d次调用，失败%d次，调用累计耗时%.3fms",
                        label, sum(len(call["image_indices"]) for call in calls),
                        sum(call["status"] == "success" for call in calls),
                        sum(call["status"] == "failed" for call in calls),
                        sum(call["elapsed_ms"] for call in calls),
                    )
            if detection_records and all(
                "first_detection_elapsed_ms" in record for record in detection_records
            ) and not cycle["detection_calls"]:
                logger.debug(
                    "  单次 DET：调用累计耗时%.3fms",
                    sum(
                        record["first_detection_elapsed_ms"]
                        for record in detection_records
                    ),
                )
            # 汇总已完成批次的中间处理时间。
            if any("intermediate_elapsed_ms" in record for record in detection_records):
                logger.debug(
                    "  中间处理累计耗时：%.3fms（已完成批次）",
                    sum(
                        record["intermediate_elapsed_ms"] for record in detection_records
                    ),
                )
            logger.debug("  DET调用含包装器及内部概率图导出，不代表纯模型推理耗时。")

        if event["stage"] == "classification_input":
            logger.debug("\n【%sCLS第%d轮】", group_prefix, event["call_number"])
            logger.debug(
                "%s：%d个文字框",
                "初次候选" if event["call_number"] == 1 else "补判候选",
                len(event["regions"]),
            )

            # 在推理前按所属图片保存本轮实际选中的裁剪图。
            for candidate_index, region in enumerate(event["regions"], start=1):
                item = items[region.image_index]
                diagnostic = diagnostics[region.image_index]
                input_number = len(diagnostic["cls_inputs"]) + 1
                input_path = f"cls/input_{input_number:02d}.png"
                directory = output_directory / item["result_directory"]
                write_image(directory / input_path, region.image)
                diagnostic["cls_inputs"].append(input_path)

                # 显示实际保存的候选来源和相对路径。
                logger.debug(
                    "候选%d：图片%03d·框%d，已保存 %s",
                    candidate_index, item["image_index"],
                    region.line_index + 1, input_path,
                )
            return

        if event["stage"] == "classification":
            # 显示本轮已经取得的分类结果，不再调用模型。
            cycle.setdefault("classification_rounds", []).append(event)
            if event["supplemental"]:
                logger.debug("触发补充CLS：%s", event["reason"])
            logger.debug("可靠性阈值：%.2f", event["confidence_threshold"])
            reliable_count = sum(
                candidate["reliable"] for candidate in event["candidates"]
            )
            logger.debug(
                "可靠判断：%d个，不可靠：%d个", reliable_count,
                event["candidate_count"] - reliable_count,
            )
            for candidate_index, candidate in enumerate(event["candidates"], start=1):
                logger.debug(
                    "文字框%d（图片%03d·框%d）：%d°，置信度%.5f，%s",
                    candidate_index, items[candidate["image_index"]]["image_index"],
                    candidate["line_index"] + 1, candidate["direction"],
                    candidate["confidence"],
                    "可靠" if candidate["reliable"] else "不可靠",
                )
            logger.debug("本轮CLS耗时：%.3fms", event["elapsed_ms"])
            return

        if event["stage"] == "orientation":
            cycle["direction"] = event["direction"]
            cycle["cls_calls"] = event["cls_calls"]
            cycle["classification_elapsed_ms"] = event["elapsed_ms"]
            cycle["orientation_status"] = event["status"]
            cycle["orientation_reason"] = event["reason"]
            # 将首次及补判结果合并为一条方向摘要。
            rounds = cycle.get("classification_rounds", [])
            candidate_count = sum(record["candidate_count"] for record in rounds)
            reliable_count = sum(
                candidate["reliable"]
                for record in rounds for candidate in record["candidates"]
            )
            label = "\n【CLS】" if cycle_kind == "正式" else "CLS："
            if event["status"] == "reliable":
                logger.info(
                    "%s方向%d°｜可靠%d/%d｜%d次｜%.0fms",
                    label, event["direction"], reliable_count, candidate_count,
                    event["cls_calls"], event["elapsed_ms"],
                )
            else:
                logger.info(
                    "%s%s｜可靠%d/%d｜%d次｜%.0fms｜%s｜REC已跳过",
                    label, "待复核" if event["status"] == "unknown" else "执行失败",
                    reliable_count, candidate_count, event["cls_calls"],
                    event["elapsed_ms"], event["reason"],
                )
            logger.debug("\n【%sCLS结果】", group_prefix)
            if event["status"] == "reliable":
                logger.debug("结果：确定本周期方向为%d°", event["direction"])
                if event["direction"] == 180:
                    logger.debug("文字裁剪图：统一旋转180°后送入REC")
                else:
                    logger.debug("文字裁剪图：保持原方向送入REC")
            elif event["status"] == "unknown":
                logger.debug("结果：无法确定文字方向。")
                logger.debug("判断依据：%s REC已跳过。", event["reason"])
            else:
                logger.error(
                    "%s：%s",
                    "方向判断流程执行失败" if event["cls_calls"]
                    else "CLS未执行，上游阶段失败",
                    event["reason"],
                )
            logger.debug(
                "CLS调用：%d次，累计耗时%.3fms", event["cls_calls"], event["elapsed_ms"],
            )
            return

        # 按真实阶段保存批次耗时和对应的输入图片编号。
        start_index = event["start_index"]
        batch_items = items[start_index:start_index + event["image_count"]]
        record = {
            "kind": cycle_kind,
            "stage": event["stage"],
            "batch_number": event["batch_number"],
            "start_index": start_index,
            "image_indices": [item["image_index"] for item in batch_items],
            "image_count": event["image_count"],
            "status": "success",
            "elapsed_ms": event["elapsed_ms"],
        }
        if event["stage"] == "recognition":
            record["region_count"] = event["region_count"]
            record["recognition_batch_size"] = event["recognition_batch_size"]
        if event["stage"] == "detection":
            record.update(event.get("timing", {}))
            record["region_count"] = len(event["regions"])
        batch_records.append(record)

        if event["stage"] == "detection":
            # 将本批调用参数与逐图原始增强尺寸一起写入诊断。
            detection = getattr(engine.backend, "_detection", None)
            if (
                isinstance(detection, DebugTextDetection)
                and detection.last_prediction
                and not event.get("two_stage_det_enabled", False)
            ):
                record["det_resolution"] = detection.last_prediction
                for item, diagnostic in zip(batch_items, diagnostics[start_index:]):
                    enhanced = item["_ocr_context"]["model_input"]
                    diagnostic["det_resolution"] = {
                        **detection.last_prediction,
                        "enhanced_width": int(enhanced.shape[1]),
                        "enhanced_height": int(enhanced.shape[0]),
                    }
                    logger.debug(
                        "图片%03d：原始增强图%d×%d",
                        item["image_index"], enhanced.shape[1], enhanced.shape[0],
                    )

                # 直接保存本次 PaddleX Resize 阶段输出的图片，避免二次缩放产生偏差。
                if len(detection.last_resized_images) == len(batch_items):
                    for item, diagnostic, resized_rgb in zip(
                        batch_items, diagnostics[start_index:], detection.last_resized_images
                    ):
                        image_path = "det/det_resized_input.png"
                        directory = output_directory / item["result_directory"]
                        write_image(
                            directory / image_path,
                            cv2.cvtColor(resized_rgb, cv2.COLOR_RGB2BGR),
                        )
                        diagnostic["det_resized_input"] = image_path
                        logger.debug(
                            "图片%03d：DET实际缩放图%d×%d，已保存%s",
                            item["image_index"],
                            resized_rgb.shape[1], resized_rgb.shape[0], image_path,
                        )
                else:
                    logger.warning("本次未取得 PaddleX 实际缩放图，不生成替代图片。")

            # 保存检测框及其所属图片，保留增强图坐标。
            logger.debug(
                "\n【%s%s · 第%d/%d批】", group_prefix,
                "两阶段 DET" if event.get("two_stage_det_enabled") else "单次 DET",
                event["batch_number"], batch_count,
            )
            logger.debug(
                "输入图片：%d张，编号：%s", event["image_count"],
                "、".join(f'{item["image_index"]:03d}' for item in batch_items),
            )
            if event.get("two_stage_det_enabled"):
                batch_diagnostics = diagnostics[
                    start_index:start_index + len(batch_items)
                ]
                first_box_count = sum(
                    diagnostic["two_stage_det"]["first"]["box_count"]
                    for diagnostic in batch_diagnostics
                )
                crop_count = sum(
                    len(diagnostic["two_stage_det"]["crops"])
                    for diagnostic in batch_diagnostics
                )
                record["first_box_count"] = first_box_count
                record["crop_count"] = crop_count
                # 分别记录原始计划数量和筛选后的实际第二次检测调用数量。
                record["second_detection_call_count"] = sum(
                    crop["status"] != "skipped_duplicate"
                    for diagnostic in batch_diagnostics
                    for crop in diagnostic["two_stage_det"]["crops"]
                )
                deduplication = batch_diagnostics[0]["two_stage_det"].get(
                    "crop_deduplication"
                )
                if deduplication is not None:
                    record["crop_deduplication"] = deduplication
                logger.debug(
                    "  第一次 DET：检测到%d个框，调用耗时%.3fms",
                    first_box_count, record["first_detection_elapsed_ms"],
                )
                logger.debug("  X轴聚合：生成%d张裁剪图", crop_count)
                logger.debug(
                    "  第二次 DET：得到%d个最终文字框，调用累计耗时%.3fms",
                    len(event["regions"]), record["second_detection_elapsed_ms"],
                )
                logger.debug(
                    "  中间处理耗时：%.3fms",
                    record["intermediate_elapsed_ms"],
                )
                logger.debug("    起点：第一次DET检测框解析完成")
                logger.debug("    终点：第二次DET最终文字裁剪完成")
                logger.debug("    包含：X轴聚合、裁剪、第二次DET及区间内诊断保存")
            logger.debug("  逐图结果：")
            for image_index in range(start_index, start_index + len(batch_items)):
                diagnostics[image_index]["batch_number"] = event["batch_number"]
                diagnostics[image_index]["detection_elapsed_ms"] = event["elapsed_ms"]
                diagnostics[image_index]["detection_regions"] = []
            for region in event["regions"]:
                diagnostic = diagnostics[region.image_index]
                diagnostic["detection_regions"].append({
                    "polygon": region.polygon.tolist(),
                    "line_index": region.line_index,
                })

                # 按检测阶段归档最终文字框裁剪图。
                crop_directory_name = (
                    "second_det_crops" if event.get("two_stage_det_enabled", False)
                    else "first_det_crops"
                )
                crop_number = len(diagnostic["det_crops"]) + 1
                crop_path = f"det/{crop_directory_name}/crop_{crop_number:02d}.png"
                item = items[region.image_index]
                directory = output_directory / item["result_directory"]
                write_image(directory / crop_path, region.image)
                diagnostic["det_crops"].append(crop_path)
                logger.debug(
                    "   图片%03d·框%d：%s",
                    items[region.image_index]["image_index"],
                    region.line_index + 1, region.polygon.tolist(),
                )
            for image_index in range(start_index, start_index + len(batch_items)):
                # 在模型输入图上绘制本图有效检测框并保存。
                item = items[image_index]
                diagnostic = diagnostics[image_index]
                if "two_stage_det" in diagnostic:
                    information = diagnostic["two_stage_det"]
                    fallback_reason = information["fallback_reason"]

                    # 在原有逐图摘要中显示实际裁剪数量和淘汰数量。
                    discarded_count = sum(
                        crop["status"] == "skipped_duplicate"
                        for crop in information["crops"]
                    )
                    retained_count = len(information["crops"]) - discarded_count
                    crop_description = f"裁剪{retained_count}张"
                    if discarded_count:
                        crop_description += f"（去重淘汰{discarded_count}张）"
                    logger.debug(
                        "    图片%03d：首次%d框 → %s → 最终%d框%s",
                        item["image_index"], information["first"]["box_count"],
                        "完整图兜底" if information["full_image_fallback"]
                        else crop_description,
                        len(diagnostic["detection_regions"]),
                        f"（{fallback_reason}）" if fallback_reason else "",
                    )
                    continue
                detection_image = item["_ocr_context"]["model_input"].copy()
                for region in diagnostic["detection_regions"]:
                    polygon = np.asarray(region["polygon"], dtype=np.int32)
                    cv2.polylines(detection_image, [polygon], True, (0, 0, 255), 1)
                directory = output_directory / item["result_directory"]
                write_image(directory / "det/det_result.png", detection_image)
                diagnostic["detection_image"] = "det/det_result.png"

                # 显示本图检测框和实际保存的裁剪图数量。
                region_count = len(diagnostic["detection_regions"])
                logger.debug(
                    "图片%03d：%s", items[image_index]["image_index"],
                    f"检测到{region_count}个文字框" if region_count
                    else "未检测到文字",
                )
                logger.debug("DET裁剪图：已保存%d张", len(diagnostic["det_crops"]))
            logger.log(
                logging.DEBUG,
                "本批文字框：%d个，DET耗时：%.3fms（整批，含裁剪）",
                len(event["regions"]), event["elapsed_ms"],
            )
            # 正常图片每批显示一行统计及裁剪保留、跳过编号。
            if cycle_kind == "正式":
                if event.get("two_stage_det_enabled"):
                    retained_count = record["second_detection_call_count"]
                    logger.info(
                        "第%d/%d批｜%d张｜首次%d框 %.0fms｜"
                        "裁剪%d→%d（去重%d）｜二次%d框 %.0fms",
                        event["batch_number"], batch_count, len(batch_items),
                        first_box_count, record["first_detection_elapsed_ms"],
                        crop_count, retained_count, crop_count - retained_count,
                        sum(
                            crop["box_count"]
                            for diagnostic in batch_diagnostics
                            for crop in diagnostic["two_stage_det"]["crops"]
                            if crop["status"] == "success"
                        ),
                        record["second_detection_elapsed_ms"],
                    )
                    retained, skipped = format_crop_selections(
                        batch_items, batch_diagnostics
                    )
                    logger.info("  保留：%s｜跳过：%s", retained, skipped)
                    if deduplication is not None:
                        report_crop_deduplication(deduplication, items, diagnostics)
                    logger.info("")
                else:
                    logger.info(
                        "第%d/%d批｜%d张｜DET %d框 %.0fms",
                        event["batch_number"], batch_count, len(batch_items),
                        len(event["regions"]),
                        record.get("first_detection_elapsed_ms", event["elapsed_ms"]),
                    )
        else:
            if cycle_kind == "正式":
                if not any(
                    previous["kind"] == cycle_kind
                    and previous["stage"] == "recognition"
                    for previous in batch_records[:-1]
                ):
                    logger.info("\n【REC】")
                logger.info(
                    "第%d/%d批｜输入%d框｜%.0fms", event["batch_number"], batch_count,
                    event["region_count"], event["elapsed_ms"],
                )
            logger.debug("\n【%sREC第%d批】", group_prefix, event["batch_number"])
            logger.debug(
                "实际识别区域：%d个，所属图片：%s",
                event["region_count"],
                "、".join(f'{item["image_index"]:03d}' for item in batch_items),
            )
            logger.debug("本批对应DET图批的一次REC调用，内部文字区域batch_size=%d",
                        event["recognition_batch_size"])

            # 保存核心已经识别出的原始行，不分摊共享批次耗时。
            recognition_line_number = 0
            for local_index, raw_lines in enumerate(event["raw_lines"]):
                diagnostic = diagnostics[start_index + local_index]
                diagnostic["raw_lines"] = raw_lines
                diagnostic["recognition_elapsed_ms"] = event["elapsed_ms"]
                diagnostic["recognition_completed"] = bool(raw_lines)
                for line in raw_lines:
                    recognition_line_number += 1
                    logger.debug(
                        "原始文字%d（图片%03d）：%s，置信度%.5f",
                        recognition_line_number,
                        batch_items[local_index]["image_index"],
                        line.text or "（空文字）", line.confidence,
                    )
                    logger.debug("   增强图文字框：%s", line.bbox)
            logger.debug(
                "识别完成：%d条文字，REC调用耗时：%.3fms（含方向矫正和结果整理）",
                recognition_line_number,
                event["elapsed_ms"],
            )

    # 该组只调用一次周期入口，计时包含诊断回调和结果整理。
    prepared = [
        (item["_ocr_context"]["model_input"], item["_ocr_context"]["metadata"])
        for item in items
    ]
    if cycle_kind == "正式":
        logger.info("\n【正常OCR · DET】")
    else:
        logger.info("\n【初筛淘汰图片 · 单独调试】")
        logger.info(
            "输入%d张：%s", len(items),
            format_image_numbers([item["image_index"] for item in items]),
        )
    logger.debug("\n【%s周期】开始识别，输入%d张", group_prefix, len(items))
    if cycle_kind == "仅调试":
        logger.debug("单独执行调试OCR，不参与正常图片的CLS方向判断。")

    # 将第三方后处理生成的概率图写入本次调试输出目录。
    probability_directory = (output_directory / "det_probability").resolve()
    previous_probability_directory = os.environ.get("BELTVISION_DET_PROBABILITY_DIR")
    os.environ["BELTVISION_DET_PROBABILITY_DIR"] = str(probability_directory)
    logger.debug("DET概率图保存目录：%s", probability_directory)

    cycle_started_at = perf_counter()
    results = []
    try:
        results = engine.process_preprocessed_cycle(
            prepared, diagnostic_callback=collect_diagnostics
        )
    except Exception as error:
        cycle["elapsed_ms"] = (perf_counter() - cycle_started_at) * 1000
        cycle["status"] = "failed"
        cycle["error"] = f"{type(error).__name__}: {error}"
        logger.exception("【%s周期】OCR执行失败：%s", group_prefix, cycle["error"])
    else:
        cycle["elapsed_ms"] = (perf_counter() - cycle_started_at) * 1000
        review_reason = next(
            (
                result["review_reason"]
                for result in results if result.get("review_reason")
            ),
            None,
        )
        cycle["status"] = "review_required" if review_reason else "success"
        cycle["review_reason"] = review_reason
        logger.debug(
            "【%s周期】%s，周期耗时%.3fms（含诊断输出和后处理，不含结果保存）",
            group_prefix, "待人工复核" if review_reason else "识别完成",
            cycle["elapsed_ms"],
        )
    finally:
        # 恢复本次调用之前的概率图输出目录设置。
        if previous_probability_directory is None:
            os.environ.pop("BELTVISION_DET_PROBABILITY_DIR", None)
        else:
            os.environ["BELTVISION_DET_PROBABILITY_DIR"] = previous_probability_directory
    # 显示本周期识别状态及后处理结果，保存仍沿用原有目录。
    recognition_executed = cycle.get("recognition_started")
    if recognition_executed is None:
        recognition_executed = any(
            record["kind"] == cycle_kind and record["stage"] == "recognition"
            for record in batch_records
        )
    if not recognition_executed:
        logger.info("REC：未执行，未进入 REC")
    elif "recognition_elapsed_ms" in cycle:
        logger.debug("REC模型调用累计耗时：%.3fms", cycle["recognition_elapsed_ms"])
    if cycle.get("failure_stage"):
        logger.error("失败位置：%s，已完成阶段统计保留。", cycle["failure_stage"])
        for item, diagnostic in zip(items, diagnostics):
            information = diagnostic.get("two_stage_det")
            if information and diagnostic["batch_number"] is None:
                first = information["first"]
                second = information["second"]
                logger.debug(
                    "图片%03d：首次%s框 → 裁剪%d张 → 最终%s框（本批未完成）",
                    item["image_index"], first.get("box_count", "未完成"),
                    len(information.get("crops", [])), second.get("box_count", "未完成"),
                )
    # 单独调试组将全部 REC 批次合并为一条统计。
    if cycle_kind == "仅调试" and recognition_executed:
        recognition_records = [
            record for record in batch_records
            if record["kind"] == cycle_kind and record["stage"] == "recognition"
        ]
        logger.info(
            "REC：输入%d框，%.0fms",
            sum(record["region_count"] for record in recognition_records),
            sum(record["elapsed_ms"] for record in recognition_records),
        )
    if cycle_kind == "正式":
        logger.info("\n【正常OCR · 结果】")
    logger.debug("\n【%s后处理与结果】", group_prefix)
    save_cycle_results(items, results, diagnostics, cycle, output_directory)
    skipped_numbers = [
        item["image_index"] for item in items if item["deduplication_skipped"]
    ]
    if cycle_kind == "正式":
        logger.info("\n【正常周期汇总】")
        logger.info(
            "处理%d张｜去重跳过%d张｜OCR耗时%.0fms",
            len(items), len(skipped_numbers), cycle["elapsed_ms"],
        )
    else:
        logger.info(
            "去重跳过：%s｜OCR耗时%.0fms",
            format_image_numbers(skipped_numbers), cycle["elapsed_ms"],
        )
    logger.debug(
        "Block分组、文字终选：%s",
        "完成" if cycle["status"] == "success" else "未取得完整结果",
    )
    logger.debug(
        "成功：%d张，待复核：%d张，失败：%d张",
        sum(item["status"] == "success" for item in items),
        sum(item["status"] == "review_required" for item in items),
        sum(item["status"] == "failed" for item in items),
    )

    # 使用后端事件的同一组耗时字段显示周期汇总。
    logger.debug("\n【%s耗时汇总】调试实际经过时间，含区间内诊断写盘", group_prefix)
    for field_name, label in (
        ("intermediate_elapsed_ms", "首次DET框解析完成 → 最终文字裁剪完成（各批累计）"),
        ("detection_to_recognition_elapsed_ms", "全部文字裁剪完成 → 首次REC模型调用"),
        ("first_detection_to_recognition_elapsed_ms", "周期首批DET框解析完成 → 首次REC模型调用"),
    ):
        if field_name in cycle:
            elapsed_ms = cycle[field_name]
            logger.debug(
                "  %s：%s", label,
                "未进入 REC" if elapsed_ms is None else f"{elapsed_ms:.3f}ms",
            )
    logger.debug("  REC前区间包含方向判断、输入准备及区间内诊断保存。")
    if "first_detection_to_recognition_elapsed_ms" in cycle:
        logger.debug("  周期连续时间还包含后续批次的首次DET及相关处理，不是前两项之和。")
    logger.debug("  OCR周期耗时：%.3fms", cycle["elapsed_ms"])


def run_debug(
    input_path: str | Path,
    output_root: str | Path | None = None,
    *,
    engine: BeltOCREngine | None = None,
    verbose: bool = False,
    two_stage_det_enabled: bool | None = None,
) -> dict[str, Any]:
    """处理单张图片或图片文件夹并生成调试汇总。

    Args:
        input_path: 单张图片路径或图片文件夹路径。
        output_root: 结果根目录，默认按倍率保存在 ocr_debug/output/scale_*。
        engine: 可选已初始化引擎，未传入时只创建一次并复用。
        verbose: 是否在控制台额外输出配置及坐标，文件始终保存 DEBUG 日志。
        two_stage_det_enabled: 本次调试的两阶段开关，None 表示沿用后端配置。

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
    # 检查顶部倍率，非法参数不创建目录或加载模型。
    if (
        isinstance(DEFAULT_DET_SCALE, bool)
        or not isinstance(DEFAULT_DET_SCALE, Real)
        or not math.isfinite(DEFAULT_DET_SCALE)
        or DEFAULT_DET_SCALE < 1.0
    ):
        raise ValueError("DEFAULT_DET_SCALE 必须是有限且不小于 1.0 的数值")
    det_scale = float(DEFAULT_DET_SCALE)

    # 稳定收集输入图片并准备本倍率的独立调试目录。
    started_at = perf_counter()
    input_path = Path(input_path)
    paths = collect_input_paths(input_path)
    output_directory = (
        Path(output_root) if output_root is not None
        else Path(__file__).resolve().parent / "output"
        / f"scale_{str(det_scale).replace('.', '_')}"
    )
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
    logger.info("【OCR调试启动】")
    logger.debug("  输入图片：%d张，DET实验倍率：%g", len(paths), det_scale)
    logger.debug("本次DET实验倍率：%g", det_scale)

    # 初始化一次模型并将真实加载故障记录到诊断日志。
    if engine is None and paths:
        logger.debug("初始化OCR引擎")
        try:
            engine = create_engine()
        except Exception:
            logger.exception("OCR引擎初始化失败，未执行图片OCR。")
            for handler in logger.handlers[:]:
                handler.close()
                logger.removeHandler(handler)
            raise

    if engine is not None:
        # 为本次调试复制引擎和后端外壳，模型与原配置继续复用。
        if isinstance(engine.backend, PaddleOCRBackend):
            debug_backend = copy(engine.backend)
            if two_stage_det_enabled is not None:
                debug_backend._two_stage_det_enabled = two_stage_det_enabled
            debug_backend._detection = DebugTextDetection(
                engine.backend._detection,
                det_scale,
            )
            engine = copy(engine)
            engine.backend = debug_backend
        # 启动摘要读取本次引擎实际使用的检测模式和去重参数。
        two_stage_enabled = getattr(engine.backend, "_two_stage_det_enabled", False)
        deduplication_enabled = getattr(
            engine.backend, "_det_crop_dedup_enabled", False,
        )
        deduplication_description = "关闭"
        if two_stage_enabled and deduplication_enabled:
            width_ratio = engine.backend._det_crop_dedup_width_ratio
            keep_count = engine.backend._det_crop_dedup_keep_count
            deduplication_description = f"{width_ratio * 100:g}%，每类留{keep_count}组"
        elif not two_stage_enabled:
            deduplication_description = "不适用（单次DET）"
        logger.info(
            "图片：%d张｜%s｜设备：%s", len(paths),
            "两阶段DET" if two_stage_enabled else "单次DET",
            engine.config.ocr.device.upper(),
        )
        logger.info(
            "DET batch：%d｜REC batch：%d｜文字组去重宽度差异上限：%s",
            engine.config.ocr.image_batch_size,
            engine.config.ocr.recognition_batch_size,
            deduplication_description,
        )
        logger.debug(
            "  检测模式：%s，DET batch：%d，REC batch：%d",
            "两阶段 DET" if getattr(engine.backend, "_two_stage_det_enabled", False)
            else "单次 DET",
            engine.config.ocr.image_batch_size,
            engine.config.ocr.recognition_batch_size,
        )
        logger.debug(
            "  模型：DET=%s，CLS=%s，REC=%s，设备=%s",
            engine.config.ocr.detection_model,
            engine.config.ocr.orientation_model,
            engine.config.ocr.recognition_model,
            engine.config.ocr.device,
        )
        if getattr(engine.backend, "_two_stage_det_enabled", False):
            logger.debug(
                "  裁剪参数：初步聚合%dpx，组间合并%dpx，左右扩充%dpx",
                engine.backend._det_initial_group_gap_px,
                engine.backend._det_crop_group_gap_px,
                engine.backend._det_crop_margin_px,
            )

        # 详细模式显示本次实际使用的模型及批次配置。
        for parameter_name, parameter_value in engine.config.ocr.model_dump().items():
            if parameter_name == "two_stage_det_enabled":
                parameter_value = getattr(
                    engine.backend, "_two_stage_det_enabled", parameter_value
                )
            logger.debug("OCR配置 %s=%s", parameter_name, parameter_value)

    # 逐张生成独立目录，序号避免不同后缀的同名文件相互覆盖。
    if engine is None:
        logger.info("图片：%d张｜未加载模型", len(paths))
    logger.info("\n【图片准备】")
    logger.debug("  输入图片：%d张", len(paths))
    preparation_started_at = perf_counter()
    image_results = []
    for image_index, path in enumerate(paths, start=1):
        directory_name = f"image_{image_index:03d}_{safe_output_name(path.stem)}"
        item = prepare_debug_image(
            path,
            engine,
            output_directory / directory_name,
            image_index,
        )
        image_results.append(item)
    formal_items = [item for item in image_results if item["success"] and not item["excluded"]]
    diagnostic_items = [item for item in image_results if item["success"] and item["excluded"]]
    batch_records: list[dict[str, Any]] = []
    logger.debug(
        "  ROI、初筛、图像增强：完成%d张，失败%d张",
        len(formal_items) + len(diagnostic_items),
        len(image_results) - len(formal_items) - len(diagnostic_items),
    )
    logger.debug("  通过初筛：%d张，进入正常OCR", len(formal_items))
    logger.debug("  初筛淘汰：%d张（单独执行调试OCR）", len(diagnostic_items))
    logger.debug(
        "    无字帧淘汰：%d张",
        sum(item["no_text_excluded"] for item in diagnostic_items),
    )
    logger.debug(
        "    边缘文字额外淘汰：%d张",
        sum(
            item["edge_excluded"] and not item["no_text_excluded"]
            for item in diagnostic_items
        ),
    )
    logger.debug(
        "  模型输入：%d张，准备总耗时：%.3fms（含诊断保存）",
        len(formal_items) + len(diagnostic_items),
        (perf_counter() - preparation_started_at) * 1000,
    )
    # 初筛淘汰按互斥原因统计，准备耗时包含本阶段诊断保存。
    no_text_count = sum(item["no_text_excluded"] for item in diagnostic_items)
    edge_count = sum(
        item["edge_excluded"] and not item["no_text_excluded"]
        for item in diagnostic_items
    )
    screening_description = f"通过初筛：{len(formal_items)}张｜边缘淘汰：{edge_count}张"
    if no_text_count:
        screening_description += f"｜无字淘汰：{no_text_count}张"
    logger.info(screening_description)

    # 按全局图片顺序列出边缘淘汰图片的编号和原文件名。
    if edge_count:
        excluded_labels = [
            f'{item["image_index"]:03d}'
            f'（{Path(item["_result_data"]["input"]["path"]).name}）'
            for item in diagnostic_items
            if item["edge_excluded"] and not item["no_text_excluded"]
        ]
        logger.info("边缘淘汰图片：%s", "、".join(excluded_labels))

    # 显示准备失败数量及包含诊断保存的准备耗时。
    logger.info(
        "准备失败：%d张｜耗时：%.0fms",
        len(image_results) - len(formal_items) - len(diagnostic_items),
        (perf_counter() - preparation_started_at) * 1000,
    )

    cycle_records: list[dict[str, Any]] = []
    execute_debug_cycle(
        formal_items, "正式", engine, output_directory, batch_records, cycle_records
    )
    execute_debug_cycle(
        diagnostic_items, "仅调试", engine, output_directory,
        batch_records, cycle_records,
    )
    formal_batches = [record for record in batch_records if record["kind"] == "正式"]
    diagnostic_batches = [
        record for record in batch_records if record["kind"] == "仅调试"
    ]
    formal_cycles = [record for record in cycle_records if record["kind"] == "正式"]
    diagnostic_cycles = [
        record for record in cycle_records if record["kind"] == "仅调试"
    ]

    # 汇总独立周期状态、阶段批次和真实调用耗时。
    public_image_results = [
        {key: value for key, value in item.items() if not key.startswith("_")}
        for item in image_results
    ]
    summary = {
        "det_scale": det_scale,
        "two_stage_det_enabled": getattr(
            getattr(engine, "backend", None), "_two_stage_det_enabled", False
        ),
        "total": len(paths),
        "success": sum(item["status"] == "success" for item in image_results),
        "review_required": sum(
            item["status"] == "review_required" for item in image_results
        ),
        "failed": sum(item["status"] == "failed" for item in image_results),
        "completed_count": sum(item["status"] != "failed" for item in image_results),
        "text_result_count": sum(
            item.get("has_text_result", False) for item in image_results
        ),
        "deduplication_skipped_count": sum(
            item.get("deduplication_skipped", False) for item in image_results
        ),
        "excluded": sum(item["excluded"] for item in image_results),
        "no_text_excluded_count": sum(item["no_text_excluded"] for item in image_results),
        "edge_excluded_count": sum(item["edge_excluded"] and not item["no_text_excluded"] for item in image_results),
        "elapsed_ms": (perf_counter() - started_at) * 1000,
        "images": public_image_results,
        "formal_qualified_count": len(formal_items),
        "formal_ocr_cycle_count": len(formal_cycles),
        "formal_detection_batch_count": sum(
            record["stage"] == "detection" for record in formal_batches
        ),
        "formal_recognition_call_count": sum(
            record["stage"] == "recognition" for record in formal_batches
        ),
        "formal_ocr_input_count": sum(
            record["image_count"] for record in formal_cycles
        ),
        "formal_ocr_elapsed_ms": sum(record["elapsed_ms"] for record in formal_cycles),
        "formal_ocr_line_count": sum(
            item["_result_data"].get("ocr", {}).get("line_count", 0)
            for item in formal_items
        ),
        "diagnostic_image_count": len(diagnostic_items),
        "diagnostic_ocr_cycle_count": len(diagnostic_cycles),
        "diagnostic_detection_batch_count": sum(
            record["stage"] == "detection" for record in diagnostic_batches
        ),
        "diagnostic_recognition_call_count": sum(
            record["stage"] == "recognition" for record in diagnostic_batches
        ),
        "diagnostic_ocr_elapsed_ms": sum(
            record["elapsed_ms"] for record in diagnostic_cycles
        ),
        "batches": batch_records,
        "cycles": cycle_records,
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

    # 只显示本次统计及输出位置，完整诊断数据保留在 JSON 文件。
    logger.info("\n【调试完成】")
    logger.info("处理完成：%d张", summary["completed_count"])
    logger.info("产生文字结果：%d张", summary["text_result_count"])
    logger.info("去重跳过：%d张", summary["deduplication_skipped_count"])
    logger.info(
        "待复核：%d张｜执行失败：%d张", summary["review_required"], summary["failed"],
    )
    logger.debug(
        "图片总数：%d，成功：%d，待复核：%d，失败：%d",
        summary["total"], summary["success"], summary["review_required"],
        summary["failed"],
    )
    logger.debug("正常OCR图片：%d张", len(formal_items))
    logger.debug("初筛淘汰调试图片：%d张", len(diagnostic_items))
    logger.debug(
        "准备失败：%d张",
        sum(item["_ocr_context"] is None for item in image_results),
    )
    for cycle in cycle_records:
        detection_count = sum(
            record["kind"] == cycle["kind"] and record["stage"] == "detection"
            for record in batch_records
        )
        recognition_count = sum(
            record["kind"] == cycle["kind"] and record["stage"] == "recognition"
            for record in batch_records
        )
        logger.debug(
            "%s：DET完成%d批，CLS调用%d次，方向%s，REC完成%d次调用，%s",
            "正常OCR" if cycle["kind"] == "正式" else "初筛淘汰图片调试OCR",
            detection_count, cycle["cls_calls"],
            f'{cycle["direction"]}°' if cycle["direction"] is not None else "未确定",
            recognition_count,
            {"success": "成功", "review_required": "待复核", "failed": "执行失败"}[
                cycle["status"]
            ],
        )
    if not cycle_records:
        logger.info("DET、CLS、REC均未执行：没有准备成功的图片。")
    logger.info("总耗时：%.0fms（含模型初始化、诊断保存）", summary["elapsed_ms"])
    logger.info("输出目录：%s", output_directory.resolve())
    logger.info("报告：summary.json｜诊断：debug.log")
    logger.debug("实际总耗时：%.3fms（含模型初始化和逐图诊断保存）", summary["elapsed_ms"])
    logger.debug("调试输出目录：%s", output_directory.resolve())
    logger.debug("汇总文件：%s", (output_directory / "summary.json").resolve())
    logger.debug("诊断日志：%s", log_path.resolve())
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
    parser.add_argument(
        "--two-stage-det",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="调试默认启用两阶段 DET；--no-two-stage-det 使用单次 DET",
    )
    parser.add_argument("--output", type=Path, help="本次调试输出目录")
    args = parser.parse_args()

    # 执行 OCR 调试并保留原有退出状态。
    summary = run_debug(
        args.input,
        args.output,
        verbose=args.verbose,
        two_stage_det_enabled=args.two_stage_det,
    )
    return 1 if summary["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())

