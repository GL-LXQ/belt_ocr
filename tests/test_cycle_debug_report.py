"""验证现场周期调试报告的数据收集、离线 HTML 生成、滚动清理与接口路径。"""

import asyncio
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import cv2
import numpy as np
import pytest
from starlette.testclient import TestClient

from src.api.app import create_app
from src.camera.hikrobot_sdk import CameraFrame, PIXEL_TYPE_MONO8
from src.config_util import AppConfig, DisplacementFilterConfig, MachineConfig
from src.debug.cycle_debug_report import (
    CycleDebugReportWriter,
    ensure_debug_report_index,
    resolve_debug_report_settings,
    submit_machine_cycle_debug_report,
)
from src.debug.cycle_debug_report_template import render_cycle_debug_html
from src.enums import CycleState, EventType
from src.exceptions import OCRProcessingError, OcrAbortedError, OcrProcessError
from src.frame_screening import FrameMemoryBudget, FrameScreeningWorker
from src.models import Cycle, FrequencyMeasurement
from src.ocr_pipeline.config import DiagnosticsConfig
from src.ocr_pipeline.image_preprocess import ImagePreprocessor
from src.runtime.machine_runtime import CycleContext, MachineRuntime
from src.text_recognizer import TextRecognizer


def _create_blank_roi(width: int = 1280, height: int = 192) -> np.ndarray:
    """生成无疑似文字的深色皮带背景图。"""
    return np.full((height, width), 25, dtype=np.uint8)


def _create_text_roi(text: str, *, text_x: int = 220, width: int = 1280, height: int = 192) -> np.ndarray:
    """在深色背景上绘制清晰亮文字，构造稳定的皮带 ROI 样本。"""
    image = _create_blank_roi(width, height)
    cv2.putText(image, text, (text_x, 90), cv2.FONT_HERSHEY_SIMPLEX, 1.3, 235, 3)
    cv2.putText(image, "001 14", (text_x + 40, 145), cv2.FONT_HERSHEY_SIMPLEX, 1.1, 225, 2)
    return image


def _create_edge_hit_roi(
    text_x: int = 260,
    width: int = 1280,
    height: int = 192,
) -> np.ndarray:
    """构造左右边缘均命中疑似字符的 ROI 样本。"""
    image = _create_text_roi("BELT20260414A", text_x=text_x, width=width, height=height)
    cv2.rectangle(image, (4, 60), (14, 95), 240, -1)
    cv2.rectangle(image, (width - 15, 60), (width - 5, 95), 240, -1)
    return image


def _to_camera_frame(image: np.ndarray, *, frame_number: int, received_monotonic: float) -> CameraFrame:
    """将灰度数组封装为 Mono8 相机帧。"""
    contiguous = np.ascontiguousarray(image, dtype=np.uint8)
    return CameraFrame(
        camera_serial="CAM-DEBUG",
        frame_number=frame_number,
        device_timestamp=frame_number * 1000,
        host_timestamp=frame_number * 1000,
        received_monotonic=received_monotonic,
        width=int(contiguous.shape[1]),
        height=int(contiguous.shape[0]),
        pixel_type=PIXEL_TYPE_MONO8,
        lost_packet_count=0,
        image_bytes=contiguous.tobytes(),
    )


def _parse_js_assignment(path: Path, variable_name: str):
    """解析 data.js 或 manifest.js 中的 JSON 载荷。"""
    content = path.read_text(encoding="utf-8").strip()
    prefix = f"window.{variable_name} = "
    assert content.startswith(prefix)
    assert content.endswith(";")
    return json.loads(content[len(prefix):-1])


def _wait_for_reports(writer):
    """停机现在会取消排队报告，测试先等正常写入完成。"""
    writer._executor.submit(lambda: None).result(timeout=3)


def _create_recognizer() -> TextRecognizer:
    """构造保留完整初筛、基准帧相位去重与终选逻辑的无子进程识别器。"""
    recognizer = TextRecognizer.__new__(TextRecognizer)
    recognizer.final_text_min_confidence = 0.9
    recognizer.preprocessor = ImagePreprocessor(SimpleNamespace(enabled=False))
    recognizer._ensure_displacement_state()
    return recognizer


def _create_machine_runtime(
    tmp_path: Path,
    recognizer: TextRecognizer,
    debug_writer: CycleDebugReportWriter | None,
    published_events: list,
    *,
    qualified_frame_count: int = 2,
) -> tuple[MachineRuntime, FrameScreeningWorker]:
    """构造单机运行时和后台初筛工作器，用于验证完整周期调试落盘。"""
    machine_config = MachineConfig(
        machine_id="1",
        machine_name="一号皮带机",
        camera_serial="CAM-DEBUG",
        frequency_meter_serial="FREQ-1",
        displacement_filter=DisplacementFilterConfig(motion_roi_top=501, motion_roi_bottom=616),
    )
    app_config = AppConfig(
        database_path=tmp_path / "beltvision.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        capture_qualified_frame_count=qualified_frame_count,
    )
    worker = FrameScreeningWorker(
        recognizer,
        machine_config.machine_id,
        worker_count=1,
        queue_capacity=32,
        memory_budget=FrameMemoryBudget(64 * 1024 * 1024),
    )

    async def publish_event(event):
        published_events.append(event)

    runtime = MachineRuntime(
        machine_config=machine_config,
        config=app_config,
        camera=Mock(),
        frequency_adapter=Mock(),
        text_recognizer=recognizer,
        database=Mock(),
        publish_event=publish_event,
        notify_cycle_progress=None,
        on_system_failure=Mock(),
        state_changed=asyncio.Event(),
        frame_screening_worker=worker,
        cycle_debug_writer=debug_writer,
    )
    return (
        runtime,
        worker,
    )


def test_offline_report_distinguishes_failed_and_empty_ocr():
    """用离线 HTML 实际渲染故障、部分诊断、零行和位移状态。"""
    node = shutil.which("node")
    repository = Path(__file__).resolve().parents[1]
    if node is None or not (repository / "desktop/node_modules/jsdom/package.json").is_file():
        pytest.skip("周期报告页面测试需要 Node.js 和桌面端已有的 jsdom")

    script = Path(__file__).with_name("verify_cycle_report.cjs")
    result = subprocess.run(
        [node, str(script)],
        cwd=repository,
        input=render_cycle_debug_html(mode="single"),
        encoding="utf-8",
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
async def test_cycle_debug_report_captures_all_stages_and_ocr_details(tmp_path, monkeypatch):
    """验证开启调试报告后完整记录无字、边缘、位移、截断、OCR 明细和离线页面。"""
    # 准备包含全部淘汰与放行路径的 6 帧序列。
    recognizer = _create_recognizer()
    ocr_process = Mock()
    ocr_process.process_id = 1001

    @asynccontextmanager
    async def acquire_ocr_access():
        yield ocr_process

    async def run_operation(func, *args):
        return func(*args)

    ocr_process.run_operation = run_operation
    ocr_process.recognize_prepared_images = Mock(return_value=[
        {
            "image_path": None,
            "blocks": [{
                "bbox": [100, 40, 500, 160],
                "lines": [
                    {"text": "BELT20260414A", "bbox": [100, 40, 380, 75], "confidence": 0.94},
                    {"text": "001", "bbox": [410, 40, 470, 75], "confidence": 0.98},
                    {"text": "12A", "bbox": [520, 40, 570, 75], "confidence": 0.96},
                    {"text": "1/×/4", "bbox": [520, 80, 570, 115], "confidence": 0.98},
                    {"text": "1234", "bbox": [520, 120, 570, 155], "confidence": 0.98},
                    {"text": "14", "bbox": [600, 40, 640, 75], "confidence": 0.72},
                    {"text": "1234567A", "bbox": [750, 40, 950, 75], "confidence": 0.98},
                ],
            }],
        },
        {
            "image_path": None,
            "blocks": [{
                "bbox": [100, 40, 500, 160],
                "lines": [
                    {"text": "BELT20260414A", "bbox": [120, 40, 400, 75], "confidence": 0.99},
                    {"text": "BELT20260414B", "bbox": [120, 78, 400, 110], "confidence": 0.93},
                    {"text": "14", "bbox": [120, 114, 400, 145], "confidence": 0.97},
                    {"text": "001", "bbox": [420, 40, 480, 75], "confidence": 0.95},
                    {"text": "26", "bbox": [610, 40, 650, 75], "confidence": 0.96},
                ],
            }],
        },
    ])

    split_changes = [{
        "kind": "trimmed",
        "source_polygon": [[410, 20], [470, 20], [470, 75], [410, 75]],
        "output_polygons": [[[410, 40], [470, 40], [470, 75], [410, 75]]],
    }]
    second_raw_polygons = [
        split_changes[0]["source_polygon"],
        [[100, 40], [380, 40], [380, 75], [100, 75]],
    ]

    def send_images(images, *, diagnostics_sink):
        frame_ids = [image[0] for image in images]
        diagnostics_sink["sent_frame_ids"] = frame_ids
        diagnostics_sink["per_frame_detection"] = {
            frame_ids[0]: {
                "second_detection_completed": True,
                "second_raw_polygons": second_raw_polygons,
                "second_split_changes": split_changes,
            },
            frame_ids[1]: {"second_detection_completed": True, "second_raw_polygons": []},
        }
        return ocr_process.recognize_prepared_images.return_value

    ocr_process.recognize_prepared_images.side_effect = send_images
    recognizer.acquire_ocr_access = acquire_ocr_access
    recognizer.request_ocr = lambda *args, **kwargs: nullcontext()

    # 创建调试写入器与单机运行时。
    debug_directory = tmp_path / "debug_cycles"
    writer = CycleDebugReportWriter(debug_directory, max_cycles=5)
    published_events = []
    monkeypatch.setattr("src.debug.cycle_debug_report.monotonic", lambda: 105.0001)
    runtime, worker = _create_machine_runtime(
        tmp_path,
        recognizer,
        writer,
        published_events,
        qualified_frame_count=2,
    )

    try:
        # 构造周期并按真实后台初筛路径提交 6 帧图片。
        cycle = Cycle(
            cycle_id="cycledebug001",
            machine_id="1",
            camera_serial="CAM-DEBUG",
            frequency_meter_serial="FREQ-1",
            capture_id="cap-1",
            start_time=datetime(2026, 11, 24, 3, 12, 8, tzinfo=timezone.utc).isoformat(),
            capture_start_time=100.0,
            capture_summary={
                "capture_duration_seconds": 1.25,
                "stop_reason": "qualified_frame_count",
                "actual_frame_rate_fps": 20.0,
                "retained_frame_count": 6,
                "cold_start_skipped_frame_count": 19,
                "cold_start_retained_frame_count": 3,
                "cold_start_duration_ms": 240,
                "cold_start_interval_ms": 50,
                "capture_timeout_ms": 5000,
                "start_to_first_frame_ms": 80.0,
                "read_loop_finished_ms": 1310.0,
                "max_frame_interval_ms": 40.5,
                "frame_number_gap_count": 1,
                "possible_missing_frame_count": 2,
                "abnormal_image_count": 2,
                "packet_loss_frame_count": 1,
                "lost_packet_count": 13,
                "invalid_payload_frame_count": 1,
                "resulting_frame_rate_fps": 24.5,
                "target_capture_fps": 30.0,
                "accepted_capture_fps": 30.0,
            },
        )
        cycle_context = CycleContext(cycle)
        screening = worker.begin_cycle(
            cycle,
            lambda error: None,
            None,
            2,
            sensor_roi_y=runtime.machine_config.camera_region[1],
            displacement_config=runtime.machine_config.displacement_filter,
            collect_debug=True,
        )
        cycle_context.frame_screening = screening
        runtime.cycle_contexts[cycle.cycle_id] = cycle_context

        raw_images = [
            _create_blank_roi(),
            _create_edge_hit_roi(),
            _create_text_roi("BELT20260414A", text_x=200),
            _create_text_roi("BELT20260414A", text_x=240),
            _create_text_roi("BELT20260414A", text_x=320),
            _create_text_roi("BELT20260414A", text_x=440),
        ]
        # 窗口前后两张帧的展示时间相同，分期仍由采集提供的保留数决定。
        capture_offsets = (0.08, 0.16, 0.23999, 0.24, 0.4, 0.48)
        raw_frames = tuple(
            _to_camera_frame(image, frame_number=index * 10, received_monotonic=100.0 + offset)
            for index, (image, offset) in enumerate(zip(raw_images, capture_offsets), start=1)
        )
        for index, raw_frame in enumerate(raw_frames, start=1):
            worker.submit_frame(screening, raw_frame, index)
        screening.finish_capture()

        # 执行正式 OCR 流水线并等待后台报告写入结束。
        await runtime.run_ocr_pipeline(cycle, raw_frames)
        assert published_events[0].payload.review_reason is None
        assert worker.memory_budget.used_bytes == sum(len(frame.image_bytes) for frame in raw_frames)
        _wait_for_reports(writer)

        # 验证正式周期产出未受影响。
        assert len(published_events) == 1
        assert published_events[0].event_type == EventType.OCR_COMPLETED

        # 验证总入口索引和单轮报告文件均已生成且零外部资源引用。
        root_index = debug_directory / "index.html"
        assert root_index.is_file()
        root_html = root_index.read_text(encoding="utf-8")
        assert 'data-mode="index"' in root_html
        sanitized_html = root_html.replace("http://www.w3.org/2000/svg", "")
        assert "http://" not in sanitized_html and "https://" not in sanitized_html
        for token in ("source-enhanced", "layer-det1", "layer-det2", "layer-rec", "方向判定"):
            assert token in root_html

        manifest = _parse_js_assignment(debug_directory / "manifest.js", "__CYCLE_DEBUG_MANIFEST__")
        assert len(manifest) == 1
        cycle_folder = debug_directory / manifest[0]["folder"]
        assert (cycle_folder / "index.html").is_file()
        assert 'data-mode="single"' in (cycle_folder / "index.html").read_text(encoding="utf-8")

        report = json.loads((cycle_folder / "report.json").read_text(encoding="utf-8"))
        data_js = _parse_js_assignment(cycle_folder / "data.js", "__CYCLE_DEBUG_DATA__")
        assert data_js == report
        assert report["frames"][2]["ocr"]["detection"]["second_raw_polygons"] == second_raw_polygons
        assert report["frames"][4]["ocr"]["detection"]["second_raw_polygons"] == []
        assert report["frames"][2]["ocr"]["detection"]["second_split_changes"] == split_changes
        assert "second_split_changes" not in report["frames"][4]["ocr"]["detection"]

        # 按报告中的路径打开 BMP，核对相机 Mono8 像素。
        for index, (frame, raw_image) in enumerate(zip(report["frames"], raw_images, strict=True), start=1):
            assert frame["image_path"] == f"frames/{index:03d}.bmp"
            image_path = cycle_folder / frame["image_path"]
            with image_path.open("rb") as image_file:
                assert image_file.read(2) == b"BM"
            decoded = cv2.imread(str(image_path), cv2.IMREAD_UNCHANGED)
            np.testing.assert_array_equal(decoded, raw_image, strict=True)

        # 验证仅进入 OCR 的第 3、5 帧落盘增强图，其余帧不额外写盘。
        for index in (3, 5):
            enhanced_path = cycle_folder / "frames_enhanced" / f"{index:03d}.jpg"
            assert enhanced_path.is_file()
            decoded_enhanced = cv2.imread(str(enhanced_path))
            assert decoded_enhanced is not None and decoded_enhanced.shape[:2] == (192, 1280)
        for index in (1, 2, 4, 6):
            assert not (cycle_folder / "frames_enhanced" / f"{index:03d}.jpg").exists()

        # 验证硬件上下文快照已记录在报告顶层。
        assert report["hardware"]["camera_region"] == list(runtime.machine_config.camera_region)

        # 验证漏斗计数和各帧淘汰路径。
        assert report["funnel"] == {
            "captured": 6,
            "passed_no_text": 5,
            "discarded_no_text": 1,
            "passed_edge": 4,
            "discarded_edge": 1,
            "passed_displacement": 3,
            "discarded_displacement": 1,
            "truncated": 1,
            "qualified": 2,
            "passed_screening": 0,
            "unscreened": 0,
            "entered_ocr": 2,
            "evidence": 2,
        }
        # 验证固定帧率、主机有效帧率及采集保留与跳过数量。
        assert report["capture"]["target_capture_fps"] == 30.0
        assert report["capture"]["accepted_capture_fps"] == 30.0
        assert report["capture"]["actual_frame_rate_fps"] == 20.0
        assert report["capture"]["retained_frame_count"] == 6
        assert report["capture"]["cold_start_skipped_frame_count"] == 19
        assert report["capture"]["cold_start_retained_frame_count"] == 3
        assert report["capture"]["cold_start_duration_ms"] == 240
        assert report["capture"]["cold_start_interval_ms"] == 50
        assert report["capture"]["max_frame_interval_ms"] == 40.5
        assert report["capture"]["frame_number_gap_count"] == 1
        assert report["capture"]["packet_loss_frame_count"] == 1
        assert report["capture"]["lost_packet_count"] == 13
        assert report["capture"]["invalid_payload_frame_count"] == 1
        assert report["capture"]["resulting_frame_rate_fps"] == 24.5

        # 凑齐时间取末张有效合格帧，端到端耗时依据实际提交时钟。
        assert report["frames"][2]["relative_ms"] == report["frames"][3]["relative_ms"] == 240.0
        assert report["timings"]["start_to_first_frame_ms"] == 80.0
        assert report["timings"]["start_to_first_qualified_frame_ms"] == 240.0
        assert report["timings"]["start_to_last_qualified_frame_ms"] == 400.0
        assert report["timings"]["start_to_capture_end_ms"] == 1310.0
        assert report["timings"]["capture_ms"] == 1250.0
        assert report["timings"]["total_elapsed_ms"] == pytest.approx(5000.1)

        # 验证相位位移阈值配置已写入报告。
        assert report["thresholds"]["min_shift_px"] == 100.0
        assert report["thresholds"]["min_response"] == 0.45
        assert report["thresholds"]["motion_roi_top"] == 501
        assert report["thresholds"]["motion_roi_bottom"] == 616

        # 前置淘汰帧不进入位移过滤，displacement 为空。
        frames_by_index = {item["frame_index"]: item for item in report["frames"]}
        assert frames_by_index[1]["stage_outcome"] == "discard_no_text"
        assert frames_by_index[1]["edge"] is None
        assert frames_by_index[1]["displacement"] is None

        # 边缘淘汰帧同时记录左右两侧命中框，不进入位移过滤。
        assert frames_by_index[2]["stage_outcome"] == "discard_edge"
        assert frames_by_index[2]["edge"]["left_hits"] >= 1
        assert frames_by_index[2]["edge"]["right_hits"] >= 1
        assert frames_by_index[2]["displacement"] is None

        # 验证首帧建基准、高相似位移不足筛除、位移达标更新基准与超上限截断。
        assert frames_by_index[3]["displacement"]["decision"] == "keep_first"
        assert frames_by_index[3]["displacement"]["baseline_frame_index"] is None
        assert frames_by_index[3]["displacement"]["baseline_updated"] is True
        assert frames_by_index[3]["displacement"]["baseline_after_frame_index"] == 3
        assert frames_by_index[3]["displacement"]["motion_box"] == [0, 65, 1280, 180]
        assert frames_by_index[3]["stage_outcome"] == "evidence"

        assert frames_by_index[4]["stage_outcome"] == "discard_displacement"
        assert frames_by_index[4]["displacement"]["decision"] == "discard_insufficient_shift"
        assert frames_by_index[4]["displacement"]["baseline_frame_index"] == 3
        assert frames_by_index[4]["displacement"]["baseline_updated"] is False
        assert frames_by_index[4]["displacement"]["baseline_after_frame_index"] == 3
        assert frames_by_index[4]["displacement"]["shift_x"] == pytest.approx(40.0, abs=8.0)
        assert frames_by_index[4]["displacement"]["response"] >= 0.45

        assert frames_by_index[5]["displacement"]["decision"] == "keep_shifted"
        assert frames_by_index[5]["displacement"]["baseline_frame_index"] == 3
        assert frames_by_index[5]["displacement"]["baseline_updated"] is True
        assert frames_by_index[5]["displacement"]["baseline_after_frame_index"] == 5
        assert frames_by_index[5]["displacement"]["shift_x"] == pytest.approx(120.0, abs=10.0)
        assert frames_by_index[5]["stage_outcome"] == "evidence"

        assert frames_by_index[6]["stage_outcome"] == "truncated"
        assert frames_by_index[6]["displacement"]["decision"] == "keep_shifted"
        assert frames_by_index[6]["displacement"]["baseline_frame_index"] == 5
        assert frames_by_index[6]["displacement"]["baseline_updated"] is True
        assert frames_by_index[6]["displacement"]["baseline_after_frame_index"] == 6
        assert frames_by_index[6]["displacement"]["shift_x"] == pytest.approx(120.0, abs=10.0)
        assert frames_by_index[6]["ocr"] is None

        # 验证单帧 OCR 行状态和跨帧投票汇总。
        frame_3_statuses = {
            (line["raw_text"], line["status"]) for line in frames_by_index[3]["ocr"]["lines"]
        }
        assert ("001", "evidence") in frame_3_statuses
        assert ("BELT20260414A", "adopted") in frame_3_statuses
        assert ("12A", "invalid_format") in frame_3_statuses
        assert ("1/×/4", "invalid_format") in frame_3_statuses
        invalid_line = next(line for line in frames_by_index[3]["ocr"]["lines"] if line["raw_text"] == "1/×/4")
        assert invalid_line["invalid_chars"] == "/×"
        assert ("1234", "invalid_length") in frame_3_statuses
        assert ("14", "low_confidence") in frame_3_statuses

        frame_5_statuses = {
            (line["raw_text"], line["status"]) for line in frames_by_index[5]["ocr"]["lines"]
        }
        assert ("BELT20260414A", "evidence") in frame_5_statuses
        assert ("26", "evidence") in frame_5_statuses
        # 帧 5 左侧同列中 >8 位占 2 行、2 位占 1 行，归列剔除的 2 位行应保留列号和胜出类别。
        assert ("14", "column_filtered") in frame_5_statuses
        frame_5_filtered_14 = next(
            line for line in frames_by_index[5]["ocr"]["lines"]
            if line["raw_text"] == "14"
        )
        assert frame_5_filtered_14["column_id"] == 1
        assert frame_5_filtered_14["column_winner"] == ">8 位"
        assert frame_5_filtered_14["column_tied"] is False
        assert frames_by_index[3]["enhanced_image_path"] == "frames_enhanced/003.jpg"
        assert frames_by_index[5]["enhanced_image_path"] == "frames_enhanced/005.jpg"
        assert frames_by_index[1]["enhanced_image_path"] is None
        assert frames_by_index[6]["enhanced_image_path"] is None
        assert report["ocr_final"]["backup_lines"] == ["BELT20260414B"]
        assert report["ocr_final"]["votes_by_category"][">8 位"][1]["winner"] is False
        assert report["ocr_final"]["votes_by_category"]["3 位"][0]["votes"] == 2
        assert report["ocr_final"]["votes_by_category"]["3 位"][0]["winner"] is True
        worker.release_context(screening)
        assert worker.memory_budget.used_bytes == 0
    finally:
        worker.close()
        writer.close()


@pytest.mark.asyncio
async def test_cycle_debug_report_written_when_all_frames_filtered(tmp_path, monkeypatch):
    """验证初筛后没有合格帧时仍完整落盘原始帧和淘汰明细。"""
    recognizer = _create_recognizer()
    debug_directory = tmp_path / "debug_cycles"
    writer = CycleDebugReportWriter(debug_directory, max_cycles=5)
    published_events = []
    monkeypatch.setattr("src.debug.cycle_debug_report.monotonic", lambda: 50.625)
    runtime, worker = _create_machine_runtime(tmp_path, recognizer, writer, published_events)

    try:
        cycle = Cycle(
            cycle_id="cycleempty01",
            machine_id="1",
            camera_serial="CAM-DEBUG",
            frequency_meter_serial="FREQ-1",
            capture_id="cap-empty",
            start_time=datetime(2026, 11, 24, 4, 0, 0, tzinfo=timezone.utc).isoformat(),
            capture_start_time=50.0,
            capture_summary={"stop_reason": "capture_timeout"},
        )
        cycle_context = CycleContext(cycle)
        screening = worker.begin_cycle(cycle, lambda error: None, None, 2, collect_debug=True)
        cycle_context.frame_screening = screening
        runtime.cycle_contexts[cycle.cycle_id] = cycle_context

        raw_frames = (
            _to_camera_frame(_create_blank_roi(), frame_number=1, received_monotonic=50.1),
            _to_camera_frame(_create_blank_roi(), frame_number=2, received_monotonic=50.2),
        )
        for index, raw_frame in enumerate(raw_frames, start=1):
            worker.submit_frame(screening, raw_frame, index)
        screening.finish_capture()

        await runtime.run_ocr_pipeline(cycle, raw_frames)
        _wait_for_reports(writer)

        manifest = _parse_js_assignment(debug_directory / "manifest.js", "__CYCLE_DEBUG_MANIFEST__")
        report = json.loads((debug_directory / manifest[0]["folder"] / "report.json").read_text(encoding="utf-8"))
        assert report["status"] == "no_qualified"
        assert report["funnel"]["captured"] == 2
        assert report["funnel"]["discarded_no_text"] == 2
        assert report["funnel"]["entered_ocr"] == 0
        assert report["funnel"]["qualified"] == 0
        assert report["timings"]["start_to_first_qualified_frame_ms"] is None
        assert report["timings"]["start_to_last_qualified_frame_ms"] is None
        assert report["timings"]["total_elapsed_ms"] == 625.0
        assert report["ocr_final"]["review_reason"] == "初筛无合格图片"
    finally:
        worker.close()
        writer.close()


@pytest.mark.asyncio
async def test_cycle_debug_report_written_on_ocr_failure_and_write_error_never_breaks_cycle(tmp_path, monkeypatch):
    """验证 OCR 失败会补写报告，且调试写盘异常不会影响正常周期提交。"""
    recognizer = _create_recognizer()
    ocr_process = Mock()
    ocr_process.process_id = 2002

    @asynccontextmanager
    async def acquire_ocr_access():
        yield ocr_process

    async def fail_ocr(callback, *args):
        raise OCRProcessingError("模型推理超时")

    ocr_process.run_operation = fail_ocr
    recognizer.acquire_ocr_access = acquire_ocr_access
    recognizer.request_ocr = lambda *args, **kwargs: nullcontext()
    recognizer.has_pending_operation = Mock(return_value=False)

    debug_directory = tmp_path / "debug_cycles"
    writer = CycleDebugReportWriter(debug_directory, max_cycles=5)
    published_events = []
    monkeypatch.setattr("src.debug.cycle_debug_report.monotonic", lambda: 61.25)
    runtime, worker = _create_machine_runtime(tmp_path, recognizer, writer, published_events)

    try:
        cycle = Cycle(
            cycle_id="cycleocrfail",
            machine_id="1",
            camera_serial="CAM-DEBUG",
            frequency_meter_serial="FREQ-1",
            capture_id="cap-fail",
            start_time=datetime(2026, 11, 24, 4, 5, 0, tzinfo=timezone.utc).isoformat(),
            capture_start_time=60.0,
        )
        cycle_context = CycleContext(cycle)
        screening = worker.begin_cycle(cycle, lambda error: None, None, 2, collect_debug=True)
        cycle_context.frame_screening = screening
        runtime.cycle_contexts[cycle.cycle_id] = cycle_context

        raw_frame = _to_camera_frame(_create_text_roi("BELT20260414A"), frame_number=1, received_monotonic=60.1)
        worker.submit_frame(screening, raw_frame, 1)
        screening.finish_capture()

        await runtime.run_ocr_pipeline(cycle, (raw_frame,))
        _wait_for_reports(writer)

        assert published_events[0].event_type == EventType.OCR_FAILED
        manifest = _parse_js_assignment(debug_directory / "manifest.js", "__CYCLE_DEBUG_MANIFEST__")
        report = json.loads((debug_directory / manifest[0]["folder"] / "report.json").read_text(encoding="utf-8"))
        assert report["status"] == "ocr_failed"
        assert "模型推理超时" in report["ocr_final"]["error"]
        assert report["timings"]["total_elapsed_ms"] == 1250.0

        # 实际推理失败仍按 OCR 归因，保留原异常堆栈和报告。
        await runtime.process_event(published_events[0])
        await cycle_context.failure_audit_task
        audit = runtime.database.save_abnormal_event.call_args
        assert audit.args[0] == "OCR 识别执行失败"
        assert audit.kwargs["event_type"] == EventType.OCR_FAILED
        assert "模型推理超时" in audit.kwargs["traceback_text"]
    finally:
        worker.close()
        writer.close()

    # 模拟调试写盘抛出磁盘错误，验证正常周期依然完成。
    broken_writer = CycleDebugReportWriter(tmp_path / "broken_debug", max_cycles=5)
    broken_writer.write_cycle_report = Mock(side_effect=OSError("磁盘不可写"))
    published_ok = []
    runtime_ok, worker_ok = _create_machine_runtime(tmp_path, recognizer, broken_writer, published_ok)
    try:
        cycle_ok = Cycle(
            cycle_id="cyclewriteerr",
            machine_id="1",
            camera_serial="CAM-DEBUG",
            frequency_meter_serial="FREQ-1",
            capture_id="cap-ok",
            start_time=datetime(2026, 11, 24, 4, 10, 0, tzinfo=timezone.utc).isoformat(),
            capture_start_time=70.0,
        )
        cycle_context_ok = CycleContext(cycle_ok)
        screening_ok = worker_ok.begin_cycle(cycle_ok, lambda error: None, None, 2, collect_debug=True)
        cycle_context_ok.frame_screening = screening_ok
        runtime_ok.cycle_contexts[cycle_ok.cycle_id] = cycle_context_ok

        blank_frame = _to_camera_frame(_create_blank_roi(), frame_number=1, received_monotonic=70.1)
        worker_ok.submit_frame(screening_ok, blank_frame, 1)
        screening_ok.finish_capture()

        await runtime_ok.run_ocr_pipeline(cycle_ok, (blank_frame,))
        _wait_for_reports(broken_writer)

        assert len(published_ok) == 1
        assert published_ok[0].event_type == EventType.OCR_COMPLETED
        assert cycle_ok.state == CycleState.RUNNING
    finally:
        worker_ok.close()
        broken_writer.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure_stage", "outcomes"),
    [
        ("交接", ["unscreened"]),
        ("初筛", ["passed_screening", "unscreened"]),
        ("增强", ["passed_screening", "passed_screening"]),
    ],
)
async def test_preparation_failure_preserves_unsent_frames(tmp_path, monkeypatch, failure_stage, outcomes):
    """交接、初筛和增强失败后仍输出报告，未送模帧按其真实阶段统计。"""
    recognizer = _create_recognizer()
    recognizer.acquire_ocr_access = Mock(side_effect=AssertionError("图片准备失败后不可启动 OCR"))
    debug_directory = tmp_path / "debug_cycles"
    writer = CycleDebugReportWriter(debug_directory)
    published_events = []
    runtime, worker = _create_machine_runtime(tmp_path, recognizer, writer, published_events)
    source_frame_count = len(outcomes)
    cycle = Cycle(
        "preparation-failure", "1", "CAM-DEBUG", "FREQ-1", "capture-id",
        datetime.now(timezone.utc).isoformat(), 20.0,
        capture_summary={"received_frame_count": source_frame_count, "retained_frame_count": source_frame_count},
    )
    raw_frames = tuple(
        _to_camera_frame(_create_text_roi("BELT20260414A", text_x=230 + index * 130),
                         frame_number=index, received_monotonic=20 + index * 0.05)
        for index in range(1, source_frame_count + 1)
    )
    screening = worker.begin_cycle(
        cycle, lambda error: None, None, 2, sensor_roi_y=436,
        displacement_config=runtime.machine_config.displacement_filter, collect_debug=True,
    )
    runtime.cycle_contexts[cycle.cycle_id] = CycleContext(cycle, frame_screening=screening)

    try:
        if failure_stage == "交接":
            monkeypatch.setattr(worker.memory_budget, "reserve", Mock(side_effect=OCRProcessingError("交接失败")))
            with pytest.raises(OCRProcessingError, match="交接失败"):
                worker.submit_frame(screening, raw_frames[0], 1)
        else:
            if failure_stage == "初筛":
                original_filter = recognizer._filter_frame_for_ocr

                def filter_frame(frame, frame_index, stats, *, debug_record):
                    if frame_index == 2:
                        raise ValueError("初筛失败")
                    return original_filter(frame, frame_index, stats, debug_record=debug_record)

                monkeypatch.setattr(recognizer, "_filter_frame_for_ocr", filter_frame)
            else:
                # 第一张已增强，第二张失败后整批都未送入 OCR。
                original_enhance = recognizer._enhance_frame_for_ocr

                def enhance_frame(roi_frame, frame_index, stats):
                    if frame_index == 2:
                        raise ValueError("增强失败")
                    return original_enhance(roi_frame, frame_index, stats)

                monkeypatch.setattr(recognizer, "_enhance_frame_for_ocr", enhance_frame)
            for frame_index, frame in enumerate(raw_frames, start=1):
                worker.submit_frame(screening, frame, frame_index)

        screening.finish_capture()
        await runtime.run_ocr_pipeline(cycle, raw_frames)
        _wait_for_reports(writer)

        assert [event.event_type for event in published_events] == [EventType.OCR_FAILED]
        report_path, = debug_directory.glob("*/report.json")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert report["status"] == "ocr_failed"
        assert f"{failure_stage}失败" in report["ocr_final"]["error"]
        assert report["ocr_final"]["executed"] is False
        assert report["capture"]["retained_frame_count"] == source_frame_count
        assert report["funnel"]["captured"] == source_frame_count
        assert report["funnel"]["passed_screening"] == outcomes.count("passed_screening")
        assert report["funnel"]["unscreened"] == outcomes.count("unscreened")
        assert report["funnel"]["passed_displacement"] == outcomes.count("passed_screening")
        assert report["funnel"]["entered_ocr"] == 0
        assert [frame["stage_outcome"] for frame in report["frames"]] == outcomes
        html = (report_path.parent / "index.html").read_text(encoding="utf-8")
        assert "已过初筛，未送OCR" in html and "未完成初筛" in html
        recognizer.acquire_ocr_access.assert_not_called()
        runtime.on_system_failure.assert_not_called()
    finally:
        worker.close()
        writer.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation_aborted", [False, True])
async def test_process_failure_cancellation_keeps_report(tmp_path, operation_aborted):
    """系统先登记源周期故障再取消任务时，仍保留报告和原异常审计。"""
    recognizer = _create_recognizer()
    operation_started = asyncio.Event()

    @asynccontextmanager
    async def acquire_ocr_access():
        yield SimpleNamespace(process_id=5000)

    async def wait_for_worker(ocr_process, cycle_id, cycle_frames, selection, *, ocr_debug):
        ocr_debug["sent_frame_ids"] = [frame.frame_id for frame in selection]
        operation_started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            if operation_aborted:
                raise OcrAbortedError("OCR 线程回收失败，停止等待") from None
            raise

    recognizer.acquire_ocr_access = acquire_ocr_access
    recognizer.request_ocr = lambda *args: nullcontext()
    recognizer.recognize_qualified_frames_async = wait_for_worker
    debug_directory = tmp_path / "debug_cycles"
    writer = CycleDebugReportWriter(debug_directory)
    published_events = []
    runtime, worker = _create_machine_runtime(tmp_path, recognizer, writer, published_events)
    cycle = Cycle("worker-fault", "1", "CAM-DEBUG", "FREQ-1", "cap", datetime.now(timezone.utc).isoformat(), 20.0)
    context = CycleContext(cycle)
    runtime.cycle_contexts[cycle.cycle_id] = context
    raw_frame = _to_camera_frame(_create_text_roi("BELT20260414A"), frame_number=1, received_monotonic=20.1)
    task = context.recognition_task = asyncio.create_task(runtime.run_ocr_pipeline(cycle, (raw_frame,)))

    try:
        await asyncio.wait_for(operation_started.wait(), 2)
        error = OcrProcessError("OCR 超过硬执行期限", phase="execution", machine_id="1", cycle_id=cycle.cycle_id,
                                timed_out=True, traceback_text="子进程原始堆栈")
        assert runtime.bind_ocr_failure(error) is cycle
        await runtime.handle_cycle_failure(cycle, str(error))
        if operation_aborted:
            await task
        else:
            with pytest.raises(asyncio.CancelledError):
                await task
        await context.failure_audit_task
        _wait_for_reports(writer)

        assert cycle.state == CycleState.FAILED
        audit = runtime.database.save_abnormal_event.call_args
        assert audit.args[0] == str(error)
        assert audit.kwargs["traceback_text"] == "子进程原始堆栈"
        assert not published_events
        report_path, = debug_directory.glob("*/report.json")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert report["ocr_final"]["error"] == str(error)
        assert report["funnel"]["entered_ocr"] == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        worker.close()
        writer.close()


def test_failure_without_available_images_keeps_capture_summary(tmp_path):
    """原始图不可用时仍落盘采集计数和故障原因。"""
    cycle = Cycle(
        "no-usable-images", "1", "CAM-DEBUG", "FREQ-1", "cap",
        datetime.now(timezone.utc).isoformat(), 20.0,
        capture_summary={"received_frame_count": 1, "retained_frame_count": 1},
    )
    writer = CycleDebugReportWriter(tmp_path)
    try:
        submit_machine_cycle_debug_report(
            writer, cycle, MachineConfig("1", "一号机", "CAM-DEBUG", "FREQ-1"),
            SimpleNamespace(capture_qualified_frame_count=2), _create_recognizer(),
            (), {}, ocr_error="初筛交接失败",
        )
        _wait_for_reports(writer)

        report_path, = tmp_path.glob("*/report.json")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert report["ocr_final"]["error"] == "初筛交接失败"
        assert report["capture"]["retained_frame_count"] == 1
        assert report["capture"]["cold_start_skipped_frame_count"] == 0
        assert report["funnel"]["captured"] == 0 and report["frames"] == []
        html = (report_path.parent / "index.html").read_text(encoding="utf-8")
        assert 'id="frame-empty"' in html
    finally:
        writer.close()


@pytest.mark.parametrize("capture_start_time", [20.0, None])
def test_report_uses_pending_qualified_frames_and_handles_missing_start(tmp_path, monkeypatch, capture_start_time):
    """OCR 启动前的合格帧计入时间点，超限帧截断，无 START 时保留账目。"""
    cycle = Cycle(
        "partial-screening", "1", "CAM-DEBUG", "FREQ-1", "cap",
        datetime.now(timezone.utc).isoformat(), capture_start_time,
        capture_summary={
            "retained_frame_count": 4,
            "cold_start_skipped_frame_count": 0,
            "cold_start_retained_frame_count": 0,
            "cold_start_duration_ms": 0,
            "cold_start_interval_ms": 0,
        },
    )
    raw_frame = _create_blank_roi(width=32, height=32)
    raw_frames = tuple(
        _to_camera_frame(raw_frame, frame_number=index, received_monotonic=20.0 + index / 10)
        for index in range(1, 5)
    )
    frame_debug_records = {
        1: {"stage_outcome": "discard_no_text"},
        2: {"stage_outcome": "passed_screening"},
        3: {"stage_outcome": "passed_screening"},
        4: {"stage_outcome": "truncated"},
    }
    monkeypatch.setattr("src.debug.cycle_debug_report.monotonic", lambda: 21.125)
    writer = CycleDebugReportWriter(tmp_path)
    try:
        submit_machine_cycle_debug_report(
            writer, cycle, MachineConfig("1", "一号机", "CAM-DEBUG", "FREQ-1"),
            SimpleNamespace(capture_qualified_frame_count=3), _create_recognizer(),
            (), frame_debug_records, ocr_error="OCR 启动失败", raw_frames=raw_frames,
        )
        _wait_for_reports(writer)

        report_path, = tmp_path.glob("*/report.json")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert report["qualified_frame_limit"] == 3
        assert report["funnel"]["qualified"] == 2
        assert report["funnel"]["passed_displacement"] == 3
        assert report["funnel"]["entered_ocr"] == 0
        assert report["capture"]["cold_start_duration_ms"] == report["capture"]["cold_start_interval_ms"] == 0
        timings = report["timings"]
        if capture_start_time is None:
            assert timings["total_elapsed_ms"] is None
            assert timings["start_to_first_qualified_frame_ms"] is None
            assert timings["start_to_last_qualified_frame_ms"] is None
            assert all(frame["relative_ms"] is None for frame in report["frames"])
        else:
            assert timings["total_elapsed_ms"] == 1125.0
            assert timings["start_to_first_qualified_frame_ms"] == 200.0
            assert timings["start_to_last_qualified_frame_ms"] == 300.0
    finally:
        writer.close()


def test_cycle_debug_report_prunes_oldest_cycles_and_keeps_unrelated_files(tmp_path):
    """验证滚动保留上限只删除最旧周期目录，保留无关文件和用户目录。"""
    debug_directory = tmp_path / "debug_cycles"
    debug_directory.mkdir()
    user_directory = debug_directory / "manual_notes"
    user_directory.mkdir()
    (user_directory / "keep.txt").write_text("保留", encoding="utf-8")
    (debug_directory / "readme.txt").write_text("保留", encoding="utf-8")

    writer = CycleDebugReportWriter(debug_directory, max_cycles=3)
    sample_frame = _to_camera_frame(_create_blank_roi(64, 32), frame_number=1, received_monotonic=1.0)
    try:
        for index in range(1, 6):
            report = {
                "schema_version": 1,
                "cycle_id": f"cycle-{index:04d}",
                "machine_id": "1",
                "machine_name": "机1",
                "start_time": f"2026-11-24T0{index}:00:00+00:00",
                "local_time_text": f"2026-11-24 1{index}:00:00",
                "status": "completed",
                "stop_reason": "qualified_frame_count",
                "funnel": {"captured": 1, "passed_displacement": 1, "entered_ocr": 1, "evidence": 1},
                "ocr_final": {"review_reason": None, "error": None},
                "frames": [],
            }
            writer.write_cycle_report(report, [(1, sample_frame)])
    finally:
        writer.close()

    # 仅保留最新 3 轮，且按倒序写入总清单。
    manifest = _parse_js_assignment(debug_directory / "manifest.js", "__CYCLE_DEBUG_MANIFEST__")
    assert [item["cycle_id"] for item in manifest] == ["cycle-0005", "cycle-0004", "cycle-0003"]
    assert user_directory.is_dir()
    assert (user_directory / "keep.txt").is_file()
    assert (debug_directory / "readme.txt").is_file()


def test_debug_report_settings_use_defaults_without_configuration_file(tmp_path):
    """验证配置文件缺失或同名路径是目录时使用默认值。"""
    configuration_directory = tmp_path / "config"
    configuration_directory.mkdir()
    defaults = (False, (tmp_path / "debug_cycles").resolve(), 20)
    assert resolve_debug_report_settings(configuration_directory) == defaults

    # 目录不作为配置文件读取。
    (configuration_directory / "config.yaml").mkdir()
    assert resolve_debug_report_settings(configuration_directory) == defaults


@pytest.mark.parametrize("content", ["", "# 现场配置\n", "diagnostics: null\n"])
def test_debug_report_settings_use_defaults_without_diagnostics(tmp_path, content):
    """验证空配置和未填写的诊断段落沿用默认设置。"""
    configuration_directory = tmp_path / "config"
    configuration_directory.mkdir()
    (configuration_directory / "config.yaml").write_text(content, encoding="utf-8")
    assert resolve_debug_report_settings(configuration_directory) == (False, (tmp_path / "debug_cycles").resolve(), 20)


@pytest.mark.parametrize(
    ("content", "message"),
    [("diagnostics: [", "配置文件解析失败"), ("[]", "配置文件根节点必须是字典")],
)
def test_debug_report_settings_report_yaml_document_errors(tmp_path, content, message):
    """验证文件语法错误或根节点类型错误会报告文件路径。"""
    configuration_path = tmp_path / "config.yaml"
    configuration_path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match=message) as failure:
        resolve_debug_report_settings(tmp_path)
    assert str(configuration_path.resolve()) in str(failure.value)


def test_debug_report_path_endpoint_creates_empty_index_and_validates_config(tmp_path):
    """验证打开报告接口按配置解析路径、按需生成空总入口，并校验配置参数。"""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text(
        "\n".join([
            "application:",
            "  database_path: ../database/test.sqlite3",
            "  evidence_directory: ../evidence",
            "camera:",
            "  mvs_development_directory: ../mvs",
            "roi:",
            "  x: 0",
            "  y: 0",
            "  w: 1280",
            "  h: 192",
            "diagnostics:",
            "  enabled: false",
            "  output_dir: ../custom_debug_cycles",
            "  max_cycles: 15",
        ]),
        encoding="utf-8",
    )

    enabled, output_directory, max_cycles = resolve_debug_report_settings(config_dir)
    assert enabled is False
    assert output_directory == (tmp_path / "custom_debug_cycles").resolve()
    assert max_cycles == 15

    # 非法 max_cycles 应明确报错。
    with pytest.raises(ValueError):
        DiagnosticsConfig.model_validate({"enabled": True, "max_cycles": 0})
    with pytest.raises(ValueError):
        DiagnosticsConfig.model_validate({"enabled": True, "max_cycles": True})

    # 通过真实 FastAPI 接口获取报告路径，空目录会自动创建总入口。
    token = "test-session-token-with-enough-length-123456"
    app = create_app(config_dir, token=token)
    with TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as client:
        response = client.get(
            "/api/v1/configuration/debug-report-path",
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    report_path = Path(payload["data"]["report_path"])
    assert report_path == (tmp_path / "custom_debug_cycles" / "index.html").resolve()
    assert report_path.is_file()
    assert _parse_js_assignment(report_path.parent / "manifest.js", "__CYCLE_DEBUG_MANIFEST__") == []
    assert ensure_debug_report_index(output_directory) == report_path


def test_disabled_diagnostics_creates_no_debug_writer_or_output(tmp_path):
    """验证关闭周期调试报告时不创建写入器和任何调试目录。"""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text(
        "\n".join([
            "application:",
            "  database_path: ../database/test.sqlite3",
            "  evidence_directory: ../evidence",
            "camera:",
            "  mvs_development_directory: ../mvs",
            "roi:",
            "  x: 0",
            "  y: 0",
            "  w: 1280",
            "  h: 192",
            "diagnostics:",
            "  enabled: false",
            "  output_dir: ../disabled_debug_cycles",
        ]),
        encoding="utf-8",
    )

    recognizer = TextRecognizer(config_dir, ocr_pool=Mock())
    assert recognizer.cycle_debug_enabled is False
    assert not (tmp_path / "disabled_debug_cycles").exists()


def test_cycle_debug_report_wide_admission_and_bidirectional_shift():
    """验证贴边帧不占基准、低响应宽进更新基准，以及双向绝对位移去重。"""
    recognizer = _create_recognizer()
    # 帧 5 构造与帧 4 结构完全不同的有字图像（不同字号与斜排字符），触发低相位响应宽进放行。
    unrelated_image = _create_blank_roi()
    cv2.putText(unrelated_image, "M8", (780, 165), cv2.FONT_HERSHEY_DUPLEX, 0.7, 235, 2)
    cv2.putText(unrelated_image, "Q7", (830, 120), cv2.FONT_HERSHEY_DUPLEX, 0.7, 235, 2)
    cv2.putText(unrelated_image, "W9", (880, 75), cv2.FONT_HERSHEY_DUPLEX, 0.7, 235, 2)

    # 帧 1 贴边被扔不占基准；帧 2 首帧建基准；帧 3 左移 -30px 被筛除；帧 4 左移 -120px 保留；帧 5 低响应放行。
    raw_images = [
        _create_edge_hit_roi(text_x=360),
        _create_text_roi("BELT20260414A", text_x=380),
        _create_text_roi("BELT20260414A", text_x=350),
        _create_text_roi("BELT20260414A", text_x=260),
        unrelated_image,
    ]
    raw_frames = tuple(
        _to_camera_frame(image, frame_number=index, received_monotonic=10.0 + index * 0.05)
        for index, image in enumerate(raw_images, start=1)
    )

    frame_debug_records: dict[int, dict] = {}
    _, selection = recognizer.prepare_frames_for_ocr(
        "cycle-wide",
        "cap-wide",
        "CAM-DEBUG",
        raw_frames,
        qualified_frame_count=5,
        sensor_roi_y=400,
        frame_debug_records=frame_debug_records,
    )

    assert len(selection) == 3
    assert frame_debug_records[1]["stage_outcome"] == "discard_edge"
    assert frame_debug_records[1].get("displacement") is None

    assert frame_debug_records[2]["stage_outcome"] == "passed_screening"
    assert frame_debug_records[2]["displacement"]["decision"] == "keep_first"
    assert frame_debug_records[2]["displacement"]["baseline_after_frame_index"] == 2

    assert frame_debug_records[3]["stage_outcome"] == "discard_displacement"
    assert frame_debug_records[3]["displacement"]["decision"] == "discard_insufficient_shift"
    assert frame_debug_records[3]["displacement"]["baseline_frame_index"] == 2
    assert frame_debug_records[3]["displacement"]["shift_x"] == pytest.approx(-30.0, abs=8.0)

    assert frame_debug_records[4]["stage_outcome"] == "passed_screening"
    assert frame_debug_records[4]["displacement"]["decision"] == "keep_shifted"
    assert frame_debug_records[4]["displacement"]["baseline_frame_index"] == 2
    assert frame_debug_records[4]["displacement"]["baseline_after_frame_index"] == 4
    assert frame_debug_records[4]["displacement"]["shift_x"] == pytest.approx(-120.0, abs=10.0)

    assert frame_debug_records[5]["stage_outcome"] == "passed_screening"
    assert frame_debug_records[5]["displacement"]["decision"] == "keep_low_response"
    assert frame_debug_records[5]["displacement"]["baseline_frame_index"] == 4
    assert frame_debug_records[5]["displacement"]["baseline_updated"] is True
    assert frame_debug_records[5]["displacement"]["baseline_after_frame_index"] == 5


@pytest.mark.asyncio
async def test_cycle_debug_report_preserves_orientation_unknown_detection_and_frequency(tmp_path):
    """验证方向未明周期仍完整保留一检、聚组、判向弃权明细、增强图、耗时与频率快照。"""
    recognizer = _create_recognizer()
    ocr_process = Mock()
    ocr_process.process_id = 2002

    @asynccontextmanager
    async def acquire_ocr_access():
        yield ocr_process

    async def run_operation(func, *args):
        return func(*args)

    # 模拟支持 diagnostics_sink 的 OCR 进程返回方向未知与完整一检/判向诊断。
    def recognize_with_unknown_orientation(images, *, diagnostics_sink=None):
        frame_ids = [item[0] for item in images]
        if diagnostics_sink is not None:
            diagnostics_sink.update({
                "sent_frame_ids": frame_ids,
                "orientation": {
                    "direction": None,
                    "status": "unknown",
                    "selected_frame_id": None,
                    "voting_group_count": None,
                    "votes": {"0": 0, "180": 0},
                    "reason": "所有图片均不满足文字组判向条件",
                    "candidates": [
                        {
                            "frame_id": frame_ids[0],
                            "group_count": 2,
                            "widths": [105, 95],
                            "height_difference": 1.2,
                            "width_difference": 10.0,
                            "direction": None,
                            "voted": False,
                            "is_selected": False,
                            "reason": "较宽组不足较窄组的 1.5 倍",
                        },
                    ],
                },
                "per_frame_detection": {
                    frame_ids[0]: {
                        "first_polygons": [[[200, 50], [320, 50], [320, 95], [200, 95]]],
                        "initial_groups": [
                            {
                                "bbox": [200, 50, 320, 95],
                                "width": 120,
                                "height": 45,
                                "box_count": 1,
                            },
                        ],
                        "filtered_initial_groups": [
                            {
                                "bbox": [10, 10, 22, 26],
                                "width": 12,
                                "height": 16,
                                "box_count": 1,
                            },
                        ],
                        "crops": [
                            {
                                "x1": 180,
                                "x2": 340,
                                "width": 160,
                            },
                        ],
                        "full_image_fallback": False,
                        "second_boxes": [],
                        "second_merge_sources": [],
                        "second_skipped_boxes": [],
                    },
                },
                "timing": {
                    "first_det_ms": 16.5,
                    "orientation_ms": 0.8,
                    "second_det_ms": None,
                    "rec_ms": None,
                },
            })
        return [
            {
                "image_path": None,
                "blocks": [],
                "review_reason": "无法确定文字方向",
            }
            for _ in images
        ]

    ocr_process.run_operation = run_operation
    ocr_process.recognize_prepared_images = recognize_with_unknown_orientation
    recognizer.acquire_ocr_access = acquire_ocr_access
    recognizer.request_ocr = lambda *args, **kwargs: nullcontext()

    debug_directory = tmp_path / "debug_cycles_unknown"
    writer = CycleDebugReportWriter(debug_directory, max_cycles=5)
    published_events = []
    runtime, worker = _create_machine_runtime(
        tmp_path,
        recognizer,
        writer,
        published_events,
        qualified_frame_count=2,
    )

    try:
        cycle = Cycle(
            cycle_id="cycleunknown1",
            machine_id="1",
            camera_serial="CAM-DEBUG",
            frequency_meter_serial="FREQ-1",
            capture_id="cap-unknown",
            start_time=datetime(2026, 11, 24, 5, 0, 0, tzinfo=timezone.utc).isoformat(),
            capture_start_time=200.0,
            capture_summary={"stop_reason": "capture_timeout"},
            measurement_frequencies=[
                FrequencyMeasurement("cycleunknown1", "FREQ-1", 49.85),
                FrequencyMeasurement("cycleunknown1", "FREQ-1", 50.12),
            ],
        )
        runtime.cycle_contexts[cycle.cycle_id] = CycleContext(cycle)
        raw_frames = (
            _to_camera_frame(_create_text_roi("BELT20260414A", text_x=220), frame_number=1, received_monotonic=200.1),
        )
        await runtime.run_ocr_pipeline(cycle, raw_frames)
        _wait_for_reports(writer)

        manifest = _parse_js_assignment(debug_directory / "manifest.js", "__CYCLE_DEBUG_MANIFEST__")
        report = json.loads((debug_directory / manifest[0]["folder"] / "report.json").read_text(encoding="utf-8"))

        # 验证方向未明时仍完整保留一检检测框、判向弃权明细、阶段耗时和频率快照。
        assert report["status"] == "review"
        assert report["ocr_final"]["orientation_unknown"] is True
        assert report["ocr_final"]["orientation"]["direction"] is None
        assert report["ocr_final"]["orientation"]["candidates"][0]["frame_index"] == 1
        assert report["ocr_final"]["orientation"]["candidates"][0]["reason"] == "较宽组不足较窄组的 1.5 倍"
        assert report["timings"]["ocr_stages"]["first_det_ms"] == 16.5
        assert report["frequency"] == {
            "latest_hz": 50.12,
            "count": 2,
            "values_hz": [49.85, 50.12],
        }
        frame_1 = report["frames"][0]
        assert frame_1["enhanced_image_path"] == "frames_enhanced/001.jpg"
        assert len(frame_1["ocr"]["detection"]["first_polygons"]) == 1
        assert len(frame_1["ocr"]["detection"]["filtered_initial_groups"]) == 1
        assert "second_raw_polygons" not in frame_1["ocr"]["detection"]
        assert frame_1["ocr"]["orientation"]["reason"] == "较宽组不足较窄组的 1.5 倍"
    finally:
        worker.close()
        writer.close()
