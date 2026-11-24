"""验证相邻帧相位相关、累计选帧和后台采集顺序。"""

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


def test_phase_correlation_measures_shift_in_original_pixels():
    """实际相位相关按图像宽度换算位移，并在累计达到 50 px 后入选。"""
    # 构造连续右移的纹理图和两种相机宽度。
    generator = np.random.default_rng(23)
    for width in (640, 1280):
        original = generator.integers(0, 256, (192, width), dtype=np.uint8)
        displacement_filter = CycleDisplacementFilter()
        results = []
        for shift in (0, 28, 56, 84):
            translation = np.float32([[1, 0, shift], [0, 1, 0]])
            image = cv2.warpAffine(original, translation, (width, 192))
            results.append(displacement_filter.evaluate_frame(image, sensor_roi_y=436))

        # 相邻帧始终约 28 px，第三帧达标后重新累计。
        assert [result.decision for result in results] == [
            "keep_first", "discard_insufficient_shift", "keep_shifted", "discard_insufficient_shift",
        ]
        assert [result.shift_x for result in results[1:]] == pytest.approx([28, 28, 28], abs=2)
        assert [result.accumulated_shift_px for result in results] == pytest.approx([0, 28, 56, 28], abs=3)
        assert results[0].motion_box == (0, 29, width, 144)


def test_frame_rejections_still_advance_reference_without_resetting_distance(monkeypatch):
    """基础淘汰的帧仍参与累计，低响应帧仍更新相邻比较图。"""
    # 固定响应和有符号位移，覆盖可信阈值等号和清零时机。
    measurements = Mock(side_effect=[((8, 0), .9), ((10, 0), .1), ((4.5, 2.5), .45), ((-1.25, 0), .9)])
    monkeypatch.setattr(cv2, "phaseCorrelate", measurements)
    displacement_filter = CycleDisplacementFilter()
    frames = [np.full((192, 1280), level, dtype=np.uint8) for level in range(1, 6)]
    results = [
        displacement_filter.evaluate_frame(frame, eligible=eligible)
        for frame, eligible in zip(frames, (True, False, True, True, True), strict=True)
    ]

    # 32 + 18 恰好选中，低响应的 40 不计入累计。
    assert [result.decision for result in results] == [
        "keep_first", "discard_ineligible", "discard_low_response", "keep_shifted", "discard_insufficient_shift",
    ]
    assert [result.accumulated_shift_px for result in results] == [0, 32, 32, 50, -5]
    assert not results[2].measurement_valid
    assert results[3].measurement_valid

    # 每次计算直接使用上一张的汉宁窗图像。
    for prior_call, next_call in zip(measurements.call_args_list, measurements.call_args_list[1:]):
        assert next_call.args[0] is prior_call.args[1]
    expected = np.full((32, 320), 2, dtype=np.float32) * cv2.createHanningWindow(MOTION_SIZE, cv2.CV_32F)
    np.testing.assert_array_equal(measurements.call_args_list[0].args[1], expected)


@pytest.mark.parametrize(
    "shift_x, shift_y, response, decision",
    [
        (190, -2.5, .45, "keep_shifted"),
        (190.1, 0, .9, "discard_step_out_of_range"),
        (-5.1, 0, .9, "discard_step_out_of_range"),
        (100, 2.51, .9, "discard_step_out_of_range"),
        (100, 0, .449, "discard_low_response"),
        (100, 0, float("nan"), "discard_low_response"),
    ],
)
def test_measurement_bounds(shift_x, shift_y, response, decision, monkeypatch):
    """只累计响应与横纵偏移均达标的单步测量。"""
    # 用确定的计算图位移验证源图像素的门槛。
    monkeypatch.setattr(cv2, "phaseCorrelate", lambda *_: ((shift_x / 4, shift_y), response))
    image = np.zeros((192, 1280), dtype=np.uint8)
    displacement_filter = CycleDisplacementFilter()
    assert displacement_filter.evaluate_frame(image).decision == "keep_first"
    result = displacement_filter.evaluate_frame(image)

    # 超限和无效响应不改变累计值。
    assert result.decision == decision
    assert result.accumulated_shift_px == (shift_x if decision == "keep_shifted" else 0)
    if not np.isfinite(response):
        assert result.response is None
        assert result.shift_x is None


@pytest.mark.parametrize(
    "sensor_roi_y, height, bounds",
    [(436, 192, (0, 29, 640, 144)), (480, 120, (0, 0, 640, 100)), (600, 64, (0, 0, 640, 64))],
)
def test_motion_strip_respects_camera_roi(sensor_roi_y, height, bounds):
    """条带使用传感器坐标，并适配只采集局部的相机。"""
    image = np.zeros((height, 640), dtype=np.uint8)
    result = CycleDisplacementFilter().evaluate_frame(image, sensor_roi_y=sensor_roi_y)
    assert result.motion_box == bounds


def test_first_eligible_frame_starts_new_distance(monkeypatch):
    """首张可选帧清除其之前的位移积累。"""
    # 首张图不合格，下一张入选时清除已经累计的 32 px。
    monkeypatch.setattr(cv2, "phaseCorrelate", lambda *_: ((8, 0), .9))
    image = np.zeros((192, 1280), dtype=np.uint8)
    displacement_filter = CycleDisplacementFilter()
    first = displacement_filter.evaluate_frame(image, eligible=False)
    second = displacement_filter.evaluate_frame(image)
    third = displacement_filter.evaluate_frame(image)
    assert first.decision == "discard_ineligible"
    assert second.decision == "keep_first"
    assert second.accumulated_shift_px == third.accumulated_shift_px == 32
    assert third.excluded


def test_displacement_state_isolated_by_camera_and_cycle(monkeypatch):
    """相机和周期各自累计，重置只作用于指定状态。"""
    # 同时给两台相机及下一轮保留独立的相邻图。
    monkeypatch.setattr(cv2, "phaseCorrelate", lambda *_: ((7.5, 0), .9))
    image = np.zeros((192, 1280), dtype=np.uint8)
    recognizer = recognizer_module.TextRecognizer.__new__(recognizer_module.TextRecognizer)
    first_camera = recognizer._get_displacement_filter("cycle-1", "camera-1")
    second_camera = recognizer._get_displacement_filter("cycle-1", "camera-2")
    next_cycle = recognizer._get_displacement_filter("cycle-2", "camera-1")
    for displacement_filter in (first_camera, second_camera, next_cycle):
        assert displacement_filter.evaluate_frame(image).decision == "keep_first"
        assert displacement_filter.evaluate_frame(image).accumulated_shift_px == 30

    # 重置指定状态只清除自己的累计量。
    restarted = recognizer.reset_displacement_filter("cycle-1", "camera-1")
    assert restarted.evaluate_frame(image).accumulated_shift_px == 0
    assert second_camera.evaluate_frame(image).accumulated_shift_px == 60
    assert next_cycle.evaluate_frame(image).accumulated_shift_px == 60


@pytest.mark.parametrize("finish", ["complete", "cancel", "fail"])
@pytest.mark.asyncio
async def test_parallel_screening_orders_phase_measurements_and_releases_waiters(monkeypatch, finish):
    """让后一线程先到达位移阶段，校验提交、取消和失败。"""
    # 创建真实筛选器和可以挂起的首帧基础检查。
    recognizer = recognizer_module.TextRecognizer.__new__(recognizer_module.TextRecognizer)
    first_started, unblock_first, later_waiting = Event(), Event(), Event()

    def analyze_no_text(image):
        if int(image[0, 0]) == 1:
            first_started.set()
            assert unblock_first.wait(2)
            if finish == "fail":
                raise ValueError("首帧测试失败")
        return SimpleNamespace(excluded=int(image[0, 0]) == 2, component_count=5, max_cluster_count=5)

    # 标记后到达的帧，并按相邻帧来源记录真实计算顺序。
    original_evaluate = recognizer._evaluate_frame_displacement
    measurements = {}

    def evaluate_displacement(frame, frame_index, image, eligible):
        if frame_index == 2:
            later_waiting.set()
        measurement = original_evaluate(frame, frame_index, image, eligible)
        measurements[frame_index] = measurement
        return measurement

    recognizer._evaluate_frame_displacement = evaluate_displacement
    phase = Mock(return_value=((7.5, 0), .9))
    monkeypatch.setattr(cv2, "phaseCorrelate", phase)
    monkeypatch.setattr(recognizer_module, "analyze_no_text_frame", analyze_no_text)
    monkeypatch.setattr(
        recognizer_module,
        "analyze_edge_text",
        lambda image: SimpleNamespace(excluded=False, left_hits=0, right_hits=0, edge_width=10),
    )

    # 用采集顺序送入三张独立图片，第二张先到状态更新点。
    worker = FrameScreeningWorker(recognizer, "machine-1", 2, 4, FrameMemoryBudget(2_000_000))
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
        assert await asyncio.to_thread(later_waiting.wait, 1)
        phase.assert_not_called()

        # 无论首帧成功、失败还是周期取消，后台等待都能结束。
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
            assert measurements[2].decision == "discard_ineligible"
            assert measurements[2].accumulated_shift_px == 30
            assert measurements[3].accumulated_shift_px == 60
            assert measurements[3].motion_box == (0, 0, 1280, 100)
            assert phase.call_args_list[0].args[1] is phase.call_args_list[1].args[0]
            assert not failures
    finally:
        unblock_first.set()
        await asyncio.to_thread(worker.close)


def test_config_loads_phase_parameters_and_accepts_legacy_keys(tmp_path):
    """运行时和离线入口读取同一组参数，旧模板字段可留在部署配置。"""
    # 创建保留旧模板设置的最小 YAML。
    configuration_path = tmp_path / "config.yaml"
    configuration_path.write_text(
        "application: {database_path: phase.db, evidence_directory: evidence}\n"
        "camera:\n"
        "  mvs_development_directory: mvs\n"
        "  displacement_filter:\n"
        "    min_shift_px: 75\n"
        "    min_response: 0.6\n"
        "    motion_roi_top: 470\n"
        "    motion_roi_bottom: 590\n"
        "    min_match_score: 0.9\n",
        encoding="utf-8",
    )
    expected = DisplacementFilterConfig(min_shift_px=75, min_response=.6, motion_roi_top=470, motion_roi_bottom=590)
    assert load_displacement_filter_config(configuration_path) == expected
    assert load_config(tmp_path).displacement_filter == expected
    legacy_config = replace(load_config(tmp_path), displacement_filter={"min_match_score": .9})
    assert legacy_config.displacement_filter.min_response == .45


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"enabled": "yes"}, "enabled"),
        ({"min_shift_px": 0}, "min_shift_px"),
        ({"min_response": 1.2}, "min_response"),
        ({"min_shift_px": float("inf")}, "min_shift_px"),
        ({"motion_roi_top": 580}, "motion_roi_top"),
        ({"motion_roi_bottom": 580.5}, "条带行号必须是整数"),
    ],
)
def test_phase_configuration_validation(changes, message, tmp_path):
    """运行配置拒绝越界或类型不符的相位参数。"""
    configuration = AppConfig(tmp_path / "db", tmp_path / "evidence", tmp_path, displacement_filter=changes)
    with pytest.raises(ValueError, match=message):
        configuration.validate()
