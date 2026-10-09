"""提供独立的 ROI 准备逻辑。"""

from dataclasses import dataclass

import cv2
import numpy as np

from .config import ROIConfig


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
    x, y, width, height = config.x, config.y, config.w, config.h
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
            x = round(x * scale_x)
            y = round(y * scale_y)
            width = round(width * scale_x)
            height = round(height * scale_y)

    # 将 ROI 限制在图片内，并拒绝空区域。
    x = max(0, x)
    y = max(0, y)
    x2 = min(source_width, x + width)
    y2 = min(source_height, y + height)
    if x2 <= x or y2 <= y:
        raise ValueError("ROI 超出图像范围或面积为 0")

    return PreparedROI(
        image=np.ascontiguousarray(roi_source[y:y2, x:x2]),
        off_x=x,
        off_y=y,
        output_scale_x=output_scale_x,
        output_scale_y=output_scale_y,
    )


ROIResult = PreparedROI
