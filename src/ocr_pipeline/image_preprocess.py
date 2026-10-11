"""准备 OCR 输入图片。"""

from __future__ import annotations

from dataclasses import dataclass
from time import perf_counter
from typing import Callable

import cv2
import numpy as np

from .config import (
    BilateralFilterStep,
    CLAHEStep,
    ContrastStretchStep,
    GammaStep,
    GaussianBlurStep,
    GrayscaleStep,
    InvertStep,
    MedianBlurStep,
    MorphologyStep,
    PreprocessConfig,
    ROIConfig,
    ResizeStep,
    SharpenStep,
    ThresholdStep,
    TophatStep,
    RemoveHorizontalLinesStep,
)


@dataclass
class PreprocessResult:
    image: np.ndarray
    stages: list[tuple[str, np.ndarray]]
    scale_x: float
    scale_y: float


class ImagePreprocessor:
    """按照配置里的顺序处理图片。"""

    _INTERPOLATIONS = {
        "nearest": cv2.INTER_NEAREST,
        "linear": cv2.INTER_LINEAR,
        "cubic": cv2.INTER_CUBIC,
        "area": cv2.INTER_AREA,
        "lanczos4": cv2.INTER_LANCZOS4,
    }

    def __init__(self, config: PreprocessConfig):
        self.config = config

    @staticmethod
    def _to_uint8(image: np.ndarray) -> np.ndarray:
        if image.dtype == np.uint8:
            return image.copy()
        min_value = float(np.min(image))
        max_value = float(np.max(image))
        if max_value <= min_value:
            return np.zeros(image.shape, dtype=np.uint8)
        scaled = (image.astype(np.float32) - min_value) * (255.0 / (max_value - min_value))
        return np.clip(scaled, 0, 255).astype(np.uint8)

    @staticmethod
    def _as_gray(image: np.ndarray) -> np.ndarray:
        if image.ndim == 2:
            return image
        if image.ndim == 3 and image.shape[2] == 1:
            return image[:, :, 0]
        if image.ndim == 3 and image.shape[2] == 3:
            return cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        if image.ndim == 3 and image.shape[2] == 4:
            return cv2.cvtColor(image, cv2.COLOR_BGRA2GRAY)
        raise ValueError(f"不支持的图像形状: {image.shape}")

    @staticmethod
    def _as_bgr(image: np.ndarray) -> np.ndarray:
        if image.ndim == 2:
            return cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
        if image.ndim == 3 and image.shape[2] == 1:
            return cv2.cvtColor(image[:, :, 0], cv2.COLOR_GRAY2BGR)
        if image.ndim == 3 and image.shape[2] == 3:
            return image.copy()
        if image.ndim == 3 and image.shape[2] == 4:
            return cv2.cvtColor(image, cv2.COLOR_BGRA2BGR)
        raise ValueError(f"不支持的图像形状: {image.shape}")

    def _apply_luminance(self, image: np.ndarray, func) -> np.ndarray:
        """对灰度图或彩色图的亮度通道执行指定处理。

        Args:
            image: 待处理的灰度或彩色图像。
            func: 接收并返回单通道图像的处理函数。

        Returns:
            返回示例：
                np.zeros((100, 200, 3), dtype=np.uint8)  # 处理后的 BGR 图像
                np.zeros((100, 200), dtype=np.uint8)  # 处理后的灰度图像
        """
        if image.ndim == 2:
            return func(image)

        # 分离彩色图的亮度通道，处理后与原色彩通道合并。
        bgr = self._as_bgr(image)
        lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
        l_channel, a_channel, b_channel = cv2.split(lab)
        l_channel = func(l_channel)
        return cv2.cvtColor(cv2.merge((l_channel, a_channel, b_channel)), cv2.COLOR_LAB2BGR)

    @staticmethod
    def _contrast_stretch_gray(gray: np.ndarray, low_percentile: float, high_percentile: float) -> np.ndarray:
        low, high = np.percentile(gray, [low_percentile, high_percentile])
        if high <= low:
            return gray.copy()
        scaled = (gray.astype(np.float32) - float(low)) * (255.0 / float(high - low))
        return np.clip(scaled, 0, 255).astype(np.uint8)

    def _apply_step(self, work: np.ndarray, step) -> np.ndarray:
        """按步骤类型执行一次图像预处理。

        Args:
            work: 上一步生成的图像。
            step: 本次预处理的类型和参数。

        Returns:
            返回示例：
                np.zeros((100, 200), dtype=np.uint8)  # 当前步骤处理后的图像
        """
        if isinstance(step, GrayscaleStep):
            return self._as_gray(work)

        if isinstance(step, ResizeStep):
            return cv2.resize(
                work,
                None,
                fx=step.scale,
                fy=step.scale,
                interpolation=self._INTERPOLATIONS[step.interpolation],
            )

        if isinstance(step, GammaStep):
            # 将 Gamma 曲线转换为查找表，再替换各像素亮度。
            table = np.clip(
                np.power(np.arange(256, dtype=np.float32) / 255.0, step.gamma) * 255.0,
                0,
                255,
            ).astype(np.uint8)
            return cv2.LUT(work, table)

        if isinstance(step, GaussianBlurStep):
            return cv2.GaussianBlur(work, (step.kernel_size, step.kernel_size), step.sigma)

        if isinstance(step, MedianBlurStep):
            return cv2.medianBlur(work, step.kernel_size)

        if isinstance(step, BilateralFilterStep):
            return cv2.bilateralFilter(work, step.diameter, step.sigma_color, step.sigma_space)

        if isinstance(step, ContrastStretchStep):
            return self._apply_luminance(
                work,
                lambda gray: self._contrast_stretch_gray(
                    gray, step.low_percentile, step.high_percentile
                ),
            )

        if isinstance(step, CLAHEStep):
            clahe = cv2.createCLAHE(
                clipLimit=step.clip_limit,
                tileGridSize=(step.tile_grid_size, step.tile_grid_size),
            )
            return self._apply_luminance(work, clahe.apply)

        if isinstance(step, SharpenStep):
            if step.strength <= 0:
                return work.copy()
            blur = cv2.GaussianBlur(work, (0, 0), step.sigma)
            return cv2.addWeighted(work, 1.0 + step.strength, blur, -step.strength, 0)

        if isinstance(step, ThresholdStep):
            # 转为灰度图，并按配置选择固定、Otsu 或自适应阈值。
            gray = self._as_gray(work)
            threshold_type = cv2.THRESH_BINARY_INV if step.invert else cv2.THRESH_BINARY
            if step.method == "fixed":
                _, result = cv2.threshold(gray, step.value, 255, threshold_type)
                return result
            if step.method == "otsu":
                _, result = cv2.threshold(gray, 0, 255, threshold_type | cv2.THRESH_OTSU)
                return result
            return cv2.adaptiveThreshold(
                gray,
                255,
                cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                threshold_type,
                step.adaptive_block_size,
                step.adaptive_c,
            )

        if isinstance(step, TophatStep):
            # 使用指定形状的核提取灰度图中的局部亮区域。
            gray = self._as_gray(work)

            shapes = {
                "rect": cv2.MORPH_RECT,
                "ellipse": cv2.MORPH_ELLIPSE,
                "cross": cv2.MORPH_CROSS,
            }

            kernel = cv2.getStructuringElement(
                shapes[step.shape],
                (step.kernel_size, step.kernel_size),
            )

            return cv2.morphologyEx(
                gray,
                cv2.MORPH_TOPHAT,
                kernel,
            )
        if isinstance(step, RemoveHorizontalLinesStep):
            # 用水平长条核提取图像中的横线。
            gray = self._as_gray(work)
            line_kernel = cv2.getStructuringElement(
                cv2.MORPH_RECT,
                (step.line_length, step.line_height),
            )
            horizontal = cv2.morphologyEx(
                gray,
                cv2.MORPH_OPEN,
                line_kernel,
            )

            if step.vertical_dilate > 1:
                # 向上下扩展横线区域。
                dilate_kernel = cv2.getStructuringElement(
                    cv2.MORPH_RECT,
                    (1, step.vertical_dilate),
                )
                horizontal = cv2.dilate(horizontal, dilate_kernel, iterations=1)

            if step.strength != 1.0:
                # 调整横线图的亮度，控制后续减除幅度。
                horizontal = np.clip(
                    horizontal.astype(np.float32) * step.strength,
                    0,
                    255,
                ).astype(np.uint8)

            # 从原灰度图中减去提取的横线。
            return cv2.subtract(gray, horizontal)
        if isinstance(step, MorphologyStep):
            kernel = cv2.getStructuringElement(
                cv2.MORPH_RECT, (step.kernel_size, step.kernel_size)
            )
            operation = cv2.MORPH_OPEN if step.operation == "open" else cv2.MORPH_CLOSE
            return cv2.morphologyEx(work, operation, kernel, iterations=step.iterations)

        if isinstance(step, InvertStep):
            return cv2.bitwise_not(work)

        raise TypeError(f"不支持的预处理步骤: {type(step).__name__}")

    def process(
        self,
        image: np.ndarray,
        stage_callback: Callable[[int, object, np.ndarray, float], None] | None = None,
        *,
        enable_debug: bool = False,
    ) -> PreprocessResult:
        """按配置执行预处理并返回最终图像和可选的阶段图像。

        Args:
            image: 待处理的非空图像。
            stage_callback: 每个启用步骤完成后调用的调试回调，参数依次为步骤序号、步骤配置、图片和耗时毫秒数。
            enable_debug: 是否保留每个启用步骤的独立图像副本。

        Returns:
            返回示例：
                PreprocessResult(
                    image=np.zeros((100, 200, 3), dtype=np.uint8),  # 最终 BGR 图像
                    stages=[],  # 未开启调试时为空，开启调试时按顺序保存阶段图像副本
                    scale_x=1.0,  # 相对输入宽度的缩放比例
                    scale_y=1.0,  # 相对输入高度的缩放比例
                )
        """
        # 检查输入图像并统一到 8 位像素格式。
        if image is None or image.size == 0:
            raise ValueError("预处理收到空图像")

        original_h, original_w = image.shape[:2]
        work = self._to_uint8(image)

        # 未启用预处理时只转换为 BGR 格式。
        if not self.config.enabled:
            return PreprocessResult(
                image=self._as_bgr(work),
                stages=[],
                scale_x=1.0,
                scale_y=1.0,
            )

        # 依次执行启用的步骤。
        stages: list[tuple[str, np.ndarray]] = []
        for step_index, step in enumerate(self.config.steps):
            if not step.enabled:
                continue
            started_at = perf_counter()
            work = self._apply_step(work, step)
            elapsed_ms = (perf_counter() - started_at) * 1000

            # 调试保存和回调各自保留独立快照，避免后续步骤修改已交付的图片。
            if enable_debug:
                stages.append((step.type, work.copy()))
            if stage_callback is not None:
                stage_callback(step_index, step, work.copy(), elapsed_ms)

        # 根据最终尺寸计算缩放比例，供识别框坐标还原使用。
        final_h, final_w = work.shape[:2]
        return PreprocessResult(
            image=self._as_bgr(work),
            stages=stages,
            scale_x=final_w / original_w,
            scale_y=final_h / original_h,
        )


# ROI 准备


@dataclass(frozen=True)
class PreparedROI:
    """保存裁剪后的 ROI 和还原原图坐标所需的信息。"""

    image: np.ndarray
    off_x: int
    off_y: int
    output_scale_x: float
    output_scale_y: float

    @property
    def offset_x(self) -> int:
        """返回 ROI 在参考图片中的横向偏移。

        Args:
            无外部参数。

        Returns:
            100  # ROI 横向偏移示例
        """
        return self.off_x

    @property
    def offset_y(self) -> int:
        """返回 ROI 在参考图片中的纵向偏移。

        Args:
            无外部参数。

        Returns:
            200  # ROI 纵向偏移示例
        """
        return self.off_y


def prepare_roi(image: np.ndarray, config: ROIConfig) -> PreparedROI:
    """按配置缩放并裁剪图片，返回 ROI 和坐标还原信息。

    Args:
        image: 原始图片数组，形状为高度、宽度或高度、宽度、通道数。
        config: ROI 配置，包含开关、区域位置和参考尺寸参数。

    Returns:
        PreparedROI(
            image=array(...),  # 连续存储的 ROI 图片
            off_x=100,  # ROI 在参考图片中的横向偏移
            off_y=200,  # ROI 在参考图片中的纵向偏移
            output_scale_x=1.0,  # 参考图片横坐标还原到原图的比例
            output_scale_y=1.0,  # 参考图片纵坐标还原到原图的比例
        )

    Raises:
        ValueError: 图片尺寸与参考尺寸不一致且未允许缩放，或 ROI 无有效面积。
    """
    if not isinstance(image, np.ndarray) or image.ndim not in (2, 3):
        raise ValueError("输入图片必须是二维灰度图或三维通道图")
    image_height, image_width = image.shape[:2]
    if image_height <= 0 or image_width <= 0:
        raise ValueError("输入图片面积必须大于 0")
    roi_source = image
    output_scale_x = 1.0
    output_scale_y = 1.0

    # 启用参考尺寸缩放时，先将整张图片调整到参考大小。
    if config.enabled and config.resize_to_reference:
        reference_width = config.reference_width
        reference_height = config.reference_height
        if reference_width is None or reference_height is None:
            raise ValueError("自动缩放需要配置 ROI 参考尺寸")
        if (image_width, image_height) != (reference_width, reference_height):
            roi_source = cv2.resize(
                image,
                (reference_width, reference_height),
                interpolation=cv2.INTER_LINEAR,
            )
            output_scale_x = image_width / reference_width
            output_scale_y = image_height / reference_height

    source_height, source_width = roi_source.shape[:2]
    if not config.enabled:
        return PreparedROI(
            image=np.ascontiguousarray(roi_source),
            off_x=0,
            off_y=0,
            output_scale_x=output_scale_x,
            output_scale_y=output_scale_y,
        )

    # 参考尺寸不同时按比例调整 ROI，未允许调整时直接报告配置错误。
    roi_x, roi_y, roi_width, roi_height = config.x, config.y, config.w, config.h
    if config.reference_width and config.reference_height:
        if (source_width, source_height) != (
            config.reference_width,
            config.reference_height,
        ):
            if not config.scale_if_size_changes:
                raise ValueError(
                    f"图像尺寸 {source_width}x{source_height} 与 ROI 参考尺寸 "
                    f"{config.reference_width}x{config.reference_height} 不一致"
                )
            scale_x = source_width / config.reference_width
            scale_y = source_height / config.reference_height
            roi_x = round(roi_x * scale_x)
            roi_y = round(roi_y * scale_y)
            roi_width = round(roi_width * scale_x)
            roi_height = round(roi_height * scale_y)

    # 将 ROI 限制在图片内，并拒绝空区域。
    roi_x = max(0, roi_x)
    roi_y = max(0, roi_y)
    roi_right = min(source_width, roi_x + roi_width)
    roi_bottom = min(source_height, roi_y + roi_height)
    if roi_right <= roi_x or roi_bottom <= roi_y:
        raise ValueError("ROI 超出图像范围或面积为 0")

    return PreparedROI(
        image=np.ascontiguousarray(roi_source[roi_y:roi_bottom, roi_x:roi_right]),
        off_x=roi_x,
        off_y=roi_y,
        output_scale_x=output_scale_x,
        output_scale_y=output_scale_y,
    )


ROIResult = PreparedROI
