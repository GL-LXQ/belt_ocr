from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from itertools import count
from types import SimpleNamespace

import cv2
import pytest

from src.camera.hikrobot_sdk import CameraFrame, PIXEL_TYPE_MONO8
from src.enums import CycleState, EventType
from src.exceptions import OCRProcessingError
from src.models import CycleFrame
from src.ocr_pipeline.image_filters import EdgeFilterResult, NoTextFilterResult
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
    monkeypatch.setattr(text_recognizer_module, "analyze_edge_text", lambda image: edge_result)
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


def test_only_uniformly_selected_frames_are_enhanced(monkeypatch):
    no_text_result = NoTextFilterResult(False, 8, 8, [], (0, 0, 2, 2))
    edge_result = EdgeFilterResult(False, (0, 2), 2, 2, 0.03, 4, 2.0, 10, 20, 10, 40, 0, 0, [])
    recognizer = _create_recognizer(monkeypatch, no_text_result, edge_result)

    selection = recognizer.select_qualified_frames(
        tuple(_create_frame(index) for index in range(1, 31))
    )

    expected_indices = [0, 1, 3, 4, 5, 6, 8, 9, 10, 11, 13, 14,
                       15, 16, 18, 19, 20, 21, 23, 24, 25, 26, 28, 29]
    expected_frame_ids = [f"capture-1-{index + 1}" for index in expected_indices]
    assert [frame.frame_id for frame in selection] == expected_frame_ids
    assert [frame.frame_id for frame in selection.prepared_frames] == expected_frame_ids
    assert selection.stats.edge_remaining_count == 30
    assert selection.stats.enhanced_count == 24
    assert recognizer.preprocessor.call_count == 24


def test_roi_is_prepared_once_for_each_captured_frame(monkeypatch):
    no_text_result = NoTextFilterResult(False, 8, 8, [], (0, 0, 2, 2))
    edge_result = EdgeFilterResult(False, (0, 2), 2, 2, 0.03, 4, 2.0, 10, 20, 10, 40, 0, 0, [])
    recognizer = _create_recognizer(monkeypatch, no_text_result, edge_result)
    original_prepare_roi = text_recognizer_module.prepare_roi
    prepare_roi_call_count = 0

    def count_prepare_roi(image, config):
        nonlocal prepare_roi_call_count
        prepare_roi_call_count += 1
        return original_prepare_roi(image, config)

    monkeypatch.setattr(text_recognizer_module, "prepare_roi", count_prepare_roi)
    recognizer.select_qualified_frames(tuple(_create_frame(index) for index in range(1, 31)))

    assert prepare_roi_call_count == 30
    assert recognizer.preprocessor.call_count == 24


@pytest.mark.parametrize("error_type", [ValueError, cv2.error])
@pytest.mark.parametrize(
    "stage", ["prepare_roi", "analyze_no_text_frame", "analyze_edge_text", "process"]
)
def test_preparation_failure_keeps_exception_boundary(monkeypatch, caplog, stage, error_type):
    no_text_result = NoTextFilterResult(False, 8, 8, [], (0, 0, 2, 2))
    edge_result = EdgeFilterResult(False, (0, 2), 2, 2, 0.03, 4, 2.0, 10, 20, 10, 40, 0, 0, [])
    recognizer = _create_recognizer(monkeypatch, no_text_result, edge_result)

    def fail_processing(*arguments):
        raise error_type("模拟处理失败")

    target = recognizer.preprocessor if stage == "process" else text_recognizer_module
    monkeypatch.setattr(target, stage, fail_processing)
    with pytest.raises(OCRProcessingError, match="capture-1-1"):
        recognizer.select_qualified_frames((_create_frame(1),))
    assert "失败阶段" in caplog.text
    assert "处理结果：进入OCR" not in caplog.text


def test_selected_frame_keeps_original_frame_and_roi_coordinates(monkeypatch):
    no_text_result = NoTextFilterResult(False, 8, 8, [], (0, 0, 1, 2))
    edge_result = EdgeFilterResult(False, (0, 2), 2, 2, 0.03, 4, 2.0, 10, 20, 10, 40, 0, 0, [])
    recognizer = _create_recognizer(monkeypatch, no_text_result, edge_result)
    recognizer.roi_config = SimpleNamespace(
        enabled=True,
        x=1,
        y=0,
        w=1,
        h=2,
        reference_width=None,
        reference_height=None,
        resize_to_reference=False,
        scale_if_size_changes=False,
    )

    selection = recognizer.select_qualified_frames((_create_frame(1),))
    prepared_frame = selection.prepared_frames[0]

    assert prepared_frame.original_frame is selection[0]
    assert prepared_frame.frame_id == selection[0].frame_id
    assert (prepared_frame.off_x, prepared_frame.off_y) == (1, 0)
    assert (prepared_frame.roi_width, prepared_frame.roi_height) == (1, 2)


def test_no_qualified_frames_keep_all_original_frames_for_review(monkeypatch):
    no_text_result = NoTextFilterResult(True, 1, 1, [], None)
    edge_result = EdgeFilterResult(False, (0, 2), 2, 2, 0.03, 4, 2.0, 10, 20, 10, 40, 0, 0, [])
    recognizer = _create_recognizer(monkeypatch, no_text_result, edge_result)
    frames = tuple(_create_frame(index) for index in range(1, 4))

    result = recognizer.create_no_qualified_frames_result(frames)

    assert result.review_frames == frames
    assert result.review_reason == "初筛后没有合格图片"


def test_ocr_submission_keeps_selected_frame_order_and_identity(monkeypatch):
    no_text_result = NoTextFilterResult(False, 8, 8, [], (0, 0, 2, 2))
    edge_result = EdgeFilterResult(False, (0, 2), 2, 2, 0.03, 4, 2.0, 10, 20, 10, 40, 0, 0, [])
    recognizer = _create_recognizer(monkeypatch, no_text_result, edge_result)
    selection = recognizer.select_qualified_frames(
        tuple(_create_frame(index) for index in range(1, 31))
    )
    submitted_images = []

    class OcrProcess:
        def recognize_prepared_images(self, images):
            submitted_images.extend(images)
            return [{"blocks": []} for _ in images]

    def generate_result(frame_results, frames):
        assert [item["frame_id"] for item in frame_results] == [frame.frame_id for frame in selection]
        assert frames == tuple(selection)
        return (), (), (), None, ()

    monkeypatch.setattr(recognizer, "generate_final_text_and_images", generate_result)
    result = recognizer.recognize_qualified_frames(
        OcrProcess(),
        "cycle-1",
        tuple(_create_frame(index) for index in range(1, 31)),
        selection,
    )

    assert [image[0] for image in submitted_images] == [frame.frame_id for frame in selection]
    assert result.review_frames == tuple(_create_frame(index) for index in range(1, 31))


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


def test_debug_log_distinguishes_filtering_and_selected_enhancement(monkeypatch, caplog):
    no_text_result = NoTextFilterResult(False, 8, 8, [], (0, 0, 2, 2))
    edge_result = EdgeFilterResult(False, (0, 2), 2, 2, 0.03, 4, 2.0, 10, 20, 10, 40, 0, 0, [])
    recognizer = _create_recognizer(monkeypatch, no_text_result, edge_result)
    recognizer.frame_debug_enabled = True

    with caplog.at_level("DEBUG", logger="src.text_recognizer"):
        recognizer.select_qualified_frames((_create_frame(1),))

    frame_logs = [record.message for record in caplog.records if record.name == "src.text_recognizer"]
    assert len(frame_logs) == 2
    assert any("初筛通过：等待均匀抽帧" in message for message in frame_logs)
    selected_log = next(message for message in frame_logs if "均匀抽帧：选中" in message)
    assert "第001张图片 frame_id=capture-1-1" in selected_log
    assert "图像增强：完成" in selected_log
    assert "处理结果：进入OCR" in selected_log


def test_sampling_uses_qualified_order_and_keeps_pixels_and_evidence(monkeypatch, caplog):
    # 用不同像素值标记图片，相机帧号使用不连续编号。
    passed_filter = NoTextFilterResult(False, 2, 2, [], None)
    passed_edge = EdgeFilterResult(False, (0, 2), 2, 2, .03, 4, 2., 10, 20, 10, 40, 0, 0, [])
    recognizer = _create_recognizer(monkeypatch, passed_filter, passed_edge)
    recognizer.frame_debug_enabled = True
    frames = []
    for identifier in range(1, 61):
        frame = _create_frame(identifier * 10)
        camera_frame = replace(frame.camera_frame, image_bytes=bytes([identifier]) * 4)
        frames.append(replace(frame, camera_frame=camera_frame))

    # 无字帧过滤淘汰奇数图片，边缘文字过滤保留其余图片。
    monkeypatch.setattr(
        text_recognizer_module,
        "analyze_no_text_frame",
        lambda image: replace(passed_filter, excluded=int(image[0, 0]) % 2 != 0),
    )
    enhanced_identifiers = []

    def enhance_image(image):
        identifier = int(image[0, 0])
        enhanced_identifiers.append(identifier)
        return SimpleNamespace(image=image + 100, scale_x=2.0, scale_y=3.0)

    monkeypatch.setattr(recognizer.preprocessor, "process", enhance_image)
    with caplog.at_level("DEBUG", logger="src.text_recognizer"):
        selection = recognizer.select_qualified_frames(tuple(frames))

    # 核对三十张合格图片中的二十四个中点采样位置。
    expected_identifiers = [
        2, 4, 8, 10, 12, 14, 18, 20, 22, 24, 28, 30,
        32, 34, 38, 40, 42, 44, 48, 50, 52, 54, 58, 60,
    ]
    assert enhanced_identifiers == expected_identifiers
    assert selection.stats.raw_frame_count == 60
    assert selection.stats.no_text_remaining_count == 30
    assert selection.stats.edge_remaining_count == 30
    assert selection.stats.enhanced_count == 24
    assert "第006张图片 frame_id=capture-1-60\n均匀抽帧：未选中" in caplog.text

    # 核对提交像素、身份和缩放元数据，返回完整类别的文字。
    def recognize_images(images):
        assert len(images) == 24
        for image, identifier in zip(images, expected_identifiers):
            frame_id, width, height, channels, pixels, metadata = image
            assert frame_id == f"capture-1-{identifier * 10}"
            assert (width, height, channels) == (2, 2, 1)
            assert pixels == bytes([identifier + 100]) * 4
            assert metadata["scale_x"] == 2.0
            assert metadata["scale_y"] == 3.0
        results = [{"blocks": []} for image in images]
        results[5] = {"blocks": [{"lines": [
            {"text": text, "confidence": .95}
            for text in ("12345678901234567890", "1234567A", "123", "12")
        ]}]}
        return results

    worker = SimpleNamespace(recognize_prepared_images=recognize_images)
    result = recognizer.recognize_qualified_frames(worker, "cycle-1", tuple(frames), selection)
    assert result.review_reason is None
    assert result.selected_frames == (frames[13],)
    assert result.line_frame_ids == (("capture-1-140",),) * 4
    assert result.selected_frames[0].camera_frame.image_bytes == bytes([14]) * 4


def test_stage_timings_count_only_executed_operations(monkeypatch):
    passed_filter = NoTextFilterResult(False, 2, 2, [], None)
    passed_edge = EdgeFilterResult(False, (0, 2), 2, 2, .03, 4, 2., 10, 20, 10, 40, 0, 0, [])
    recognizer = _create_recognizer(monkeypatch, passed_filter, passed_edge)

    # 第一帧无字淘汰，第二帧边缘淘汰，第三帧完成增强。
    no_text_results = iter([replace(passed_filter, excluded=True), passed_filter, passed_filter])
    edge_results = iter([replace(passed_edge, excluded=True), passed_edge])
    monkeypatch.setattr(text_recognizer_module, "analyze_no_text_frame", lambda image: next(no_text_results))
    monkeypatch.setattr(text_recognizer_module, "analyze_edge_text", lambda image: next(edge_results))
    clock_ticks = count()
    monkeypatch.setattr(text_recognizer_module.time, "perf_counter", lambda: next(clock_ticks) / 1000)
    selection = recognizer.select_qualified_frames(tuple(_create_frame(index) for index in range(1, 4)))

    # 每个执行阶段固定耗时一毫秒。
    stats = selection.stats
    assert (stats.roi_frame_count, stats.no_text_remaining_count, stats.edge_remaining_count) == (3, 2, 1)
    assert stats.enhanced_count == 1
    assert stats.roi_elapsed_ms == pytest.approx(3)
    assert stats.no_text_elapsed_ms == pytest.approx(3)
    assert stats.edge_elapsed_ms == pytest.approx(2)
    assert stats.enhancement_elapsed_ms == pytest.approx(1)
    assert stats.preparation_elapsed_ms == pytest.approx(19)


@pytest.mark.asyncio
@pytest.mark.parametrize("has_qualified_frames", [False, True])
async def test_runtime_logs_counts_and_preserves_review_frames(monkeypatch, caplog, has_qualified_frames):
    from src.runtime.machine_runtime import MachineRuntime

    # 使用真实准备流程和受控 Worker，不启动相机或模型。
    passed_filter = NoTextFilterResult(not has_qualified_frames, 2, 2, [], None)
    passed_edge = EdgeFilterResult(False, (0, 2), 2, 2, .03, 4, 2., 10, 20, 10, 40, 0, 0, [])
    recognizer = _create_recognizer(monkeypatch, passed_filter, passed_edge)
    submitted_counts = []

    def recognize_images(images):
        submitted_counts.append(len(images))
        return [{"blocks": []} for image in images]

    async def run_operation(callback, *arguments):
        return callback(*arguments)

    worker = SimpleNamespace(
        process_id=123,
        recognize_prepared_images=recognize_images,
        run_operation=run_operation,
    )

    @asynccontextmanager
    async def acquire_worker():
        assert has_qualified_frames
        yield worker

    monkeypatch.setattr(recognizer, "acquire_ocr_access", acquire_worker)
    monkeypatch.setattr(recognizer, "request_ocr", lambda *arguments: nullcontext())

    # 只收集周期事件，不连接数据库和现场设备。
    events = []

    async def publish_event(event):
        events.append(event)

    runtime = MachineRuntime.__new__(MachineRuntime)
    runtime.text_recognizer = recognizer
    runtime.config = SimpleNamespace(ocr_result_timeout_ms=30000)
    runtime.cycle_contexts = {"cycle-1": SimpleNamespace(ocr_result_pending=False)}
    runtime.publish_event = publish_event
    cycle = SimpleNamespace(
        cycle_id="cycle-1",
        capture_id="capture-1",
        camera_serial="CAM01",
        machine_id="machine-1",
        state=CycleState.RUNNING,
        capture_start_time=0.0,
        capture_summary={},
    )
    frames = tuple(_create_frame(index).camera_frame for index in range(1, 31))
    with caplog.at_level("DEBUG"):
        await runtime.run_ocr_pipeline(cycle, frames)

    # 两种情况都保留全部原始帧供复核。
    assert events[0].event_type == EventType.OCR_COMPLETED
    assert tuple(frame.camera_frame for frame in events[0].payload.review_frames) == frames
    if has_qualified_frames:
        assert submitted_counts == [24]
        assert "采集30张，初筛合格30张，实际增强24张" in caplog.text
        assert "进入OCR 24 张" in caplog.text
    else:
        assert submitted_counts == []
        assert "采集30张，初筛合格0张，实际增强0张" in caplog.text
        assert "跳过OCR" in caplog.text
