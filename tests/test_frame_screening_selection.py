"""验证逐帧初筛与前 24 张合格帧增强共用现有图片规则。"""

from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import numpy as np
import pytest

from src.camera.hikrobot_sdk import CameraFrame, PIXEL_TYPE_MONO8
from src.config_util import DisplacementFilterConfig
from src.ocr_pipeline.image_preprocess import ImagePreprocessor
import src.text_recognizer as text_recognizer_module


def create_recognizer():
    """创建不启动 OCR Worker 的真实图片处理器。"""
    recognizer = text_recognizer_module.TextRecognizer.__new__(
        text_recognizer_module.TextRecognizer
    )
    recognizer.roi_config = SimpleNamespace(enabled=False)
    recognizer.preprocessor = ImagePreprocessor(SimpleNamespace(enabled=False))
    recognizer.frame_debug_enabled = False
    recognizer.displacement_filter_config = DisplacementFilterConfig(enabled=False)
    return recognizer


def create_camera_frame(identifier):
    """使用不连续相机帧号和独立像素值标记每张图片。"""
    return CameraFrame(
        camera_serial="camera-1",
        frame_number=identifier * 10,
        device_timestamp=0,
        host_timestamp=0,
        received_monotonic=16.5,
        width=2,
        height=2,
        pixel_type=PIXEL_TYPE_MONO8,
        lost_packet_count=0,
        image_bytes=bytes([identifier]) * 4,
    )


def test_create_cycle_frame_preserves_identity_pixels_and_receiving_time(monkeypatch):
    # 固定当前时间和单调时间，核对接收时间换算。
    current_time = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(
        text_recognizer_module,
        "datetime",
        SimpleNamespace(now=lambda zone: current_time),
    )
    monkeypatch.setattr(text_recognizer_module.time, "monotonic", lambda: 20.0)
    recognizer = create_recognizer()
    camera_frame = create_camera_frame(3)

    # 同一份原始图片分别生成两轮身份，不修改相机帧。
    first_frame = recognizer.create_cycle_frame(
        "cycle-1", "capture-1", "camera-1", camera_frame
    )
    second_frame = recognizer.create_cycle_frame(
        "cycle-2", "capture-2", "camera-1", camera_frame
    )

    assert first_frame.cycle_id == "cycle-1"
    assert first_frame.capture_id == "capture-1"
    assert first_frame.camera_serial == "camera-1"
    assert first_frame.frame_id == "capture-1-30"
    assert second_frame.frame_id == "capture-2-30"
    assert first_frame.camera_frame is camera_frame
    assert second_frame.camera_frame is camera_frame
    assert first_frame.captured_monotonic == 16.5
    assert first_frame.captured_at == "2030-01-02T03:04:01.500000+00:00"


def test_incremental_screening_keeps_serial_selection_pixels_and_metadata(monkeypatch):
    # 分别通过无字帧和边缘规则淘汰不同图片，保留三十张合格图片。
    monkeypatch.setattr(
        text_recognizer_module,
        "analyze_no_text_frame",
        lambda image: SimpleNamespace(excluded=int(image[0, 0]) % 2 != 0),
    )
    monkeypatch.setattr(
        text_recognizer_module,
        "analyze_edge_text",
        lambda image: SimpleNamespace(excluded=int(image[0, 0]) % 6 == 0),
    )
    recognizer = create_recognizer()
    camera_frames = tuple(create_camera_frame(number) for number in range(1, 91))

    # 批量入口完成身份补充、初筛和前 24 张合格帧增强。
    serial_frames, serial_selection = recognizer.prepare_frames_for_ocr(
        "cycle-1", "capture-1", "camera-1", camera_frames
    )

    # 按采集顺序逐帧初筛，再使用共用入口增强前 24 张合格帧。
    stats = text_recognizer_module.FrameProcessingStats(len(camera_frames))
    qualified_roi_frames = []
    for frame_index, frame in enumerate(serial_frames, start=1):
        prepared_frame = recognizer._filter_frame_for_ocr(frame, frame_index, stats)
        if prepared_frame is not None:
            qualified_roi_frames.append((frame_index, prepared_frame))
    incremental_selection = recognizer.select_and_enhance_frames(
        qualified_roi_frames, stats
    )

    # 两种入口保持相同的阶段数量、原始帧顺序和统计对象。
    assert len(qualified_roi_frames) == 30
    assert len(incremental_selection) == 24
    assert tuple(incremental_selection) == tuple(serial_selection)
    assert incremental_selection.stats is stats
    assert stats.roi_frame_count == 90
    assert stats.no_text_remaining_count == 45
    assert stats.edge_remaining_count == 30
    assert stats.enhanced_count == 24
    assert stats.raw_frame_count == serial_selection.stats.raw_frame_count

    # 两种入口保留相同增强像素、ROI 坐标和缩放元数据。
    for serial_frame, incremental_frame in zip(
        serial_selection.prepared_frames, incremental_selection.prepared_frames
    ):
        np.testing.assert_array_equal(
            serial_frame.enhanced_image, incremental_frame.enhanced_image
        )
        assert replace(serial_frame, enhanced_image=None) == replace(
            incremental_frame, enhanced_image=None
        )


def test_select_and_enhance_frames_preserves_empty_selection_statistics():
    # 直接整理全部筛除的结果，保留本轮统计和空增强列表。
    recognizer = create_recognizer()
    stats = text_recognizer_module.FrameProcessingStats(raw_frame_count=5)
    selection = recognizer.select_and_enhance_frames([], stats)

    assert not selection
    assert selection.prepared_frames == ()
    assert selection.stats is stats
    assert stats.raw_frame_count == 5
    assert stats.enhanced_count == 0


def test_prepare_frames_for_ocr_keeps_zero_frame_failure():
    recognizer = create_recognizer()

    with pytest.raises(ValueError, match="cycle_id=cycle-1 本轮没有采集到任何帧"):
        recognizer.prepare_frames_for_ocr("cycle-1", "capture-1", "camera-1", ())
