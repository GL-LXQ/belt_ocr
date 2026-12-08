"""验证真实 OCR 子进程收发和周期报告的诊断开关。"""

import asyncio
import json
import os
import time
from datetime import datetime, timezone
from functools import partial
from unittest.mock import AsyncMock, Mock

import cv2
import numpy as np
import pytest

from src.camera.hikrobot_sdk import CameraFrame, PIXEL_TYPE_MONO8
from src.config_util import AppConfig, MachineConfig
from src.debug.cycle_debug_report import CycleDebugReportWriter
from src.enums import EventType, OCRState
from src.exceptions import OcrProcessError
from src.models import Cycle
from src.ocr_pipeline import ocr_worker_pool
from src.ocr_pipeline.ocr_subprocess import OcrProcess
from src.runtime.machine_runtime import CycleContext, MachineRuntime
from src.text_recognizer import TextRecognizer


def run_worker_with_test_backend(connection, config_path, *, behavior):
    """在真实子进程中只替换模型推理，保留引擎及 IPC。"""
    from src.ocr_pipeline import backends
    from src.ocr_pipeline.ocr_worker import run_ocr_worker
    from src.ocr_pipeline.types import OCRLine

    class TestBackend:
        def __init__(self, configuration):
            pass

        def predict_cycle(self, images, *, diagnostic_callback=None):
            assert len(images) == 1 and images[0].shape[:2] == (192, 1280)
            assert (diagnostic_callback is not None) == (behavior != "disabled")
            if behavior == "error":
                raise RuntimeError("测试模型推理失败")
            if behavior == "timeout":
                time.sleep(15)

            if diagnostic_callback is not None:
                diagnostic_callback({
                    "stage": "detection_pass",
                    "pass_name": "first",
                    "status": "success",
                    "elapsed_ms": 12.5,
                    "image_indices": [0],
                    "polygons_by_image": [[[[220, 50], [340, 50], [340, 90], [220, 90]]]],
                })
                diagnostic_callback({
                    "stage": "detection_crop_plan",
                    "image_index": 0,
                    "plan": {
                        "crop_groups": [{"x_min": 220, "x_max": 340, "first_box_indices": [0]}],
                        "crops": [{"crop_x1": 180, "crop_x2": 380}],
                    },
                })
                diagnostic_callback({
                    "stage": "orientation",
                    "direction": 0,
                    "status": "reliable",
                    "image_index": 0,
                })

            lines = [OCRLine("1234567A", [220, 50, 340, 90], 0.98)]
            if behavior != "missing-long":
                lines.append(OCRLine("BELT20260414A", [460, 110, 720, 150], 0.98))
            return [lines]

    backends.PaddleOCRBackend = TestBackend
    run_ocr_worker(connection, config_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("behavior", ["disabled", "enabled", "missing-long", "error", "timeout"])
async def test_cycle_debug_uses_real_ocr_process_and_ipc(tmp_path, monkeypatch, behavior):
    """通过真实进程入口识别，检查文字终选、失败归属及离线报告。"""
    diagnostics_enabled = behavior != "disabled"
    (tmp_path / "config.yaml").write_text(
        "roi: {x: 0, y: 436, w: 1280, h: 192}\n"
        "ocr: {worker_count: 1, image_batch_size: 1}\n"
        "preprocess: {enabled: false}\n"
        f"diagnostics: {{enabled: {str(diagnostics_enabled).lower()}, output_dir: debug}}\n",
        encoding="utf-8",
    )
    worker = partial(run_worker_with_test_backend, behavior=behavior)
    monkeypatch.setattr(ocr_worker_pool, "OcrProcess", partial(OcrProcess, worker=worker))
    recognizer = TextRecognizer(tmp_path)
    process = recognizer.ocr_pool.workers[0]
    debug_directory = recognizer.cycle_debug_output_dir
    writer = CycleDebugReportWriter(debug_directory) if recognizer.cycle_debug_enabled else None

    # 创建有可初筛文字的 Mono8 帧，使用真实帧准备和终选流程。
    captured_at = time.monotonic()
    image = np.full((192, 1280), 25, dtype=np.uint8)
    cv2.putText(image, "1234567A", (220, 90), cv2.FONT_HERSHEY_SIMPLEX, 1.3, 235, 3)
    cv2.putText(image, "001 14", (260, 145), cv2.FONT_HERSHEY_SIMPLEX, 1.1, 225, 2)
    frame = CameraFrame(
        camera_serial="CAM-TEST",
        frame_number=1,
        device_timestamp=1000,
        host_timestamp=1000,
        received_monotonic=captured_at,
        width=1280,
        height=192,
        pixel_type=PIXEL_TYPE_MONO8,
        lost_packet_count=0,
        image_bytes=image.tobytes(),
    )
    cycle = Cycle(
        cycle_id="cycle-ipc",
        machine_id="1",
        camera_serial="CAM-TEST",
        frequency_meter_serial="FREQ-TEST",
        capture_id="capture-ipc",
        start_time=datetime.now(timezone.utc).isoformat(),
        capture_start_time=captured_at,
        ocr_state=OCRState.RUNNING,
    )
    published_events = AsyncMock()
    runtime = MachineRuntime(
        machine_config=MachineConfig("1", "测试机台", "CAM-TEST", "FREQ-TEST"),
        config=AppConfig(
            database_path=tmp_path / "beltvision.sqlite3",
            evidence_directory=tmp_path / "evidence",
            mvs_development_directory=tmp_path,
            ocr_result_timeout_ms=1000 if behavior == "timeout" else 5000,
        ),
        camera=Mock(),
        frequency_adapter=Mock(),
        text_recognizer=recognizer,
        database=Mock(),
        publish_event=published_events,
        notify_cycle_progress=None,
        on_system_failure=Mock(),
        state_changed=asyncio.Event(),
        cycle_debug_writer=writer,
    )
    runtime.cycle_contexts[cycle.cycle_id] = CycleContext(cycle)

    try:
        await recognizer.initialize_async()
        assert process.process_id is not None and process.process_id != os.getpid()
        expected_reason = "缺少 >8位" if behavior == "missing-long" else None
        expected_lines = ("1234567A",) if expected_reason else ("BELT20260414A", "1234567A")
        if behavior in {"timeout", "error"}:
            # 进程首因交给周期完成回调，正常识别结果事件入口没有重复上报。
            with pytest.raises(OcrProcessError) as fault:
                await runtime.run_ocr_pipeline(cycle, (frame,))
            assert fault.value is process.failure
            assert fault.value.machine_id == "1" and fault.value.cycle_id == cycle.cycle_id
            assert fault.value.timed_out is (behavior == "timeout")
            expected_reason = "超过硬执行期限" if behavior == "timeout" else "测试模型推理失败"
            assert expected_reason in str(fault.value)
            if behavior == "error":
                assert "RuntimeError: 测试模型推理失败" in fault.value.traceback_text
            published_events.assert_not_awaited()
        else:
            await runtime.run_ocr_pipeline(cycle, (frame,))
            published_events.assert_awaited_once()
            event = published_events.await_args.args[0]
            assert event.event_type == EventType.OCR_COMPLETED
            await runtime.process_event(event)
            assert cycle.ocr_result.recognized_lines == expected_lines
            assert cycle.ocr_result.review_reason == expected_reason
            assert [saved.frame_id for saved in cycle.ocr_result.selected_frames] == ["capture-ipc-1"]

        if writer is None:
            assert not debug_directory.exists()
            return

        # 一轮 HTML 完整写出后才更新总入口。
        async with asyncio.timeout(5):
            while not (debug_directory / "index.html").is_file():
                await asyncio.sleep(0.01)
        report_path, = debug_directory.glob("*/report.json")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert (report_path.parent / "index.html").is_file()
        assert (report_path.parent / "data.js").is_file()
        report_frame, = report["frames"]
        assert report_frame["frame_id"] == "capture-ipc-1"
        assert report["funnel"]["entered_ocr"] == 1
        assert (report_path.parent / report_frame["image_path"]).is_file()
        assert (report_path.parent / report_frame["enhanced_image_path"]).is_file()
        if behavior in {"error", "timeout"}:
            assert report["status"] == "ocr_failed"
            assert report["ocr_final"]["error"] == str(fault.value)
            assert report_frame["stage_outcome"] == "ocr"
        else:
            assert report["status"] == ("review" if expected_reason else "completed")
            assert report["ocr_final"]["recognized_lines"] == list(expected_lines)
            assert report["ocr_final"]["review_reason"] == expected_reason
            assert report["ocr_final"]["orientation"]["direction"] == 0
            assert report["timings"]["ocr_stages"]["first_det_ms"] == 12.5
            detection = report_frame["ocr"]["detection"]
            assert detection["first_polygons"] == [[[220, 50], [340, 50], [340, 90], [220, 90]]]
            assert detection["crop_groups"] == [{"x1": 220, "x2": 340, "width": 120, "box_count": 1}]
            assert detection["crops"] == [{"x1": 180, "x2": 380, "width": 200}]
            assert report_frame["stage_outcome"] == "evidence"
    finally:
        try:
            await recognizer.close_async()
        finally:
            if writer is not None:
                writer.close()
