"""使用真实周期核心验证调试判向、裁剪保存和失败边界。"""

import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
import numpy as np
import pytest

from ocr_debug import debug_ocr_image as debug
from src.ocr_pipeline.backends.paddle_ocr_backend import PaddleOCRBackend
from src.ocr_pipeline.config import GrayscaleStep, OcrPipelineConfig, PreprocessConfig, ROIConfig
from src.ocr_pipeline.image_filters import EdgeFilterResult, NoTextFilterResult
from src.ocr_pipeline.ocr_engine import BeltOCREngine
from src.ocr_pipeline.second_detection_image import prepare_second_detection_image
from test_two_stage_detection import create_polygon


class RecordingModels:
    """记录两阶段模型输入，按图片编号返回模拟文字框。"""

    def __init__(self):
        self.detection_calls = []
        self.recognition_calls = []
        self.polygons = {}
        self.fail_at = None

    def detect(self, *, input, batch_size, **kwargs):
        self.detection_calls.append((input, batch_size))
        if len(self.detection_calls) == self.fail_at:
            raise RuntimeError("模拟 DET 失败")

        # 从真实像素行读取图片编号，跳过顶部黑色补边。
        results = []
        for image in input:
            source_top = int(np.flatnonzero(image[:, 0, 0])[0])
            identifier = int(image[source_top, 0, 0])
            polygons = self.polygons.get(identifier, [create_polygon(40, 100), create_polygon(140, 180)])

            # 将模拟框平移到补边后的实际图片区域。
            offset = np.array([0, source_top], dtype=np.float32)
            results.append({
                "dt_polys": [polygon + offset for polygon in polygons],
            })
        return results

    def recognize(self, *, input, batch_size):
        self.recognition_calls.append((input, batch_size))
        return [{"rec_text": "1234567A", "rec_score": 0.99} for image in input]


@pytest.fixture
def debug_cycle(tmp_path, monkeypatch):
    """使用真实引擎和两种模拟模型创建独立调试环境。"""
    models = RecordingModels()
    constructors = SimpleNamespace(
        TextDetection=Mock(return_value=SimpleNamespace(predict=models.detect)),
        TextRecognition=Mock(return_value=SimpleNamespace(predict=models.recognize)),
    )
    monkeypatch.setitem(sys.modules, "paddleocr", constructors)
    configuration = OcrPipelineConfig(
        roi=ROIConfig(x=0, y=0, w=240, h=100),
        preprocess=PreprocessConfig(steps=[GrayscaleStep()]),
    )
    configuration.ocr.image_batch_size = 8
    configuration.ocr.recognition_batch_size = 5
    backend = PaddleOCRBackend(configuration.ocr)
    engine = BeltOCREngine(configuration, backend=backend)

    # 流程专项让图片通过初筛，筛选专项单独替换对应结果。
    monkeypatch.setattr(
        debug, "analyze_no_text_frame",
        lambda image, **options: NoTextFilterResult(False, 8, 5, [], None),
    )
    monkeypatch.setattr(
        debug, "analyze_edge_text",
        lambda image, **options: EdgeFilterResult(
            False, (0, image.shape[0]), image.shape[1], image.shape[0], .03, 7, 2., 10, 20, 0, 30, 0, 0, []
        ),
    )
    input_directory = tmp_path / "input"
    input_directory.mkdir()
    return SimpleNamespace(
        models=models,
        engine=engine,
        input_directory=input_directory,
        output_directory=tmp_path / "output",
    )


def write_inputs(directory, count):
    """保存带编号和不对称像素的图片，供旋转前后比对。"""
    images = []
    for identifier in range(1, count + 1):
        image = np.full((100, 240, 3), identifier, dtype=np.uint8)
        image[15:25, 42:72] = 100 + identifier
        debug.write_image(directory / f"{identifier:03d}.bmp", image)
        images.append(image)
    return images


def read_result(output_directory, identifier):
    directory = output_directory / f"image_{identifier:03d}_{identifier:03d}"
    return json.loads((directory / "result.json").read_text(encoding="utf-8"))


def test_debug_saves_raw_and_merged_boxes_and_actual_rec_image(debug_cycle):
    write_inputs(debug_cycle.input_directory, 1)
    first_polygons = [create_polygon(10, 80), create_polygon(120, 150), create_polygon(180, 210)]
    second_polygons = [create_polygon(10, 50, 210, 230), create_polygon(65, 200, 210, 230)]

    def detect(*, input, batch_size, **kwargs):
        debug_cycle.models.detection_calls.append((input, batch_size))
        polygons = first_polygons if len(debug_cycle.models.detection_calls) == 1 else second_polygons
        return [{"dt_polys": polygons}]

    # 只模拟模型输出，合并和诊断均走正式入口。
    debug_cycle.engine.backend._detection.predict = detect
    debug.run_debug(debug_cycle.input_directory, debug_cycle.output_directory, engine=debug_cycle.engine)
    result = read_result(debug_cycle.output_directory, 1)
    information = result["ocr"]["two_stage_det"]
    directory = debug_cycle.output_directory / "image_001_001"
    crop = information["crops"][0]

    # JSON 保留原始两个框及唯一合并框的对应关系。
    assert crop["source_box_indices"] == [[0, 1]]
    assert crop["raw_boxes"] == [polygon.tolist() for polygon in second_polygons]
    assert information["second"]["second_det_raw_box_count"] == 2
    assert information["second"]["second_det_merged_box_count"] == 1

    # 两种框图分别展示原框和实际送入裁剪的最终框。
    input_image = debug.read_image(directory / crop["input_image"])
    for key, polygons in (("raw_detection_image", second_polygons), ("detection_image", crop["boxes"])):
        expected = input_image.copy()
        for polygon in polygons:
            cv2.polylines(expected, [np.asarray(polygon, dtype=np.int32)], True, (0, 0, 255), 1)
        np.testing.assert_array_equal(debug.read_image(directory / crop[key]), expected)

    # 保存的 REC 图片与模型实际接收的整行逐像素一致。
    recognized = debug_cycle.models.recognition_calls[0][0]
    assert len(recognized) == 1
    saved = debug.read_image(directory / "det/second_det_crops/crop_01.png")
    np.testing.assert_array_equal(saved, recognized[0])


def test_debug_keeps_split_boxes_aligned_with_merge_sources(debug_cycle):
    image = np.zeros((100, 240, 3), dtype=np.uint8)
    image[7:22, 32:63] = 160
    image[33:48, 32:63] = 120
    image[7:22, 70:106] = 210
    image[33:48, 70:106] = 90
    debug.write_image(debug_cycle.input_directory / "001.bmp", image)

    first_polygons = [create_polygon(10, 80), create_polygon(120, 150), create_polygon(180, 210)]
    right_boxes = [create_polygon(68, 107, 203, 221), create_polygon(68, 107, 229, 247)]
    second_polygons = [create_polygon(30, 64, 201, 248), *right_boxes]
    debug_cycle.engine.backend._detection.predict = Mock(
        side_effect=[[{"dt_polys": first_polygons}], [{"dt_polys": second_polygons}]]
    )
    debug.run_debug(debug_cycle.input_directory, debug_cycle.output_directory, engine=debug_cycle.engine)
    information = read_result(debug_cycle.output_directory, 1)["ocr"]["two_stage_det"]
    crop = information["crops"][0]

    # 离线调试按阶段保留数量，合并配对索引只引用拆分后的直接输入。
    left_boxes = [create_polygon(30, 64, 202, 222), create_polygon(30, 64, 228, 248)]
    assert crop["second_det_raw_box_count"] == information["second"]["second_det_raw_box_count"] == 3
    assert crop["second_det_split_box_count"] == information["second"]["second_det_split_box_count"] == 4
    assert crop["second_det_merged_box_count"] == information["second"]["second_det_merged_box_count"] == 2
    assert crop["raw_boxes"] == [polygon.tolist() for polygon in [*left_boxes, *right_boxes]]
    assert crop["source_box_indices"] == [[0, 2], [1, 3]]


@pytest.mark.parametrize("direction", [0, 180])
def test_debug_saves_corrected_crops_and_original_coordinate_results(debug_cycle, direction):
    write_inputs(debug_cycle.input_directory, 3)
    widths = [70, 32, 35] if direction == 0 else [35, 32, 70]
    positions = [10, 110, 180] if direction == 0 else [10, 90, 160]
    polygons = [create_polygon(left, left + width) for left, width in zip(positions, widths)]
    debug_cycle.models.polygons = {identifier: polygons for identifier in range(1, 4)}
    summary = debug.run_debug(
        debug_cycle.input_directory, debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    assert summary["success"] == 3
    assert summary["cycles"][0]["direction"] == direction
    report = summary["cycles"][0]["orientation"]
    assert report["source_image_index"] == 1
    assert report["selected"]["group_count"] == 3
    assert [group["height"] for group in report["selected"]["groups"]] == [40, 40, 40]

    # 第二次 DET 输入文件与模型输入逐像素一致，REC 文件保持正向。
    for identifier in range(1, 4):
        directory = debug_cycle.output_directory / f"image_{identifier:03d}_{identifier:03d}"
        result = read_result(debug_cycle.output_directory, identifier)
        information = result["ocr"]["two_stage_det"]
        saved_input = debug.read_image(
            directory / information["crops"][0]["input_image"]
        )
        actual_input = debug_cycle.models.detection_calls[identifier][0][0]
        np.testing.assert_array_equal(saved_input, actual_input)
        original = debug.read_image(directory / "model_input.png")
        crop = information["crops"][0]
        expected, inverse, preprocessing = prepare_second_detection_image(
            original, polygons, crop["crop_x1"], crop["crop_x2"], direction
        )
        np.testing.assert_array_equal(saved_input, expected)
        assert crop["preprocessing"] == preprocessing
        assert [crop["width"], crop["height"]] == [expected.shape[1], expected.shape[0]]
        assert saved_input.shape[0] % 32 == 0
        assert saved_input.shape[1] == crop["crop_x2"] - crop["crop_x1"]
        assert preprocessing["vertical_margin_px"] == 200
        assert not saved_input[:preprocessing["top_padding_px"]].any()
        assert not saved_input[-preprocessing["bottom_padding_px"]:].any()

        # 检测框叠加在实际第二次 DET 输入上。
        expected_overlay = saved_input.copy()
        offset = np.array([0, preprocessing["top_padding_px"]], dtype=np.float32)
        second_polygons = [polygon + offset for polygon in polygons]
        for polygon in second_polygons:
            cv2.polylines(expected_overlay, [polygon.astype(np.int32)], True, (0, 0, 255), 1)
        saved_overlay = debug.read_image(directory / crop["detection_image"])
        np.testing.assert_array_equal(saved_overlay, expected_overlay)

        # 第二次 DET 的框还原到原图。
        expected_boxes = []
        for polygon in second_polygons:
            restored = cv2.transform(polygon[None], inverse)[0]
            if direction == 180:
                restored = restored[[2, 3, 0, 1]]
            expected_boxes.append([*restored.min(axis=0), *restored.max(axis=0)])
        actual_boxes = [
            [*np.min(box["polygon"], axis=0), *np.max(box["polygon"], axis=0)]
            for box in information["second"]["final_boxes"]
        ]
        assert sorted(actual_boxes) == sorted(expected_boxes)
        assert sorted(line["bbox"] for line in result["ocr"]["raw_lines"]) == sorted(expected_boxes)

        # 各图片的裁剪计划保留原始编号。
        assert information["source_image_index"] == identifier
        assert result["ocr"]["orientation"]["source_image_index"] == 1
        assert not (directory / "cls").exists()
        assert "cls_inputs" not in result["ocr"]
    saved_recognition = [
        debug.read_image(
            debug_cycle.output_directory
            / f"image_{identifier:03d}_{identifier:03d}"
            / path
        )
        for identifier in range(1, 4)
        for path in read_result(debug_cycle.output_directory, identifier)["ocr"][
            "det_crops"
        ]
    ]
    actual_recognition = [
        image
        for images, batch_size in debug_cycle.models.recognition_calls
        for image in images
    ]
    assert len(saved_recognition) == len(actual_recognition) == 9
    for saved, actual in zip(saved_recognition, actual_recognition):
        np.testing.assert_array_equal(saved, actual)


@pytest.mark.parametrize(
    "widths_by_image, selected_identifier, direction",
    [
        ([[35, 70], [70, 35], [70, 30, 35]], 3, 0),
        ([[35, 70, 30], [70, 70, 30], [40, 60]], 3, 180),
        ([[70, 30, 35], [70, 30, 35], [35, 30, 70], [35, 30, 70], [35, 30, 70]], 3, 180),
        ([[35, 70, 30], [35, 30, 70]], 2, 180),
    ],
)
def test_debug_uses_three_group_priority_and_two_group_fallback(
    debug_cycle,
    widths_by_image,
    selected_identifier,
    direction,
):
    write_inputs(debug_cycle.input_directory, len(widths_by_image))
    debug_cycle.engine.backend._image_batch_size = 2

    # 为每张图片保留独立初步组，三组候选可以位于后续 DET 批次。
    for identifier, widths in enumerate(widths_by_image, 1):
        left = 5
        polygons = []
        for width in widths:
            polygons.append(create_polygon(left, left + width))
            left += width + 30
        debug_cycle.models.polygons[identifier] = polygons

    # 调试输出使用正式核心的方向，并将选图索引关联回原始图片编号。
    summary = debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    report = summary["cycles"][0]["orientation"]
    assert summary["success"] == len(widths_by_image)
    assert report["source_image_index"] == selected_identifier
    assert report["direction"] == direction
    for identifier in range(1, len(widths_by_image) + 1):
        result = read_result(debug_cycle.output_directory, identifier)
        assert result["ocr"]["direction"] == direction
        assert result["ocr"]["orientation"]["source_image_index"] == selected_identifier


def test_unknown_direction_saves_first_pass_only(debug_cycle):
    write_inputs(debug_cycle.input_directory, 2)
    debug_cycle.models.polygons = {
        identifier: [create_polygon(40, 100)] for identifier in (1, 2)
    }
    summary = debug.run_debug(
        debug_cycle.input_directory, debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    assert summary["review_required"] == 2
    assert summary["failed"] == 0
    assert len(debug_cycle.models.detection_calls) == 1
    assert not debug_cycle.models.recognition_calls
    result = read_result(debug_cycle.output_directory, 1)
    assert result["ocr"]["review_reason"] == "无法确定文字方向"
    assert result["ocr"]["two_stage_det"]["second"]["status"] == "not_started"
    assert result["ocr"]["orientation"]["candidates"][0]["reason"] == "有效文字组不足两个"
    directory = debug_cycle.output_directory / "image_001_001"
    assert (directory / "det/first_det_boxes.json").exists()
    assert not (directory / "det/second_det_groups").exists()


@pytest.mark.parametrize("failed_call", [1, 2])
def test_model_failure_is_not_orientation_review(debug_cycle, failed_call):
    write_inputs(debug_cycle.input_directory, 2)
    debug_cycle.models.fail_at = failed_call
    summary = debug.run_debug(
        debug_cycle.input_directory, debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    assert summary["failed"] == 2
    assert summary["review_required"] == 0
    assert not debug_cycle.models.recognition_calls


def test_debug_and_production_return_same_blocks(debug_cycle):
    images = write_inputs(debug_cycle.input_directory, 2)
    summary = debug.run_debug(
        debug_cycle.input_directory, debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    metadata = {
        "roi_width": 240,
        "roi_height": 100,
        "off_x": 0,
        "off_y": 0,
        "scale_x": 1.0,
        "scale_y": 1.0,
        "output_scale_x": 1.0,
        "output_scale_y": 1.0,
    }
    results = debug_cycle.engine.process_preprocessed_cycle(
        [(image, metadata) for image in images]
    )
    assert summary["success"] == 2
    for identifier, result in enumerate(results, 1):
        debug_result = read_result(debug_cycle.output_directory, identifier)["ocr"]
        assert result["blocks"] == debug_result["blocks"]
        assert "direction" not in result
