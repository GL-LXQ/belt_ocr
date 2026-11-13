"""验证第二次 DET 的扶正、最少裁剪、底部补边和坐标还原。"""

import cv2
import numpy as np
import pytest

from src.ocr_pipeline.second_detection_image import prepare_second_detection_image


def test_minimum_crop_keeps_maximum_size_and_adds_bottom_background():
    """只裁尺寸零头，不沿文字上下边界紧裁。"""
    image = np.arange(246 * 689 * 3, dtype=np.uint8).reshape(246, 689, 3)
    polygon = np.array([[95, 131], [595, 131], [595, 230], [95, 230]], dtype=np.float32)
    processed, inverse, report = prepare_second_detection_image(image, [polygon], 50, 639, 0)

    # 589×246 的裁剪图只收缩到 576×224，底部增加 32px。
    assert processed.shape == (256, 576, 3)
    assert report["crop_bounds"] == {
        "left": 7,
        "top": 22,
        "right_exclusive": 583,
        "bottom_exclusive": 246,
    }
    np.testing.assert_array_equal(processed[:224], image[22:246, 57:633])
    assert not processed[224:].any()
    np.testing.assert_array_equal(inverse, [[1, 0, 57], [0, 1, 22]])
    assert report["bottom_padding_px"] == 32
    assert report["alignment_applied"]


def test_direction_rotation_and_original_image_offset_are_restored():
    """将局部框经过一百八十度反向映射到原始增强图。"""
    image = np.arange(246 * 689 * 3, dtype=np.uint8).reshape(246, 689, 3)
    original = image.copy()
    polygon = np.array([[95, 15], [595, 15], [595, 115], [95, 115]], dtype=np.float32)
    processed, inverse, report = prepare_second_detection_image(image, [polygon], 50, 639, 180)

    # 先旋转真实裁剪像素，再只裁去左右和顶部的尺寸零头。
    rotated = cv2.rotate(image[:, 50:639], cv2.ROTATE_180)
    np.testing.assert_array_equal(processed[:224], rotated[22:246, 5:581])
    np.testing.assert_array_equal(inverse, [[-1, 0, 633], [0, -1, 223]])
    np.testing.assert_array_equal(image, original)
    assert report["deskew_angle_degrees"] == 0


@pytest.mark.parametrize("direction", [0, 180])
@pytest.mark.parametrize("angle", [-4.0, 4.0])
def test_deskew_uses_first_detection_angle_and_keeps_coordinate_round_trip(direction, angle):
    """验证正负倾角、周期方向及原图坐标的往返关系。"""
    image = np.zeros((200, 700, 3), dtype=np.uint8)
    horizontal = np.array([[150, 65], [550, 65], [550, 95], [150, 95]], dtype=np.float32)
    tilt_matrix = cv2.getRotationMatrix2D((350, 100), -angle, 1.0)
    polygon = cv2.transform(horizontal[None], tilt_matrix)[0]
    processed, inverse, report = prepare_second_detection_image(image, [polygon], 70, 630, direction)

    # 扶正角度只来自第一次检测框，输出宽高保持三十二倍数。
    assert report["deskew_angle_degrees"] == pytest.approx(angle, abs=1e-5)
    assert report["alignment_applied"]
    assert processed.shape[0] % 32 == processed.shape[1] % 32 == 0
    forward = cv2.invertAffineTransform(inverse)
    transformed = cv2.transform(polygon[None], forward)[0]
    assert np.ptp(transformed[:2, 1]) == pytest.approx(0, abs=1e-4)

    # 所有第一次检测框顶点仍在未补边的文字画布内。
    assert float(transformed[:, 0].min()) >= 0
    assert float(transformed[:, 0].max()) < processed.shape[1]
    assert float(transformed[:, 1].min()) >= 0
    assert float(transformed[:, 1].max()) < processed.shape[0] - 32
    recovered = cv2.transform(transformed[None], inverse)[0]
    np.testing.assert_allclose(recovered, polygon, atol=1e-4, rtol=0)


@pytest.mark.parametrize("size", [100, 25])
def test_alignment_preserves_full_image_when_rounding_would_cut_text(size):
    """图边没有足够背景时保留全部文字，不强行裁到三十二倍数。"""
    image = np.full((size, size, 3), 123, dtype=np.uint8)
    polygon = np.array([[0, 0], [size - 1, 0], [size - 1, size - 1], [0, size - 1]], dtype=np.float32)
    processed, inverse, report = prepare_second_detection_image(image, [polygon], 0, size, 0)
    np.testing.assert_array_equal(processed[:size], image)
    assert processed.shape == (size + 32, size, 3)
    assert not report["alignment_applied"]
    assert "切到" in report["alignment_skipped_reason"]
    np.testing.assert_array_equal(inverse, np.eye(2, 3))


@pytest.mark.parametrize("direction", [0, 180])
def test_no_first_detection_boxes_keep_existing_full_image_fallback(direction):
    """首次零框沿用整图兜底，不增加扶正、尺寸裁剪或补边。"""
    image = np.arange(80 * 600 * 3, dtype=np.uint8).reshape(80, 600, 3)
    processed, inverse, report = prepare_second_detection_image(image, [], 20, 580, direction)
    expected = image[:, 20:580]
    if direction == 180:
        expected = cv2.rotate(expected, cv2.ROTATE_180)
    np.testing.assert_array_equal(processed, expected)
    assert report["deskew_angle_degrees"] == report["bottom_padding_px"] == 0
    assert not report["alignment_applied"]
    expected_inverse = [[1, 0, 20], [0, 1, 0]] if direction == 0 else [[-1, 0, 579], [0, -1, 79]]
    np.testing.assert_array_equal(inverse, expected_inverse)
