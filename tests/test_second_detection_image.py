"""验证第二次 DET 的上下背景、原有倾斜和坐标还原。"""

import cv2
import numpy as np
import pytest

from src.ocr_pipeline.second_detection_image import prepare_second_detection_image


@pytest.mark.parametrize(
    "height,text_top,text_bottom,crop_top,crop_bottom,top_padding,bottom_padding",
    [
        (700, 300, 399, 94, 606, 0, 0),
        (800, 620, 719, 414, 800, 0, 126),
        (800, 80, 179, 0, 386, 126, 0),
        (228, 124, 227, 0, 228, 80, 204),
        (228, 0, 103, 0, 228, 204, 80),
        (228, 0, 111, 0, 228, 200, 84),
    ],
)
def test_vertical_background_is_balanced_without_changing_horizontal_crop(
    height,
    text_top,
    text_bottom,
    crop_top,
    crop_bottom,
    top_padding,
    bottom_padding,
):
    """裁去多余背景，补齐缺少的背景，并完整保留原有左右裁剪。"""
    image = np.arange(height * 689 * 3, dtype=np.uint8).reshape(height, 689, 3)
    original = image.copy()
    polygon = np.array([[95, text_top], [595, text_top], [595, text_bottom], [95, text_bottom]], dtype=np.float32)
    processed, inverse, report = prepare_second_detection_image(image, [polygon], 50, 639, 0)

    # 只调整上下背景，宽度仍为五百八十九像素。
    assert processed.shape == (512, 589, 3)
    assert report["crop_bounds"] == {
        "left": 0,
        "top": crop_top,
        "right_exclusive": 589,
        "bottom_exclusive": crop_bottom,
    }
    assert report["vertical_margin_px"] == 200
    assert report["top_padding_px"] == top_padding
    assert report["bottom_padding_px"] == bottom_padding

    # 保留区域像素不变，上下缺少的背景全部补黑。
    retained_height = crop_bottom - crop_top
    np.testing.assert_array_equal(
        processed[top_padding:top_padding + retained_height],
        image[crop_top:crop_bottom, 50:639],
    )
    assert not processed[:top_padding].any()
    assert not processed[top_padding + retained_height:].any()
    np.testing.assert_array_equal(image, original)
    np.testing.assert_array_equal(inverse, [[1, 0, 50], [0, 1, crop_top - top_padding]])

    # 文字上下背景至少两百像素，厚度最多相差一像素。
    top_background = text_top - crop_top + top_padding
    bottom_background = processed.shape[0] - (text_bottom - crop_top + top_padding + 1)
    assert min(top_background, bottom_background) >= 200
    assert abs(top_background - bottom_background) <= 1


def test_direction_rotation_and_original_image_offset_are_restored():
    """将补边后的局部框经过一百八十度反向映射到原始增强图。"""
    image = np.arange(246 * 689 * 3, dtype=np.uint8).reshape(246, 689, 3)
    original = image.copy()
    polygon = np.array([[95, 15], [595, 15], [595, 115], [95, 115]], dtype=np.float32)
    processed, inverse, report = prepare_second_detection_image(image, [polygon], 50, 639, 180)

    # 旋转后的真实裁剪像素完整保留，额外背景只向上下补黑。
    rotated = cv2.rotate(image[:, 50:639], cv2.ROTATE_180)
    assert processed.shape == (512, 589, 3)
    np.testing.assert_array_equal(processed[75:321], rotated)
    assert not processed[:75].any()
    assert not processed[321:].any()
    np.testing.assert_array_equal(inverse, [[-1, 0, 638], [0, -1, 320]])
    np.testing.assert_array_equal(image, original)
    assert report["top_padding_px"] == 75
    assert report["bottom_padding_px"] == 191

    # 正向框的首尾顺序还原后，与第一次检测的原图框一致。
    prepared_polygon = np.array([[43, 205], [543, 205], [543, 305], [43, 305]], dtype=np.float32)
    restored = cv2.transform(prepared_polygon[None], inverse)[0][[2, 3, 0, 1]]
    np.testing.assert_array_equal(restored, polygon)


@pytest.mark.parametrize("direction", [0, 180])
@pytest.mark.parametrize("angle", [-4.0, 4.0])
def test_text_tilt_and_pixels_are_preserved_with_coordinate_round_trip(direction, angle):
    """保留正负倾斜，验证两个周期方向下的像素和坐标往返。"""
    image = np.arange(200 * 700 * 3, dtype=np.uint8).reshape(200, 700, 3)
    horizontal = np.array([[150, 65], [550, 65], [550, 95], [150, 95]], dtype=np.float32)
    tilt_matrix = cv2.getRotationMatrix2D((350, 100), -angle, 1.0)
    polygon = cv2.transform(horizontal[None], tilt_matrix)[0]
    processed, inverse, report = prepare_second_detection_image(image, [polygon], 70, 630, direction)

    # 仅改变周期方向和位置，文字行原有倾斜保持不变。
    forward = cv2.invertAffineTransform(inverse)
    transformed = cv2.transform(polygon[None], forward)[0]
    assert np.ptp(transformed[:2, 1]) == pytest.approx(np.ptp(polygon[:2, 1]), abs=1e-4)
    assert processed.shape[0] % 32 == 0
    assert float(transformed[:, 1].min()) >= 200
    assert processed.shape[0] - 1 - float(transformed[:, 1].max()) >= 200
    recovered = cv2.transform(transformed[None], inverse)[0]
    np.testing.assert_allclose(recovered, polygon, atol=1e-4, rtol=0)

    # 方向校正后的源像素原样保留，不进行插值缩放或小角度旋转。
    corrected_image = image[:, 70:630]
    if direction == 180:
        corrected_image = cv2.rotate(corrected_image, cv2.ROTATE_180)
    bounds = report["crop_bounds"]
    retained = corrected_image[bounds["top"]:bounds["bottom_exclusive"]]
    top_padding = report["top_padding_px"]
    np.testing.assert_array_equal(processed[top_padding:top_padding + retained.shape[0]], retained)


def test_all_first_detection_boxes_define_vertical_range():
    """使用当前裁剪组全部文字框的整体上下范围。"""
    image = np.full((700, 600, 3), 123, dtype=np.uint8)
    polygons = [
        np.array([[40, 250], [200, 250], [200, 279], [40, 279]], dtype=np.float32),
        np.array([[300, 370], [550, 370], [550, 399], [300, 399]], dtype=np.float32),
    ]
    processed, inverse, report = prepare_second_detection_image(image, polygons, 30, 570, 0)
    assert processed.shape == (576, 540, 3)
    assert report["text_vertical_range"] == {
        "top": 250,
        "bottom_exclusive": 400,
    }
    np.testing.assert_array_equal(processed, image[37:613, 30:570])
    np.testing.assert_array_equal(inverse, [[1, 0, 30], [0, 1, 37]])


def test_fractional_text_edges_are_rounded_outward():
    """浮点框向外取整，保留上下边界像素。"""
    image = np.full((400, 200, 3), 123, dtype=np.uint8)
    polygon = np.array([[20, 150.2], [180, 150.2], [180, 249.7], [20, 249.7]], dtype=np.float32)
    processed, inverse, report = prepare_second_detection_image(image, [polygon], 0, 200, 0)
    assert processed.shape == (512, 200, 3)
    assert report["text_vertical_range"] == {
        "top": 150,
        "bottom_exclusive": 251,
    }
    assert report["top_padding_px"] == 55
    assert report["bottom_padding_px"] == 57
    np.testing.assert_array_equal(processed[55:455], image)
    np.testing.assert_array_equal(inverse, [[1, 0, 0], [0, 1, -55]])


@pytest.mark.parametrize("direction", [0, 180])
def test_no_first_detection_boxes_keep_existing_full_image_fallback(direction):
    """首次零框沿用完整方向校正图，不调整背景和尺寸。"""
    image = np.arange(80 * 600 * 3, dtype=np.uint8).reshape(80, 600, 3)
    processed, inverse, report = prepare_second_detection_image(image, [], 20, 580, direction)
    expected = image[:, 20:580]
    if direction == 180:
        expected = cv2.rotate(expected, cv2.ROTATE_180)
    np.testing.assert_array_equal(processed, expected)
    assert report["vertical_margin_px"] == report["top_padding_px"] == report["bottom_padding_px"] == 0
    assert report["text_vertical_range"] is None
    expected_inverse = [[1, 0, 20], [0, 1, 0]] if direction == 0 else [[-1, 0, 579], [0, -1, 79]]
    np.testing.assert_array_equal(inverse, expected_inverse)
