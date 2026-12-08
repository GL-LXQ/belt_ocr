import asyncio
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from itertools import count
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import cv2
import pytest

from src.camera.hikrobot_sdk import CameraFrame, PIXEL_TYPE_MONO8
from src.config_util import DEFAULT_CAMERA_REGION, DisplacementFilterConfig
from src.enums import CycleState, EventType
from src.exceptions import OCRProcessingError
from src.logging_config import RuntimeLogFormatter
from src.models import CycleFrame, OCRResult
from src.ocr_pipeline.image_filters import EdgeFilterResult, NoTextFilterResult
import src.text_recognizer as text_recognizer_module
from src.runtime import machine_runtime as machine_runtime_module


class _Preprocessor:
    def __init__(self):
        self.call_count = 0

    def process(self, image):
        self.call_count += 1
        return SimpleNamespace(image=image, scale_x=1.0, scale_y=1.0)


def _create_recognizer(monkeypatch, no_text_result, edge_result):
    recognizer = text_recognizer_module.TextRecognizer.__new__(text_recognizer_module.TextRecognizer)
    recognizer.final_text_min_confidence = 0.9
    recognizer.roi_config = SimpleNamespace(enabled=False)
    recognizer.preprocessor = _Preprocessor()
    monkeypatch.setattr(cv2, "phaseCorrelate", lambda *_: ((0.0, 0.0), 0.1))
    monkeypatch.setattr(text_recognizer_module, "analyze_no_text_frame", lambda image, **options: no_text_result)
    monkeypatch.setattr(text_recognizer_module, "analyze_edge_text", lambda image, **kwargs: edge_result)
    return recognizer


def _create_frame(frame_number, captured_monotonic=0.0):
    camera_frame = CameraFrame(
        camera_serial="CAM01",
        frame_number=frame_number,
        device_timestamp=0,
        host_timestamp=0,
        received_monotonic=captured_monotonic,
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
        captured_monotonic=captured_monotonic,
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


def test_only_selected_primary_and_backup_frames_are_enhanced(monkeypatch):
    no_text_result = NoTextFilterResult(False, 8, 8, [], (0, 0, 2, 2))
    edge_result = EdgeFilterResult(False, (0, 2), 2, 2, 0.03, 4, 2.0, 10, 20, 10, 40, 0, 0, [])
    recognizer = _create_recognizer(monkeypatch, no_text_result, edge_result)

    selection = recognizer.select_qualified_frames(
        tuple(_create_frame(index) for index in range(1, 31))
    )

    omitted = {4, 9, 14, 18, 23, 28}
    expected_frame_ids = [f"capture-1-{number}" for number in range(1, 31) if number not in omitted]
    assert [frame.frame_id for frame in selection] == expected_frame_ids
    assert [frame.frame_id for frame in selection.prepared_frames] == expected_frame_ids
    assert selection.stats.edge_remaining_count == 30
    assert selection.stats.enhanced_count == 24
    assert recognizer.preprocessor.call_count == 24


def test_camera_frame_is_converted_once_without_software_crop(monkeypatch):
    no_text_result = NoTextFilterResult(False, 8, 8, [], (0, 0, 2, 2))
    edge_result = EdgeFilterResult(False, (0, 2), 2, 2, 0.03, 4, 2.0, 10, 20, 10, 40, 0, 0, [])
    recognizer = _create_recognizer(monkeypatch, no_text_result, edge_result)
    original_convert_frame = text_recognizer_module.convert_mono8_frame_to_array
    convert_frame_call_count = 0

    def count_convert_frame(frame):
        nonlocal convert_frame_call_count
        convert_frame_call_count += 1
        return original_convert_frame(frame)

    monkeypatch.setattr(text_recognizer_module, "convert_mono8_frame_to_array", count_convert_frame)
    recognizer.select_qualified_frames(tuple(_create_frame(index) for index in range(1, 31)))

    assert convert_frame_call_count == 30
    assert recognizer.preprocessor.call_count == 24


@pytest.mark.parametrize("error_type", [ValueError, cv2.error])
@pytest.mark.parametrize(
    "stage",
    [
        "convert_mono8_frame_to_array",
        "extract_text_components",
        "analyze_no_text_frame",
        "analyze_edge_text",
        "process",
    ],
)
def test_preparation_failure_keeps_exception_boundary(monkeypatch, caplog, stage, error_type):
    no_text_result = NoTextFilterResult(False, 8, 8, [], (0, 0, 2, 2))
    edge_result = EdgeFilterResult(False, (0, 2), 2, 2, 0.03, 4, 2.0, 10, 20, 10, 40, 0, 0, [])
    recognizer = _create_recognizer(monkeypatch, no_text_result, edge_result)

    def fail_processing(*arguments, **options):
        raise error_type("模拟处理失败")

    target = recognizer.preprocessor if stage == "process" else text_recognizer_module
    monkeypatch.setattr(target, stage, fail_processing)
    with pytest.raises(OCRProcessingError, match="capture-1-1"):
        recognizer.select_qualified_frames((_create_frame(1),))
    assert "失败阶段" in caplog.text
    assert "处理结果：进入OCR" not in caplog.text


def test_selected_camera_roi_keeps_evidence_pixels_and_zero_origin(monkeypatch):
    no_text_result = NoTextFilterResult(False, 8, 8, [], (0, 0, 1, 2))
    edge_result = EdgeFilterResult(False, (0, 2), 2, 2, 0.03, 4, 2.0, 10, 20, 10, 40, 0, 0, [])
    recognizer = _create_recognizer(monkeypatch, no_text_result, edge_result)
    original_frame = _create_frame(1)
    camera_frame = replace(
        original_frame.camera_frame,
        width=1280,
        height=224,
        image_bytes=bytes(range(256)) * 1120,
    )
    selection = recognizer.select_qualified_frames((replace(original_frame, camera_frame=camera_frame),))
    prepared_frame = selection.prepared_frames[0]

    assert prepared_frame.original_frame is selection[0]
    assert prepared_frame.frame_id == selection[0].frame_id
    assert (prepared_frame.off_x, prepared_frame.off_y) == (0, 0)
    assert (prepared_frame.roi_width, prepared_frame.roi_height) == (1280, 224)
    assert prepared_frame.enhanced_image.tobytes() == camera_frame.image_bytes


def test_no_qualified_frames_keep_every_original_within_three_seconds_of_first_frame(monkeypatch):
    no_text_result = NoTextFilterResult(True, 1, 1, [], None)
    edge_result = EdgeFilterResult(False, (0, 2), 2, 2, 0.03, 4, 2.0, 10, 20, 10, 40, 0, 0, [])
    recognizer = _create_recognizer(monkeypatch, no_text_result, edge_result)
    frames = tuple(_create_frame(index, 10.0 + index / 160) for index in range(482))

    result = recognizer.create_no_qualified_frames_result(frames)

    assert result.review_frames == frames[:481]
    assert result.review_reason == "初筛无合格图片"


def test_ocr_submission_keeps_selected_frame_order_and_identity(monkeypatch):
    no_text_result = NoTextFilterResult(False, 8, 8, [], (0, 0, 2, 2))
    edge_result = EdgeFilterResult(False, (0, 2), 2, 2, 0.03, 4, 2.0, 10, 20, 10, 40, 0, 0, [])
    recognizer = _create_recognizer(monkeypatch, no_text_result, edge_result)
    frames = tuple(_create_frame(index) for index in range(1, 31))
    selection = recognizer.select_qualified_frames(frames)
    submitted_images = []

    class OcrProcess:
        def recognize_prepared_images(self, images):
            submitted_images.extend(images)
            return [{"blocks": []} for _ in images]

    def generate_result(frame_results, frames, *, ocr_debug=None):
        assert [item["frame_id"] for item in frame_results] == [frame.frame_id for frame in selection]
        assert frames == tuple(selection)
        return OCRResult(recognized_lines=(), selected_frames=(), line_frame_ids=(), review_reason="未识别出有效文字")

    monkeypatch.setattr(recognizer, "generate_final_text_and_images", generate_result)
    result = recognizer.recognize_qualified_frames(
        OcrProcess(),
        "cycle-1",
        frames,
        selection,
    )

    assert [image[0] for image in submitted_images] == [frame.frame_id for frame in selection]
    assert result.review_frames == frames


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


def test_frame_screening_and_enhancement_do_not_emit_per_frame_debug_logs(monkeypatch, caplog):
    no_text_result = NoTextFilterResult(False, 8, 8, [], (0, 0, 2, 2))
    edge_result = EdgeFilterResult(False, (0, 2), 2, 2, 0.03, 4, 2.0, 10, 20, 10, 40, 0, 0, [])
    recognizer = _create_recognizer(monkeypatch, no_text_result, edge_result)
    frame_debug_records = {}

    with caplog.at_level("DEBUG", logger="src.text_recognizer"):
        recognizer.select_qualified_frames(
            (_create_frame(1),),
            frame_debug_records=frame_debug_records,
        )

    frame_logs = [record.message for record in caplog.records if record.name == "src.text_recognizer"]
    assert frame_logs == []
    assert frame_debug_records[1]["stage_outcome"] == "passed_screening"


def test_backup_selection_keeps_pixels_and_evidence(monkeypatch):
    # 用不同像素值标记图片，相机帧号使用不连续编号。
    passed_filter = NoTextFilterResult(False, 2, 2, [], None)
    passed_edge = EdgeFilterResult(False, (0, 2), 2, 2, .03, 4, 2., 10, 20, 10, 40, 0, 0, [])
    recognizer = _create_recognizer(monkeypatch, passed_filter, passed_edge)
    frames = []
    for identifier in range(1, 61):
        frame = _create_frame(identifier * 10)
        camera_frame = replace(frame.camera_frame, image_bytes=bytes([identifier]) * 4)
        frames.append(replace(frame, camera_frame=camera_frame))

    # 无字帧过滤淘汰奇数图片，边缘文字过滤保留其余图片。
    monkeypatch.setattr(
        text_recognizer_module,
        "analyze_no_text_frame",
        lambda image, **options: replace(passed_filter, excluded=int(image[0, 0]) % 2 != 0),
    )
    enhanced_identifiers = []

    def enhance_image(image):
        identifier = int(image[0, 0])
        enhanced_identifiers.append(identifier)
        return SimpleNamespace(image=image + 100, scale_x=2.0, scale_y=3.0)

    monkeypatch.setattr(recognizer.preprocessor, "process", enhance_image)
    frame_debug_records = {}
    selection = recognizer.select_qualified_frames(
        tuple(frames),
        frame_debug_records=frame_debug_records,
    )

    # 核对首张主力图和按采集顺序均匀补入的备用图。
    omitted = {8, 18, 28, 36, 46, 56}
    expected_identifiers = [index for index in range(2, 61, 2) if index not in omitted]
    assert enhanced_identifiers == expected_identifiers
    assert selection.stats.raw_frame_count == 60
    assert selection.stats.no_text_remaining_count == 30
    assert selection.stats.edge_remaining_count == 30
    assert selection.stats.enhanced_count == 24
    assert {index for index, row in frame_debug_records.items() if row["stage_outcome"] == "truncated"} == omitted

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
            {
                "text": text,
                "confidence": .95,
                "bbox": [index * 60, 0, index * 60 + 40, 20],
            }
            for index, text in enumerate(("12345678901234567890", "1234567A", "123", "12"))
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
    monkeypatch.setattr(text_recognizer_module, "analyze_no_text_frame", lambda image, **options: next(no_text_results))
    monkeypatch.setattr(text_recognizer_module, "analyze_edge_text", lambda image, **options: next(edge_results))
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
@pytest.mark.parametrize("log_level", [logging.INFO, logging.DEBUG])
async def test_runtime_logs_counts_and_preserves_review_frames(
    monkeypatch, caplog, has_qualified_frames, log_level
):
    from src.runtime.machine_runtime import MachineRuntime

    # 使用真实准备流程和受控 Worker，不启动相机或模型。
    passed_filter = NoTextFilterResult(not has_qualified_frames, 2, 2, [], None)
    passed_edge = EdgeFilterResult(False, (0, 2), 2, 2, .03, 4, 2., 10, 20, 10, 40, 0, 0, [])
    recognizer = _create_recognizer(monkeypatch, passed_filter, passed_edge)
    submitted_frame_ids = []

    def recognize_images(images):
        submitted_frame_ids.extend(image[0] for image in images)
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
    runtime.config = SimpleNamespace(ocr_result_timeout_ms=30000, capture_qualified_frame_count=24)
    runtime.machine_config = SimpleNamespace(
        camera_region=DEFAULT_CAMERA_REGION,
        displacement_filter=DisplacementFilterConfig(),
    )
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
    frames = tuple(_create_frame(index, 10.0 + (index - 1) / 8).camera_frame for index in range(1, 31))
    with caplog.at_level(log_level, logger=MachineRuntime.__module__):
        await runtime.run_ocr_pipeline(cycle, frames)

    # 复核保存延迟到达的首帧起连续三秒的原图，并入跨窗送检帧。
    assert events[0].event_type == EventType.OCR_COMPLETED
    review_frames = events[0].payload.review_frames
    if has_qualified_frames:
        assert len(submitted_frame_ids) == 24
        expected_frames = [
            frame for index, frame in enumerate(frames, start=1)
            if index <= 25 or f"capture-1-{index}" in submitted_frame_ids
        ]
        assert [frame.camera_frame for frame in review_frames] == expected_frames
        assert "初筛保留：30张，进入OCR：24张，处理耗时合计：" in caplog.text
        assert "OCR开始识别 machine_id=machine-1 cycle_id=cycle-1，图片：24张" in caplog.text
        assert "OCR识别完成，文字：0条，耗时：" in caplog.text
        assert events[0].payload.review_reason is not None
    else:
        assert submitted_frame_ids == []
        assert tuple(frame.camera_frame for frame in review_frames) == frames[:25]
        assert "初筛保留：0张，进入OCR：0张，处理耗时合计：" in caplog.text
        assert "跳过OCR" in caplog.text

    # 开发明细只在 DEBUG 记录，正常排队结束日志不再重复输出。
    assert ("图片处理明细" in caplog.text) is (log_level == logging.DEBUG)
    assert ("OCR调度" in caplog.text) is (
        has_qualified_frames and log_level == logging.DEBUG
    )
    assert "OCR排队结束 machine_id=" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("log_level", [logging.INFO, logging.DEBUG])
@pytest.mark.parametrize("expire_while_waiting", [False, True])
async def test_ocr_logs_start_only_after_valid_worker_access(
    monkeypatch, caplog, log_level, expire_while_waiting
):
    """验证实际排队、周期失效和识别结果的日志时点、耗时与身份。"""
    # 保留真实图片准备流程，使用受控 Worker 和识别结果。
    passed_filter = NoTextFilterResult(False, 2, 2, [], None)
    passed_edge = EdgeFilterResult(
        False, (0, 2), 2, 2, .03, 4, 2., 10, 20, 10, 40, 0, 0, []
    )
    recognizer = _create_recognizer(monkeypatch, passed_filter, passed_edge)
    result = OCRResult(
        recognized_lines=("BATCH20261020", "2926214D", "834", "23"),
        selected_frames=(),
        line_frame_ids=((), (), (), ()),
        recognized_confidences=(.96, .95, .92, .91),
    )

    # 固定单调时间，分别模拟一毫秒排队和五千五百毫秒识别。
    clock = SimpleNamespace(current=10.0)
    monkeypatch.setattr(
        machine_runtime_module, "time", SimpleNamespace(monotonic=lambda: clock.current)
    )

    async def recognize_frames(*arguments):
        clock.current += 5.5
        return result

    recognition_operation = AsyncMock(side_effect=recognize_frames)
    monkeypatch.setattr(
        recognizer,
        "recognize_qualified_frames_async",
        recognition_operation,
    )
    monkeypatch.setattr(recognizer, "request_ocr", lambda *arguments: nullcontext())

    # 在取得空闲 Worker 之前暂停排队。
    worker_wait_started = asyncio.Event()
    allow_worker_access = asyncio.Event()

    @asynccontextmanager
    async def acquire_worker():
        worker_wait_started.set()
        await allow_worker_access.wait()
        yield SimpleNamespace(process_id=15320)

    monkeypatch.setattr(recognizer, "acquire_ocr_access", acquire_worker)

    # 使用独立的完整周期身份执行真实 OCR 主流程。
    cycle_identifier = "07e3da173ed140bb80d2a76b3bce3e3f"
    cycle = SimpleNamespace(
        cycle_id=cycle_identifier,
        capture_id="capture-1",
        camera_serial="CAM01",
        machine_id="1",
        state=CycleState.RUNNING,
        capture_start_time=0.0,
        capture_summary={},
    )
    runtime = machine_runtime_module.MachineRuntime.__new__(
        machine_runtime_module.MachineRuntime
    )
    runtime.text_recognizer = recognizer
    runtime.config = SimpleNamespace(ocr_result_timeout_ms=30000, capture_qualified_frame_count=24)
    runtime.machine_config = SimpleNamespace(
        camera_region=DEFAULT_CAMERA_REGION,
        displacement_filter=DisplacementFilterConfig(),
    )
    runtime.cycle_contexts = {
        cycle_identifier: SimpleNamespace(ocr_result_pending=False),
    }
    runtime.publish_event = AsyncMock()
    caplog.set_level(log_level, logger=machine_runtime_module.__name__)

    # 排队期间不得记录真正开始识别或 Worker 调度。
    pipeline_task = asyncio.create_task(
        runtime.run_ocr_pipeline(cycle, (_create_frame(1).camera_frame,))
    )
    try:
        await asyncio.wait_for(worker_wait_started.wait(), 1)
        assert "OCR开始识别" not in caplog.text
        assert "OCR调度" not in caplog.text
        clock.current += .001
        if expire_while_waiting:
            cycle.state = CycleState.FAILED
        allow_worker_access.set()
        await asyncio.wait_for(pipeline_task, 1)

        # 失效周期只保留取消诊断，不执行推理或交付结果。
        if expire_while_waiting:
            recognition_operation.assert_not_awaited()
            runtime.publish_event.assert_not_awaited()
            assert "OCR开始识别" not in caplog.text
            assert "OCR调度" not in caplog.text
            assert ("周期已失效，已取消识别" in caplog.text) is (
                log_level == logging.DEBUG
            )
            return

        # 正常结果保持原对象，识别条数和耗时使用实际结果与时钟。
        recognition_operation.assert_awaited_once()
        runtime.publish_event.assert_awaited_once()
        assert runtime.publish_event.await_args.args[0].payload is result
        messages = [
            RuntimeLogFormatter().format(record) for record in caplog.records
            if record.name == machine_runtime_module.__name__
        ]
        prefix = "【机1·07e3da17】"
        assert sum(f"{prefix}OCR开始识别，图片：1张" in value for value in messages) == 1
        assert sum(
            f"{prefix}OCR识别完成，文字：4条，耗时：5500ms" in value
            for value in messages
        ) == 1

        # DEBUG 记录调度和置信度，INFO 不携带这些开发明细。
        if log_level == logging.DEBUG:
            assert any(
                f"{prefix}OCR调度，进程：15320，排队耗时：1ms" in value
                for value in messages
            )
            assert any(
                "识别文字及置信度：BATCH20261020(0.960)，2926214D(0.950)，"
                "834(0.920)，23(0.910)" in value
                for value in messages
            )
        else:
            assert "OCR调度" not in caplog.text
            assert "识别文字及置信度" not in caplog.text
    finally:
        # 回收测试创建的识别任务。
        pipeline_task.cancel()
        await asyncio.gather(pipeline_task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["normal", "cancelled", "failed"])
async def test_ocr_task_recovery_logs_only_cancellation_or_failure(caplog, outcome):
    """验证正常回收保持安静，取消与异常仍保留诊断并完成原有回收。"""
    # 创建正常完成、被取消或抛出异常的真实任务。
    error = RuntimeError("模拟 OCR 后台异常")

    async def finish_recognition():
        if outcome == "failed":
            raise error

    recognition_task = asyncio.create_task(finish_recognition())
    if outcome == "cancelled":
        recognition_task.cancel()
    await asyncio.gather(recognition_task, return_exceptions=True)

    # 只替换资源释放和故障通知，执行真实完成回调。
    runtime = machine_runtime_module.MachineRuntime.__new__(
        machine_runtime_module.MachineRuntime
    )
    context = SimpleNamespace(recognition_task=recognition_task)
    runtime.cycle_contexts = {"cycle-1": context}
    runtime.machine_config = SimpleNamespace(machine_id="1")
    runtime.on_system_failure = Mock()
    runtime.release_finished_cycle = Mock()
    runtime.state_changed = asyncio.Event()
    caplog.set_level(logging.DEBUG, logger=machine_runtime_module.__name__)
    runtime.handle_recognition_task_finished(recognition_task, "cycle-1")

    # 三种结果均清理任务引用并检查资源释放条件。
    assert context.recognition_task is None
    runtime.release_finished_cycle.assert_called_once_with("cycle-1")
    assert runtime.state_changed.is_set()
    recovery_messages = [
        record.getMessage() for record in caplog.records
        if record.getMessage().startswith("OCR后台任务")
    ]

    # 异常继续上报原对象，正常结果不再重复记录回收日志。
    if outcome == "normal":
        assert recovery_messages == []
        runtime.on_system_failure.assert_not_called()
    elif outcome == "cancelled":
        assert len(recovery_messages) == 1
        assert recovery_messages[0].startswith("OCR后台任务已取消并回收")
        runtime.on_system_failure.assert_not_called()
    else:
        assert len(recovery_messages) == 1
        assert recovery_messages[0].startswith("OCR后台任务异常结束并回收")
        runtime.on_system_failure.assert_called_once_with(error)
