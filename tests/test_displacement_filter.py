"""验证基准帧相位去重、宽进规则、默认配置和后台采集排序。"""

import asyncio
from dataclasses import replace
from threading import Event
import time
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
import numpy as np
import pytest

from src.camera.hikrobot_sdk import CameraFrame, PIXEL_TYPE_MONO8
from src.config_util import AppConfig, DisplacementFilterConfig, load_config, load_displacement_filter_config
from src.exceptions import OCRProcessingError, OcrAbortedError
from src.frame_screening import FrameMemoryBudget, FrameScreeningWorker
from src.ocr_pipeline.displacement_filter import CycleDisplacementFilter, MOTION_SIZE
from src import text_recognizer as recognizer_module


def test_phase_correlation_measures_net_shift_against_baseline_in_original_pixels():
    """真实相位相关直接与基准帧比较，净位移达 100 px 后保留并更新基准。"""
    # 构造连续右移纹理图并覆盖两种相机宽度。
    generator = np.random.default_rng(23)
    for width in (640, 1280):
        original = generator.integers(0, 256, (192, width), dtype=np.uint8)
        displacement_filter = CycleDisplacementFilter()
        results = []
        for frame_index, shift in enumerate((0, 48, 92, 108, 148), start=1):
            translation = np.float32([[1, 0, shift], [0, 1, 0]])
            image = cv2.warpAffine(original, translation, (width, 192))
            results.append(
                displacement_filter.evaluate_frame(image, sensor_roi_y=436, frame_index=frame_index)
            )

        # 帧 2、3 相对基准帧 1 位移不足被筛除，帧 4 达 108 px 更新基准，帧 5 相对帧 4 仅移 40 px 被筛除。
        assert [result.decision for result in results] == [
            "keep_first",
            "discard_insufficient_shift",
            "discard_insufficient_shift",
            "keep_shifted",
            "discard_insufficient_shift",
        ]
        assert [result.baseline_frame_index for result in results] == [None, 1, 1, 1, 4]
        assert [result.baseline_updated for result in results] == [True, False, False, True, False]
        assert [result.baseline_after_frame_index for result in results] == [1, 1, 1, 4, 4]
        assert [result.shift_x for result in results[1:]] == pytest.approx([48, 92, 108, 40], abs=4)
        assert results[0].motion_box == (0, 29, width, 144)


def test_discard_keeps_baseline_and_wide_admission_updates_baseline(monkeypatch):
    """筛除帧不改动基准图，低响应与达标帧均保留并更新基准图。"""
    # 依次模拟：位移不足筛除、低响应放行更新基准、相对新基准双向达标保留。
    measurements = Mock(side_effect=[((10.0, 0.0), 0.9), ((5.0, 0.0), 0.2), ((-25.0, 0.0), 0.85)])
    monkeypatch.setattr(cv2, "phaseCorrelate", measurements)
    displacement_filter = CycleDisplacementFilter()
    frames = [np.full((192, 1280), level, dtype=np.uint8) for level in range(1, 5)]
    results = [
        displacement_filter.evaluate_frame(frame, frame_index=index)
        for index, frame in enumerate(frames, start=1)
    ]

    # 校验判定结果、基准帧索引链和传给 phaseCorrelate 的基准图引用。
    assert [result.decision for result in results] == [
        "keep_first",
        "discard_insufficient_shift",
        "keep_low_response",
        "keep_shifted",
    ]
    assert [result.excluded for result in results] == [False, True, False, False]
    assert [result.baseline_frame_index for result in results] == [None, 1, 1, 3]
    assert [result.baseline_after_frame_index for result in results] == [1, 1, 3, 4]

    # 帧 2 被筛除后，帧 3 依然与帧 1 的加窗图比对；帧 3 保留后，帧 4 与帧 3 的加窗图比对。
    window = cv2.createHanningWindow(MOTION_SIZE, cv2.CV_32F)
    expected_frame_1 = np.full((32, 320), 1, dtype=np.float32) * window
    expected_frame_3 = np.full((32, 320), 3, dtype=np.float32) * window
    np.testing.assert_array_equal(measurements.call_args_list[0].args[0], expected_frame_1)
    np.testing.assert_array_equal(measurements.call_args_list[1].args[0], expected_frame_1)
    np.testing.assert_array_equal(measurements.call_args_list[2].args[0], expected_frame_3)


@pytest.mark.parametrize(
    "shift_x, shift_y, response, decision, excluded",
    [
        (99.9, 0.0, 0.45, "discard_insufficient_shift", True),
        (-99.9, -2.5, 0.45, "discard_insufficient_shift", True),
        (0.0, 2.5, 0.9, "discard_insufficient_shift", True),
        (100.0, 0.0, 0.45, "keep_shifted", False),
        (-100.0, 2.5, 0.8, "keep_shifted", False),
        (240.0, 0.0, 0.9, "keep_shifted", False),
        (10.0, 2.51, 0.9, "keep_vertical_mismatch", False),
        (10.0, -2.51, 0.9, "keep_vertical_mismatch", False),
        (10.0, 0.0, 0.449, "keep_low_response", False),
        (10.0, 0.0, float("nan"), "keep_low_response", False),
        (float("inf"), 0.0, 0.9, "keep_low_response", False),
    ],
)
def test_wide_admission_decision_boundaries(shift_x, shift_y, response, decision, excluded, monkeypatch):
    """仅当高响应、纵移正常且双向净位移小于门槛时筛除，其余一律保留并更新基准。"""
    monkeypatch.setattr(cv2, "phaseCorrelate", lambda *_: ((shift_x / 4, shift_y), response))
    image = np.zeros((192, 1280), dtype=np.uint8)
    displacement_filter = CycleDisplacementFilter()
    assert displacement_filter.evaluate_frame(image, frame_index=1).decision == "keep_first"
    result = displacement_filter.evaluate_frame(image, frame_index=2)

    assert result.decision == decision
    assert result.excluded is excluded
    assert result.baseline_frame_index == 1
    assert result.baseline_updated is (not excluded)
    assert result.baseline_after_frame_index == (1 if excluded else 2)
    if not (np.isfinite(shift_x) and np.isfinite(shift_y) and np.isfinite(response)):
        assert result.response is None
        assert result.shift_x is None
        assert result.shift_y is None


@pytest.mark.parametrize(
    "sensor_roi_y, height, bounds",
    [(436, 192, (0, 29, 640, 144)), (480, 120, (0, 0, 640, 100)), (600, 64, (0, 0, 640, 64))],
)
def test_motion_strip_respects_camera_roi(sensor_roi_y, height, bounds):
    """条带使用传感器坐标，并适配只采集局部的相机。"""
    image = np.zeros((height, 640), dtype=np.uint8)
    result = CycleDisplacementFilter().evaluate_frame(image, sensor_roi_y=sensor_roi_y)
    assert result.motion_box == bounds


def test_geometry_change_resets_baseline_within_cycle():
    """同周期内图像或条带几何变化时重置基准并保留当前帧。"""
    displacement_filter = CycleDisplacementFilter()
    first = displacement_filter.evaluate_frame(np.zeros((192, 1280), dtype=np.uint8), frame_index=1)
    second = displacement_filter.evaluate_frame(np.zeros((160, 1280), dtype=np.uint8), frame_index=2)

    assert first.decision == "keep_first"
    assert second.decision == "keep_first"
    assert second.baseline_frame_index is None
    assert second.baseline_after_frame_index == 2


def test_displacement_state_isolated_by_camera_and_cycle(monkeypatch):
    """相机和周期各自维护基准帧，重置只作用于指定状态。"""
    monkeypatch.setattr(cv2, "phaseCorrelate", lambda *_: ((10.0, 0.0), 0.9))
    image = np.zeros((192, 1280), dtype=np.uint8)
    recognizer = recognizer_module.TextRecognizer.__new__(recognizer_module.TextRecognizer)
    # 为同名周期的两台相机和首台相机的下一轮分别登记条带。
    first_config = DisplacementFilterConfig(motion_roi_top=450, motion_roi_bottom=500)
    second_config = DisplacementFilterConfig(motion_roi_top=570, motion_roi_bottom=620)
    first_camera = recognizer.reset_displacement_filter("cycle-1", "camera-1", displacement_config=first_config)
    second_camera = recognizer.reset_displacement_filter("cycle-1", "camera-2", displacement_config=second_config)
    next_cycle = recognizer.reset_displacement_filter("cycle-2", "camera-1", displacement_config=first_config)

    # 检查相机和周期对应的过滤器，再逐帧建立各自的基准。
    assert recognizer._get_displacement_filter("cycle-1", "camera-1").config == first_config
    assert recognizer._get_displacement_filter("cycle-1", "camera-2").config == second_config
    assert recognizer._get_displacement_filter("cycle-2", "camera-1").config == first_config
    for displacement_filter in (first_camera, second_camera, next_cycle):
        assert displacement_filter.evaluate_frame(image, frame_index=1).decision == "keep_first"
        assert displacement_filter.evaluate_frame(image, frame_index=2).decision == "discard_insufficient_shift"

    # 重置指定相机周期只清空其自身基准。
    restarted = recognizer.reset_displacement_filter("cycle-1", "camera-1", displacement_config=first_config)
    assert restarted.evaluate_frame(image, frame_index=1).decision == "keep_first"
    assert second_camera.evaluate_frame(image, frame_index=3).decision == "discard_insufficient_shift"
    assert next_cycle.evaluate_frame(image, frame_index=3).decision == "discard_insufficient_shift"


@pytest.mark.parametrize("finish", ["complete", "cancel", "fail"])
@pytest.mark.asyncio
async def test_parallel_screening_skips_prefiltered_frames_and_orders_baseline_comparisons(monkeypatch, finish):
    """多线程初筛中前置淘汰帧不调用相位相关，合格帧严格按采集顺序与基准比对。"""
    # 创建真实筛选器：帧 1 先挂起，帧 2 被无字淘汰，帧 3 通过无字和边缘等待帧 1。
    recognizer = recognizer_module.TextRecognizer.__new__(recognizer_module.TextRecognizer)
    first_started, unblock_first, third_waiting = Event(), Event(), Event()

    def analyze_no_text(image, *, components):
        marker = int(image[0, 0])
        if marker == 1:
            first_started.set()
            assert unblock_first.wait(2)
            if finish == "fail":
                raise ValueError("首帧测试失败")
        return SimpleNamespace(excluded=marker == 2, component_count=5, max_cluster_count=5)

    # 记录真正进入位移过滤的帧与调用参数。
    original_evaluate = recognizer._evaluate_frame_displacement
    measurements = {}

    def evaluate_displacement(frame, frame_index, image):
        if frame_index == 3:
            third_waiting.set()
        measurement = original_evaluate(frame, frame_index, image)
        measurements[frame_index] = measurement
        return measurement

    recognizer._evaluate_frame_displacement = evaluate_displacement
    phase = Mock(return_value=((30.0, 0.0), 0.9))
    monkeypatch.setattr(cv2, "phaseCorrelate", phase)
    monkeypatch.setattr(recognizer_module, "analyze_no_text_frame", analyze_no_text)
    monkeypatch.setattr(
        recognizer_module,
        "analyze_edge_text",
        lambda image, **options: SimpleNamespace(excluded=False, left_hits=0, right_hits=0, edge_width=10),
    )

    # 用 3 个工作线程并发提交 3 帧：帧 2 提前跳过，帧 3 等待帧 1 完成。
    worker = FrameScreeningWorker(recognizer, "machine-1", 3, 8, FrameMemoryBudget(4_000_000))
    cycle = SimpleNamespace(cycle_id="cycle", camera_serial="camera", capture_id="capture")
    failures = []
    context = worker.begin_cycle(cycle, failures.append, sensor_roi_y=480)
    try:
        for frame_index in range(1, 4):
            frame = CameraFrame(
                camera_serial="camera",
                frame_number=10 - frame_index,
                device_timestamp=0,
                host_timestamp=0,
                received_monotonic=time.monotonic(),
                width=1280,
                height=120,
                pixel_type=PIXEL_TYPE_MONO8,
                lost_packet_count=0,
                image_bytes=bytes([frame_index]) * (1280 * 120),
            )
            worker.submit_frame(context, frame, frame_index)
        context.finish_capture()
        assert await asyncio.to_thread(first_started.wait, 1)
        assert await asyncio.to_thread(third_waiting.wait, 1)
        phase.assert_not_called()

        # 无论首帧完成、周期取消还是初筛异常，等待线程都能及时退出。
        if finish == "cancel":
            context.cancel()
        unblock_first.set()
        if finish != "complete":
            exception = OcrAbortedError if finish == "cancel" else OCRProcessingError
            with pytest.raises(exception):
                await asyncio.wait_for(context.wait_finished(), 1)
            phase.assert_not_called()
        else:
            frames, qualified, _ = await asyncio.wait_for(context.wait_finished(), 1)
            assert [frame.sensor_roi_y for frame in frames] == [480, 480, 480]
            assert [index for index, _ in qualified] == [1, 3]
            assert set(measurements) == {1, 3}
            assert measurements[1].decision == "keep_first"
            assert measurements[3].decision == "keep_shifted"
            assert measurements[3].baseline_frame_index == 1
            assert measurements[3].motion_box == (0, 0, 1280, 100)
            assert phase.call_count == 1
            assert not failures
    finally:
        unblock_first.set()
        await asyncio.to_thread(worker.close)


def test_config_loads_phase_parameters_with_100px_default_and_accepts_legacy_keys(tmp_path):
    """默认位移门槛为 100 px，运行时与离线入口共用参数并兼容旧模板字段。"""
    assert DisplacementFilterConfig().min_shift_px == 100.0
    assert DisplacementFilterConfig().min_response == 0.45

    configuration_path = tmp_path / "config.yaml"
    configuration_path.write_text(
        "application: {database_path: phase.db, evidence_directory: evidence}\n"
        "camera:\n"
        "  mvs_development_directory: mvs\n"
        "  displacement_filter:\n"
        "    min_shift_px: 120\n"
        "    min_response: 0.6\n"
        "    motion_roi_top: 470\n"
        "    motion_roi_bottom: 590\n"
        "    min_match_score: 0.9\n",
        encoding="utf-8",
    )
    expected = DisplacementFilterConfig(min_shift_px=120, min_response=0.6, motion_roi_top=470, motion_roi_bottom=590)
    assert load_displacement_filter_config(configuration_path) == expected
    assert load_config(tmp_path).displacement_filter == expected
    legacy_config = replace(load_config(tmp_path), displacement_filter={"min_match_score": 0.9})
    assert legacy_config.displacement_filter.min_shift_px == 100.0
    assert legacy_config.displacement_filter.min_response == 0.45


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"motion_roi_top": -1}, "条带上下沿（px）"),
        ({"motion_roi_bottom": False}, "条带上下沿（px）"),
        ({"motion_roi_bottom": -1}, "条带上下沿（px）"),
        ({"min_shift_px": 0}, "min_shift_px"),
        ({"min_response": 1.2}, "min_response"),
        ({"min_shift_px": float("inf")}, "min_shift_px"),
        ({"motion_roi_top": 580}, "motion_roi_top"),
        ({"motion_roi_bottom": 580.5}, "条带上下沿（px）必须是整数"),
    ],
)
def test_phase_configuration_validation(changes, message, tmp_path):
    """运行配置拒绝越界或类型不符的相位参数。"""
    configuration = AppConfig(tmp_path / "db", tmp_path / "evidence", tmp_path, displacement_filter=changes)
    with pytest.raises(ValueError, match=message):
        configuration.validate()
