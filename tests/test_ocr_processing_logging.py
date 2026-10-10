from types import SimpleNamespace

from src.camera.hikrobot_sdk import CameraFrame, PIXEL_TYPE_MONO8
from src.models import CycleFrame
from src.ocr.belt_edge_filter import EdgeFilterResult
from src.ocr.belt_no_text_filter import NoTextFilterResult
import src.text_recognizer as text_recognizer_module


class _Preprocessor:
    def __init__(self):
        self.call_count = 0

    def process(self, image):
        self.call_count += 1
        return SimpleNamespace(image=image, scale_x=1.0, scale_y=1.0)


def _create_recognizer(monkeypatch, no_text_result, edge_result):
    recognizer = text_recognizer_module.TextRecognizer.__new__(text_recognizer_module.TextRecognizer)
    recognizer.roi_config = SimpleNamespace(enabled=False)
    recognizer.preprocessor = _Preprocessor()
    recognizer.frame_debug_enabled = False
    monkeypatch.setattr(text_recognizer_module, "analyze_no_text_frame", lambda image: no_text_result)
    monkeypatch.setattr(text_recognizer_module, "analyze_edge_filter", lambda image: edge_result)
    return recognizer


def _create_frame(frame_number):
    camera_frame = CameraFrame(
        camera_serial="CAM01",
        frame_number=frame_number,
        device_timestamp=0,
        host_timestamp=0,
        received_monotonic=0.0,
        width=2,
        height=2,
        pixel_type=PIXEL_TYPE_MONO8,
        lost_packet_count=0,
        image_bytes=b"\x01\x02\x03\x04",
    )
    return CycleFrame(
        cycle_id="cycle-1",
        capture_id="capture-1",
        camera_serial="CAM01",
        frame_id=f"capture-1-{frame_number}",
        captured_at="2026-01-01T00:00:00+00:00",
        captured_monotonic=0.0,
        camera_frame=camera_frame,
    )


def test_processing_stats_count_each_stage_once(monkeypatch):
    no_text_result = NoTextFilterResult(False, 8, 8, [], (0, 0, 2, 2))
    edge_result = EdgeFilterResult(False, (0, 2), 2, 2, 0.03, 4, 2.0, 10, 20, 10, 40, 0, 0, [])
    recognizer = _create_recognizer(monkeypatch, no_text_result, edge_result)

    selection = recognizer.select_qualified_frames(tuple(_create_frame(index) for index in range(1, 4)))

    assert selection.stats.raw_frame_count == 3
    assert selection.stats.roi_frame_count == 3
    assert selection.stats.no_text_remaining_count == 3
    assert selection.stats.edge_remaining_count == 3
    assert selection.stats.enhanced_count == 3
    assert recognizer.preprocessor.call_count == 3


def test_filtered_frame_skips_later_stages(monkeypatch):
    no_text_result = NoTextFilterResult(True, 2, 1, [], None)
    edge_result = EdgeFilterResult(False, (0, 2), 2, 2, 0.03, 4, 2.0, 10, 20, 10, 40, 0, 0, [])
    recognizer = _create_recognizer(monkeypatch, no_text_result, edge_result)

    selection = recognizer.select_qualified_frames((_create_frame(1),))

    assert not selection
    assert selection.stats.no_text_remaining_count == 0
    assert selection.stats.edge_remaining_count == 0
    assert selection.stats.enhanced_count == 0
    assert recognizer.preprocessor.call_count == 0


def test_debug_log_contains_one_frame_detail(monkeypatch, caplog):
    no_text_result = NoTextFilterResult(False, 8, 8, [], (0, 0, 2, 2))
    edge_result = EdgeFilterResult(False, (0, 2), 2, 2, 0.03, 4, 2.0, 10, 20, 10, 40, 0, 0, [])
    recognizer = _create_recognizer(monkeypatch, no_text_result, edge_result)
    recognizer.frame_debug_enabled = True

    with caplog.at_level("DEBUG", logger="src.text_recognizer"):
        recognizer.select_qualified_frames((_create_frame(1),))

    frame_logs = [record.message for record in caplog.records if record.name == "src.text_recognizer"]
    assert len(frame_logs) == 1
    assert "第001张图片 frame_id=capture-1-1" in frame_logs[0]
    assert "ROI裁剪：完成" in frame_logs[0]
    assert "图像增强：完成" in frame_logs[0]
