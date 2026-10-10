"""验证 OCR 图片初筛和边缘文字检测。"""

from dataclasses import replace
from unittest.mock import Mock

import numpy as np
import pytest

import src.text_recognizer as text_recognizer
from src.camera.hikrobot_sdk import PIXEL_TYPE_MONO8, CameraFrame, convert_mono8_frame_to_array
from src.models import CycleFrame
from src.ocr.belt_edge_filter import should_exclude
from src.ocr.belt_no_text_filter import is_no_text_frame
from src.ocr.config import ROIConfig
from src.text_recognizer import OCRProcessingError, TextRecognizer


def create_cycle_frame(frame_number: int, image: np.ndarray) -> CycleFrame:
    """根据灰度数组建立带完整元数据的周期帧。

    Args:
        frame_number: 相机帧编号。
        image: 二维 Mono8 灰度数组。

    Returns:
        CycleFrame(... )  # 包含原始图像字节和完整尺寸信息的周期帧
    """
    camera_frame = CameraFrame(
        camera_serial="camera-1",
        frame_number=frame_number,
        device_timestamp=frame_number,
        host_timestamp=frame_number,
        received_monotonic=float(frame_number),
        width=image.shape[1],
        height=image.shape[0],
        pixel_type=PIXEL_TYPE_MONO8,
        lost_packet_count=0,
        image_bytes=image.tobytes(),
    )
    return CycleFrame(
        cycle_id="cycle-1",
        capture_id="capture-1",
        camera_serial="camera-1",
        frame_id=f"capture-1-{frame_number}",
        captured_at="2026-10-09T00:00:00+00:00",
        captured_monotonic=float(frame_number),
        camera_frame=camera_frame,
    )


def create_recognizer() -> TextRecognizer:
    """建立不启动 OCR Worker 的测试识别器。

    Args:
        无外部参数。

    Returns:
        TextRecognizer(...)  # 使用测试替身 Worker 池的识别器
    """
    return TextRecognizer(ocr_pool=Mock())


def create_clustered_image(
    height: int,
    width: int,
    top: int = 20,
) -> np.ndarray:
    """创建包含四个局部聚集亮色连通域的灰度图。

    Args:
        height: 图片高度。
        width: 图片宽度。
        top: 连通域顶部位置。

    Returns:
        np.ndarray  # 包含四个疑似文字连通域的灰度图片
    """
    image = np.zeros((height, width), dtype=np.uint8)
    for position_x in (10, 25, 40, 55):
        image[top:top + 20, position_x:position_x + 4] = 255
    return image


def test_is_no_text_frame_excludes_normal_and_black_images() -> None:
    """确认没有疑似文字聚集的普通图和全黑图会被淘汰。"""
    for image in (
        np.full((8, 8), 80, dtype=np.uint8),
        np.zeros((8, 8), dtype=np.uint8),
    ):
        original_image = image.copy()

        assert is_no_text_frame(image) is True
        np.testing.assert_array_equal(image, original_image)


def test_select_qualified_frames_filters_left_right_edges_and_preserves_order() -> None:
    """确认初筛过滤左右边缘文字并保留正常帧的原始顺序。

    Args:
        无外部参数。

    Returns:
        None  # 仅正常帧进入合格结果
    """
    recognizer = create_recognizer()
    recognizer.roi_config = ROIConfig(enabled=False)
    left_edge_image = np.zeros((100, 100), dtype=np.uint8)
    left_edge_image[20:80, :4] = 255
    normal_image = create_clustered_image(100, 100)
    right_edge_image = np.zeros((100, 100), dtype=np.uint8)
    right_edge_image[20:80, -4:] = 255
    frames = tuple(
        create_cycle_frame(frame_number, image)
        for frame_number, image in enumerate(
            (left_edge_image, normal_image, right_edge_image),
            start=1,
        )
    )
    qualified_frames = recognizer.select_qualified_frames(frames)

    assert qualified_frames == (frames[1],)
    assert qualified_frames[0] is frames[1]


def test_no_text_frame_skips_edge_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    """确认无字帧淘汰后不会进入边缘文字过滤。

    Args:
        monkeypatch: pytest 提供的函数替换工具。

    Returns:
        None  # 无字帧返回空结果且边缘过滤没有调用
    """
    recognizer = create_recognizer()
    recognizer.roi_config = ROIConfig(enabled=False)
    frame = create_cycle_frame(1, np.zeros((100, 100), dtype=np.uint8))
    edge_filter = Mock(return_value=False)
    monkeypatch.setattr(text_recognizer, "should_exclude", edge_filter)

    assert recognizer.select_qualified_frames((frame,)) == ()
    edge_filter.assert_not_called()


def test_select_qualified_frames_handles_empty_and_all_filtered_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """确认空输入和全部命中过滤条件时返回空元组。

    Args:
        monkeypatch: pytest 提供的函数替换工具。

    Returns:
        None  # 两种边界输入均正确处理
    """
    recognizer = create_recognizer()
    recognizer.roi_config = ROIConfig(enabled=False)
    normal_image = create_clustered_image(100, 100)
    frames = (
        create_cycle_frame(1, normal_image),
        create_cycle_frame(2, normal_image),
    )
    monkeypatch.setattr(text_recognizer, "should_exclude", Mock(return_value=True))

    assert recognizer.select_qualified_frames(()) == ()
    assert recognizer.select_qualified_frames(frames) == ()


def test_select_qualified_frames_keeps_all_qualified_inputs_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """确认所有帧合格时保持对象身份和采集顺序。

    Args:
        monkeypatch: pytest 提供的函数替换工具。

    Returns:
        None  # 所有原始周期帧均被保留
    """
    recognizer = create_recognizer()
    recognizer.roi_config = ROIConfig(enabled=False)
    normal_image = create_clustered_image(100, 100)
    frames = (
        create_cycle_frame(1, normal_image),
        create_cycle_frame(2, normal_image),
    )
    monkeypatch.setattr(text_recognizer, "should_exclude", Mock(return_value=False))

    qualified_frames = recognizer.select_qualified_frames(frames)

    assert qualified_frames == frames
    assert qualified_frames[0] is frames[0]
    assert qualified_frames[1] is frames[1]


@pytest.mark.parametrize(
    ("side", "column_slice"),
    [("left", slice(None, 4)), ("right", slice(-4, None))],
)
def test_should_exclude_detects_edge_text(side: str, column_slice: slice) -> None:
    """确认边缘检测算法能识别左右边缘的可控疑似字符。

    Args:
        side: 当前测试的边缘名称。
        column_slice: 当前边缘对应的像素列切片。

    Returns:
        None  # 指定边缘被判定为需要过滤
    """
    image = np.zeros((100, 100), dtype=np.uint8)
    image[20:80, column_slice] = 255

    assert should_exclude(image, belt_y=(0, image.shape[0])) is True


def test_should_exclude_keeps_normal_image() -> None:
    """确认无边缘文字的正常图像不会被过滤。

    Args:
        无外部参数。

    Returns:
        None  # 正常图像通过边缘检测
    """
    image = np.full((100, 100), 80, dtype=np.uint8)

    assert should_exclude(image, belt_y=(0, image.shape[0])) is False


def test_select_qualified_frames_uses_enhanced_bgr_once_and_keeps_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """确认筛选只裁剪和增强一次，并将同一 BGR 图传给两项过滤。

    Args:
        monkeypatch: pytest 提供的函数替换工具。

    Returns:
        None  # 两项过滤输入、图像格式和原始帧元数据均已核对
    """
    recognizer = create_recognizer()
    recognizer.roi_config = ROIConfig(enabled=False)
    image = (np.arange(12, dtype=np.uint8) + 80).reshape(3, 4)
    frame = create_cycle_frame(1, image)
    original_frame = replace(frame)
    no_text_images = []
    edge_images = []
    original_prepare_roi = text_recognizer.prepare_roi
    prepare_roi_mock = Mock(wraps=original_prepare_roi)
    monkeypatch.setattr(text_recognizer, "prepare_roi", prepare_roi_mock)
    process_mock = Mock(wraps=recognizer.preprocessor.process)
    monkeypatch.setattr(recognizer.preprocessor, "process", process_mock)

    def record_no_text_check(image_array: np.ndarray) -> bool:
        """记录无字帧过滤收到的增强图片。

        Args:
            image_array: 图像增强后的 BGR 数组。

        Returns:
            False  # 测试帧保留
        """
        no_text_images.append(image_array)
        return False

    def record_edge_check(image_array: np.ndarray) -> bool:
        """记录边缘过滤收到的增强图片。

        Args:
            image_array: 图像增强后的 BGR 数组。

        Returns:
            False  # 测试帧保留
        """
        edge_images.append(image_array)
        return False

    monkeypatch.setattr(text_recognizer, "is_no_text_frame", record_no_text_check)
    monkeypatch.setattr(text_recognizer, "should_exclude", record_edge_check)
    qualified_frames = recognizer.select_qualified_frames((frame,))

    assert qualified_frames == (frame,)
    assert qualified_frames[0] is frame
    assert frame == original_frame
    assert prepare_roi_mock.call_count == 1
    assert process_mock.call_count == 1
    assert len(no_text_images) == 1
    assert len(edge_images) == 1
    enhanced_image = no_text_images[0]
    assert enhanced_image.ndim == 3
    assert enhanced_image.shape == (3, 4, 3)
    assert enhanced_image.dtype == np.uint8
    assert edge_images[0] is enhanced_image


def test_select_qualified_frames_reuses_configured_ocr_roi_height(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """确认生产尺寸图像使用现有 OCR ROI 的纵向范围并输出 BGR 图。

    Args:
        monkeypatch: pytest 提供的函数替换工具。

    Returns:
        None  # 边缘检测收到配置中的 BGR ROI 尺寸
    """
    recognizer = create_recognizer()
    image = create_clustered_image(700, 100, top=20)
    frame = create_cycle_frame(1, image)
    roi_shapes = []

    def record_edge_check(image_array: np.ndarray) -> bool:
        """记录边缘检测收到的 ROI 尺寸。

        Args:
            image_array: Mono8 转换后的图像数组。
        Returns:
            False  # 测试帧保留
        """
        roi_shapes.append(image_array.shape)
        return False

    monkeypatch.setattr(text_recognizer, "should_exclude", record_edge_check)
    qualified_frames = recognizer.select_qualified_frames((frame,))

    assert qualified_frames == (frame,)
    assert roi_shapes == [(224, 100, 3)]


def test_select_qualified_frames_raises_for_invalid_image() -> None:
    """确认异常图像会明确报告图片准备失败。

    Args:
        无外部参数。

    Returns:
            None  # 异常帧不会进入合格帧结果
    """
    recognizer = create_recognizer()
    valid_image = np.zeros((8, 8), dtype=np.uint8)
    invalid_frame = create_cycle_frame(1, valid_image)
    invalid_camera_frame = replace(invalid_frame.camera_frame, image_bytes=b"bad")
    invalid_frame = replace(invalid_frame, camera_frame=invalid_camera_frame)

    with pytest.raises(
        OCRProcessingError,
        match="图片准备失败 frame_id=capture-1-1",
    ):
        recognizer.select_qualified_frames((invalid_frame,))


def test_convert_mono8_frame_to_array_keeps_source_bytes_unchanged() -> None:
    """确认 Mono8 转换返回二维数组且不修改原始图片字节。

    Args:
        无外部参数。

    Returns:
        None  # 数组内容、形状和原始字节均已核对
    """
    image = np.array([[1, 2], [3, 4]], dtype=np.uint8)
    frame = create_cycle_frame(1, image)
    original_bytes = frame.camera_frame.image_bytes

    converted_image = convert_mono8_frame_to_array(frame.camera_frame)

    np.testing.assert_array_equal(converted_image, image)
    assert converted_image.shape == (2, 2)
    assert frame.camera_frame.image_bytes == original_bytes
