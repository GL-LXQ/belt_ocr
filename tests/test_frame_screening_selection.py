"""验证逐帧初筛与整轮准备共用主备选帧和增强规则。"""

from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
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


@pytest.mark.parametrize("collect_debug", [False, True])
def test_screening_extracts_components_once_and_skips_rejected_frames(monkeypatch, collect_debug):
    """每帧只做一次模糊和连通域分析，两道初筛分别短路和计数。"""
    blank = np.zeros((60, 200), dtype=np.uint8)
    centered = blank.copy()
    centered[14:28, 80:84] = 255
    centered[14:28, 94:98] = 255

    # 第二张另加左右各一个字块，第三张仅保留中间的聚集字块。
    edged = centered.copy()
    edged[18:32, 5:9] = 255
    edged[18:32, 192:196] = 255
    frames = tuple(
        replace(create_camera_frame(index), height=60, width=200, image_bytes=image.tobytes())
        for index, image in enumerate((blank, edged, centered), start=1)
    )

    # 在正式流水线上记录图像运算和位移排序的调用。
    recognizer = create_recognizer()
    blur = Mock(wraps=cv2.GaussianBlur)
    components = Mock(wraps=cv2.connectedComponentsWithStats)
    skip_frame = Mock(wraps=recognizer._skip_frame_displacement)
    evaluate_frame = Mock(wraps=recognizer._evaluate_frame_displacement)
    monkeypatch.setattr(cv2, "GaussianBlur", blur)
    monkeypatch.setattr(cv2, "connectedComponentsWithStats", components)
    monkeypatch.setattr(recognizer, "_skip_frame_displacement", skip_frame)
    monkeypatch.setattr(recognizer, "_evaluate_frame_displacement", evaluate_frame)

    # 检查每次提取都覆盖完整原图，以及每一关的通过数。
    records = {} if collect_debug else None
    _, selected = recognizer.prepare_frames_for_ocr("cycle", "capture", "camera", frames, frame_debug_records=records)
    assert [call.args[0].shape for call in blur.call_args_list] == [(60, 200)] * 3
    assert [call.args[0].shape for call in components.call_args_list] == [(60, 200)] * 3
    assert selected.stats.no_text_remaining_count == 2
    assert selected.stats.edge_remaining_count == selected.stats.displacement_remaining_count == len(selected) == 1

    # 两种淘汰都推进位移排序，只有第三帧执行位移判定。
    assert [call.args[1] for call in skip_frame.call_args_list] == [1, 2]
    assert [call.args[1] for call in evaluate_frame.call_args_list] == [3]
    if collect_debug:
        assert records[1]["stage_outcome"] == "discard_no_text"
        assert "edge" not in records[1] and "displacement" not in records[1]
        assert records[2]["stage_outcome"] == "discard_edge" and "displacement" not in records[2]
        assert (records[2]["edge"]["left_hits"], records[2]["edge"]["right_hits"]) == (1, 1)
        assert records[2]["edge"]["boxes"] == [[5, 18, 4, 14], [192, 18, 4, 14]]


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
    # 低相位响应时保留合格帧。
    monkeypatch.setattr(cv2, "phaseCorrelate", lambda *_: ((0.0, 0.0), 0.1))

    # 分别通过无字帧和边缘规则淘汰不同图片，保留三十张合格图片。
    monkeypatch.setattr(
        text_recognizer_module,
        "analyze_no_text_frame",
        lambda image, **options: SimpleNamespace(excluded=int(image[0, 0]) % 2 != 0),
    )
    monkeypatch.setattr(
        text_recognizer_module,
        "analyze_edge_text",
        lambda image, **options: SimpleNamespace(excluded=int(image[0, 0]) % 6 == 0),
    )
    recognizer = create_recognizer()
    camera_frames = tuple(create_camera_frame(number) for number in range(1, 91))

    # 批量入口完成身份补充、初筛和主备选帧增强。
    serial_frames, serial_selection = recognizer.prepare_frames_for_ocr(
        "cycle-1", "capture-1", "camera-1", camera_frames
    )

    # 按采集顺序逐帧初筛，再使用共用入口增强入选的 24 张候选图。
    recognizer.reset_displacement_filter("cycle-1", "camera-1")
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


@pytest.mark.parametrize(("count", "target", "expected"), [
    (10, 4, [1, 4, 6, 8]),
    (9, 6, [1, 3, 4, 6, 8, 9]),
    (10, 6, [1, 4, 5, 6, 8, 9]),
    (10, 7, [1, 2, 4, 6, 8, 9, 10]),
    (10, 8, [1, 2, 4, 5, 6, 8, 9, 10]),
    (10, 10, list(range(1, 11))),
    (10, 24, list(range(1, 11))),
])
def test_mixed_candidates_select_and_mark_actual_frames(monkeypatch, count, target, expected):
    """主力图优先，备用图均匀补位，提交和调试均跟随实际选中的采集序号。"""
    primary = ((120.0, 0.0), 0.95)
    low = ((0.0, 0.0), 0.1)
    vertical = ((0.0, 4.0), 0.95)
    measurements = iter([low, vertical, primary, low, primary, vertical, primary, primary, low])
    monkeypatch.setattr(cv2, "phaseCorrelate", lambda *_: next(measurements))
    passed = SimpleNamespace(excluded=False, to_dict=lambda: {})
    monkeypatch.setattr(text_recognizer_module, "analyze_no_text_frame", lambda image, **options: passed)
    monkeypatch.setattr(text_recognizer_module, "analyze_edge_text", lambda image, **options: passed)

    frames = tuple(create_camera_frame(index) for index in range(1, count + 1))
    records = {}
    originals, selection = create_recognizer().prepare_frames_for_ocr(
        "cycle", "capture", "camera", frames, target,
        displacement_config=DisplacementFilterConfig(min_shift_px=0.5), frame_debug_records=records,
    )
    assert list(selection) == [originals[index - 1] for index in expected]
    assert selection.stats.displacement_remaining_count == count
    assert selection.stats.primary_frame_count == 5
    assert [i for i, row in records.items() if row["displacement"]["is_primary"]] == [1, 4, 6, 8, 9]
    assert {i for i, row in records.items() if row["stage_outcome"] == "truncated"} == set(records) - set(expected)


def test_prepare_frames_for_ocr_keeps_zero_frame_failure():
    recognizer = create_recognizer()

    with pytest.raises(ValueError, match="cycle_id=cycle-1 本轮没有采集到任何帧"):
        recognizer.prepare_frames_for_ocr("cycle-1", "capture-1", "camera-1", ())
