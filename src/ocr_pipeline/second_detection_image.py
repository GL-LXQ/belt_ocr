"""准备第二次 DET 图片，并保存还原原图坐标的变换。"""

import math

import cv2
import numpy as np

DETECTION_SIZE_MULTIPLE = 32
VERTICAL_BACKGROUND_MARGIN_PX = 200


def prepare_second_detection_image(
    image: np.ndarray,
    first_polygons: list[np.ndarray],
    crop_left: int,
    crop_right: int,
    direction: int,
) -> tuple[np.ndarray, np.ndarray, dict]:
    """校正周期方向，按文字范围调整上下背景，并将高度补齐为三十二倍数。

    Args:
        image: 原始增强图片。
        first_polygons: 当前裁剪组所属的第一次 DET 原图坐标框。
        crop_left: 原有横向裁剪左边界。
        crop_right: 原有横向裁剪右边界。
        direction: 当前周期的零度或一百八十度方向。

    Returns:
        第二次 DET 输入、将局部框还原到增强原图的逆变换、包含裁剪及上下补边的处理记录。
    """
    # 沿用原有左右裁剪。
    cropped_image = image[:, crop_left:crop_right]
    height, width = cropped_image.shape[:2]
    original_transform = np.eye(3, dtype=np.float64)
    original_transform[0, 2] = crop_left

    # 按当前周期方向旋转裁剪图。
    if direction == 180:
        cropped_image = cv2.rotate(cropped_image, cv2.ROTATE_180)
        original_transform[:2, :2] = -np.eye(2)
        original_transform[:2, 2] = [crop_left + width - 1, height - 1]

    # 第一次检测无框时保留完整方向校正图。
    crop_top, crop_bottom = 0, height
    top_padding, bottom_padding = 0, 0
    desired_top = 0
    text_vertical_range = None

    if first_polygons:
        # 统计方向校正后全部文字框的上下范围。
        first_points = np.concatenate(first_polygons)
        text_top = float(first_points[:, 1].min())
        text_bottom = float(first_points[:, 1].max())
        if direction == 180:
            text_top, text_bottom = height - 1 - text_bottom, height - 1 - text_top

        # 向外取整，保留文字边界像素。
        text_top = math.floor(text_top)
        text_bottom = math.ceil(text_bottom) + 1
        text_vertical_range = {
            "top": text_top,
            "bottom_exclusive": text_bottom,
        }

        # 上下各留两百像素背景，将高度补齐到三十二倍数。
        requested_height = text_bottom - text_top + 2 * VERTICAL_BACKGROUND_MARGIN_PX
        target_height = math.ceil(requested_height / DETECTION_SIZE_MULTIPLE) * DETECTION_SIZE_MULTIPLE
        extra_height = target_height - requested_height
        desired_top = text_top - VERTICAL_BACKGROUND_MARGIN_PX - extra_height // 2
        desired_bottom = text_bottom + VERTICAL_BACKGROUND_MARGIN_PX + extra_height - extra_height // 2

        # 背景过多时裁去，背景不足时记录补边厚度。
        crop_top = max(0, desired_top)
        crop_bottom = min(height, desired_bottom)
        top_padding = max(0, -desired_top)
        bottom_padding = max(0, desired_bottom - height)

    # 裁取现有背景，缺少的上下背景填黑色。
    processed_image = cv2.copyMakeBorder(
        cropped_image[crop_top:crop_bottom],
        top_padding,
        bottom_padding,
        0,
        0,
        cv2.BORDER_CONSTANT,
        value=(0, 0, 0),
    )

    # 合并上下调整、方向校正和左右裁剪的坐标偏移。
    inverse_transform = original_transform[:2].copy()
    inverse_transform[:, 2] += inverse_transform[:, 1] * desired_top
    report = {
        "direction": direction,
        "original_crop_size": [width, height],
        "processed_size": [processed_image.shape[1], processed_image.shape[0]],
        "vertical_margin_px": VERTICAL_BACKGROUND_MARGIN_PX if first_polygons else 0,
        "text_vertical_range": text_vertical_range,
        "crop_bounds": {
            "left": 0,
            "top": crop_top,
            "right_exclusive": width,
            "bottom_exclusive": crop_bottom,
        },
        "top_padding_px": top_padding,
        "bottom_padding_px": bottom_padding,
        "inverse_transform": inverse_transform.tolist(),
    }
    return (
        processed_image,
        inverse_transform,
        report,
    )
