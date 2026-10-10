"""验证独立 OCR 调试工具的输出和错误隔离。"""

import json
import sys
from pathlib import Path
from unittest.mock import Mock

import cv2
import numpy as np
import pytest

import ocr_debug.debug_ocr_image as debug_ocr_image
import src.text_recognizer as text_recognizer
from ocr_debug.debug_ocr_image import read_image, run_debug
from src.camera.hikrobot_sdk import PIXEL_TYPE_MONO8, CameraFrame
from src.models import CycleFrame
from src.ocr.belt_edge_filter import analyze
from src.ocr.belt_no_text_filter import analyze_no_text_frame
from src.ocr.config import (
    AppConfig,
    BilateralFilterStep,
    FilterConfig,
    PreprocessConfig,
    ResizeStep,
    ROIConfig,
    TophatStep,
)
from src.ocr.engine import BeltOCREngine
from src.ocr.types import OCRLine
from src.text_recognizer import TextRecognizer


class FakeBackend:
    """记录实际模型输入并返回固定文字的测试后端。"""

    def __init__(self) -> None:
        """初始化模型输入记录列表。

        Args:
            无外部参数。

        Returns:
            None  # 测试后端已准备记录输入
        """
        self.images: list[np.ndarray] = []
        self.batch_calls = 0

    def predict(self, image: np.ndarray) -> list[OCRLine]:
        """记录单张模型输入并返回一条识别结果。

        Args:
            image: 传给 OCR 后端的图片数组。

        Returns:
            返回示例：
                [OCRLine("ABC", [1, 1, 10, 10], 0.95)]  # 固定测试文字
        """
        self.images.append(image.copy())
        return [OCRLine("ABC", [1, 1, 10, 10], 0.95)]

    def predict_batch(self, images: list[np.ndarray]) -> list[list[OCRLine]]:
        """记录批量模型输入并返回每张图片的一条识别结果。

        Args:
            images: 传给 OCR 后端的图片列表。

        Returns:
            返回示例：
                [[OCRLine("ABC", [1, 1, 10, 10], 0.95)]]  # 每张图片对应一组结果
        """
        self.batch_calls += 1
        return [self.predict(image) for image in images]


def create_engine(backend: FakeBackend) -> BeltOCREngine:
    """创建不加载真实模型的测试引擎。

    Args:
        backend: 测试 OCR 后端。

    Returns:
        返回示例：
            BeltOCREngine(...)  # 使用测试配置的引擎
    """
    config = AppConfig(
        roi=ROIConfig(enabled=False),
        filters=FilterConfig(discard_edge_lines=False),
        preprocess=PreprocessConfig(
            steps=[
                TophatStep(kernel_size=3),
                TophatStep(kernel_size=5),
                BilateralFilterStep(enabled=False),
            ]
        ),
    )
    return BeltOCREngine(config, backend=backend)


def create_roi_engine(backend: FakeBackend) -> BeltOCREngine:
    """创建启用固定 ROI 且包含禁用步骤的测试引擎。

    Args:
        backend: 测试 OCR 后端。

    Returns:
        返回示例：
            BeltOCREngine(...)  # 使用 ROI 测试配置的引擎
    """
    config = AppConfig(
        roi=ROIConfig(enabled=True, x=5, y=6, w=20, h=10),
        filters=FilterConfig(discard_edge_lines=False),
        preprocess=PreprocessConfig(steps=[BilateralFilterStep(enabled=False)]),
    )
    return BeltOCREngine(config, backend=backend)


def save_png(path: Path, image: np.ndarray) -> None:
    """使用 OpenCV 编码写入测试图片。

    Args:
        path: 测试图片路径。
        image: 测试图片数组。

    Returns:
        None  # 测试图片已保存
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    success, encoded = cv2.imencode(path.suffix.lower() or ".png", image)
    assert success
    encoded.tofile(str(path))


def test_single_image_saves_complete_flow_and_continues_after_edge_exclusion(
    tmp_path: Path,
) -> None:
    """确认边缘淘汰图片仍继续 OCR 并保存完整输出。

    Args:
        tmp_path: pytest 提供的临时目录。

    Returns:
        None  # 单图步骤、OCR 结果和实际模型输入已核对
    """
    # 创建在原始 ROI 上触发左侧边缘筛选的图片。
    image = np.zeros((100, 100), dtype=np.uint8)
    image[20:80, :1] = 255
    image_path = tmp_path / "中文目录" / "现场图片.png"
    save_png(image_path, image)
    backend = FakeBackend()

    summary = run_debug(image_path, tmp_path / "output", engine=create_engine(backend))

    # 核对淘汰记录和调试路径继续执行的 OCR 结果。
    assert summary["success"] == 1
    assert summary["excluded"] == 1
    assert len(backend.images) == 1
    assert backend.batch_calls == 1
    result_directory = tmp_path / "output" / "image_001_现场图片"
    result = json.loads(
        (result_directory / "result.json").read_text(encoding="utf-8")
    )
    assert result["edge_filter"]["excluded"] is True
    assert result["ocr"]["executed"] is True
    assert result["ocr"]["lines"][0]["text"] == "ABC"

    # 核对过滤先于增强，且调试路径继续保存全部步骤。
    assert [step["name"] for step in result["steps"]] == [
        "original",
        "roi",
        "no_text_filter",
        "edge_filter",
        "tophat",
        "tophat",
    ]
    assert result["no_text_filter"]["implemented"] is True
    assert result["no_text_filter"]["excluded"] is True
    assert result["no_text_filter"]["component_count"] == 1
    assert "black_filter" not in result
    assert result["steps"][1]["image"] == "01_roi.png"
    assert result["steps"][2]["image"] == "02_no_text_filter.png"
    assert result["steps"][3]["image"] == "03_edge_filter.png"
    assert (result_directory / result["steps"][3]["image"]).is_file()
    np.testing.assert_array_equal(
        read_image(result_directory / "model_input.png"), backend.images[0]
    )
    assert (result_directory / "ocr_result.png").is_file()

    # 使用原始 ROI 核对边缘统计、命中框和调试图片文件。
    expected_debug_path = tmp_path / "expected_edge.png"
    expected_edge = analyze(
        read_image(result_directory / "01_roi.png"),
        debug_path=expected_debug_path,
    )
    edge_step = result["steps"][3]
    assert edge_step["result"] == expected_edge.to_dict()
    assert edge_step["result"]["left_hits"] > 0
    assert edge_step["result"]["boxes"]
    for parameter_name, parameter_value in edge_step["parameters"].items():
        assert parameter_value == expected_edge.to_dict()[parameter_name]
    assert (result_directory / edge_step["image"]).is_file()
    assert edge_step["width"] == expected_edge.image_width
    assert edge_step["height"] == expected_edge.image_height
    assert edge_step["channels"] == 3


def test_folder_keeps_processing_after_invalid_image(tmp_path: Path) -> None:
    """确认文件夹中的坏图片记录错误且不阻断后续图片。

    Args:
        tmp_path: pytest 提供的临时目录。

    Returns:
        None  # 汇总数量、失败 JSON 和后续成功图片已核对
    """
    input_directory = tmp_path / "输入"
    input_directory.mkdir()
    (input_directory / "01_bad.png").write_bytes(b"invalid image")
    save_png(input_directory / "02_good.png", np.full((40, 50), 80, dtype=np.uint8))
    backend = FakeBackend()

    summary = run_debug(input_directory, tmp_path / "output", engine=create_engine(backend))

    assert summary["total"] == 2
    assert summary["success"] == 1
    assert summary["failed"] == 1
    assert len(backend.images) == 1
    saved_summary = json.loads((tmp_path / "output" / "summary.json").read_text(encoding="utf-8"))
    assert saved_summary["failed"] == 1
    failed_result = json.loads(
        (tmp_path / "output" / "image_001_01_bad" / "result.json").read_text(encoding="utf-8")
    )
    assert "error" in failed_result

    # 核对成功图片仍保留输入序号和连续的阶段图片序号。
    assert [item["image_index"] for item in summary["images"]] == [1, 2]
    result_directory = tmp_path / "output" / "image_002_02_good"
    successful_result = json.loads(
        (result_directory / "result.json").read_text(encoding="utf-8")
    )
    image_names = [
        step["image"] for step in successful_result["steps"] if step["image"]
    ]
    assert [int(name[:2]) for name in image_names] == list(range(len(image_names)))
    assert all((result_directory / name).is_file() for name in image_names)


def test_preprocess_steps_keep_order_and_duplicate_names(tmp_path: Path) -> None:
    """确认重复预处理步骤按启用顺序保存且包含统计数据。

    Args:
        tmp_path: pytest 提供的临时目录。

    Returns:
        None  # 预处理步骤顺序、文件名和统计字段已核对
    """
    image_path = tmp_path / "sample.bmp"
    save_png(image_path, np.full((40, 50), 100, dtype=np.uint8))

    summary = run_debug(image_path, tmp_path / "output", engine=create_engine(FakeBackend()))

    assert summary["success"] == 1
    result_directory = tmp_path / "output" / "image_001_sample"
    result = json.loads((result_directory / "result.json").read_text(encoding="utf-8"))
    preprocess_steps = [step for step in result["steps"] if step["name"] == "tophat"]
    assert len(preprocess_steps) == 2
    assert preprocess_steps[0]["index"] < preprocess_steps[1]["index"]
    assert preprocess_steps[0]["image"] != preprocess_steps[1]["image"]
    assert "mean_gray" in preprocess_steps[0]
    assert all(step["elapsed_ms"] >= 0 for step in preprocess_steps)
    expected_step_images = [
        "00_original.png",
        "01_roi.png",
        "02_no_text_filter.png",
        "03_edge_filter.png",
        "04_tophat.png",
        "05_tophat.png",
    ]
    actual_step_images = [
        path.name
        for path in sorted(result_directory.glob("[0-9][0-9]_*.png"))
    ]
    assert actual_step_images == expected_step_images
    assert [step["index"] for step in result["steps"]] == list(range(6))
    for step in result["steps"]:
        if step["image"] is not None:
            assert (result_directory / step["image"]).is_file()


def test_roi_and_same_stem_files_keep_separate_outputs(tmp_path: Path) -> None:
    """确认 ROI 配置生效、禁用步骤不输出且同名不同后缀不会覆盖。

    Args:
        tmp_path: pytest 提供的临时目录。

    Returns:
        None  # ROI 尺寸和两个独立结果目录已核对
    """
    input_directory = tmp_path / "images"
    input_directory.mkdir()
    image = np.full((30, 40), 100, dtype=np.uint8)
    save_png(input_directory / "same.png", image)
    save_png(input_directory / "same.jpg", image)
    backend = FakeBackend()

    summary = run_debug(input_directory, tmp_path / "output", engine=create_roi_engine(backend))

    assert summary["success"] == 2
    assert (tmp_path / "output" / "image_001_same" / "01_roi.png").is_file()
    assert (tmp_path / "output" / "image_002_same" / "01_roi.png").is_file()
    for index in (1, 2):
        result = json.loads(
            (tmp_path / "output" / f"image_{index:03d}_same" / "result.json").read_text(encoding="utf-8")
        )
        roi_step = next(step for step in result["steps"] if step["name"] == "roi")
        assert roi_step["parameters"]["actual"]["width"] == 20
        assert roi_step["parameters"]["actual"]["height"] == 10
        assert not any(step["name"] == "bilateral_filter" for step in result["steps"])


def test_repeated_run_removes_old_step_files(tmp_path: Path) -> None:
    """确认重复运行不会保留上一次的预处理图片。

    Args:
        tmp_path: pytest 提供的临时目录。

    Returns:
        None  # 第二次运行的目录只保留当前结果
    """
    image_path = tmp_path / "sample.png"
    save_png(image_path, np.full((40, 50), 100, dtype=np.uint8))
    input_directory = tmp_path / "images"
    input_directory.mkdir()
    save_png(input_directory / "sample.png", np.full((40, 50), 100, dtype=np.uint8))
    save_png(input_directory / "second.png", np.full((40, 50), 100, dtype=np.uint8))
    output_directory = tmp_path / "output"

    run_debug(input_directory, output_directory, engine=create_engine(FakeBackend()))
    assert (output_directory / "image_001_sample" / "04_tophat.png").is_file()
    assert (output_directory / "image_002_second" / "result.json").is_file()

    run_debug(image_path, output_directory, engine=create_roi_engine(FakeBackend()))

    result_directory = output_directory / "image_001_sample"
    assert not (result_directory / "04_tophat.png").exists()
    assert (result_directory / "01_roi.png").is_file()
    assert not (output_directory / "image_002_second").exists()


@pytest.mark.parametrize("image_count", [1, 2])
def test_debug_filters_raw_roi_then_enhances_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    image_count: int,
) -> None:
    """确认单图和文件夹按顺序过滤原始 ROI 并只增强一次。

    Args:
        tmp_path: pytest 提供的临时目录。
        monkeypatch: pytest 提供的临时替换工具。
        image_count: 输入图片数量，单张时直接使用文件入口。

    Returns:
        None  # 每张图片的执行顺序、调用次数和共享输入已核对
    """
    # 准备包含 ROI 和尺寸增强的测试配置及输入文件。
    backend = FakeBackend()
    engine = create_roi_engine(backend)
    engine.config.preprocess.steps = [ResizeStep(scale=2.0)]
    image_paths = []
    for image_index in range(image_count):
        image_path = tmp_path / "input" / f"sample_{image_index}.png"
        save_png(image_path, np.full((30, 40), 80 + image_index, dtype=np.uint8))
        image_paths.append(image_path)

    # 记录真实裁剪、两项过滤、增强和后端的执行顺序。
    operation_calls = Mock()
    roi_spy = Mock(wraps=debug_ocr_image.prepare_roi)
    preprocess_spy = Mock(wraps=engine.preprocessor.process)
    no_text_spy = Mock(wraps=debug_ocr_image.analyze_no_text_frame)
    edge_spy = Mock(wraps=debug_ocr_image.analyze)
    backend_spy = Mock(wraps=backend.predict_batch)
    for operation_name, operation_spy in (
        ("prepare_roi", roi_spy),
        ("no_text_filter", no_text_spy),
        ("edge_filter", edge_spy),
        ("enhance", preprocess_spy),
        ("predict_batch", backend_spy),
    ):
        operation_calls.attach_mock(operation_spy, operation_name)

    # 将记录器接入调试路径并处理指定入口。
    monkeypatch.setattr(debug_ocr_image, "prepare_roi", roi_spy)
    monkeypatch.setattr(engine.preprocessor, "process", preprocess_spy)
    monkeypatch.setattr(debug_ocr_image, "analyze_no_text_frame", no_text_spy)
    monkeypatch.setattr(debug_ocr_image, "analyze", edge_spy)
    monkeypatch.setattr(backend, "predict_batch", backend_spy)
    input_path = image_paths[0] if image_count == 1 else image_paths[0].parent
    summary = run_debug(input_path, tmp_path / "output", engine=engine)

    # 核对每张图片只有一次裁剪和增强，并按正确顺序进入过滤与 OCR。
    assert summary["success"] == image_count
    expected_operations = [
        "prepare_roi",
        "no_text_filter",
        "edge_filter",
        "enhance",
        "predict_batch",
    ]
    assert [call[0] for call in operation_calls.mock_calls] == (
        expected_operations * image_count
    )
    assert roi_spy.call_count == image_count
    assert preprocess_spy.call_count == image_count

    # 核对过滤器收到同一份原始灰度 ROI，增强后再发送给模型。
    for image_index in range(image_count):
        roi_image = no_text_spy.call_args_list[image_index].args[0]
        assert roi_image.shape == (10, 20)
        assert roi_image.ndim == 2
        assert roi_image.dtype == np.uint8
        assert preprocess_spy.call_args_list[image_index].args[0] is roi_image
        assert edge_spy.call_args_list[image_index].args[0] is roi_image
        backend_input = backend_spy.call_args_list[image_index].args[0][0]
        assert backend_input.shape == (20, 40, 3)
        assert backend_input.dtype == np.uint8
        assert backend_input is not roi_image
        result_directory = tmp_path / "output" / (
            f"image_{image_index + 1:03d}_sample_{image_index}"
        )
        np.testing.assert_array_equal(
            read_image(result_directory / "model_input.png"), backend_input
        )

        # 核对文件名无重复、图片序号连续且 JSON 能定位全部阶段图片。
        result = json.loads(
            (result_directory / "result.json").read_text(encoding="utf-8")
        )
        image_names = [step["image"] for step in result["steps"] if step["image"]]
        assert len(image_names) == len(set(image_names))
        assert [int(name[:2]) for name in image_names] == list(
            range(len(image_names))
        )
        assert all((result_directory / name).is_file() for name in image_names)


def test_black_image_is_excluded_and_reaches_debug_ocr(tmp_path: Path) -> None:
    """确认全黑图片被无字检测淘汰但继续执行调试 OCR。

    Args:
        tmp_path: pytest 提供的临时目录。

    Returns:
        None  # 全黑图片被正式淘汰但后端仍收到增强图
    """
    # 创建全黑输入并使用固定结果后端执行调试流程。
    image_path = tmp_path / "black.png"
    save_png(image_path, np.zeros((40, 50), dtype=np.uint8))
    backend = FakeBackend()
    summary = run_debug(image_path, tmp_path / "output", engine=create_engine(backend))

    # 核对无字检测结果和调试路径继续执行 OCR。
    result_directory = tmp_path / "output" / "image_001_black"
    result = json.loads(
        (result_directory / "result.json").read_text(encoding="utf-8")
    )
    assert summary["success"] == 1
    assert summary["excluded"] == 1
    assert result["no_text_filter"]["implemented"] is True
    assert result["no_text_filter"]["excluded"] is True
    assert result["no_text_filter"]["component_count"] == 0
    no_text_step = next(
        step for step in result["steps"] if step["name"] == "no_text_filter"
    )
    assert no_text_step["result"] == result["no_text_filter"]
    assert "black_filter" not in result
    assert all(step["name"] != "black_filter" for step in result["steps"])

    # 核对最终模型输入仍是黑色 BGR 图且 OCR 已执行。
    assert result["ocr"]["executed"] is True
    assert len(backend.images) == 1
    assert backend.images[0].shape == (40, 50, 3)
    assert not np.any(backend.images[0])
    np.testing.assert_array_equal(
        read_image(result_directory / "model_input.png"), backend.images[0]
    )


def test_debug_model_input_matches_text_recognizer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """确认调试输入与正式帧准备的增强图和坐标还原结果一致。

    Args:
        tmp_path: pytest 提供的临时目录。

    Returns:
        None  # 模型输入、ROI 元数据、坐标和原始帧关联已核对
    """
    # 准备同时包含参考尺寸还原和增强缩放的配置。
    config = AppConfig(
        roi=ROIConfig(
            enabled=True,
            x=5,
            y=6,
            w=20,
            h=10,
            reference_width=40,
            reference_height=30,
            resize_to_reference=True,
        ),
        preprocess=PreprocessConfig(steps=[ResizeStep(scale=2.0)]),
        filters=FilterConfig(discard_edge_lines=False),
    )
    config_path = tmp_path / "config.yaml"
    config_path.write_text(config.model_dump_json(), encoding="utf-8")

    # 创建包含原始 Mono8 字节和帧编号的正式输入。
    image = np.tile(np.arange(80, dtype=np.uint8), (60, 1))
    for position_x in (20, 28, 36, 44):
        image[12:32, position_x:position_x + 6] = 255
    camera_frame = CameraFrame(
        camera_serial="camera_1",
        frame_number=1,
        device_timestamp=0,
        host_timestamp=0,
        received_monotonic=1.0,
        width=80,
        height=60,
        pixel_type=PIXEL_TYPE_MONO8,
        lost_packet_count=0,
        image_bytes=image.tobytes(),
    )
    cycle_frame = CycleFrame(
        cycle_id="cycle_1",
        capture_id="capture_1",
        camera_serial="camera_1",
        frame_id="frame_1",
        captured_at="2026-10-10T00:00:00+00:00",
        captured_monotonic=1.0,
        camera_frame=camera_frame,
    )

    # 仅对正式筛选入口放行，避免坐标元数据测试依赖真实过滤阈值。
    monkeypatch.setattr(text_recognizer, "is_no_text_frame", Mock(return_value=False))
    monkeypatch.setattr(text_recognizer, "should_exclude", Mock(return_value=False))

    # 正式路径准备增强图后，通过 Worker 使用的引擎入口执行假后端。
    recognizer = TextRecognizer(config_path, ocr_pool=object())
    selection = recognizer.select_qualified_frames((cycle_frame,))
    assert len(selection.prepared_frames) == 1
    prepared_frame = selection.prepared_frames[0]
    metadata = {
        "roi_width": prepared_frame.roi_width,
        "roi_height": prepared_frame.roi_height,
        "off_x": prepared_frame.off_x,
        "off_y": prepared_frame.off_y,
        "scale_x": prepared_frame.scale_x,
        "scale_y": prepared_frame.scale_y,
        "output_scale_x": prepared_frame.output_scale_x,
        "output_scale_y": prepared_frame.output_scale_y,
        "source_path": None,
    }
    formal_backend = FakeBackend()
    formal_engine = BeltOCREngine(config, backend=formal_backend)
    formal_results = formal_engine.process_preprocessed_images([
        (prepared_frame.enhanced_image, metadata)
    ])

    # 将同一原始图片交给调试入口，比较最终模型输入和输出元数据。
    image_path = tmp_path / "sample.png"
    save_png(image_path, image)
    debug_backend = FakeBackend()
    debug_engine = BeltOCREngine(config, backend=debug_backend)
    summary = run_debug(image_path, tmp_path / "output", engine=debug_engine)
    assert summary["success"] == 1
    result_directory = tmp_path / "output" / "image_001_sample"
    result = json.loads(
        (result_directory / "result.json").read_text(encoding="utf-8")
    )
    np.testing.assert_array_equal(debug_backend.images[0], formal_backend.images[0])
    np.testing.assert_array_equal(
        read_image(result_directory / "model_input.png"),
        prepared_frame.enhanced_image,
    )
    assert result["prepare"]["metadata"] == metadata
    assert result["ocr"]["blocks"] == formal_results[0]["blocks"]
    assert result["ocr"]["lines"][0]["bbox"] == [10, 12, 20, 22]

    # 核对原始证据帧保持原对象和原始字节。
    assert selection[0] is cycle_frame
    assert prepared_frame.original_frame is cycle_frame
    assert camera_frame.image_bytes == image.tobytes()


def test_main_returns_failure_code_when_any_image_fails(monkeypatch) -> None:
    """确认命令行在存在失败图片时返回非零退出码。

    Args:
        monkeypatch: pytest 提供的临时替换工具。

    Returns:
        None  # 失败汇总返回退出码 1，成功汇总返回退出码 0
    """
    monkeypatch.setattr(sys, "argv", ["debug_ocr_image.py", "--input", "sample.png"])
    monkeypatch.setattr(
        debug_ocr_image,
        "run_debug",
        lambda input_path: {"failed": 1},
    )
    assert debug_ocr_image.main() == 1

    monkeypatch.setattr(
        debug_ocr_image,
        "run_debug",
        lambda input_path: {"failed": 0},
    )
    assert debug_ocr_image.main() == 0
