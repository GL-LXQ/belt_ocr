"""验证 OCR 按采集顺序保留前 24 张合格帧。"""

from types import SimpleNamespace

import pytest

from src.camera.hikrobot_sdk import CameraFrame, PIXEL_TYPE_MONO8
from src.config_util import DisplacementFilterConfig
from src.ocr_pipeline.image_preprocess import ImagePreprocessor
from src import text_recognizer as text_recognizer_module


@pytest.mark.parametrize("frame_count", [0, 1, 23, 24, 25, 30, 41, 48, 49, 150])
@pytest.mark.parametrize("qualified_frame_count", [1, 7, 24, 32])
def test_select_first_qualified_frames_preserves_capture_order_and_pixels(
    monkeypatch,
    frame_count,
    qualified_frame_count,
):
    # 保留真实图片转换和增强入口，让全部图片通过初筛。
    recognizer = text_recognizer_module.TextRecognizer.__new__(text_recognizer_module.TextRecognizer)
    recognizer.preprocessor = ImagePreprocessor(SimpleNamespace(enabled=False))
    recognizer.frame_debug_enabled = False
    recognizer.displacement_filter_config = DisplacementFilterConfig(enabled=False)
    monkeypatch.setattr(text_recognizer_module, "analyze_no_text_frame", lambda image: SimpleNamespace(excluded=False))
    monkeypatch.setattr(text_recognizer_module, "analyze_edge_text", lambda image: SimpleNamespace(excluded=False))

    # 使用递减的相机编号，保持输入顺序与编号排序不同。
    frames = []
    for frame_index in range(frame_count):
        camera_frame = CameraFrame(
            camera_serial="camera-1",
            frame_number=1000 - frame_index * 3,
            device_timestamp=frame_index,
            host_timestamp=frame_index,
            received_monotonic=float(frame_index),
            width=2,
            height=2,
            pixel_type=PIXEL_TYPE_MONO8,
            lost_packet_count=0,
            image_bytes=bytes([frame_index]) * 4,
        )
        frames.append(recognizer.create_cycle_frame("cycle-1", "capture-1", "camera-1", camera_frame))

    # 按目标数量保留最早采集的合格图片。
    selection = recognizer.select_qualified_frames(tuple(frames), qualified_frame_count)
    expected_frames = tuple(frames[:qualified_frame_count])
    assert tuple(selection) == expected_frames
    assert selection.stats.raw_frame_count == frame_count
    assert selection.stats.edge_remaining_count == frame_count
    assert selection.stats.enhanced_count == min(frame_count, qualified_frame_count)
    assert tuple(frame.original_frame for frame in selection.prepared_frames) == expected_frames

    # 灰度转为 BGR 后，各通道仍保留对应原图的像素。
    for channel_index in range(3):
        assert [frame.enhanced_image[:, :, channel_index].tobytes() for frame in selection.prepared_frames] == [
            frame.camera_frame.image_bytes for frame in expected_frames
        ]
