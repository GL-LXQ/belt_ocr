"""验证后台图片初筛的纯视觉皮带横向位移过滤（AC-1 至 AC-8）。"""

from dataclasses import replace
import logging
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
import yaml

from src.camera.hikrobot_sdk import CameraFrame, PIXEL_TYPE_MONO8
from src.config_util import (
    AppConfig,
    DisplacementFilterConfig,
    load_config,
    load_displacement_filter_config,
)
from src.frame_screening import FrameMemoryBudget, FrameScreeningWorker
from src.models import Cycle, CycleFrame
from src.ocr_pipeline.image_filters import (
    CycleDisplacementFilter,
    DECISION_DISCARD_INSUFFICIENT_SHIFT,
    DECISION_KEEP_FIRST,
    DECISION_KEEP_LOW_CONTRAST,
    DECISION_KEEP_LOW_SCORE,
    DECISION_KEEP_SHIFTED,
    analyze_edge_text,
    analyze_no_text_frame,
    compute_landmark_bounds,
)
from src.ocr_pipeline.image_preprocess import ImagePreprocessor
from src.text_recognizer import TextRecognizer


def create_belt_roi_image(
    text: str,
    text_x: int,
    text_y: int = 115,
    *,
    width: int = 1280,
    height: int = 228,
    stretch_ratio: float = 1.0,
    brightness_offset: int = 0,
    glare_strength: int = 0,
    seed: int = 42,
) -> np.ndarray:
    """生成带皮带底纹、指定文字组及可选拉伸和反光扰动的单通道 ROI 图像。

    Args:
        text: 绘制在皮带上的文字内容。
        text_x: 文字左起点横坐标，单位像素。
        text_y: 文字基线纵坐标，单位像素。
        width: ROI 图像宽度。
        height: ROI 图像高度。
        stretch_ratio: 皮带横向弹性拉伸比例（如 1.02 表示拉伸 2%）。
        brightness_offset: 全局亮度偏移量。
        glare_strength: 局部反光高光强度。
        seed: 背景轻微纹理的随机种子。

    Returns:
        np.ndarray  # uint8 单通道灰度 ROI 图像
    """
    # 生成稳定的低对比度皮带底纹。
    random_generator = np.random.default_rng(seed)
    base_canvas = random_generator.integers(12, 18, size=(height, width), dtype=np.uint8)

    # 在独立图层绘制亮色字符并支持横向弹性拉伸形变。
    text_layer = np.zeros((height, width), dtype=np.uint8)
    cv2.putText(
        text_layer,
        text,
        (0, text_y),
        cv2.FONT_HERSHEY_SIMPLEX,
        1.4,
        215,
        3,
        cv2.LINE_AA,
    )
    if abs(stretch_ratio - 1.0) > 1e-6:
        stretched_width = max(1, round(width * stretch_ratio))
        stretched_layer = cv2.resize(
            text_layer,
            (stretched_width, height),
            interpolation=cv2.INTER_LINEAR,
        )
    else:
        stretched_layer = text_layer

    # 将拉伸后的文字图层平移到目标横坐标位置。
    non_zero_columns = np.where(stretched_layer > 0)[1]
    if non_zero_columns.size > 0:
        max_column = int(non_zero_columns.max()) + 1
        cropped_glyph = stretched_layer[:, :max_column]
        target_left = max(0, text_x)
        target_right = min(width, target_left + cropped_glyph.shape[1])
        copy_width = max(0, target_right - target_left)
        if copy_width > 0:
            region = base_canvas[:, target_left:target_right]
            glyph_slice = cropped_glyph[:, :copy_width]
            base_canvas[:, target_left:target_right] = np.maximum(region, glyph_slice)

    # 叠加全局亮度波动与局部高斯反光。
    output_float = base_canvas.astype(np.float32) + float(brightness_offset)
    if glare_strength > 0:
        grid_x = np.linspace(0, width - 1, width, dtype=np.float32)
        glare_profile = glare_strength * np.exp(-((grid_x - (text_x + 120.0)) ** 2) / (2.0 * 90.0 ** 2))
        output_float += glare_profile[np.newaxis, :]

    return np.clip(output_float, 0, 255).astype(np.uint8)


def create_camera_frame(
    image: np.ndarray,
    frame_number: int,
    *,
    camera_serial: str = "CAM-01",
) -> CameraFrame:
    """将灰度 ROI 数组包装为工业相机原始帧对象。"""
    contiguous_image = np.ascontiguousarray(image, dtype=np.uint8)
    height, width = contiguous_image.shape
    return CameraFrame(
        camera_serial=camera_serial,
        frame_number=frame_number,
        device_timestamp=frame_number * 100,
        host_timestamp=frame_number * 100,
        received_monotonic=frame_number * 0.05,
        width=width,
        height=height,
        pixel_type=PIXEL_TYPE_MONO8,
        lost_packet_count=0,
        image_bytes=contiguous_image.tobytes(),
    )


def create_test_recognizer(
    config: DisplacementFilterConfig | None = None,
    *,
    frame_debug_enabled: bool = False,
) -> TextRecognizer:
    """构造无需启动子进程但保留完整三项初筛逻辑的识别器实例。"""
    recognizer = TextRecognizer.__new__(TextRecognizer)
    recognizer.final_text_min_confidence = 0.9
    recognizer.frame_debug_enabled = frame_debug_enabled
    recognizer.preprocessor = ImagePreprocessor(SimpleNamespace(enabled=False))
    recognizer.displacement_filter_config = config or DisplacementFilterConfig()
    recognizer._ensure_displacement_state()
    return recognizer


def test_ac1_first_qualified_frame_establishes_baseline_and_resets_per_cycle(caplog):
    """验证 AC-1：首帧无条件入库、按比例裁剪路标基准、输出日志并在新周期重置。"""
    config = DisplacementFilterConfig()
    recognizer = create_test_recognizer(config, frame_debug_enabled=True)
    first_image = create_belt_roi_image("BELT20260414A", text_x=220)
    assert not analyze_no_text_frame(first_image).excluded
    assert not analyze_edge_text(first_image).excluded

    # 送入第 1 张通过基础初筛的帧，验证保留结果与日志记录。
    camera_frame = create_camera_frame(first_image, frame_number=1)
    cycle_frame = recognizer.create_cycle_frame("cycle-ac1-a", "cap-1", "CAM-01", camera_frame)
    with caplog.at_level(logging.DEBUG):
        prepared_roi = recognizer._filter_frame_for_ocr(cycle_frame, frame_index=1)

    assert prepared_roi is not None
    assert "decision=keep_first" in caplog.text
    assert "shift_x=null" in caplog.text
    assert "match_score=null" in caplog.text
    assert "初始基准建立完成" in caplog.text

    # 校验路标缓存尺寸严格匹配下采样后的左 6%、右 25%、上下 8% 比例。
    cycle_filter = recognizer._get_displacement_filter("cycle-ac1-a", "CAM-01")
    assert cycle_filter.baseline_landmark is not None
    downsampled_width = 1280 // config.downsample_factor
    downsampled_height = 228 // config.downsample_factor
    left, top, right, bottom = compute_landmark_bounds(downsampled_width, downsampled_height, config)
    assert (left, top, right, bottom) == (19, 5, 240, 52)
    assert cycle_filter.baseline_landmark.shape == (bottom - top, right - left)

    # 启动新周期时重置状态，同一画面在新周期再次作为首帧无条件入库。
    recognizer.reset_displacement_filter("cycle-ac1-b", "CAM-01")
    second_cycle_frame = recognizer.create_cycle_frame("cycle-ac1-b", "cap-2", "CAM-01", camera_frame)
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        second_prepared_roi = recognizer._filter_frame_for_ocr(second_cycle_frame, frame_index=1)

    assert second_prepared_roi is not None
    assert "cycle_id=cycle-ac1-b" in caplog.text
    assert "decision=keep_first" in caplog.text


def test_ac2_sufficient_rightward_shift_keeps_frame_and_updates_baseline(caplog):
    """验证 AC-2：相似度达标且向右横向位移 >= 100px 时保留帧并更新基准。"""
    displacement_filter = CycleDisplacementFilter(DisplacementFilterConfig())
    frame_first = create_belt_roi_image("BELT20260414A", text_x=200)
    frame_shifted = create_belt_roi_image("BELT20260414A", text_x=320)

    # 首帧建立基准后，第二帧向右移动 120px。
    result_first = displacement_filter.evaluate_frame(frame_first, cycle_id="c-ac2", frame_id="f-1")
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="src.ocr_pipeline.image_filters"):
        result_shifted = displacement_filter.evaluate_frame(frame_shifted, cycle_id="c-ac2", frame_id="f-2")

    assert result_first.decision == DECISION_KEEP_FIRST
    assert not result_shifted.excluded
    assert result_shifted.decision == DECISION_KEEP_SHIFTED
    assert result_shifted.match_score is not None and result_shifted.match_score >= 0.55
    assert result_shifted.shift_x is not None and result_shifted.shift_x >= 100.0
    assert result_shifted.shift_x == pytest.approx(120.0, abs=8.0)
    assert "decision=keep_shifted" in caplog.text

    # 验证基准已更新为第二帧：第三帧仅较第二帧移动 20px 时应基于新基准被丢弃。
    frame_third = create_belt_roi_image("BELT20260414A", text_x=340)
    result_third = displacement_filter.evaluate_frame(frame_third, cycle_id="c-ac2", frame_id="f-3")
    assert result_third.excluded
    assert result_third.decision == DECISION_DISCARD_INSUFFICIENT_SHIFT
    assert result_third.shift_x == pytest.approx(20.0, abs=8.0)


def test_ac3_insufficient_or_negative_shift_discards_frame_and_accumulates_from_baseline(caplog):
    """验证 AC-3：向右位移不足 100px 或发生负向回弹时丢弃该帧，并保持原基准继续累计。"""
    recognizer = create_test_recognizer()
    frame_positions = [200, 184, 240, 292, 316]
    frames = tuple(
        recognizer.create_cycle_frame(
            "cycle-ac3",
            "cap-ac3",
            "CAM-01",
            create_camera_frame(create_belt_roi_image("BELT20260414A", text_x=pos), index),
        )
        for index, pos in enumerate(frame_positions, start=1)
    )

    # 依次筛选：首帧保留(200)，回弹(-16)丢弃，+40丢弃，+92丢弃，累计到 +116(316) 保留。
    with caplog.at_level(logging.DEBUG, logger="src.ocr_pipeline.image_filters"):
        selection = recognizer.select_qualified_frames(frames, qualified_frame_count=24)

    retained_ids = [frame.frame_id for frame in selection]
    assert retained_ids == ["cap-ac3-1", "cap-ac3-5"]
    assert selection.stats.edge_remaining_count == 5
    assert selection.stats.displacement_remaining_count == 2

    # 核对中间 3 帧全部记录为 discard_insufficient_shift 且包含负向位移记录。
    discard_logs = [
        record.message
        for record in caplog.records
        if "decision=discard_insufficient_shift" in record.message
    ]
    assert len(discard_logs) == 3
    assert any("shift_x=-" in message for message in discard_logs)


def test_ac4_high_speed_low_match_score_keeps_frame_and_updates_baseline(caplog):
    """验证 AC-4：皮带高速运行使旧文字移出画面导致相似度 < 0.55 时直接放行并更新基准。"""
    displacement_filter = CycleDisplacementFilter(DisplacementFilterConfig())
    frame_first = create_belt_roi_image("BELT20260414A", text_x=220, seed=10)

    # 构造旧文字已移出、新文字组形态与位置完全不同的下一帧，使互相关低于 0.55。
    frame_high_speed = np.full((228, 1280), 14, dtype=np.uint8)
    for circle_index in range(6):
        center_x = 580 + circle_index * 45
        cv2.circle(frame_high_speed, (center_x, 75), 14, 220, 2)
        cv2.rectangle(
            frame_high_speed,
            (center_x - 10, 135),
            (center_x + 10, 175),
            210,
            -1,
        )

    displacement_filter.evaluate_frame(frame_first, cycle_id="c-ac4", frame_id="f-1")
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="src.ocr_pipeline.image_filters"):
        result_fast = displacement_filter.evaluate_frame(frame_high_speed, cycle_id="c-ac4", frame_id="f-2")

    assert not result_fast.excluded
    assert result_fast.decision == DECISION_KEEP_LOW_SCORE
    assert result_fast.match_score is not None and result_fast.match_score < 0.55
    assert "decision=keep_low_score" in caplog.text


def test_ac5_narrow_text_outside_landmark_triggers_low_contrast_fallback(caplog):
    """验证 AC-5：2/3 位窄文字落在路标框右侧跑道内且路标区为纯黑皮带时，直接放行不漏采。"""
    config = DisplacementFilterConfig()
    displacement_filter = CycleDisplacementFilter(config)

    # 第 1 帧包含常规长文字，建立正常对比度基准。
    normal_frame = create_belt_roi_image("BELT20260414A", text_x=220)
    first_result = displacement_filter.evaluate_frame(normal_frame, cycle_id="c-ac5", frame_id="f-1")
    assert first_result.decision == DECISION_KEEP_FIRST
    assert first_result.landmark_std >= config.min_landmark_std

    # 第 2 帧仅在右侧跑道区域（x=1020，位于右 25% 跑道内且不触碰右 3% 边缘）包含 2 位窄文字。
    narrow_text_frame = np.full((228, 1280), 15, dtype=np.uint8)
    cv2.putText(
        narrow_text_frame,
        "86",
        (1020, 125),
        cv2.FONT_HERSHEY_SIMPLEX,
        1.4,
        220,
        3,
        cv2.LINE_AA,
    )
    assert not analyze_no_text_frame(narrow_text_frame).excluded
    assert not analyze_edge_text(narrow_text_frame).excluded

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="src.ocr_pipeline.image_filters"):
        second_result = displacement_filter.evaluate_frame(
            narrow_text_frame,
            cycle_id="c-ac5",
            frame_id="f-2",
        )

    assert not second_result.excluded
    assert second_result.decision == DECISION_KEEP_LOW_CONTRAST
    assert second_result.shift_x is None
    assert second_result.match_score is None
    assert second_result.landmark_std < config.min_landmark_std
    assert "decision=keep_low_contrast" in caplog.text

    # 第 3 帧进入新的长文字组，因上一帧缓存基准标准差过低，同样走低对比度放行并恢复正常基准。
    next_normal_frame = create_belt_roi_image("12345678", text_x=180)
    third_result = displacement_filter.evaluate_frame(
        next_normal_frame,
        cycle_id="c-ac5",
        frame_id="f-3",
    )
    assert not third_result.excluded
    assert third_result.decision == DECISION_KEEP_LOW_CONTRAST
    assert displacement_filter.baseline_std >= config.min_landmark_std


@pytest.mark.parametrize("stretch_ratio", [1.01, 1.02, 1.03, 0.98])
@pytest.mark.parametrize(
    ("true_shift_px", "expected_decision", "expected_excluded"),
    [
        (36, DECISION_DISCARD_INSUFFICIENT_SHIFT, True),
        (72, DECISION_DISCARD_INSUFFICIENT_SHIFT, True),
        (116, DECISION_KEEP_SHIFTED, False),
        (164, DECISION_KEEP_SHIFTED, False),
    ],
)
def test_ac6_elastic_stretch_and_reflection_fluctuation_preserve_decision_accuracy(
    stretch_ratio: float,
    true_shift_px: int,
    expected_decision: str,
    expected_excluded: bool,
):
    """验证 AC-6：1%~3% 弹性拉伸形变、局部反光与上下轻微抖动下放行/丢弃决策 100% 准确。"""
    displacement_filter = CycleDisplacementFilter(DisplacementFilterConfig())
    baseline_frame = create_belt_roi_image("BELT20260414A", text_x=180, text_y=115)
    displacement_filter.evaluate_frame(baseline_frame, cycle_id="c-ac6", frame_id="f-1")

    # 构造带弹性拉伸、亮度偏移、局部反光及垂直方向 6px 抖动的测试帧。
    perturbed_frame = create_belt_roi_image(
        "BELT20260414A",
        text_x=180 + true_shift_px,
        text_y=121,
        stretch_ratio=stretch_ratio,
        brightness_offset=18,
        glare_strength=40,
        seed=99,
    )
    result = displacement_filter.evaluate_frame(perturbed_frame, cycle_id="c-ac6", frame_id="f-2")

    assert result.excluded is expected_excluded
    assert result.decision == expected_decision
    assert result.match_score is not None and result.match_score >= 0.55
    assert result.shift_x is not None
    assert result.shift_x == pytest.approx(float(true_shift_px), abs=16.0)


@pytest.mark.parametrize(
    ("roi_width", "roi_height"),
    [
        (1280, 1024),
        (1280, 228),
        (640, 180),
        (480, 120),
        (2, 2),
    ],
)
def test_ac7_config_loading_multi_roi_adaptation_and_multi_machine_isolation(
    tmp_path: Path,
    roi_width: int,
    roi_height: int,
):
    """验证 AC-7：配置文件加载生效、多 ROI 尺寸自适应不越界，以及多机多周期状态严格隔离。"""
    # 写入自定义位移过滤配置并验证 load_config 与 load_displacement_filter_config 同步生效。
    document = {
        "application": {
            "database_path": "database.sqlite3",
            "evidence_directory": "evidence",
        },
        "camera": {
            "mvs_development_directory": "mvs",
            "displacement_filter": {
                "enabled": True,
                "min_shift_px": 140,
                "min_match_score": 0.6,
                "min_landmark_std": 9.5,
                "downsample_factor": 4,
                "landmark_left_ratio": 0.08,
                "landmark_right_margin_ratio": 0.22,
                "landmark_vertical_margin_ratio": 0.1,
            },
        },
    }
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(document, allow_unicode=True, sort_keys=False), encoding="utf-8")

    app_config = load_config(tmp_path)
    loaded_filter_config = load_displacement_filter_config(config_path)
    assert app_config.displacement_filter == loaded_filter_config
    assert loaded_filter_config.min_shift_px == 140
    assert loaded_filter_config.min_match_score == 0.6

    # 验证不同 ROI 尺寸下路标框计算不越界且图像评估正常完成。
    left, top, right, bottom = compute_landmark_bounds(roi_width, roi_height, loaded_filter_config)
    assert 0 <= left < right <= roi_width
    assert 0 <= top < bottom <= roi_height
    synthetic_roi = np.random.default_rng(7).integers(0, 255, size=(roi_height, roi_width), dtype=np.uint8)
    roi_filter = CycleDisplacementFilter(loaded_filter_config)
    eval_result = roi_filter.evaluate_frame(synthetic_roi, cycle_id="c-roi", frame_id="f-roi")
    assert eval_result.decision == DECISION_KEEP_FIRST

    # 验证修改 min_shift_px=140 后，120px 位移由默认放行变为丢弃。
    strict_recognizer = create_test_recognizer(loaded_filter_config)
    frame_a = strict_recognizer.create_cycle_frame(
        "cycle-strict",
        "cap-s",
        "CAM-01",
        create_camera_frame(create_belt_roi_image("BELT20260414A", text_x=200), 1),
    )
    frame_b = strict_recognizer.create_cycle_frame(
        "cycle-strict",
        "cap-s",
        "CAM-01",
        create_camera_frame(create_belt_roi_image("BELT20260414A", text_x=320), 2),
    )
    assert strict_recognizer._filter_frame_for_ocr(frame_a, frame_index=1) is not None
    assert strict_recognizer._filter_frame_for_ocr(frame_b, frame_index=2) is None

    # 验证多台机器并发周期的状态按 (camera_serial, cycle_id) 严格隔离。
    shared_recognizer = create_test_recognizer()
    machine1_first = shared_recognizer.create_cycle_frame(
        "shared-cycle",
        "cap-m1",
        "CAM-M1",
        create_camera_frame(create_belt_roi_image("BELT20260414A", text_x=200), 1, camera_serial="CAM-M1"),
    )
    machine2_first = shared_recognizer.create_cycle_frame(
        "shared-cycle",
        "cap-m2",
        "CAM-M2",
        create_camera_frame(create_belt_roi_image("BELT20260414A", text_x=400), 1, camera_serial="CAM-M2"),
    )
    machine1_second = shared_recognizer.create_cycle_frame(
        "shared-cycle",
        "cap-m1",
        "CAM-M1",
        create_camera_frame(create_belt_roi_image("BELT20260414A", text_x=220), 2, camera_serial="CAM-M1"),
    )
    assert shared_recognizer._filter_frame_for_ocr(machine1_first, frame_index=1) is not None
    assert shared_recognizer._filter_frame_for_ocr(machine2_first, frame_index=1) is not None
    assert shared_recognizer._filter_frame_for_ocr(machine1_second, frame_index=2) is None


@pytest.mark.parametrize(
    ("invalid_overrides", "expected_message"),
    [
        ({"enabled": "yes"}, "displacement_filter.enabled 必须是布尔值"),
        ({"downsample_factor": 0}, "displacement_filter.downsample_factor 必须是正整数"),
        ({"min_shift_px": 0}, "displacement_filter.min_shift_px 必须大于零"),
        ({"min_match_score": 1.2}, "displacement_filter.min_match_score 必须在 \\(0, 1\\] 范围内"),
        ({"min_landmark_std": -1.0}, "displacement_filter.min_landmark_std 不能小于零"),
        ({"landmark_left_ratio": 0.8, "landmark_right_margin_ratio": 0.3}, "左右留白比例之和必须小于 1"),
        ({"landmark_vertical_margin_ratio": 0.5}, "landmark_vertical_margin_ratio 必须在 \\[0, 0.5\\) 范围内"),
    ],
)
def test_ac7_invalid_displacement_filter_config_raises_value_error(
    invalid_overrides: dict,
    expected_message: str,
):
    """验证 AC-7：位移过滤配置包含非法参数时拒绝通过校验。"""
    base_config = AppConfig(
        database_path=Path("database.sqlite3"),
        evidence_directory=Path("evidence"),
        mvs_development_directory=Path("mvs"),
        displacement_filter=replace(DisplacementFilterConfig(), **invalid_overrides),
    )
    with pytest.raises(ValueError, match=expected_message):
        base_config.validate()


@pytest.mark.asyncio
async def test_ac8_offline_acceleration_sequence_replays_24_frames_covering_four_text_groups():
    """验证 AC-8：慢速起步到加速的完整图像序列过滤重复帧，满 24 张合格帧停拍并覆盖四类文字组。"""
    recognizer = create_test_recognizer()
    memory_budget = FrameMemoryBudget(128 * 1024 * 1024)
    worker = FrameScreeningWorker(
        recognizer=recognizer,
        machine_id="1",
        worker_count=1,
        queue_capacity=256,
        memory_budget=memory_budget,
    )

    # 构造皮带一圈的四类文字组（>8位、8位、3位、2位），每组模拟慢速起步小位移重复帧与加速推进帧。
    text_groups = [
        ("BELT20260414LONG", [120, 136, 152, 232, 260, 344, 372, 460, 572, 684, 796]),
        ("1234567A", [120, 140, 232, 252, 348, 464, 580, 696, 812]),
        ("680", [140, 160, 256, 372, 488, 604, 720, 1020]),
        ("42", [160, 180, 276, 392, 508, 624, 740, 1030]),
    ]
    sequence_records: list[tuple[str, int, CameraFrame]] = []
    frame_number = 0
    for group_index, (group_text, x_positions) in enumerate(text_groups):
        for pos_x in x_positions:
            frame_number += 1
            image = create_belt_roi_image(
                group_text,
                text_x=pos_x,
                stretch_ratio=1.01,
                brightness_offset=4,
                seed=100 + group_index,
            )
            sequence_records.append((
                group_text,
                pos_x,
                create_camera_frame(image, frame_number=frame_number),
            ))

    # 通过后台初筛线程回放序列，并在达到 24 张合格帧时触发停拍标志。
    stop_triggered = False

    def on_qualified_limit() -> None:
        nonlocal stop_triggered
        stop_triggered = True

    cycle = Cycle(
        cycle_id="cycle-ac8",
        machine_id="1",
        camera_serial="CAM-01",
        frequency_meter_serial="FREQ-01",
        capture_id="cap-ac8",
        start_time="2026-11-14T00:00:00+00:00",
        capture_start_time=1.0,
    )
    context = worker.begin_cycle(
        cycle,
        on_failure=lambda error: None,
        on_qualified_limit=on_qualified_limit,
        qualified_frame_count=24,
    )

    try:
        for index, (_, _, camera_frame) in enumerate(sequence_records, start=1):
            worker.submit_frame(context, camera_frame, index)
        context.finish_capture()
        _, qualified_roi_frames, stats = await context.wait_finished()
        selection = recognizer.select_and_enhance_frames(qualified_roi_frames, stats, 24)
    finally:
        worker.release_context(context)
        worker.close()

    # 验证起步慢速重复帧被过滤、触发 24 张满额停拍，且最终保留 24 张合格帧。
    assert stop_triggered is True
    assert stats.raw_frame_count == len(sequence_records)
    assert stats.displacement_remaining_count < stats.edge_remaining_count
    assert len(selection) == 24

    # 验证保留的 24 张合格帧在同一文字组内稳步向右推进，并完整覆盖四类文字组。
    retained_indices = [int(frame.frame_id.split("-")[-1]) - 1 for frame in selection]
    retained_groups: dict[str, list[int]] = {}
    for record_index in retained_indices:
        group_text, pos_x, _ = sequence_records[record_index]
        retained_groups.setdefault(group_text, []).append(pos_x)

    assert set(retained_groups) == {"BELT20260414LONG", "1234567A", "680", "42"}
    for group_text, positions in retained_groups.items():
        assert positions == sorted(positions), f"{group_text} 文字位置未按采集顺序向右推进"
        for prev_x, next_x in zip(positions, positions[1:]):
            assert next_x - prev_x >= 90, f"{group_text} 相邻合格帧位移不足：{prev_x} -> {next_x}"
