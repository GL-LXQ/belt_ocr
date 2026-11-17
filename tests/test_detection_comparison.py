"""验证三阶段对比使用相同坐标和实际 REC 文件。"""

import hashlib
import json

import cv2
import numpy as np
import pytest
from PIL import Image

from ocr_debug.compare_detection_stages import export_image_comparison, write_comparison_index
from ocr_debug.debug_ocr_image import write_image
from src.ocr_pipeline.backends.paddle_ocr_backend import PaddleOCRBackend
from src.ocr_pipeline.second_detection_image import prepare_second_detection_image


@pytest.mark.parametrize("direction", [0, 180])
@pytest.mark.parametrize("supplemental", [False, True])
def test_comparison_aligns_first_detection_and_copies_actual_rec(tmp_path, direction, supplemental):
    # 用真实图片准备函数生成两种方向的第二次 DET 输入。
    original_image = np.arange(100 * 400 * 3, dtype=np.uint8).reshape(100, 400, 3)
    original_box = np.array([[50, 30], [170, 30], [170, 50], [50, 50]], dtype=np.float32)
    image, inverse, preprocessing = prepare_second_detection_image(original_image, [original_box], 30, 300, direction)
    expected = original_box.copy()
    if direction == 180:
        expected = [299, 99] - expected
    else:
        expected[:, 0] -= 30
    expected[:, 1] += preprocessing["top_padding_px"] - preprocessing["crop_bounds"]["top"]

    # 生成同一行的两个碎框及对应完整框。
    left, top = expected.min(axis=0)
    right, bottom = expected.max(axis=0)
    merged = np.array([[left, top], [right, top], [right, bottom], [left, bottom]], dtype=np.float32)
    first_fragment = merged.copy()
    first_fragment[[1, 2], 0] = left + 40
    second_fragment = merged.copy()
    second_fragment[[0, 3], 0] = left + 50

    # 模拟正式调试保存的图片和唯一 REC 切图。
    source_directory = tmp_path / "raw/test_cls/image_001_Image_test"
    source_directory.mkdir(parents=True)
    write_image(source_directory / "input.png", image)
    write_image(source_directory / "rec.png", PaddleOCRBackend._crop_polygon(image, merged))
    crop = {
        "crop_index": 0,
        "first_box_indices": [0],
        "preprocessing": preprocessing,
    }
    result = {
        "input": {
            "path": str(tmp_path / "Image_test.bmp"),
        },
        "excluded": False,
        "ocr": {
            "orientation": {
                "direction": direction,
            },
            "raw_lines": [{
                "text": "2449787 VEGA X 6EPJ1152",
                "confidence": 0.95,
            }],
            "det_crops": ["rec.png"],
            "two_stage_det": {
                "first": {
                    "boxes": [original_box.tolist()],
                },
                "second": {
                    "final_boxes": [{
                        "crop_index": 0,
                        "box_index": 0,
                    }],
                },
                "crops": [crop],
            },
        },
    }
    result_path = source_directory / "result.json"
    result_path.write_text(json.dumps(result), encoding="utf-8")
    case = {
        "origin": "supplemental_skipped_duplicate" if supplemental else "formal",
        "input_image": str(source_directory / "input.png"),
        "raw_polygons": [first_fragment.tolist(), second_fragment.tolist()],
        "polygons": [merged.tolist()],
        "source_box_indices": [[0, 1]],
        "preprocessing": preprocessing,
        "recognition": [{
            "box_index": 0,
            "rec_input": str(source_directory / "rec.png"),
            "text": "2449787 VEGA X 6EPJ1152",
            "confidence": 0.95,
        }],
    }

    # 第一次框按方向和补边映射，未修改原框。
    output = tmp_path / "report/test_cls/Image_test"
    cases = {
        "test_cls_Image_test_group_00": case,
    }
    record = export_image_comparison(result_path, cases, output)
    group = record["groups"][0]
    np.testing.assert_array_equal(group["first_boxes"][0], expected)
    np.testing.assert_array_equal(group["first_original_boxes"][0], original_box)
    np.testing.assert_array_equal(cv2.transform(np.asarray(group["first_boxes"]), inverse)[0], original_box)
    assert group["origin"] == case["origin"]
    assert group["source_box_indices"] == [[0, 1]]

    # 三栏尺寸一致，REC 文件保持实际保存字节。
    group_directory = output / "group_01"
    sizes = [
        Image.open(group_directory / filename).size
        for filename in ("first_det.png", "second_det.png", "merged.png")
    ]
    assert sizes[0] == sizes[1] == sizes[2]
    assert Image.open(group_directory / "compare.png").width == sizes[0][0] * 3 + 24
    assert hashlib.sha256((group_directory / "rec_input_00.png").read_bytes()).digest() == hashlib.sha256(
        (source_directory / "rec.png").read_bytes()
    ).digest()
    np.testing.assert_array_equal(cv2.imread(str(group_directory / "input.png")), image)


def test_index_orders_merged_samples_first_and_has_local_filters(tmp_path):
    records = []
    for name, pair_count in (("Image_unchanged", 0), ("Image_merged", 1)):
        records.append({
            "dataset": "test_cls",
            "name": name,
            "filename": f"{name}.bmp",
            "merged_pair_count": pair_count,
            "groups": [],
            "unavailable_groups": [],
            "excluded_by_screening": False,
            "result_file": f"test_cls/{name}/result.json",
        })
    index_path = write_comparison_index(records, tmp_path)
    page = index_path.read_text(encoding="utf-8")
    assert page.index('<h2>Image_merged.bmp</h2>') < page.index('<h2>Image_unchanged.bmp</h2>')
    assert 'id="folder"' in page and 'id="changed"' in page and 'id="search"' in page
    assert '__CARDS__' not in page and '__IMAGE_COUNT__' not in page
    assert '__FOLDER_OPTIONS__' not in page
    assert 'src="http' not in page


def test_index_supports_clean_directory_without_fixed_test_options(tmp_path):
    records = [{
        "dataset": "clean",
        "name": "Image_clean",
        "filename": "Image_clean.bmp",
        "merged_pair_count": 0,
        "groups": [],
        "unavailable_groups": [],
        "excluded_by_screening": False,
        "result_file": "clean/Image_clean/result.json",
    }]
    page = write_comparison_index(records, tmp_path).read_text(encoding="utf-8")
    assert '<option value="clean">clean</option>' in page
    assert '<option value="test_cls">' not in page
    assert '__FOLDER_OPTIONS__' not in page
