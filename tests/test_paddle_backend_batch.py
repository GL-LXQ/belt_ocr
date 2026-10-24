import numpy as np
from paddlex.inference.pipelines.components.common.crop_image_regions import CropByPolys
from paddlex.inference.pipelines.components.common.sort_boxes import SortQuadBoxes

from src.ocr_pipeline.backends.paddle_ocr_backend import PaddleOCRBackend


def test_crop_polygon_matches_paddlex_without_extra_vertical_rotation():
    image = np.arange(120 * 160 * 3, dtype=np.uint8).reshape(120, 160, 3)
    polygons = [
        np.array([[10, 10], [70, 12], [68, 28], [8, 26]], dtype=np.float32),
        np.array([[90, 15], [105, 5], [120, 35], [105, 45]], dtype=np.float32),
        np.array([[20, 80], [35, 75], [45, 110], [30, 115]], dtype=np.float32),
    ]
    official_cropper = CropByPolys(det_box_type="quad")

    for polygon in polygons:
        expected = official_cropper(image, [polygon.tolist()])[0]
        actual = PaddleOCRBackend._crop_polygon(image, polygon)
        # 撤销官方对竖向行的额外 90° 旋转，保持已确定的文字方向。
        if actual.shape[0] / actual.shape[1] >= 1.5:
            expected = np.rot90(expected, 3)
        np.testing.assert_array_equal(actual, expected)


def test_sort_polygons_matches_paddlex_height_tie_breaking():
    polygons = [
        np.array([[60, 105], [80, 105], [80, 115], [60, 115]], dtype=np.float32),
        np.array([[10, 100], [30, 100], [30, 110], [10, 110]], dtype=np.float32),
        np.array([[15, 120], [35, 120], [35, 130], [15, 130]], dtype=np.float32),
        np.array([[5, 130], [25, 130], [25, 140], [5, 140]], dtype=np.float32),
    ]

    expected = SortQuadBoxes()(polygons)
    actual = PaddleOCRBackend._sort_polygons(polygons)

    assert all(np.array_equal(left, right) for left, right in zip(actual, expected))
