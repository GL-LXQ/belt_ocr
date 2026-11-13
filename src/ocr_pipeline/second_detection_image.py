"""准备第二次 DET 图片，并保存还原原图坐标的变换。"""

import math

import cv2
import numpy as np

DETECTION_SIZE_MULTIPLE = 32
BOTTOM_BACKGROUND_PADDING_PX = 32


def _deskew_text_lines(image: np.ndarray, polygons: list[np.ndarray]) -> tuple[np.ndarray, np.ndarray, float]:
    """按文字行长边方向扶正整张裁剪图，并保留完整画布。"""
    # 第一次检测没有框时保留现有图片。
    if not polygons:
        return (
            image,
            np.eye(2, 3, dtype=np.float64),
            0.0,
        )

    # 分别计算文字框上下长边的平均方向。
    line_angles = []
    for polygon in polygons:
        line_direction = (polygon[1] - polygon[0]) + (polygon[2] - polygon[3])
        line_angles.append(math.degrees(math.atan2(float(line_direction[1]), float(line_direction[0]))))
    angle = float(np.median(line_angles))

    # 以各行角度的中位数旋转，并计算完整画布尺寸。
    height, width = image.shape[:2]
    matrix = cv2.getRotationMatrix2D(((width - 1) / 2, (height - 1) / 2), angle, 1.0)
    target_width = math.ceil(width * abs(matrix[0, 0]) + height * abs(matrix[0, 1]))
    target_height = math.ceil(height * abs(matrix[0, 0]) + width * abs(matrix[0, 1]))

    # 将旋转中心移到新画布中心，空白区域填黑色。
    matrix[0, 2] += (target_width - width) / 2
    matrix[1, 2] += (target_height - height) / 2
    deskewed_image = cv2.warpAffine(
        image,
        matrix,
        (target_width, target_height),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(0, 0, 0),
    )
    return (
        deskewed_image,
        matrix,
        angle,
    )


def prepare_second_detection_image(
    image: np.ndarray,
    first_polygons: list[np.ndarray],
    crop_left: int,
    crop_right: int,
    direction: int,
) -> tuple[np.ndarray, np.ndarray, dict]:
    """完成方向校正、扶正、最少裁剪和底部补边。

    Args:
        image: 原始增强图片。
        first_polygons: 当前裁剪组所属的第一次 DET 原图坐标框。
        crop_left: 原有横向裁剪左边界。
        crop_right: 原有横向裁剪右边界。
        direction: 当前周期的零度或一百八十度方向。

    Returns:
        第二次 DET 输入、将局部框还原到增强原图的逆变换、可序列化的处理记录。
    """
    # 沿用原有左右裁剪，并校正当前周期方向。
    cropped_image = image[:, crop_left:crop_right]
    height, width = cropped_image.shape[:2]
    original_transform = np.eye(3, dtype=np.float64)
    original_transform[0, 2] = crop_left
    if direction == 180:
        cropped_image = cv2.rotate(cropped_image, cv2.ROTATE_180)
        original_transform[:2, :2] = -np.eye(2)
        original_transform[:2, 2] = [crop_left + width - 1, height - 1]

    # 将第一次检测框换算到方向校正后的裁剪图。
    corrected_polygons = []
    for polygon in first_polygons:
        corrected = polygon.copy()
        corrected[:, 0] -= crop_left
        if direction == 180:
            corrected[:, 0] = width - 1 - corrected[:, 0]
            corrected[:, 1] = height - 1 - corrected[:, 1]
            corrected = corrected[[2, 3, 0, 1]]
        corrected_polygons.append(corrected)

    # 仅使用第一次检测框扶正，并保留文字的变换坐标。
    deskewed_image, deskew_matrix, angle = _deskew_text_lines(cropped_image, corrected_polygons)
    transformed_polygons = [cv2.transform(polygon[None], deskew_matrix)[0] for polygon in corrected_polygons]
    deskewed_height, deskewed_width = deskewed_image.shape[:2]
    left, top, right, bottom = 0, 0, deskewed_width, deskewed_height
    alignment_applied = False
    alignment_skipped_reason = "第一次 DET 无框，保留完整方向校正图"

    # 只去掉不足三十二像素的零头，将保留区域尽量靠近文字中心。
    if transformed_polygons:
        points = np.concatenate(transformed_polygons)
        minimum = points.min(axis=0)
        maximum = points.max(axis=0)
        center = (minimum + maximum) / 2
        aligned_width = deskewed_width // DETECTION_SIZE_MULTIPLE * DETECTION_SIZE_MULTIPLE
        aligned_height = deskewed_height // DETECTION_SIZE_MULTIPLE * DETECTION_SIZE_MULTIPLE
        aligned_left = max(0, min(round(float(center[0]) - aligned_width / 2), deskewed_width - aligned_width))
        aligned_top = max(0, min(round(float(center[1]) - aligned_height / 2), deskewed_height - aligned_height))

        # 文字范围放不下时保留完整扶正图。
        alignment_applied = bool(
            aligned_width > 0 and aligned_height > 0
            and aligned_left <= minimum[0] and aligned_left + aligned_width >= maximum[0]
            and aligned_top <= minimum[1] and aligned_top + aligned_height >= maximum[1]
        )
        alignment_skipped_reason = None if alignment_applied else "最大三十二倍数区域会切到第一次 DET 框"
        if alignment_applied:
            left, top = aligned_left, aligned_top
            right, bottom = left + aligned_width, top + aligned_height

    # 裁取真实像素，仅在有第一次检测框时向底部补三十二像素背景。
    processed_image = deskewed_image[top:bottom, left:right]
    bottom_padding = BOTTOM_BACKGROUND_PADDING_PX if first_polygons else 0
    processed_image = cv2.copyMakeBorder(
        processed_image, 0, bottom_padding, 0, 0, cv2.BORDER_CONSTANT, value=(0, 0, 0)
    )

    # 合并裁剪偏移、扶正和方向校正的逆变换。
    inverse_deskew = cv2.invertAffineTransform(deskew_matrix)
    inverse_deskew[:, 2] += inverse_deskew[:, 0] * left + inverse_deskew[:, 1] * top
    inverse_transform = (original_transform @ np.vstack([inverse_deskew, [0, 0, 1]]))[:2]
    report = {
        "direction": direction,
        "deskew_angle_degrees": angle,
        "original_crop_size": [width, height],
        "deskewed_size": [deskewed_width, deskewed_height],
        "processed_size": [processed_image.shape[1], processed_image.shape[0]],
        "alignment_applied": alignment_applied,
        "alignment_skipped_reason": alignment_skipped_reason,
        "crop_bounds": {
            "left": left,
            "top": top,
            "right_exclusive": right,
            "bottom_exclusive": bottom,
        },
        "bottom_padding_px": bottom_padding,
        "inverse_transform": inverse_transform.tolist(),
    }
    return (
        processed_image,
        inverse_transform,
        report,
    )
