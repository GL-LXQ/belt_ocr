"""使用真实运行时和受控线程验证采集与图片初筛并行。"""

import asyncio
import gc
import json
import logging
import threading
import time
import sqlite3
import weakref
from dataclasses import FrozenInstanceError, replace
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import cv2
import numpy as np
import pytest

from src.camera import camera as camera_module
from src.camera.hikrobot_sdk import CameraFrame, PIXEL_TYPE_MONO8
from src.config_util import AppConfig
from src.database import initialize_database_schema
from src.exceptions import CameraParameterError
from src.enums import (
    CycleState,
    EventType,
    FrequencyMode,
    FrequencyState,
    MachineOverallStatus,
    OCRState,
    ProgressStage,
    ProgressStatus,
)
from src.evidence_storage import FREQUENCY_IMAGE_PATH
from src.logging_config import RuntimeLogFormatter
from tests.machine_fps_helpers import save_machine_fps
from tests.test_frequency_adapter import FrameVision
from src.frequency_adapter import FrequencyReading, FrequencySnapshot
from src.models import FrequencyMeasurement, OCRResult, RuntimeEvent
from src.ocr_pipeline.image_preprocess import ImagePreprocessor
from src.repo.cycle_record_repo import CycleRecordRepo
from src.repo.machine_repo import MachineRepo
from src.runtime import system_runtime as system_runtime_module
from src import text_recognizer as text_recognizer_module


class SimulatedStreamingCamera:
    """按固定间隔生成独立图片，并保留各轮采集记录。"""

    def __init__(self, serial, frame_interval_seconds, stop_after_frames):
        # 登记设备状态和各轮图片记录。
        self.serial = serial
        self.closed = False
        self.faulted = False
        self.capture_lock = threading.Lock()
        self.received_frame_count = 0
        self.abnormal_image_count = 0

        # 模拟设备的坏帧分类和预计帧率。
        self.packet_loss_frame_count = 0
        self.lost_packet_count = 0
        self.invalid_payload_frame_count = 0
        self.resulting_frame_rate = None
        self.frame_interval_seconds = frame_interval_seconds
        self.stop_after_frames = stop_after_frames
        self.capture_round = 0
        self.frame_sequence = 0
        self.captured_frames = {}
        self.image_size = (320, 2)
        self.stopped = threading.Event()

        # 配置单次取帧的受控等待。
        self.blocked_read_sequence = None
        self.read_blocked = threading.Event()
        self.allow_frame_return = threading.Event()
        self.requested_frame_rates = []

    def prepare_capture_fps(self, target_fps):
        """记录取流前写入的固定帧率。"""
        self.requested_frame_rates.append(target_fps)
        return target_fps

    def start_grabbing(self):
        # 初始化新一轮帧序号和停流状态。
        self.capture_round += 1
        self.frame_sequence = 0
        self.captured_frames[self.capture_round] = []
        self.stopped.clear()

    def read_frame(self, stop_requested, timeout_ms):
        # 在配置的取帧位置等待外部放行。
        if self.frame_sequence + 1 == self.blocked_read_sequence:
            self.read_blocked.set()
            assert self.allow_frame_return.wait(timeout=3)
        time.sleep(self.frame_interval_seconds)
        self.frame_sequence += 1

        # 为每轮图片生成独立字节和连续 SDK 帧编号。
        image_value = self.capture_round * 40 + self.frame_sequence
        width, height = self.image_size
        frame = CameraFrame(
            camera_serial=self.serial,
            frame_number=self.capture_round * 1000 + self.frame_sequence,
            device_timestamp=self.frame_sequence,
            host_timestamp=self.frame_sequence,
            received_monotonic=time.monotonic(),
            width=width,
            height=height,
            pixel_type=PIXEL_TYPE_MONO8,
            lost_packet_count=0,
            image_bytes=bytes([image_value]) * (width * height),
        )
        self.received_frame_count += 1
        self.captured_frames[self.capture_round].append(frame)

        # 到达测试指定位置时模拟外部停拍通知。
        if self.stop_after_frames is not None and self.frame_sequence >= self.stop_after_frames:
            stop_requested.set()
        return frame

    def stop_grabbing(self):
        self.stopped.set()


async def wait_until(predicate):
    """在有限期限内等待真实线程和运行时状态变化。"""
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.002)


@asynccontextmanager
async def create_runtime(
    temporary_directory,
    monkeypatch,
    *,
    machine_count=1,
    frame_count=8,
    frame_interval_seconds=0.005,
    filter_operation=None,
    worker_count=1,
    queue_capacity=64,
    parallel=True,
    capture_timeout_ms=2000,
    qualified_frame_count=24,
    machine_frame_rates=None,
    frequency_mode=FrequencyMode.ENABLED,
    start_ignore_ms=0,
    diagnostics_enabled=False,
):
    """建立真实系统、机器事件处理和图片初筛，替换实际 OCR。"""
    # 保留真实图片转换、ROI、筛选和前 24 张合格帧增强逻辑。
    recognizer = text_recognizer_module.TextRecognizer.__new__(
        text_recognizer_module.TextRecognizer
    )
    recognizer.roi_config = SimpleNamespace(enabled=False)
    recognizer.preprocessor = ImagePreprocessor(SimpleNamespace(enabled=False))
    original_filter = recognizer._filter_frame_for_ocr
    recognized_inputs = {}

    def filter_frame(frame, frame_index, stats, **options):
        if filter_operation is not None:
            filter_operation(frame, frame_index)
        return original_filter(frame, frame_index, stats, **options)

    @asynccontextmanager
    async def acquire_ocr_access():
        yield SimpleNamespace(process_id=12345)

    async def recognize_frames(process, cycle_id, cycle_frames, selected_frames):
        # 记录实际 OCR 输入并模拟固定的识别耗时。
        await asyncio.sleep(0.015)
        recognized_inputs[cycle_id] = tuple(
            frame.camera_frame.frame_number for frame in selected_frames
        )
        return OCRResult(
            recognized_lines=("12345678",),
            selected_frames=(),
            line_frame_ids=((),),
            recognized_confidences=(0.99,),
        )

    recognizer._filter_frame_for_ocr = filter_frame
    recognizer.acquire_ocr_access = acquire_ocr_access
    recognizer.request_ocr = lambda *arguments: nullcontext()
    recognizer.recognize_qualified_frames_async = recognize_frames
    recognizer.has_pending_operation = Mock(return_value=False)
    recognizer.request_abort = Mock()
    recognizer.close_async = AsyncMock()
    recognizer.cycle_debug_enabled = diagnostics_enabled
    recognizer.cycle_debug_output_dir = temporary_directory / "debug_cycles"
    recognizer.cycle_debug_max_cycles = 20

    # 模拟横移达标，让通过前置初筛的图片计入停拍名额。
    monkeypatch.setattr(cv2, "phaseCorrelate", lambda *_: ((110.0, 0.0), 0.95))

    # 受控筛选器保留每帧处理顺序，避免图片内容影响并发测试。
    monkeypatch.setattr(
        text_recognizer_module,
        "analyze_no_text_frame",
        lambda image, **options: SimpleNamespace(excluded=False),
    )
    monkeypatch.setattr(
        text_recognizer_module,
        "analyze_edge_text",
        lambda image, **options: SimpleNamespace(excluded=False),
    )
    monkeypatch.setattr(
        system_runtime_module, "TextRecognizer", lambda directory: recognizer
    )

    # 创建独立数据库和四机可共用的真实采集执行器。
    configuration = AppConfig(
        database_path=temporary_directory / "runtime.db",
        evidence_directory=temporary_directory / "evidence",
        mvs_development_directory=temporary_directory,
        capture_timeout_ms=capture_timeout_ms,
        capture_qualified_frame_count=qualified_frame_count,
        frame_screening_worker_count=worker_count,
        frame_screening_queue_capacity=queue_capacity,
        frequency_mode=frequency_mode,
        start_ignore_ms=start_ignore_ms,
    )
    runtime = system_runtime_module.SystemRuntime(configuration, Mock())
    runtime.runtime_loop = asyncio.get_running_loop()
    runtime.database.initialize()
    if not runtime.database.machine_repo.list_all():
        for machine_number in range(1, machine_count + 1):
            runtime.database.machine_repo.insert(
                f"机器{machine_number}",
                f"CAM{machine_number}",
                f"FREQ{machine_number}",
                capture_fps=(machine_frame_rates or {}).get(machine_number, 100),
                cold_start_duration_ms=0,
            )
    runtime.initialize_machines()

    # 使用模拟相机替换硬件，启动真实机器业务事件处理。
    screening_workers = []
    for machine in runtime.machines.values():
        machine.camera.sdk_camera = SimulatedStreamingCamera(
            machine.machine_config.camera_serial,
            frame_interval_seconds,
            frame_count,
        )
        machine.initialized = True
        screening_workers.append(machine.frame_screening_worker)
        if not parallel:
            machine.frame_screening_worker.close()
            machine.frame_screening_worker = None
        runtime.worker_tasks.append(asyncio.create_task(machine.listen_events()))
    runtime.recognized_inputs = recognized_inputs
    runtime.screening_workers = screening_workers

    try:
        yield runtime
    finally:
        # 放行相机受控读取，完整回收系统与初筛线程。
        for machine in runtime.machines.values():
            machine.camera.sdk_camera.allow_frame_return.set()
        runtime.application_exit_requested.set()
        await asyncio.wait_for(runtime.stop(), 3)


async def start_cycle(runtime, machine_id="1"):
    """通过真实业务事件创建周期并返回所属上下文。"""
    machine = runtime.machines[machine_id]
    await runtime.publish_event(RuntimeEvent(EventType.MACHINE_STARTED, machine_id))
    await asyncio.wait_for(machine.queue.join(), 1)
    return machine.cycle_contexts[machine.active_cycle_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [True, False], ids=["streaming", "batch"])
async def test_overlapping_cycles_use_each_machines_band(tmp_path, monkeypatch, parallel):
    """两机同时采集两轮，实时初筛和整轮初筛都从单机快照取得实际条带。"""
    database_path = tmp_path / "runtime.db"
    initialize_database_schema(database_path)
    repository = MachineRepo(database_path)
    for machine_id, origin, band in [(1, 100, (110, 142)), (2, 750, (770, 830))]:
        repository.insert(
            f"机台{machine_id}",
            f"CAM{machine_id}",
            f"FREQ{machine_id}",
            camera_region=(0, origin, 64, 96),
            motion_band=band,
            capture_fps=100,
            cold_start_duration_ms=0,
        )

    # 记录共享识别器对每帧的实际计算结果。
    async with create_runtime(tmp_path, monkeypatch, machine_count=2, frame_count=3, parallel=parallel) as runtime:
        for machine in runtime.machines.values():
            machine.camera.sdk_camera.image_size = (64, 96)
        evaluate_frame = runtime.text_recognizer._evaluate_frame_displacement
        measurements = {}

        def record_displacement(frame, frame_index, roi_image):
            result = evaluate_frame(frame, frame_index, roi_image)
            measurements[frame.cycle_id, frame_index] = result
            return result

        monkeypatch.setattr(runtime.text_recognizer, "_evaluate_frame_displacement", record_displacement)
        monkeypatch.setattr(cv2, "phaseCorrelate", lambda *_: ((0.0, 0.0), 0.95))

        # 每轮从各自的第一张图建立基准，重复帧使用同一条带。
        for _ in range(2):
            contexts = await asyncio.gather(start_cycle(runtime, "1"), start_cycle(runtime, "2"))
            await wait_until(lambda: all(context.cycle.ocr_state == OCRState.COMPLETED for context in contexts))
            for context, bounds in zip(contexts, [(0, 10, 64, 42), (0, 20, 64, 80)]):
                first = measurements[context.cycle.cycle_id, 1]
                second = measurements[context.cycle.cycle_id, 2]
                assert first.motion_box == second.motion_box == bounds
                assert first.decision == "keep_first"
                assert second.decision == "discard_insufficient_shift"
                assert second.baseline_frame_index == 1

            # 等待两台机台都收到现场结束事件。
            for machine_id, machine in runtime.machines.items():
                await runtime.publish_event(RuntimeEvent(EventType.MACHINE_CLOSED, machine_id))
                await asyncio.wait_for(machine.queue.join(), 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("qualified_frame_count", [1, 7, 32])
@pytest.mark.parametrize("parallel", [True, False])
async def test_configured_qualified_count_controls_capture_and_ocr(
    tmp_path,
    monkeypatch,
    caplog,
    qualified_frame_count,
    parallel,
):
    """停拍通知和两个图片准备入口共用配置数量，支持超过原来的 24 张。"""
    caplog.set_level(logging.INFO, logger="src.camera.camera")
    async with create_runtime(
        tmp_path,
        monkeypatch,
        frame_count=qualified_frame_count + 5,
        frame_interval_seconds=0.003,
        parallel=parallel,
        qualified_frame_count=qualified_frame_count,
    ) as runtime:
        # 等待真实采集、图片准备和模拟 OCR 完成本轮处理。
        context = await start_cycle(runtime)
        await wait_until(lambda: context.cycle.ocr_state == OCRState.COMPLETED)
        summary = context.cycle.capture_summary
        expected = tuple(range(1001, 1001 + qualified_frame_count))

        # 原图仍完整保留，OCR 只处理配置要求的最早合格帧。
        assert runtime.recognized_inputs[context.cycle.cycle_id] == expected
        assert summary["qualified_frame_count"] == qualified_frame_count
        assert summary["ocr_frame_count"] == qualified_frame_count
        assert summary["retained_frame_count"] >= qualified_frame_count
        assert runtime.machines["1"].camera.qualified_frame_count == qualified_frame_count
        if parallel:
            assert context.capture_task.qualified_frame_limit_reached.is_set()
            assert summary["stop_reason"] == "qualified_frame_count"
            assert f"停止原因：达到{qualified_frame_count}张主力图" in caplog.text
        assert runtime.failure is None


@pytest.mark.asyncio
async def test_fixed_fps_snapshot_is_immutable_and_cycles_do_not_query_machine_table(tmp_path, monkeypatch):
    async with create_runtime(tmp_path, monkeypatch, frame_count=8) as runtime:
        machine = runtime.machines["1"]
        snapshot = machine.machine_config.capture_fps
        with pytest.raises(FrozenInstanceError):
            machine.machine_config.capture_fps = 20

        # 启动完成后记录所有连接上的机器配置查询。
        original_connect = sqlite3.connect
        configuration_queries = []

        def trace_query(statement):
            normalized = statement.lower()
            if normalized.lstrip().startswith("select") and "from machine" in normalized:
                configuration_queries.append(statement)

        def connect_database(*arguments, **options):
            connection = original_connect(*arguments, **options)
            connection.set_trace_callback(trace_query)
            return connection

        monkeypatch.setattr(sqlite3, "connect", connect_database)

        # 连续周期复用监测启动时读取的固定帧率。
        for _ in range(2):
            context = await start_cycle(runtime)
            await wait_until(lambda: context.cycle.ocr_state == OCRState.COMPLETED)
            assert context.capture_task.capture_fps == snapshot
            await runtime.publish_event(RuntimeEvent(EventType.MACHINE_CLOSED, "1"))
            await asyncio.wait_for(machine.queue.join(), 1)
        assert configuration_queries == []


@pytest.mark.asyncio
async def test_database_fps_change_waits_for_next_monitoring_start(tmp_path, monkeypatch):
    """下一次启动监测时载入数据库中更新的固定帧率。"""
    async with create_runtime(
        tmp_path,
        monkeypatch,
        machine_count=2,
        frame_count=8,
        frame_interval_seconds=0.01,
        machine_frame_rates={1: 5, 2: 7},
    ) as runtime:
        service = runtime.machine_service
        first_machine = runtime.machines["1"]
        first_camera = first_machine.camera.sdk_camera
        first_camera.blocked_read_sequence = 2
        old_context = await start_cycle(runtime, "1")
        await wait_until(first_camera.read_blocked.is_set)
        peer_context = await start_cycle(runtime, "2")

        # 在旧轮取帧期间保存新帧率，核对本轮采集任务的帧率。
        save_machine_fps(service, 1, 8)
        assert old_context.capture_task.capture_fps == 5
        first_camera.allow_frame_return.set()
        await wait_until(lambda: old_context.cycle.ocr_state == OCRState.COMPLETED)
        await wait_until(lambda: peer_context.cycle.ocr_state == OCRState.COMPLETED)
        assert first_camera.requested_frame_rates == [5]
        assert runtime.machines["2"].camera.sdk_camera.requested_frame_rates == [7]

        # 正常关闭旧轮后，机器一后续周期仍复用启动时的快照。
        await runtime.publish_event(RuntimeEvent(EventType.MACHINE_CLOSED, "1"))
        await asyncio.wait_for(first_machine.queue.join(), 1)
        first_camera.blocked_read_sequence = None
        new_context = await start_cycle(runtime, "1")
        await wait_until(lambda: new_context.cycle.ocr_state == OCRState.COMPLETED)
        assert new_context.capture_task.capture_fps == 5
        assert first_camera.requested_frame_rates == [5, 5]
        assert runtime.machines["2"].camera.sdk_camera.requested_frame_rates == [7]
        assert runtime.failure is None

    # 完全结束监测后，重新载入各机器的固定帧率。
    async with create_runtime(tmp_path, monkeypatch, machine_count=2) as restarted:
        assert restarted.machines["1"].machine_config.capture_fps == 8
        assert restarted.machines["2"].machine_config.capture_fps == 7


@pytest.mark.asyncio
async def test_cold_start_sampling_uses_each_machine_snapshot_and_contiguous_screening_indices(tmp_path, monkeypatch):
    """两机按各自间隔抽帧并连续送筛，监测重启加载新设置。"""
    database_path = tmp_path / "runtime.db"
    initialize_database_schema(database_path)
    repository = MachineRepo(database_path)
    for machine_number, duration_ms, interval_ms in [(1, 50, 30), (2, 45, 15)]:
        repository.insert(
            f"机器{machine_number}",
            f"CAM{machine_number}",
            f"FREQ{machine_number}",
            capture_fps=100,
            cold_start_duration_ms=duration_ms,
            cold_start_interval_ms=interval_ms,
        )

    # 记录真正进入初筛的采集序号及 SDK 帧号。
    screened_frames = {"CAM1": [], "CAM2": []}

    def record_screened_frame(frame, frame_index):
        camera_frame = frame.camera_frame
        screened_frames[camera_frame.camera_serial].append((frame_index, camera_frame.frame_number))

    received_offsets_ms = (5, 15, 25, 35, 45, 50, 55)
    async with create_runtime(
        tmp_path,
        monkeypatch,
        frame_count=len(received_offsets_ms),
        filter_operation=record_screened_frame,
    ) as runtime:
        # 控制 START 与帧的接收时刻，保持抽帧断言独立于线程调度速度。
        start_received_at = time.monotonic() - 0.1
        read_frame = SimulatedStreamingCamera.read_frame

        def read_timed_frame(camera, stop_requested, timeout_ms):
            frame = read_frame(camera, stop_requested, timeout_ms)
            received_at = start_received_at + received_offsets_ms[camera.frame_sequence - 1] / 1000
            return replace(frame, received_monotonic=received_at)

        monkeypatch.setattr(SimulatedStreamingCamera, "read_frame", read_timed_frame)
        first_camera = runtime.machines["1"].camera.sdk_camera
        first_camera.blocked_read_sequence = 2

        # 系统路由以入队时间覆盖事件自带的时间。
        with monkeypatch.context() as clock_patch:
            clock_patch.setattr(system_runtime_module, "time", SimpleNamespace(monotonic=lambda: start_received_at))
            for machine_id in runtime.machines:
                await runtime.publish_event(RuntimeEvent(EventType.MACHINE_STARTED, machine_id))
        contexts = []
        for machine in runtime.machines.values():
            await asyncio.wait_for(machine.queue.join(), 1)
            contexts.append(machine.cycle_contexts[machine.active_cycle_id])

        # 第一台仍在取流时保存新配置，当前监测继续按原快照处理。
        await wait_until(first_camera.read_blocked.is_set)
        runtime.machine_service.update_machine(
            1, "机器1", "CAM1", "FREQ1", cold_start_duration_ms=0, cold_start_interval_ms=60,
        )
        first_camera.allow_frame_return.set()
        await wait_until(lambda: all(context.cycle.ocr_state == OCRState.COMPLETED for context in contexts))

        expected_frames = {"CAM1": (1001, 1004, 1006, 1007), "CAM2": (1001, 1003, 1004, 1005, 1006, 1007)}
        expected_cold_start = {"CAM1": (50, 30, 2), "CAM2": (45, 15, 3)}
        for context in contexts:
            cycle = context.cycle
            kept_frames = expected_frames[cycle.camera_serial]
            assert screened_frames[cycle.camera_serial] == list(enumerate(kept_frames, start=1))
            assert runtime.recognized_inputs[cycle.cycle_id] == kept_frames
            summary = cycle.capture_summary
            assert summary["received_frame_count"] == len(received_offsets_ms)
            assert summary["retained_frame_count"] == len(kept_frames)
            assert summary["cold_start_skipped_frame_count"] == len(received_offsets_ms) - len(kept_frames)
            assert (
                summary["cold_start_duration_ms"],
                summary["cold_start_interval_ms"],
                summary["cold_start_retained_frame_count"],
            ) == expected_cold_start[cycle.camera_serial]
            assert summary["actual_frame_rate_fps"] == pytest.approx(
                len(received_offsets_ms) / summary["capture_duration_seconds"]
            )
            assert summary["frame_number_gap_count"] == 0
        assert runtime.failure is None

    async with create_runtime(tmp_path, monkeypatch) as restarted:
        first_config = restarted.machines["1"].machine_config
        second_config = restarted.machines["2"].machine_config
        assert (first_config.cold_start_duration_ms, first_config.cold_start_interval_ms) == (0, 60)
        assert (second_config.cold_start_duration_ms, second_config.cold_start_interval_ms) == (45, 15)


@pytest.mark.asyncio
async def test_rejected_fixed_fps_allows_retry_with_same_snapshot_after_device_recovers(
    tmp_path,
    monkeypatch,
):
    """真实事件流程保留参数失败原因，相机恢复并复位后使用同一启动快照接受新轮。"""
    async with create_runtime(
        tmp_path,
        monkeypatch,
        frame_count=8,
        frame_interval_seconds=0.01,
        machine_frame_rates={1: 5},
    ) as runtime:
        machine = runtime.machines["1"]
        camera = machine.camera.sdk_camera
        prepare_capture_fps = camera.prepare_capture_fps
        machine.notify_machine_warning = Mock()

        def reject_target_fps(target_fps):
            raise CameraParameterError("参数不可写", "设置固定帧率", "AcquisitionFrameRate", target_fps, 0x80000106)

        camera.prepare_capture_fps = reject_target_fps
        failed_context = await start_cycle(runtime)
        await wait_until(lambda: failed_context.cycle.state == CycleState.FAILED)
        assert not camera.faulted
        assert machine.camera.available
        assert machine.machine_failure_reason is None
        assert camera.capture_round == 0
        assert any(
            "0x80000106" in reason and "AcquisitionFrameRate" in reason
            for reason in failed_context.cycle.errors
        )
        machine.notify_machine_warning.assert_called_once()
        machine_id, warning = machine.notify_machine_warning.call_args.args
        assert machine_id == "1"
        assert "0x80000106" in warning and "AcquisitionFrameRate" in warning
        assert failed_context.cycle.cycle_id not in runtime.recognized_inputs

        # 设备恢复后只重试新的现场周期，数据库改动不替换当前快照。
        save_machine_fps(runtime.machine_service, 1, 8)
        camera.prepare_capture_fps = prepare_capture_fps
        await runtime.publish_event(RuntimeEvent(EventType.MACHINE_CLOSED, "1"))
        await asyncio.wait_for(machine.queue.join(), 1)
        new_context = await start_cycle(runtime)
        await wait_until(lambda: new_context.cycle.ocr_state == OCRState.COMPLETED)
        assert new_context.cycle.cycle_id != failed_context.cycle.cycle_id
        assert new_context.capture_task.capture_fps == 5
        assert failed_context.cycle.state == CycleState.FAILED
        machine.notify_machine_warning.assert_called_once()
        assert runtime.failure is None


@pytest.mark.asyncio
@pytest.mark.parametrize("uncertain", [((0.0, 0.0), 0.1), ((0.0, 4.0), 0.95)])
async def test_startup_backups_wait_for_later_primary_frames(tmp_path, monkeypatch, uncertain):
    """起步积累超过 24 张备用图后继续拍，OCR 收到首张和随后跑稳的主力图。"""
    async with create_runtime(tmp_path, monkeypatch, frame_count=None, worker_count=3) as runtime:
        # 第一张建立基准，随后三十张模拟抖动，再恢复可靠横移。
        measurements = iter([uncertain] * 30)
        monkeypatch.setattr(cv2, "phaseCorrelate", lambda *_: next(measurements, ((110.0, 0.0), 0.95)))

        # 按送入模型的像素标记返回印字。起步时只有八位号，长码在跑稳后才出现。
        sent_numbers = []
        recognizer = runtime.machines["1"].text_recognizer
        recognizer.final_text_min_confidence = 0.9

        def read_images(images):
            results = []
            for _, _, _, _, pixels, _ in images:
                number = pixels[0] - 40
                sent_numbers.append(number)
                text = "1234567A" if number < 32 else "2449787VEGAX6EPJ1152"
                line = {"text": text, "confidence": 0.99, "bbox": [20, 0, 180, 2]}
                results.append({"blocks": [{"lines": [line]}]})
            return results

        async def recognize_frames(process, cycle_id, cycle_frames, selection):
            reader = SimpleNamespace(recognize_prepared_images=read_images)
            return recognizer.recognize_qualified_frames(reader, cycle_id, cycle_frames, selection)

        monkeypatch.setattr(recognizer, "recognize_qualified_frames_async", recognize_frames)
        context = await start_cycle(runtime)
        await wait_until(lambda: context.cycle.ocr_state == OCRState.COMPLETED)

        stats = context.frame_screening.stats
        assert stats.primary_frame_count >= 24
        assert stats.displacement_remaining_count - stats.primary_frame_count == 30
        assert context.cycle.capture_summary["stop_reason"] == "qualified_frame_count"
        assert sent_numbers == [1, *range(32, 55)]
        assert context.cycle.ocr_result.recognized_lines == ("2449787VEGAX6EPJ1152", "1234567A")
        assert context.cycle.ocr_result.review_reason is None


@pytest.mark.asyncio
async def test_qualified_capture_counts_passed_frames_and_keeps_frequency_running(tmp_path, monkeypatch, caplog):
    """无字和边缘过滤均不占名额，满额停拍后仍继续接收本轮频率。"""
    caplog.set_level(logging.DEBUG, logger="src")
    async with create_runtime(
        tmp_path,
        monkeypatch,
        frame_count=None,
        frame_interval_seconds=0.003,
    ) as runtime:
        # 分别过滤奇数图片和六的倍数，只保留其余偶数图片。
        monkeypatch.setattr(
            text_recognizer_module,
            "analyze_no_text_frame",
            lambda image, **options: SimpleNamespace(excluded=(int(image[0, 0]) - 40) % 2 != 0),
        )
        monkeypatch.setattr(
            text_recognizer_module,
            "analyze_edge_text",
            lambda image, **options: SimpleNamespace(excluded=(int(image[0, 0]) - 40) % 6 == 0),
        )
        machine = runtime.machines["1"]
        context = await start_cycle(runtime)
        await wait_until(lambda: context.cycle.ocr_state == OCRState.COMPLETED)

        # OCR 使用最早二十四张合格帧。
        expected_numbers = tuple(1000 + number for number in range(1, 71) if number % 2 == 0 and number % 6 != 0)
        assert len(expected_numbers) == 24
        assert runtime.recognized_inputs[context.cycle.cycle_id] == expected_numbers
        assert context.cycle.capture_summary["retained_frame_count"] >= 70
        assert context.cycle.capture_summary["stop_reason"] == "qualified_frame_count"
        assert context.capture_task.qualified_frame_limit_reached.is_set()
        assert not machine.camera.is_capturing
        assert "停止原因：达到24张主力图" in caplog.text

        # 首末帧范围写入统计，采集结束后本轮频率仍然处于接收状态。
        summary = context.cycle.capture_summary
        assert summary["ocr_frame_count"] == 24
        assert summary["first_ocr_frame_id"] == f"{context.cycle.capture_id}-1002"
        assert summary["last_ocr_frame_id"] == f"{context.cycle.capture_id}-1070"
        assert summary["ocr_frame_span_ms"] > 0
        assert context.cycle.frequency_state == FrequencyState.RUNNING
        measurement = FrequencyMeasurement(context.cycle.cycle_id, context.cycle.frequency_meter_serial, 47.25)
        await runtime.publish_event(
            RuntimeEvent(EventType.FREQUENCY_MEASURED, "1", context.cycle.cycle_id, FrequencyReading(measurement))
        )
        await asyncio.wait_for(machine.queue.join(), 1)
        assert context.cycle.measurement_frequencies == [measurement]
        assert machine.active_cycle_id == context.cycle.cycle_id
        assert runtime.failure is None


@pytest.mark.asyncio
@pytest.mark.parametrize("frequency_mode", [FrequencyMode.CAPTURE_ONLY, FrequencyMode.DISABLED])
async def test_frequency_bypass_commits_only_after_close_and_keeps_selected_evidence(
    tmp_path, monkeypatch, frequency_mode,
):
    """实走采集、初筛、OCR 和月库检索，CLOSE 后立即结算缺频率记录。"""
    capture_only = frequency_mode == FrequencyMode.CAPTURE_ONLY
    async with create_runtime(
        tmp_path, monkeypatch, frame_count=None, qualified_frame_count=2,
        frequency_mode=frequency_mode, start_ignore_ms=1000,
    ) as runtime:
        machine = runtime.machines["1"]
        machine.notify_cycle_progress = Mock()
        machine.camera.encode_image = Mock(return_value=b"belt-evidence")
        machine.notify_machine_warning = Mock()
        adapter = machine.frequency_adapter
        close_image = np.zeros((8, 10, 3), dtype=np.uint8)
        adapter.dark_since = time.monotonic() - 1
        # 模拟 CLOSE 排队时的黑屏与待确认标记，未识别模式仍直接结算。
        monkeypatch.setattr(adapter, "snapshot", Mock())

        async def recognize_one(process, cycle_id, cycle_frames, selected_frames):
            return OCRResult(
                recognized_lines=("1234567A",),
                selected_frames=(cycle_frames[0],),
                line_frame_ids=((cycle_frames[0].frame_id,),),
            )

        monkeypatch.setattr(runtime.text_recognizer, "recognize_qualified_frames_async", recognize_one)

        context = await start_cycle(runtime)
        cycle = context.cycle
        await wait_until(lambda: cycle.ocr_state == OCRState.COMPLETED)
        assert cycle.capture_summary["stop_reason"] == "qualified_frame_count"
        selected_frame = cycle.ocr_result.selected_frames[0]
        assert context.frame_screening.stats.raw_frame_count >= 2
        assert runtime.frame_screening_memory_budget.used_bytes == len(selected_frame.camera_frame.image_bytes)
        assert EventType.FREQUENCY_BASELINE not in context.deadline_tasks
        adapter.snapshot.assert_not_called()

        repository = CycleRecordRepo(runtime.config.database_path)
        assert machine.active_cycle is cycle
        assert context.result_storage_task is None
        assert repository.get_record(cycle.cycle_id) is None

        adapter.snapshot.return_value = FrequencySnapshot(close_image, None, True, True, captured_at=time.monotonic())
        await runtime.publish_event(RuntimeEvent(EventType.MACHINE_CLOSED, "1"))
        # 入队后换图，验证落盘使用 CLOSE 到达时的快照。
        adapter.snapshot.return_value = FrequencySnapshot(
            np.full_like(close_image, 255), None, False, False, captured_at=time.monotonic(),
        )
        await asyncio.wait_for(machine.queue.join(), 1)
        assert EventType.FREQUENCY_TAIL_TIMEOUT not in context.deadline_tasks
        assert machine.frequency_tail_cycle_id is None
        await wait_until(lambda: cycle.state == CycleState.COMMITTED)

        records = repository.get_record_page(text_query="34567", review_status="pending")["records"]
        assert [record["cycle_id"] for record in records] == [cycle.cycle_id]
        record = repository.get_record(cycle.cycle_id)
        assert record["final_frequency_hz"] is None
        assert record["needs_review"]
        assert record["review_reason"] == "缺少频率"
        evidence_directory = Path(record["evidence_directory"])
        assert [path.stem for path in evidence_directory.glob("*.jpg")] == [selected_frame.frame_id]
        await wait_until(lambda: cycle.cycle_id not in machine.cycle_contexts)
        assert runtime.frame_screening_memory_budget.used_bytes == 0

        frequency_progress = [
            call.args[3] for call in machine.notify_cycle_progress.call_args_list
            if call.args[2] == ProgressStage.FREQUENCY_COLLECTION
        ]
        image_path = evidence_directory / FREQUENCY_IMAGE_PATH
        if capture_only:
            assert record["frequency_image_path"] == FREQUENCY_IMAGE_PATH
            np.testing.assert_array_equal(cv2.imread(str(image_path)), close_image)
            assert frequency_progress == [ProgressStatus.RUNNING, ProgressStatus.FAILED]
            adapter.snapshot.assert_called_once()
        else:
            assert record["frequency_image_path"] is None
            assert not image_path.parent.exists()
            assert frequency_progress == []
            adapter.snapshot.assert_not_called()
        machine.notify_machine_warning.assert_not_called()
        assert runtime.failure is None


@pytest.mark.asyncio
@pytest.mark.parametrize("frequency_mode", [FrequencyMode.CAPTURE_ONLY, FrequencyMode.ENABLED])
async def test_stalled_frequency_camera_resumes_after_two_cycles(tmp_path, monkeypatch, frequency_mode, caplog):
    """真实取帧线程停在 read 时仍能连续落库；重新取到图后自动恢复。"""
    async with create_runtime(tmp_path, monkeypatch, qualified_frame_count=2, frequency_mode=frequency_mode) as runtime:
        machine = runtime.machines["1"]
        machine.config = replace(machine.config, close_tail_window_ms=40)
        machine.notify_machine_warning = Mock()
        adapter = machine.frequency_adapter
        detect_value = Mock(wraps=adapter.detect_close_value)
        monkeypatch.setattr(adapter, "detect_close_value", detect_value)
        repository = CycleRecordRepo(runtime.config.database_path)
        enabled = frequency_mode == FrequencyMode.ENABLED

        # 首帧提供期初基准。队列为空时，设备读取阻塞，直到测试投递下一张图。
        frames = Queue()
        image = np.full((machine.config.camera_height, machine.config.camera_width, 3), 100, dtype=np.uint8)
        frames.put((True, image))
        device = SimpleNamespace(read=lambda: frames.get(timeout=5), release=Mock())
        adapter.capture_factory = lambda *_: device
        await adapter.open(FrameVision() if enabled else None)
        listener = asyncio.create_task(adapter.listen_measurements())
        try:
            for marker in (120, None, None, 140):
                machine.notify_machine_warning.reset_mock()
                detect_value.reset_mock()
                cycle = (await start_cycle(runtime)).cycle
                if marker is not None:
                    frames.put((True, np.full_like(image, marker)))
                    await wait_until(lambda: adapter.snapshot().image[0, 0, 0] == marker)

                # 等待皮带识别完毕，随后由真实 CLOSE、尾窗及证据写入流程结算。
                await wait_until(lambda: cycle.ocr_state == OCRState.COMPLETED)
                await runtime.publish_event(RuntimeEvent(EventType.MACHINE_CLOSED, "1"))
                await wait_until(lambda: cycle.state == CycleState.COMMITTED)
                record = repository.get_record(cycle.cycle_id)
                assert json.loads(record["recognized_lines"]) == ["12345678"]
                assert adapter.online and machine.machine_failure_reason is None and runtime.failure is None
                path = Path(record["evidence_directory"]) / FREQUENCY_IMAGE_PATH
                if marker is None:
                    assert record["frequency_image_path"] is None and not path.exists()
                    machine.notify_machine_warning.assert_called_once()
                    machine_id, message = machine.notify_machine_warning.call_args.args
                    assert machine_id == cycle.machine_id and "疑似停帧，本轮未取得表屏画面" in message
                    assert any(
                        row.levelno == logging.WARNING and message in row.message and cycle.cycle_id in row.message
                        for row in caplog.records
                    )
                else:
                    assert record["frequency_image_path"] == FREQUENCY_IMAGE_PATH
                    assert np.all(cv2.imread(str(path)) == marker)
                    machine.notify_machine_warning.assert_not_called()

                if enabled and marker is not None:
                    detect_value.assert_called_once()
                    assert record["final_frequency_hz"] == marker / 10 and not record["needs_review"]
                else:
                    detect_value.assert_not_called()
                    assert record["final_frequency_hz"] is None and record["needs_review"]
                    assert record["review_reason"] == "缺少频率"

                if marker == 120:
                    frames.put((False, None))
        finally:
            listener.cancel()
            frames.put((False, None))
            await asyncio.gather(listener, return_exceptions=True)


@pytest.mark.asyncio
async def test_qualified_limit_keeps_in_flight_tail_out_of_ocr(tmp_path, monkeypatch):
    """第 24 张通过时已经在读取第 25 张，收尾原图保留且不增加 OCR 输入。"""
    last_screening_started = threading.Event()
    allow_last_screening = threading.Event()

    def pause_last_screening(frame, frame_index):
        if frame_index == 24:
            last_screening_started.set()
            assert allow_last_screening.wait(3)

    async with create_runtime(
        tmp_path,
        monkeypatch,
        frame_interval_seconds=0.003,
        filter_operation=pause_last_screening,
        frame_count=None,
    ) as runtime:
        machine = runtime.machines["1"]
        sdk_camera = machine.camera.sdk_camera
        sdk_camera.blocked_read_sequence = 25
        try:
            # 同时阻塞第 24 张初筛与第 25 张 SDK 读取。
            context = await start_cycle(runtime)
            await wait_until(last_screening_started.is_set)
            await wait_until(sdk_camera.read_blocked.is_set)
            allow_last_screening.set()
            await wait_until(context.capture_task.qualified_frame_limit_reached.is_set)
            assert machine.camera.is_capturing

            # 放行在途尾帧，等待初筛收尾和最终 OCR 输入。
            sdk_camera.allow_frame_return.set()
            await wait_until(lambda: context.cycle.cycle_id in runtime.recognized_inputs)
            assert len(sdk_camera.captured_frames[1]) == 25
            assert context.cycle.capture_summary["retained_frame_count"] == 25
            assert context.frame_screening.stats.edge_remaining_count == 25
            assert runtime.recognized_inputs[context.cycle.cycle_id] == tuple(range(1001, 1025))
            assert context.cycle.capture_summary["stop_reason"] == "qualified_frame_count"
            assert runtime.failure is None
        finally:
            allow_last_screening.set()
            sdk_camera.allow_frame_return.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("frame_condition", ["partial", "filtered", "empty"])
async def test_qualified_capture_timeout_handles_partial_filtered_and_empty_frames(
    tmp_path,
    monkeypatch,
    frame_condition,
):
    """一直凑不满合格帧时，超时后分别继续识别、人工复核或报告无图故障。"""
    async with create_runtime(
        tmp_path,
        monkeypatch,
        frame_interval_seconds=0.005,
        frame_count=None,
        capture_timeout_ms=60,
    ) as runtime:
        machine = runtime.machines["1"]
        sdk_camera = machine.camera.sdk_camera

        # 分别设置部分图片通过、全部筛除和 SDK 始终无图。
        if frame_condition == "partial":
            monkeypatch.setattr(
                text_recognizer_module,
                "analyze_no_text_frame",
                lambda image, **options: SimpleNamespace(excluded=(int(image[0, 0]) - 40) % 2 != 0),
            )
        elif frame_condition == "filtered":
            monkeypatch.setattr(
                text_recognizer_module, "analyze_no_text_frame", lambda image, **options: SimpleNamespace(excluded=True)
            )
        else:
            def read_empty_frame(stop_requested, timeout_ms):
                time.sleep(0.005)
                return None

            sdk_camera.read_frame = read_empty_frame

        # 安全超时结束采集，原始相机保持可用。
        context = await start_cycle(runtime)
        await asyncio.wait_for(context.capture_task.capture_finished.wait(), 1)
        await wait_until(lambda: "stop_reason" in context.cycle.capture_summary)
        assert context.cycle.capture_summary["stop_reason"] == "capture_timeout"
        assert not context.capture_task.qualified_frame_limit_reached.is_set()
        assert not machine.camera.is_capturing
        assert not sdk_camera.faulted

        # 根据实际图片状态整理结果，不等待凑满二十四张。
        if frame_condition == "empty":
            await wait_until(lambda: bool(context.cycle.errors))
            assert context.cycle.cycle_id not in runtime.recognized_inputs
            assert context.cycle.capture_summary["retained_frame_count"] == 0
        else:
            await wait_until(lambda: context.cycle.ocr_state == OCRState.COMPLETED)
            original_frames = sdk_camera.captured_frames[1]
            if frame_condition == "partial":
                expected = tuple(frame.frame_number for frame in original_frames if frame.frame_number % 2 == 0)
                assert 0 < len(expected) < 24
                assert runtime.recognized_inputs[context.cycle.cycle_id] == expected
            else:
                assert context.cycle.cycle_id not in runtime.recognized_inputs
                assert context.cycle.ocr_result.review_reason == "初筛无合格图片"
                assert tuple(frame.camera_frame for frame in context.cycle.ocr_result.review_frames) == tuple(
                    original_frames
                )
        assert runtime.failure is None


@pytest.mark.asyncio
async def test_old_qualified_limit_cannot_stop_next_cycle(tmp_path, monkeypatch):
    """旧轮停拍后积压的初筛满额通知，不影响新轮正在进行的采集。"""
    old_screening_started = threading.Event()
    allow_old_screening = threading.Event()
    old_limit_notified = threading.Event()
    old_cycle_id = None

    def pause_old_screening(frame, frame_index):
        nonlocal old_cycle_id
        if old_cycle_id is None:
            old_cycle_id = frame.cycle_id
        if frame.cycle_id == old_cycle_id and frame_index == 1:
            old_screening_started.set()
            assert allow_old_screening.wait(3)

    async with create_runtime(
        tmp_path,
        monkeypatch,
        frame_count=32,
        frame_interval_seconds=0.003,
        filter_operation=pause_old_screening,
    ) as runtime:
        machine = runtime.machines["1"]
        sdk_camera = machine.camera.sdk_camera
        try:
            # 旧轮收到模拟停拍通知，初筛仍阻塞在第一张。
            old_context = await start_cycle(runtime)
            await wait_until(old_screening_started.is_set)
            await asyncio.wait_for(old_context.capture_task.capture_finished.wait(), 1)
            original_callback = old_context.frame_screening._on_qualified_limit

            def notify_old_limit():
                original_callback()
                old_limit_notified.set()

            old_context.frame_screening._on_qualified_limit = notify_old_limit
            await runtime.publish_event(RuntimeEvent(EventType.MACHINE_CLOSED, "1"))
            await asyncio.wait_for(machine.queue.join(), 1)

            # 新轮持续拍照，并暂时阻塞首张 SDK 读取。
            sdk_camera.stop_after_frames = None
            sdk_camera.blocked_read_sequence = 1
            new_context = await start_cycle(runtime)
            await wait_until(sdk_camera.read_blocked.is_set)
            allow_old_screening.set()
            await wait_until(old_limit_notified.is_set)
            assert old_context.capture_task.lock_released
            assert not new_context.capture_task.qualified_frame_limit_reached.is_set()
            assert not new_context.capture_task.stop_requested.is_set()
            assert machine.camera.current_capture is new_context.capture_task
            assert machine.camera.is_capturing

            # 新轮只在自己的合格帧满额后停止。
            sdk_camera.allow_frame_return.set()
            await wait_until(lambda: new_context.cycle.cycle_id in runtime.recognized_inputs)
            assert runtime.recognized_inputs[new_context.cycle.cycle_id] == tuple(range(2001, 2025))
            assert new_context.cycle.capture_summary["stop_reason"] == "qualified_frame_count"
            assert runtime.failure is None
        finally:
            allow_old_screening.set()
            sdk_camera.allow_frame_return.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["close", "io_interrupted", "shutdown", "encode_failure"])
async def test_shared_evidence_budget_through_cycle_end(tmp_path, monkeypatch, ending):
    """两条正式字共用一张图，交付结果前即释放其余原图，正常和异常收尾均清零。"""
    async with create_runtime(tmp_path, monkeypatch) as runtime:
        machine = runtime.machines["1"]
        budget = runtime.frame_screening_memory_budget
        raw_refs = []
        roi_refs = []
        delivery_started = asyncio.Event()
        allow_delivery = asyncio.Event()
        publish_event = machine.publish_event

        def screen_image(image, **options):
            roi_refs.append(weakref.ref(image))
            return SimpleNamespace(excluded=int(image[0, 0]) % 2 == 1)

        async def recognize_shared(process, cycle_id, frames, qualified):
            raw_refs.extend(weakref.ref(frame.camera_frame) for frame in frames)
            evidence = qualified[1]
            return OCRResult(("1234567A", "014"), (evidence,), ((evidence.frame_id,), (evidence.frame_id,)))

        async def pause_delivery(event):
            if event.event_type == EventType.OCR_COMPLETED:
                delivery_started.set()
                await allow_delivery.wait()
            await publish_event(event)

        def encode_image(frame, image_format):
            assert budget.used_bytes == len(frame.image_bytes)
            if ending == "encode_failure":
                raise ValueError("模拟证据编码失败")
            pixels = np.frombuffer(frame.image_bytes, np.uint8).reshape(frame.height, frame.width)
            return cv2.imencode(f".{image_format}", pixels)[1].tobytes()

        monkeypatch.setattr(text_recognizer_module, "analyze_no_text_frame", screen_image)
        monkeypatch.setattr(runtime.text_recognizer, "recognize_qualified_frames_async", recognize_shared)
        monkeypatch.setattr(machine, "publish_event", pause_delivery)
        monkeypatch.setattr(machine.camera, "encode_image", encode_image)
        cycle = (await start_cycle(runtime)).cycle
        try:
            # 结果仍在协程中等待交付，去掉模拟 SDK 专为测试保留的采集历史。
            await asyncio.wait_for(delivery_started.wait(), 2)
            machine.camera.sdk_camera.captured_frames.clear()
            assert len(raw_refs) == len(roi_refs) == 8
            assert [index for index, ref in enumerate(raw_refs) if ref() is not None] == [3]
            assert all(ref() is None for ref in roi_refs)
            evidence_bytes = len(raw_refs[3]().image_bytes)
            assert budget.used_bytes == evidence_bytes

            if ending == "shutdown":
                # 停机取消尚在交付结果的 OCR 任务，此时预算已收缩。
                runtime.application_exit_requested.set()
                await asyncio.wait_for(runtime.stop(), 3)
            else:
                allow_delivery.set()
                await wait_until(lambda: cycle.ocr_state == OCRState.COMPLETED)
                assert budget.used_bytes == evidence_bytes
                evidence_id = cycle.ocr_result.selected_frames[0].frame_id
        finally:
            allow_delivery.set()

        if ending == "io_interrupted":
            await runtime.publish_event(RuntimeEvent(EventType.IO_INTERRUPTED, "1", cycle.cycle_id))
        elif ending in ("close", "encode_failure"):
            measurement = FrequencyMeasurement(cycle.cycle_id, cycle.frequency_meter_serial, 47.25)
            await runtime.publish_event(
                RuntimeEvent(EventType.FREQUENCY_MEASURED, "1", cycle.cycle_id, FrequencyReading(measurement))
            )
            await runtime.publish_event(RuntimeEvent(EventType.MACHINE_CLOSED, "1"))

        await wait_until(lambda: cycle.cycle_id not in machine.cycle_contexts)
        assert budget.used_bytes == 0
        # 编码失败的异常栈可能形成可回收的循环引用。
        gc.collect()
        assert all(ref() is None for ref in raw_refs)
        record = CycleRecordRepo(runtime.config.database_path).get_record(cycle.cycle_id)
        if ending == "close":
            assert cycle.state == CycleState.COMMITTED
            assert not record["needs_review"]
            assert json.loads(record["recognized_lines"]) == ["1234567A", "014"]
            files = list(Path(record["evidence_directory"]).glob("*.jpg"))
            assert [path.stem for path in files] == [evidence_id]
            np.testing.assert_array_equal(cv2.imread(str(files[0]), cv2.IMREAD_GRAYSCALE), np.full((2, 320), 44))
        else:
            assert cycle.state == CycleState.FAILED
            assert record is None
        assert runtime.failure is None


@pytest.mark.asyncio
@pytest.mark.parametrize("log_level", [logging.INFO, logging.DEBUG])
async def test_normal_cycle_logs_capture_processing_storage_and_release(
    tmp_path, monkeypatch, caplog, log_level
):
    """真实正常周期按级别记录关键节点，保留原始初筛和处理统计。"""
    # 按业务日志级别接收本轮采集、处理和证据保存消息。
    logger_names = (
        "src",
        "src.camera.camera",
        "src.runtime.machine_runtime",
        "src.evidence_storage",
    )
    for logger_name in logger_names:
        caplog.set_level(log_level, logger=logger_name)
    caplog.handler.setLevel(logging.DEBUG)
    processing_statistics = {}
    recognized_lines = ("BATCH20261020", "2926214D", "834", "23")

    def delay_screening(frame, frame_index):
        """保留可观察的尾帧初筛积压和实际等待时间。"""
        time.sleep(0.006)

    async def recognize_four_lines(process, cycle_id, cycle_frames, selected_frames):
        """从本轮原始帧中选出四张证据，返回四条文字及置信度。"""
        processing_statistics[cycle_id] = selected_frames.stats
        await asyncio.sleep(0.015)
        evidence_frames = cycle_frames[:4]
        return OCRResult(
            recognized_lines=recognized_lines,
            selected_frames=evidence_frames,
            line_frame_ids=tuple((frame.frame_id,) for frame in evidence_frames),
            recognized_confidences=(0.96, 0.95, 0.92, 0.91),
        )

    async with create_runtime(
        tmp_path,
        monkeypatch,
        frame_interval_seconds=0.002,
        filter_operation=delay_screening,
    ) as runtime:
        # 只替换实际推理和 SDK 编码，保留原有采集、处理及保存流程。
        machine = runtime.machines["1"]
        monkeypatch.setattr(
            runtime.text_recognizer,
            "recognize_qualified_frames_async",
            recognize_four_lines,
        )
        machine.camera.encode_image = Mock(return_value=b"encoded-evidence")
        caplog.clear()

        # 通过真实 START 完成采集、并行初筛和 OCR 调度。
        context = await start_cycle(runtime)
        cycle = context.cycle
        screening = context.frame_screening
        await wait_until(lambda: cycle.ocr_state == OCRState.COMPLETED)
        statistics = processing_statistics[cycle.cycle_id]

        # 送入有效频率事件，再正常关闭现场。
        measurement = FrequencyMeasurement(
            cycle.cycle_id, cycle.frequency_meter_serial, 47.25
        )
        await runtime.publish_event(
            RuntimeEvent(
                EventType.FREQUENCY_MEASURED,
                cycle.machine_id,
                cycle.cycle_id,
                FrequencyReading(measurement),
            )
        )
        await asyncio.wait_for(machine.queue.join(), 1)
        await runtime.publish_event(RuntimeEvent(EventType.MACHINE_CLOSED, "1"))
        await asyncio.wait_for(machine.queue.join(), 1)
        await wait_until(lambda: cycle.cycle_id not in machine.cycle_contexts)

        # 真实 SQLite 记录和四张证据均已保存，周期资源已经释放。
        repository = CycleRecordRepo(runtime.config.database_path)
        record = repository.get_record(cycle.cycle_id)
        assert cycle.state == CycleState.COMMITTED
        assert tuple(json.loads(record["recognized_lines"])) == recognized_lines
        assert record["final_frequency_hz"] == 47.25
        assert not record["needs_review"]
        assert len(tuple(Path(record["evidence_directory"]).glob("*.jpg"))) == 4
        assert machine.camera.encode_image.call_count == 4
        assert runtime.frame_screening_memory_budget.used_bytes == 0
        assert runtime.failure is None

        # 原始初筛统计保留真实积压、实际等待和逐张处理耗时合计。
        summary = cycle.capture_summary
        assert (
            summary["pending_screening_frame_count"] == screening.pending_at_capture_end
        )
        assert summary["screening_elapsed_ms"] == screening.screening_elapsed_ms
        expected_wait_ms = max(
            0.0, screening.screening_finished_at - screening.capture_finished_at
        ) * 1000
        assert summary["screening_wait_ms"] == expected_wait_ms
        assert statistics.preparation_elapsed_ms >= summary["screening_elapsed_ms"]

        # 整理本轮业务日志，逐条检查完整机器和周期身份。
        records = [
            log_record for log_record in caplog.records
            if log_record.name in logger_names
        ]
        if log_level == logging.INFO:
            assert all(log_record.levelno >= logging.INFO for log_record in records)
        detailed_formatter = RuntimeLogFormatter(detailed=True)
        identity = f"[machine_id=1 cycle_id={cycle.cycle_id}]"
        for log_record in records:
            assert identity in detailed_formatter.format(log_record)
        formatter = RuntimeLogFormatter()
        messages = [formatter.format(log_record) for log_record in records]

        # INFO 节点各出现一次，处理总耗时沿用实际统计口径。
        info_events = (
            "周期开始，完整周期ID：" + cycle.cycle_id,
            "相机采集完成，保留帧：8张，冷启动跳过：0张，耗时：",
            "图片处理完成，初筛保留：8张，进入OCR：8张，"
            f"处理耗时合计：{statistics.preparation_elapsed_ms:.0f}ms",
            "OCR开始识别，图片：8张",
            "OCR识别完成，文字：4条，耗时：",
            "现场关闭已受理，方式：正常关闭",
            "现场阶段结束，相机：已停止采集",
            "下一周期可启动，从本周期收到启动信号到下一周期就绪：",
            "周期结果已保存，人工复核：否",
            "周期结束，结果：成功",
        )
        for event_message in info_events:
            matching_records = [
                log_record for log_record in records
                if event_message in formatter.format(log_record)
            ]
            assert len(matching_records) == 1
            assert matching_records[0].levelno == logging.INFO

        # DEBUG 节点各出现一次，INFO 模式不输出这些执行明细。
        debug_events = (
            "相机采集已安排",
            "相机准备耗时，",
            "相机取帧检查，",
            "图片初筛完成，"
            f"停拍未筛完：{summary['pending_screening_frame_count']}张，"
            f"停拍后等待：{summary['screening_wait_ms']:.0f}ms，"
            f"逐张处理耗时合计：{summary['screening_elapsed_ms']:.0f}ms",
            "图片处理明细，ROI裁剪：8张/",
            "OCR调度，进程：12345，排队耗时：",
            "识别文字及置信度：BATCH20261020(0.960)，2926214D(0.950)，"
            "834(0.920)，23(0.910)",
            "准备保存周期结果，证据：4张",
            "证据保存统计，格式：JPG，图片：4张，已写入：4张，",
            "周期资源已释放，未结束周期：0/"
            + str(machine.config.max_inflight_cycles),
        )
        for event_message in debug_events:
            matching_records = [
                log_record for log_record in records
                if event_message in formatter.format(log_record)
            ]
            assert len(matching_records) == int(log_level == logging.DEBUG)
            assert all(
                log_record.levelno == logging.DEBUG for log_record in matching_records
            )

        # 正常周期不输出已删除的重复消息或模拟频率数值。
        removed_messages = (
            "相机采集结束待初筛",
            "相机采集结果已进入周期流程",
            "本轮OCR流程已启动",
            "OCR排队结束",
            "OCR后台任务已结束并回收",
            "频率读数",
            "频率采集结束",
            "现场采集统计",
            "最终频率",
            "47.25",
        )
        assert all(
            removed_message not in message
            for removed_message in removed_messages
            for message in messages
        )

        # 只在本次测试临时目录输出可阅读的 DEBUG 正常周期样例。
        if log_level == logging.DEBUG:
            example_path = tmp_path / "cycle_debug_example.log"
            example_path.write_text("\n".join(messages) + "\n", encoding="utf-8")
            print(f"正常周期 DEBUG 日志示例：{example_path.resolve()}")


@pytest.mark.asyncio
async def test_slow_screening_keeps_capture_running_and_releases_lock(
    tmp_path, monkeypatch
):
    """初筛首帧等待期间，相机仍采满目标帧并释放现场锁。"""
    screening_started = threading.Event()
    allow_screening = threading.Event()

    def pause_screening(frame, frame_index):
        screening_started.set()
        assert allow_screening.wait(timeout=3)

    async with create_runtime(
        tmp_path, monkeypatch, filter_operation=pause_screening
    ) as runtime:
        try:
            context = await start_cycle(runtime)
            await wait_until(screening_started.is_set)
            await asyncio.wait_for(context.capture_task.capture_finished.wait(), 1)

            # 初筛仍在等待时，相机已经交付完整八帧。
            assert not context.frame_screening.completion.done()
            assert not runtime.machines["1"].camera.is_capturing
            assert context.frame_screening.pending_at_capture_end == 8
            frames = runtime.machines["1"].camera.sdk_camera.captured_frames[1]
            assert [frame.frame_number for frame in frames] == list(range(1001, 1009))
            assert context.capture_task.frame_processing_error is None
        finally:
            allow_screening.set()

        # 放行后按原始顺序完成本轮 OCR。
        await wait_until(lambda: context.cycle.cycle_id in runtime.recognized_inputs)
        assert runtime.recognized_inputs[context.cycle.cycle_id] == tuple(
            range(1001, 1009)
        )


@pytest.mark.asyncio
async def test_close_stops_camera_before_screening_and_keeps_tail_frame(tmp_path, monkeypatch):
    """提前 CLOSE 归还相机锁，读取中的尾帧继续完成初筛。"""
    screening_started = threading.Event()
    allow_screening = threading.Event()

    def pause_screening(frame, frame_index):
        screening_started.set()
        assert allow_screening.wait(timeout=3)

    async with create_runtime(
        tmp_path,
        monkeypatch,
        filter_operation=pause_screening,
    ) as runtime:
        machine = runtime.machines["1"]
        camera = machine.camera.sdk_camera
        camera.blocked_read_sequence = 2
        try:
            context = await start_cycle(runtime)
            await wait_until(camera.read_blocked.is_set)
            await wait_until(screening_started.is_set)

            # CLOSE 到达时放行正在读取的第二帧。
            await runtime.publish_event(RuntimeEvent(EventType.MACHINE_CLOSED, "1"))
            assert context.capture_task.stop_requested.is_set()
            camera.allow_frame_return.set()
            await asyncio.wait_for(machine.queue.join(), 1)
            assert camera.stopped.is_set()
            assert not machine.camera.is_capturing
            assert machine.active_cycle_id is None
            assert not context.frame_screening.completion.done()
            assert len(camera.captured_frames[1]) == 2
        finally:
            camera.allow_frame_return.set()
            allow_screening.set()

        # 已采集的两张图片全部按顺序进入 OCR。
        await wait_until(lambda: context.cycle.cycle_id in runtime.recognized_inputs)
        assert runtime.recognized_inputs[context.cycle.cycle_id] == (1001, 1002)


@pytest.mark.asyncio
async def test_queued_close_skips_expired_capture_and_allows_next_start(tmp_path, monkeypatch):
    """在同一时钟刻度内按入队顺序区分已关闭的 START 和下一轮 START。"""
    async with create_runtime(tmp_path, monkeypatch, frequency_mode=FrequencyMode.DISABLED) as runtime:
        machine = runtime.machines["1"]
        camera = machine.camera.sdk_camera
        signal_time = time.monotonic()
        monkeypatch.setattr(system_runtime_module, "time", SimpleNamespace(monotonic=lambda: signal_time))
        handle_start = machine.handle_machine_start
        started = asyncio.Event()
        resume = asyncio.Event()

        async def pause_first_start(event):
            await handle_start(event)
            started.set()
            await resume.wait()

        monkeypatch.setattr(machine, "handle_machine_start", pause_first_start)
        await runtime.publish_event(RuntimeEvent(EventType.MACHINE_STARTED, "1"))
        await runtime.publish_event(RuntimeEvent(EventType.MACHINE_CLOSED, "1"))
        try:
            await asyncio.wait_for(started.wait(), 1)
            cycle = machine.active_cycle
            task = machine.cycle_contexts[cycle.cycle_id].capture_task
            await asyncio.wait_for(task.capture_finished.wait(), 1)
            assert camera.capture_round == 0
        finally:
            resume.set()

        await wait_until(lambda: cycle.cycle_id not in machine.cycle_contexts)
        assert cycle.state == CycleState.FAILED
        assert "本轮未采集到图像" in cycle.errors
        assert cycle.cycle_id not in runtime.recognized_inputs

        # 下一轮 START 晚于旧 CLOSE，初筛和 OCR 正常得到新图。
        next_context = await start_cycle(runtime)
        await asyncio.wait_for(next_context.capture_task.capture_finished.wait(), 1)
        assert camera.capture_round == 1
        await wait_until(lambda: next_context.cycle.cycle_id in runtime.recognized_inputs)
        assert runtime.recognized_inputs[next_context.cycle.cycle_id]


@pytest.mark.asyncio
async def test_targeted_close_only_stops_its_active_cycle(tmp_path, monkeypatch):
    """定向 CLOSE 即时停掉匹配的采集，重复投递也不会使排队或在拍的新周期失效。"""
    async with create_runtime(tmp_path, monkeypatch, frequency_mode=FrequencyMode.DISABLED) as runtime:
        machine = runtime.machines["1"]
        camera = machine.camera.sdk_camera
        camera.blocked_read_sequence = 1
        first = await start_cycle(runtime)
        await wait_until(camera.read_blocked.is_set)
        close = RuntimeEvent(EventType.MACHINE_CLOSED, "1", first.cycle.cycle_id)
        await runtime.publish_event(close)
        assert first.capture_task.stop_requested.is_set()

        # 旧轮仍在等待尾帧时排入新 START 和重复的旧 CLOSE。
        await runtime.publish_event(RuntimeEvent(EventType.MACHINE_STARTED, "1"))
        await runtime.publish_event(close)
        first_read = camera.allow_frame_return
        camera.allow_frame_return = threading.Event()
        camera.read_blocked.clear()
        first_read.set()
        await asyncio.wait_for(machine.queue.join(), 1)
        current = machine.cycle_contexts[machine.active_cycle_id]
        assert current.cycle.cycle_id != first.cycle.cycle_id
        assert not current.capture_task.stop_requested.is_set()

        # 新轮采集中再收到旧 CLOSE，必须继续收图并交付 OCR。
        await wait_until(camera.read_blocked.is_set)
        await runtime.publish_event(close)
        assert not current.capture_task.stop_requested.is_set()
        camera.allow_frame_return.set()
        await wait_until(lambda: current.cycle.cycle_id in runtime.recognized_inputs)
        assert machine.active_cycle_id == current.cycle.cycle_id
        assert runtime.recognized_inputs[current.cycle.cycle_id] == tuple(range(2001, 2009))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fps", "valid_ticks", "expected_gap_ms", "expected_threshold_ms", "has_gap"),
    [
        (80, (1, 2), 1750, 1000, True),
        (80, (1, 2, *range(10, 17)), 1000, 1000, True),
        (8, tuple(range(1, 17)), 125, 1000, False),
        (1, (8, 16), 1000, 3000, False),
        (2, (4, 16), 1500, 1500, True),
        (None, (1, 2, *range(10, 17)), 1000, 1000, True),
    ],
    ids=["stalled", "resumed", "under-target", "low-fps-below-threshold", "low-fps-at-threshold", "missing-fps"],
)
async def test_capture_gap_audit_and_evidence(
    tmp_path, monkeypatch, fps, valid_ticks, expected_gap_ms, expected_threshold_ms, has_gap,
):
    """按真实取帧流程验证断帧阈值、独立后台审计与正常周期证据。"""
    async with create_runtime(
        tmp_path, monkeypatch, frame_count=None, frame_interval_seconds=0,
        machine_frame_rates={1: fps if fps is not None else 80}, capture_timeout_ms=2000,
    ) as runtime:
        machine = runtime.machines["1"]
        if fps is None:
            machine.machine_config = replace(machine.machine_config, capture_fps=None)
        camera = machine.camera.sdk_camera
        machine.camera.camera_timeout_ms = 125
        machine.camera.encode_image = Mock(return_value=b"belt-evidence")
        original_read = camera.read_frame
        started_at = time.monotonic()
        tick = 0
        monkeypatch.setattr(camera_module, "time", SimpleNamespace(monotonic=lambda: started_at + tick / 8))

        def read_frame(stop_requested, timeout_ms):
            nonlocal tick
            tick += 1
            if tick in valid_ticks:
                return original_read(stop_requested, timeout_ms)
            if tick == 3:
                camera.received_frame_count += 1
                camera.abnormal_image_count += 1
                camera.packet_loss_frame_count += 1
                camera.lost_packet_count += 4
            return None

        async def recognize_one(process, cycle_id, frames, qualified):
            return OCRResult(("1234567A",), (frames[0],), ((frames[0].frame_id,),))

        # 受控延迟主库写入，验证 OCR、月库保存与停机排空的边界。
        audit_started = threading.Event()
        allow_audit = threading.Event()
        save_abnormal_event = runtime.database.save_abnormal_event

        def save_event(reason, **fields):
            if reason == "相机采集中途断帧":
                audit_started.set()
                assert allow_audit.wait(timeout=5)
            return save_abnormal_event(reason, **fields)

        monkeypatch.setattr(camera, "read_frame", read_frame)
        monkeypatch.setattr(runtime.text_recognizer, "recognize_qualified_frames_async", recognize_one)
        monkeypatch.setattr(runtime.database, "save_abnormal_event", save_event)
        try:
            context = await start_cycle(runtime)
            cycle = context.cycle
            await wait_until(lambda: cycle.ocr_state == OCRState.COMPLETED)
            evidence = cycle.ocr_result.selected_frames[0]
            assert runtime.frame_screening_memory_budget.used_bytes == len(evidence.camera_frame.image_bytes)

            # 提供有效频率并正常关闭现场周期。
            measurement = FrequencyMeasurement(cycle.cycle_id, cycle.frequency_meter_serial, 47.25)
            await runtime.publish_event(
                RuntimeEvent(EventType.FREQUENCY_MEASURED, "1", cycle.cycle_id, FrequencyReading(measurement))
            )
            await machine.queue.join()
            await runtime.publish_event(RuntimeEvent(EventType.MACHINE_CLOSED, "1"))
            await wait_until(lambda: cycle.state == CycleState.COMMITTED)
            await wait_until(lambda: cycle.cycle_id not in machine.cycle_contexts)

            if has_gap:
                await wait_until(audit_started.is_set)
                with pytest.raises(asyncio.TimeoutError):
                    await runtime.wait_until_idle(0.01)
        finally:
            allow_audit.set()
        await runtime.wait_until_idle(1)

        record = CycleRecordRepo(runtime.config.database_path).get_record(cycle.cycle_id)
        assert cycle.capture_summary["max_capture_gap_ms"] == pytest.approx(expected_gap_ms)
        assert not record["needs_review"]
        assert record["review_reason"] is None
        assert json.loads(record["recognized_lines"]) == ["1234567A"]
        assert record["final_frequency_hz"] == 47.25
        assert [path.stem for path in Path(record["evidence_directory"]).glob("*.jpg")] == [evidence.frame_id]
        assert runtime.frame_screening_memory_budget.used_bytes == 0
        assert machine.overall_status == MachineOverallStatus.ONLINE
        assert runtime.failure is None

        events = runtime.database.abnormal_event_repo.get_event_page(machine_id="1", cycle_id=cycle.cycle_id)["events"]
        if has_gap:
            audit, = events
            assert audit["reason"] == "相机采集中途断帧"
            assert audit["event_type"] == EventType.CAPTURE_COMPLETED.value
            assert audit["event_id"]
            target_fps = "未配置" if fps is None else f"{fps} FPS"
            assert f"最长缺帧间隔：{expected_gap_ms} ms" in audit["detail"]
            assert f"判定阈值：{expected_threshold_ms} ms" in audit["detail"]
            assert f"目标帧率：{target_fps}" in audit["detail"]
            assert f"接收帧数：{len(valid_ticks) + 1}" in audit["detail"]
            assert "异常帧数：1；丢包帧：1 张；丢包：4 个" in audit["detail"]
        else:
            assert events == []

        # 已登记断帧的机台仍可受理下一轮 START。
        if has_gap:
            monkeypatch.setattr(camera_module, "time", time)
            monkeypatch.setattr(camera, "read_frame", original_read)
            camera.stop_after_frames = 1
            next_context = await start_cycle(runtime)
            assert next_context.cycle.cycle_id != cycle.cycle_id
            await wait_until(lambda: next_context.cycle.ocr_state == OCRState.COMPLETED)
            await runtime.publish_event(RuntimeEvent(EventType.MACHINE_CLOSED, "1"))
            await wait_until(lambda: next_context.cycle.state == CycleState.COMMITTED)


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted", [False, True], ids=["no-frames", "interrupted"])
async def test_capture_gap_audit_ignores_unsuccessful_capture(tmp_path, monkeypatch, interrupted):
    """零帧结果或已中断周期的迟到采图结果均不登记断帧。"""
    async with create_runtime(tmp_path, monkeypatch, frame_count=1) as runtime:
        machine = runtime.machines["1"]
        capture_events = []

        async def hold_capture_result(event):
            capture_events.append(event)

        monkeypatch.setattr(machine.camera, "publish_event", hold_capture_result)
        context = await start_cycle(runtime)
        cycle = context.cycle
        await wait_until(lambda: bool(capture_events))

        # 延迟采图结果，模拟它在中断后才到达机器队列。
        if interrupted:
            await runtime.publish_event(RuntimeEvent(EventType.IO_INTERRUPTED, "1", cycle.cycle_id))
            await machine.queue.join()
            assert cycle.state == CycleState.FAILED

        event, = capture_events
        assert event.event_type == EventType.CAPTURE_COMPLETED
        capture_result = replace(
            event.payload,
            frames=event.payload.frames if interrupted else (),
            statistics={**event.payload.statistics, "max_capture_gap_ms": 1500},
        )
        await runtime.publish_event(replace(event, payload=capture_result))
        await machine.queue.join()
        assert cycle.state == CycleState.FAILED
        assert not machine.background_audit_tasks
        await wait_until(lambda: context.failure_audit_task is None)
        events = runtime.database.abnormal_event_repo.get_event_page(cycle_id=cycle.cycle_id)["events"]
        assert [event["reason"] for event in events] == ([] if interrupted else ["本轮未采集到图像"])


@pytest.mark.asyncio
async def test_old_screening_failure_does_not_stop_next_cycle(tmp_path, monkeypatch):
    """旧轮慢初筛失败时，新轮继续独立采集并正常识别。"""
    first_screening_started = threading.Event()
    allow_old_failure = threading.Event()
    first_cycle_identifier = None

    def delay_old_failure(frame, frame_index):
        nonlocal first_cycle_identifier
        if first_cycle_identifier is None:
            first_cycle_identifier = frame.cycle_id
        if frame.cycle_id == first_cycle_identifier and frame_index == 1:
            first_screening_started.set()
            assert allow_old_failure.wait(timeout=3)
            raise ValueError("旧周期初筛失败")

    async with create_runtime(
        tmp_path,
        monkeypatch,
        frame_count=12,
        filter_operation=delay_old_failure,
        worker_count=2,
    ) as runtime:
        machine = runtime.machines["1"]
        try:
            old_context = await start_cycle(runtime)
            await wait_until(first_screening_started.is_set)
            await asyncio.wait_for(old_context.capture_task.capture_finished.wait(), 1)
            await runtime.publish_event(RuntimeEvent(EventType.MACHINE_CLOSED, "1"))
            await asyncio.wait_for(machine.queue.join(), 1)

            # 旧轮仍保留后台任务时，允许新轮占用相机采集。
            new_context = await start_cycle(runtime)
            await wait_until(lambda: machine.camera.sdk_camera.capture_round == 2)
            assert new_context.cycle.cycle_id != old_context.cycle.cycle_id
            assert not old_context.frame_screening.completion.done()
            allow_old_failure.set()
            await wait_until(lambda: old_context.cycle.state == CycleState.FAILED)
            assert not new_context.capture_task.stop_requested.is_set()
            assert machine.active_cycle_id == new_context.cycle.cycle_id
            assert not machine.camera.sdk_camera.faulted

            # 旧轮先正常停拍，随后完成的初筛失败仍按初筛归因。
            assert old_context.cycle.capture_summary["stop_reason"] == "external_close"
            await wait_until(lambda: old_context.failure_audit_task is None)
            audit_page = runtime.database.abnormal_event_repo.get_event_page(cycle_id=old_context.cycle.cycle_id)
            audit, = audit_page["events"]
            assert audit["reason"] == "图片初筛失败"
            assert audit["event_type"] == EventType.OCR_FAILED.value
            assert "旧周期初筛失败" in audit["detail"]

            # 新轮独立采满目标帧，旧轮图片不进入新轮 OCR。
            await wait_until(
                lambda: new_context.cycle.cycle_id in runtime.recognized_inputs
            )
            assert runtime.recognized_inputs[new_context.cycle.cycle_id] == tuple(
                range(2001, 2013)
            )
            assert old_context.cycle.cycle_id not in runtime.recognized_inputs
            assert new_context.capture_task.frame_processing_error is None
        finally:
            allow_old_failure.set()


@pytest.mark.asyncio
async def test_single_screening_worker_keeps_new_capture_isolated_after_old_cancel(
    tmp_path, monkeypatch
):
    """单个初筛线程被旧轮占用时，新轮照常采集且不受旧轮取消影响。"""
    old_screening_started = threading.Event()
    allow_old_screening = threading.Event()
    old_cycle_identifier = None

    def pause_old_screening(frame, frame_index):
        nonlocal old_cycle_identifier
        if old_cycle_identifier is None:
            old_cycle_identifier = frame.cycle_id
        if frame.cycle_id == old_cycle_identifier and frame_index == 1:
            old_screening_started.set()
            assert allow_old_screening.wait(timeout=3)

    async with create_runtime(
        tmp_path, monkeypatch, filter_operation=pause_old_screening
    ) as runtime:
        machine = runtime.machines["1"]
        try:
            old_context = await start_cycle(runtime)
            await wait_until(old_screening_started.is_set)
            await asyncio.wait_for(old_context.capture_task.capture_finished.wait(), 1)
            await runtime.publish_event(RuntimeEvent(EventType.MACHINE_CLOSED, "1"))
            await asyncio.wait_for(machine.queue.join(), 1)

            # 新轮取帧不等待旧轮占用的唯一初筛线程。
            new_context = await start_cycle(runtime)
            await asyncio.wait_for(new_context.capture_task.capture_finished.wait(), 1)
            assert len(machine.camera.sdk_camera.captured_frames[2]) == 8
            assert not new_context.frame_screening.completion.done()
            assert not machine.camera.is_capturing
            assert len(machine.frame_screening_worker._threads) == 1

            # 按真实周期失败入口取消旧轮，只影响旧轮处理上下文。
            await machine.handle_cycle_failure(old_context.cycle, "测试取消旧轮")
            assert old_context.frame_screening.cancelled
            assert not new_context.frame_screening.cancelled
            assert new_context.capture_task.frame_processing_error is None
            assert machine.active_cycle_id == new_context.cycle.cycle_id
            assert not machine.camera.sdk_camera.faulted
        finally:
            allow_old_screening.set()

        # 旧轮排队图片回收后，唯一线程继续完成新轮全部图片。
        await wait_until(
            lambda: new_context.cycle.cycle_id in runtime.recognized_inputs
        )
        assert runtime.recognized_inputs[new_context.cycle.cycle_id] == tuple(
            range(2001, 2009)
        )
        assert old_context.cycle.cycle_id not in runtime.recognized_inputs
        assert runtime.failure is None


@pytest.mark.asyncio
async def test_four_machines_match_serial_frames_and_reduce_elapsed_time(
    tmp_path, monkeypatch
):
    """四机并发保留相同 OCR 输入，合格满额时提前停拍并减少等待。"""
    measurements = {}

    def delay_screening(frame, frame_index):
        time.sleep(0.008)

    for parallel in (False, True):
        async with create_runtime(
            tmp_path / str(parallel),
            monkeypatch,
            machine_count=4,
            frame_count=32,
            frame_interval_seconds=0.008,
            filter_operation=delay_screening,
            parallel=parallel,
        ) as runtime:
            # 同时受理四台机器 START，等待每轮真实 OCR 入口返回。
            contexts = await asyncio.gather(
                *(start_cycle(runtime, str(number)) for number in range(1, 5))
            )
            await wait_until(lambda: len(runtime.recognized_inputs) == 4)
            await wait_until(
                lambda: all(
                    "start_to_ocr_result_ms" in context.cycle.capture_summary
                    for context in contexts
                )
            )

            # 记录帧数、编号缺口、OCR 输入和端到端耗时。
            measurements[parallel] = [
                {
                    "count": context.cycle.capture_summary["retained_frame_count"],
                    "gaps": context.cycle.capture_summary[
                        "possible_missing_frame_count"
                    ],
                    "selected": runtime.recognized_inputs[context.cycle.cycle_id],
                    "capture_ms": context.cycle.capture_summary[
                        "capture_duration_seconds"
                    ] * 1000,
                    "elapsed_ms": context.cycle.capture_summary[
                        "start_to_ocr_result_ms"
                    ],
                }
                for context in contexts
            ]
            assert runtime.failure is None

    # 输出四台机器前后对照的紧凑验收记录。
    comparison_summary = {
        mode_name: [
            {
                "frames": measurement["count"],
                "gaps": measurement["gaps"],
                "capture_ms": round(measurement["capture_ms"], 1),
                "start_to_ocr_ms": round(measurement["elapsed_ms"], 1),
            }
            for measurement in measurements[parallel]
        ]
        for mode_name, parallel in (("serial", False), ("parallel", True))
    }
    print(json.dumps(comparison_summary))

    # 并行采集满额后提前停止，OCR 输入和编号完整性与串行基线一致。
    for serial, parallel in zip(measurements[False], measurements[True]):
        assert serial["count"] == 32
        assert 24 <= parallel["count"] <= 32
        assert serial["gaps"] == parallel["gaps"] == 0
        assert serial["selected"] == parallel["selected"]
        assert len(parallel["selected"]) == 24
        assert parallel["capture_ms"] < serial["capture_ms"] + 150
        assert parallel["elapsed_ms"] < serial["elapsed_ms"] * 0.8


@pytest.mark.asyncio
async def test_monitor_stop_cancels_pending_screening_and_releases_resources(
    tmp_path, monkeypatch
):
    """停止监测取消积压图片，最后释放线程、队列和内存预算。"""
    screening_started = threading.Event()
    allow_screening = threading.Event()
    processed_frame_numbers = []

    def pause_screening(frame, frame_index):
        processed_frame_numbers.append(frame.camera_frame.frame_number)
        screening_started.set()
        assert allow_screening.wait(timeout=3)

    async with create_runtime(
        tmp_path, monkeypatch, filter_operation=pause_screening
    ) as runtime:
        stop_task = None
        try:
            context = await start_cycle(runtime)
            await wait_until(screening_started.is_set)
            await asyncio.wait_for(context.capture_task.capture_finished.wait(), 1)

            # 应用退出取消排队图片，正在执行的一张图片继续收尾。
            runtime.application_exit_requested.set()
            stop_task = asyncio.create_task(runtime.stop())
            await wait_until(lambda: context.frame_screening.cancelled)
            assert not runtime.machines["1"].camera.is_capturing
            assert not stop_task.done()
        finally:
            allow_screening.set()
            if stop_task is not None:
                await asyncio.wait_for(stop_task, 3)

        assert processed_frame_numbers == [1001]
        assert runtime.frame_screening_memory_budget.used_bytes == 0
        for worker in runtime.screening_workers:
            assert worker.queue.empty()
            assert worker.queue.unfinished_tasks == 0
            assert all(not thread.is_alive() for thread in worker._threads)


@pytest.mark.asyncio
async def test_monitor_stop_during_first_read_discards_cancelled_tail_safely(
    tmp_path, monkeypatch, caplog
):
    """停止监测时读取中的首帧返回，取消周期安全回收尾帧。"""
    caplog.set_level(logging.ERROR, logger="src.frame_screening")

    async with create_runtime(tmp_path, monkeypatch) as runtime:
        machine = runtime.machines["1"]
        camera = machine.camera.sdk_camera
        camera.blocked_read_sequence = 1
        stop_task = None
        try:
            context = await start_cycle(runtime)
            await wait_until(camera.read_blocked.is_set)
            assert camera.received_frame_count == 0

            # 首帧仍在读取时停止监测，先等所属初筛上下文取消。
            runtime.application_exit_requested.set()
            stop_task = asyncio.create_task(runtime.stop())
            await wait_until(lambda: context.frame_screening.cancelled)
            assert not context.capture_task.capture_finished.is_set()
            assert machine.camera.is_capturing
        finally:
            # 放行已在读取的尾帧，让原有停流和清理流程收尾。
            camera.allow_frame_return.set()
            if stop_task is not None:
                await asyncio.wait_for(stop_task, 3)

        # 已取消轮次安全释放尾帧，不将相机误标为故障。
        assert camera.received_frame_count == 1
        assert camera.stopped.is_set()
        assert context.capture_task.capture_finished.is_set()
        assert context.capture_task.frame_processing_error is None
        assert not camera.capture_lock.locked()
        assert not camera.faulted
        assert runtime.frame_screening_memory_budget.used_bytes == 0
        assert runtime.failure is None

        # 所有初筛线程和队列引用均已回收，不记录取消输入错误。
        for worker in runtime.screening_workers:
            assert worker.queue.empty()
            assert worker.queue.unfinished_tasks == 0
            assert all(not thread.is_alive() for thread in worker._threads)
        assert not any(
            "输入已经关闭" in record.getMessage()
            for record in caplog.records
            if record.levelno >= logging.ERROR
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("review_reason", "expected_indices", "diagnostics_enabled"),
    [
        ("初筛无合格图片", (1, 2, 3, 4, 5, 6), False),
        ("无法确定文字方向", (1, 2, 3, 4, 5, 6, 8), False),
        ("未识别出有效文字", (1, 2, 3, 4, 5, 6, 8), False),
        ("缺少 8位", (1, 2, 3, 4, 5, 6, 8), False),
        ("缺少 >8位", (1, 2, 3, 4, 5, 6, 8), False),
        ("缺少 >8位；缺少 8位", (1, 2, 3, 4, 5, 6, 8), False),
        ("缺少 8位", (1, 2, 3, 4, 5, 6, 8), True),
    ],
    ids=["screening", "orientation", "no-text", "missing-eight", "missing-long", "missing-both", "diagnostics"],
)
async def test_ocr_review_saves_window_and_det_frames(
    tmp_path, monkeypatch, review_reason, expected_indices, diagnostics_enabled,
):
    """OCR 复核落盘保留三秒窗口与送检图，调试报告仍使用全帧。"""
    async with create_runtime(
        tmp_path, monkeypatch, frequency_mode=FrequencyMode.DISABLED, diagnostics_enabled=diagnostics_enabled,
    ) as runtime:
        machine = runtime.machines["1"]
        camera = machine.camera.sdk_camera
        recognizer = runtime.text_recognizer
        budget = runtime.frame_screening_memory_budget
        detected_indices = () if review_reason == "初筛无合格图片" else (2, 5, 8)
        read_frame = camera.read_frame
        frame_offsets = (0, 0.05, 0.2, 1.0, 2.5, 3.0, 3.1, 3.2)

        # 固定原图时间戳，使第六帧恰在截断点，第八帧在窗外进入 DET。
        def read_timed_frame(stop_requested, timeout_ms):
            frame = read_frame(stop_requested, timeout_ms)
            first_frame_at = camera.captured_frames[1][0].received_monotonic
            return replace(frame, received_monotonic=first_frame_at + frame_offsets[frame.host_timestamp - 1])

        def analyze_no_text(image, **options):
            excluded = int(image[0, 0]) - 40 not in detected_indices
            return SimpleNamespace(excluded=excluded, to_dict=lambda: {"excluded": excluded})

        monkeypatch.setattr(camera, "read_frame", read_timed_frame)
        monkeypatch.setattr(text_recognizer_module, "analyze_no_text_frame", analyze_no_text)
        monkeypatch.setattr(
            text_recognizer_module, "analyze_edge_text",
            lambda *args, **kwargs: SimpleNamespace(excluded=False, to_dict=dict),
        )

        # 模拟模型输出，沿用正式识别器的判向、文字终选和留图规则。
        def infer(process, prepared_frames, *, diagnostics_sink=None):
            actual_indices = tuple(frame.original_frame.camera_frame.host_timestamp for frame in prepared_frames)
            assert actual_indices == detected_indices
            if diagnostics_sink is not None:
                diagnostics_sink["sent_frame_ids"] = [frame.frame_id for frame in prepared_frames]
            if review_reason == "无法确定文字方向":
                return [{"blocks": [], "review_reason": review_reason} for _ in prepared_frames]
            if review_reason == "未识别出有效文字":
                return [{"blocks": []} for _ in prepared_frames]
            text = {
                "缺少 8位": "BELT20260414A",
                "缺少 >8位": "1234567A",
                "缺少 >8位；缺少 8位": "123",
            }[review_reason]
            line = {"text": text, "bbox": [10, 10, 80, 40], "confidence": 0.99}
            return [{"blocks": [{"lines": [line]}]} for _ in prepared_frames]

        async def recognize(process, cycle_id, frames, qualified, *, ocr_debug=None):
            return recognizer.recognize_qualified_frames(process, cycle_id, frames, qualified, ocr_debug=ocr_debug)

        recognizer.final_text_min_confidence = 0.9
        monkeypatch.setattr(recognizer, "recognize_prepared_images", infer)
        monkeypatch.setattr(recognizer, "recognize_qualified_frames_async", recognize)
        context = await start_cycle(runtime)
        cycle = context.cycle
        await wait_until(lambda: cycle.ocr_state == OCRState.COMPLETED)
        result = cycle.ocr_result
        assert result.review_reason == review_reason
        assert tuple(frame.camera_frame.host_timestamp for frame in result.review_frames) == expected_indices
        raw_frames = camera.captured_frames[1]
        assert len(raw_frames) == len(frame_offsets)
        expected_bytes = sum(
            len(frame.image_bytes) for frame in raw_frames
            if diagnostics_enabled or frame.host_timestamp in expected_indices
        )
        assert context.result_storage_task is None
        assert budget.used_bytes == expected_bytes
        encoded_indices = []

        def encode_image(frame, image_format):
            assert budget.used_bytes == expected_bytes
            encoded_indices.append(frame.host_timestamp)
            return frame.image_bytes

        monkeypatch.setattr(machine.camera, "encode_image", encode_image)
        await runtime.publish_event(RuntimeEvent(EventType.MACHINE_CLOSED, "1"))
        await wait_until(lambda: cycle.cycle_id not in machine.cycle_contexts)
        record = CycleRecordRepo(runtime.config.database_path).get_record(cycle.cycle_id)
        assert record["needs_review"]
        assert record["review_reason"] == f"{review_reason}；缺少频率"
        assert tuple(encoded_indices) == expected_indices
        assert {path.stem for path in Path(record["evidence_directory"]).glob("*.jpg")} == {
            frame.frame_id for frame in result.review_frames
        }
        assert budget.used_bytes == 0

        if diagnostics_enabled:
            report_directory = recognizer.cycle_debug_output_dir
            await wait_until(lambda: (report_directory / "manifest.js").is_file())
            report_path, = report_directory.glob("*/report.json")
            report = json.loads(report_path.read_text(encoding="utf-8"))
            assert [frame["frame_number"] for frame in report["frames"]] == [frame.frame_number for frame in raw_frames]
            for frame, original in zip(report["frames"], raw_frames, strict=True):
                assert frame["no_text"]["excluded"] == (original.host_timestamp not in detected_indices)
                image = cv2.imread(str(report_path.parent / frame["image_path"]), cv2.IMREAD_GRAYSCALE)
                assert image.tobytes() == original.image_bytes


@pytest.mark.asyncio
async def test_all_frames_filtered_keeps_original_review_order_without_ocr(
    tmp_path, monkeypatch
):
    """并行初筛全部淘汰时按采集顺序留图复核，跳过后续增强和 OCR。"""
    async with create_runtime(tmp_path, monkeypatch) as runtime:
        # 无字帧全部淘汰后，不再执行边缘筛选和图像增强。
        monkeypatch.setattr(
            text_recognizer_module,
            "analyze_no_text_frame",
            lambda image, **options: SimpleNamespace(excluded=True),
        )
        analyze_edge_text = Mock(side_effect=AssertionError("不应执行边缘筛选"))
        enhance_image = Mock(side_effect=AssertionError("不应执行图像增强"))
        monkeypatch.setattr(
            text_recognizer_module, "analyze_edge_text", analyze_edge_text
        )
        monkeypatch.setattr(
            runtime.text_recognizer.preprocessor,
            "process",
            enhance_image,
        )

        # 等待真实 OCR_COMPLETED 事件进入本轮业务状态。
        context = await start_cycle(runtime)
        await wait_until(lambda: context.cycle.ocr_state == OCRState.COMPLETED)
        result = context.cycle.ocr_result
        original_frames = runtime.machines["1"].camera.sdk_camera.captured_frames[1]

        # 本轮所有原图均在三秒窗内，保留原始顺序和对应周期。
        assert runtime.recognized_inputs == {}
        assert result.recognized_lines == ()
        assert result.selected_frames == ()
        assert result.review_reason == "初筛无合格图片"
        assert tuple(frame.camera_frame for frame in result.review_frames) == tuple(
            original_frames
        )
        frame_numbers = [
            frame.camera_frame.frame_number for frame in result.review_frames
        ]
        assert frame_numbers == list(range(1001, 1009))
        assert all(
            frame.cycle_id == context.cycle.cycle_id for frame in result.review_frames
        )

        # 统计完整记录八张原图，后续步骤没有处理任何图片。
        statistics = context.frame_screening.stats
        assert statistics.raw_frame_count == statistics.roi_frame_count == 8
        assert statistics.no_text_remaining_count == 0
        assert statistics.edge_remaining_count == 0
        assert statistics.enhanced_count == 0
        assert context.cycle.capture_summary["screening_qualified_frame_count"] == 0
        analyze_edge_text.assert_not_called()
        enhance_image.assert_not_called()
        assert runtime.failure is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_kind", ["filter", "queue", "memory"])
async def test_screening_failure_stops_only_its_cycle_without_deadlock(tmp_path, monkeypatch, failure_kind):
    """筛选异常、队列不足和内存不足均结束本轮且不禁用相机。"""
    screening_started = threading.Event()
    allow_screening = threading.Event()

    def fail_or_pause_screening(frame, frame_index):
        screening_started.set()
        if failure_kind == "filter":
            raise ValueError("初筛测试异常")
        assert allow_screening.wait(timeout=3)

    async with create_runtime(
        tmp_path,
        monkeypatch,
        frame_count=32,
        filter_operation=fail_or_pause_screening,
        queue_capacity=1 if failure_kind == "queue" else 64,
    ) as runtime:
        machine = runtime.machines["1"]
        if failure_kind == "memory":
            runtime.frame_screening_memory_budget.limit_bytes = 3
        try:
            context = await start_cycle(runtime)
            await asyncio.wait_for(context.capture_task.capture_finished.wait(), 1)
            assert context.capture_task.frame_processing_error is not None
            assert not machine.camera.sdk_camera.faulted
            assert not machine.camera.is_capturing
            assert context.frame_screening.error is not None
        finally:
            allow_screening.set()

        # 失败事件仅终止本周期，系统仍可继续处理其他周期。
        await wait_until(lambda: context.cycle.state == CycleState.FAILED)
        assert context.cycle.cycle_id not in runtime.recognized_inputs
        assert runtime.failure is None

        # 保留失败事件身份和具体初筛错误，异常主因用于现场定位。
        await wait_until(lambda: context.failure_audit_task is None)
        audit_page = runtime.database.abnormal_event_repo.get_event_page(cycle_id=context.cycle.cycle_id)
        audit, = audit_page["events"]
        assert audit["reason"] == "图片初筛失败"
        assert audit["event_type"] == EventType.OCR_FAILED.value
        assert audit["event_id"]
        expected_detail = {
            "filter": "初筛测试异常",
            "queue": "图片初筛交接队列已满",
            "memory": "图片内存预算不足",
        }
        assert expected_detail[failure_kind] in audit["detail"]
