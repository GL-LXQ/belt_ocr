"""使用可推进时钟核对阶段边界和调试摘要。"""

import json

import numpy as np
import pytest

from ocr_debug import debug_ocr_image as debug
from src.ocr_pipeline.backends import paddle_ocr_backend as backend_module
from src.ocr_pipeline.image_filters import NoTextFilterResult
from test_ocr_debug_cycle_orientation import (
    create_classification,
    debug_cycle,
    read_result,
    write_inputs,
)
from test_two_stage_detection import create_backend, create_polygon


def test_elapsed_boundaries_include_callbacks_and_later_first_detection(
    create_backend, monkeypatch,
):
    """多裁剪、多批次计时包含写盘和方向旋转，连续时间保留后续首次检测。"""
    backend, detection, orientation, recognition, _ = create_backend(image_batch_size=2)
    clock = {"seconds": 0.0}
    events = []
    first_return_times = []
    final_ready_times = []
    recognition_start_times = []
    monkeypatch.setattr(backend_module, "perf_counter", lambda: clock["seconds"])

    # 为首次检测提供两个相隔较远的框，每张裁剪图返回一个框。
    def detect(**arguments):
        clock["seconds"] += 10
        polygons = (
            [create_polygon(10, 30), create_polygon(400, 420)]
            if detection.predict.call_count in (1, 6)
            else [create_polygon(5, 25)]
        )
        return [{"dt_polys": polygons} for image in arguments["input"]]

    plan_crops = backend._plan_detection_crops
    crop_polygon = backend._crop_polygon
    rotate_image = backend_module.cv2.rotate

    # 模拟聚合、最终文字裁剪和方向旋转各自的耗时。
    def plan_with_delay(polygons, width):
        clock["seconds"] += 3
        return plan_crops(polygons, width)

    def crop_with_delay(image, polygon):
        clock["seconds"] += 4
        final_ready_times.append(clock["seconds"])
        return crop_polygon(image, polygon)

    def rotate_with_delay(image, rotation):
        clock["seconds"] += 23
        return rotate_image(image, rotation)

    def classify(**arguments):
        clock["seconds"] += 13
        return [create_classification(180) for image in arguments["input"]]

    def recognize(**arguments):
        recognition_start_times.append(clock["seconds"])
        clock["seconds"] += 29
        return [
            {"rec_text": "BELT123", "rec_score": 0.99}
            for image in arguments["input"]
        ]

    # 在诊断回调中模拟保存耗时，并记录模型结果交付时刻。
    def collect(event):
        events.append(event)
        if event["stage"] == "detection_pass" and event["pass_name"] == "first":
            first_return_times.append(clock["seconds"])
        clock["seconds"] += {
            "detection_pass_input": 1,
            "detection_pass": 2,
            "detection_final": 5,
            "detection": 7,
            "classification_input": 11,
            "classification": 17,
            "orientation": 19,
        }.get(event["stage"], 0)

    detection.predict.side_effect = detect
    orientation.predict.side_effect = classify
    recognition.predict.side_effect = recognize
    monkeypatch.setattr(backend, "_plan_detection_crops", plan_with_delay)
    monkeypatch.setattr(backend, "_crop_polygon", crop_with_delay)
    monkeypatch.setattr(backend_module.cv2, "rotate", rotate_with_delay)
    backend.predict_cycle(
        [np.zeros((60, 600, 3), dtype=np.uint8) for image_index in range(3)],
        diagnostic_callback=collect,
    )

    # 两个批次的终点取最后一次文字裁剪完成，不包含末图最终诊断保存。
    batches = [event for event in events if event["stage"] == "detection"]
    assert [event["image_count"] for event in batches] == [2, 1]
    assert [event["timing"]["intermediate_elapsed_ms"] for event in batches] == [
        81000, 39000,
    ]
    assert [event["timing"]["first_detection_elapsed_ms"] for event in batches] == [
        10000, 10000,
    ]
    assert [event["timing"]["second_detection_elapsed_ms"] for event in batches] == [
        40000, 20000,
    ]
    assert batches[0]["timing"]["intermediate_elapsed_ms"] == (
        final_ready_times[3] - first_return_times[0]
    ) * 1000

    # 周期连续时间直接使用首个返回和首个模型开始的时间差。
    timing = events[-1]
    assert timing["stage"] == "cycle_timing"
    assert timing["intermediate_elapsed_ms"] == 120000
    assert timing["detection_to_recognition_elapsed_ms"] == 164000
    assert timing["detection_to_recognition_elapsed_ms"] == (
        recognition_start_times[0] - final_ready_times[-1]
    ) * 1000
    assert timing["first_detection_to_recognition_elapsed_ms"] == (
        recognition_start_times[0] - first_return_times[0]
    ) * 1000
    assert timing["first_detection_to_recognition_elapsed_ms"] > 120000 + 13000
    assert timing["recognition_elapsed_ms"] == 58000


@pytest.mark.parametrize("image_count", [2, 3])
@pytest.mark.parametrize("verbose", [False, True])
def test_two_stage_console_counts_and_json(debug_cycle, capsys, image_count, verbose):
    """核对不足整批时的摘要、INFO 分层和 JSON 耗时来源。"""
    write_inputs(debug_cycle.input_directory, image_count)
    debug_cycle.engine.backend._image_batch_size = 2
    debug_cycle.engine.config.ocr.image_batch_size = 2
    debug_cycle.models.classification_batches = [[create_classification(0)] * 2]
    summary = debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
        two_stage_det_enabled=True,
        verbose=verbose,
    )
    console = capsys.readouterr().err
    log = (debug_cycle.output_directory / "debug.log").read_text(encoding="utf-8")
    assert "正式组" not in console
    batch_count = (image_count + 1) // 2
    assert f"第{batch_count}/{batch_count}批｜" in console
    assert log.count("X轴聚合：生成") == batch_count
    for image_index in range(1, image_count + 1):
        assert log.count(
            f"图片{image_index:03d}：首次1框 → 裁剪1张 → 最终1框"
        ) == 1
    assert ("原始检测框坐标" in console) is verbose
    assert ("置信度0.990" in console) is verbose
    assert ("原始文字1" in console) is verbose
    assert "图片001（001.bmp）｜1条｜1组｜BELT001" in console

    # 周期时间保存在汇总中，逐图只保留原有批次归属及每裁剪调用时间。
    saved = json.loads(
        (debug_cycle.output_directory / "summary.json").read_text(encoding="utf-8")
    )
    assert saved == summary
    cycle = summary["cycles"][0]
    batches = [
        record for record in summary["batches"] if record["stage"] == "detection"
    ]
    assert cycle["intermediate_elapsed_ms"] == pytest.approx(
        sum(record["intermediate_elapsed_ms"] for record in batches)
    )
    assert sum(record["crop_count"] for record in batches) == image_count
    assert (
        f"第一次：{image_count}张，{batch_count}次调用，{image_count}框，"
        f'{sum(record["first_detection_elapsed_ms"] for record in batches):.0f}ms'
    ) in console

    # 详细日志保留原始计时口径，控制台只显示整数毫秒。
    assert "起点：第一次DET检测框解析完成" in log
    assert "终点：第二次DET最终文字裁剪完成" in log
    assert "包含：X轴聚合、裁剪、第二次DET及区间内诊断保存" in log
    for field_name, label in (
        ("intermediate_elapsed_ms", "首次DET框解析完成 → 最终文字裁剪完成（各批累计）"),
        ("detection_to_recognition_elapsed_ms", "全部文字裁剪完成 → 首次REC模型调用"),
        ("first_detection_to_recognition_elapsed_ms", "周期首批DET框解析完成 → 首次REC模型调用"),
    ):
        assert f"{label}：{cycle[field_name]:.3f}ms" in log
    for batch in batches:
        assert f'中间处理耗时：{batch["intermediate_elapsed_ms"]:.3f}ms' in log
        assert (
            f'首次{batch["first_box_count"]}框 '
            f'{batch["first_detection_elapsed_ms"]:.0f}ms'
        ) in console
        assert (
            f'二次{batch["region_count"]}框 '
            f'{batch["second_detection_elapsed_ms"]:.0f}ms'
        ) in console
    assert f'OCR耗时{cycle["elapsed_ms"]:.0f}ms' in console
    assert ("中间处理耗时" in console) is verbose
    assert "第一次DET返回 →" not in console and "全部DET就绪 →" not in console

    # 逐图文件继续保留共享 DET 批次和裁剪调用耗时。
    for image_index in range(1, image_count + 1):
        result = read_result(debug_cycle.output_directory, image_index)["ocr"]
        batch = batches[result["detection_batch_number"] - 1]
        assert result["two_stage_det"]["first"]["elapsed_ms"] == batch[
            "first_detection_elapsed_ms"
        ]
        assert "first_detection_to_recognition_elapsed_ms" not in result
    log = (debug_cycle.output_directory / "debug.log").read_text(encoding="utf-8")
    assert "原始检测框坐标" in log and "裁剪区域" in log
    assert "原始文字1" in log and "已保存 cls/input_01.png" in log


@pytest.mark.parametrize(
    "scenario", ["fallback", "empty_second", "conflict", "failure"],
)
def test_two_stage_console_boundaries(debug_cycle, monkeypatch, capsys, scenario):
    """零框、方向冲突和第二次检测失败保留已完成统计。"""
    write_inputs(debug_cycle.input_directory, 2)
    original_detect = debug_cycle.models.detect
    call_count = 0

    def detect(**arguments):
        nonlocal call_count
        call_count += 1
        if scenario == "fallback" and call_count == 1:
            return [{"dt_polys": []}] * 2
        if scenario == "empty_second" and call_count > 1:
            return [{"dt_polys": []}]
        if scenario == "failure" and call_count == 3:
            raise RuntimeError("第二张裁剪图检测失败")
        return original_detect(**arguments)

    monkeypatch.setattr(debug_cycle.engine.backend._detection, "predict", detect)
    debug_cycle.models.classification_batches = [[
        create_classification(0),
        create_classification(180 if scenario == "conflict" else 0),
    ]]
    summary = debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
        two_stage_det_enabled=True,
    )
    console = capsys.readouterr().err
    log = (debug_cycle.output_directory / "debug.log").read_text(encoding="utf-8")
    cycle = summary["cycles"][0]
    if scenario == "fallback":
        assert log.count("首次0框 → 完整图兜底 → 最终1框") == 2
        assert "裁剪2→2（去重0）" in console
        assert cycle["recognition_started"] is True
    else:
        assert "未进入 REC" in console
        assert "全部文字裁剪完成 → 首次REC模型调用：未进入 REC" in log
        assert "周期首批DET框解析完成 → 首次REC模型调用：未进入 REC" in log
        assert cycle["detection_to_recognition_elapsed_ms"] is None
        assert cycle["first_detection_to_recognition_elapsed_ms"] is None
        assert not debug_cycle.models.recognition_calls
    if scenario == "empty_second":
        assert console.count("｜第二次 DET 未检测到文字") == 2
        assert summary["deduplication_skipped_count"] == 0
        assert summary["text_result_count"] == 0
    if scenario == "conflict":
        assert "可靠方向发生冲突" in console
    if scenario == "failure":
        assert "失败位置：第二次 DET" in console
        assert "首次1框 → 裁剪1张 → 最终1框（本批未完成）" in log
        assert cycle["detection_calls"][-1]["status"] == "failed"
        assert cycle["intermediate_elapsed_ms"] == 0
        assert read_result(debug_cycle.output_directory, 1)["ocr"]["detection_regions"]


@pytest.mark.parametrize("failed_stage", ["first", "classification", "recognition"])
def test_failure_keeps_real_recognition_boundary(
    debug_cycle, monkeypatch, failed_stage,
):
    """REC 调用失败仍保留开始时间，上游失败则不产生终点。"""
    write_inputs(debug_cycle.input_directory, 2)
    debug_cycle.models.classification_batches = [[create_classification(0)] * 2]
    failed_model = {
        "first": debug_cycle.engine.backend._detection,
        "classification": debug_cycle.engine.backend._orientation,
        "recognition": debug_cycle.engine.backend._recognition,
    }[failed_stage]

    def fail(**arguments):
        raise RuntimeError("模型执行失败")

    monkeypatch.setattr(failed_model, "predict", fail)
    summary = debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
        two_stage_det_enabled=True,
    )
    cycle = summary["cycles"][0]
    assert summary["failed"] == 2
    assert cycle["failure_stage"] == {
        "first": "第一次 DET",
        "classification": "CLS",
        "recognition": "REC",
    }[failed_stage]
    assert cycle["recognition_started"] is (failed_stage == "recognition")
    assert (cycle["detection_to_recognition_elapsed_ms"] is None) is (
        failed_stage != "recognition"
    )
    assert (cycle["first_detection_to_recognition_elapsed_ms"] is None) is (
        failed_stage != "recognition"
    )
    assert not any(record["stage"] == "recognition" for record in summary["batches"])


def test_two_stage_groups_keep_separate_timing_and_direction(debug_cycle, monkeypatch):
    """正式组成功、仅调试组方向冲突时各自保留批次及计时。"""
    write_inputs(debug_cycle.input_directory, 4)
    debug_cycle.models.classification_batches = [
        [create_classification(0)] * 2,
        [create_classification(0), create_classification(180)],
    ]
    monkeypatch.setattr(
        debug, "analyze_no_text_frame",
        lambda image: NoTextFilterResult(bool(image[0, 0, 0] % 2), 8, 5, [], None),
    )
    summary = debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
        two_stage_det_enabled=True,
    )
    formal, diagnostic = summary["cycles"]
    assert formal["image_indices"] == [2, 4]
    assert diagnostic["image_indices"] == [1, 3]
    assert formal["direction"] == 0
    assert diagnostic["direction"] is None
    assert formal["detection_to_recognition_elapsed_ms"] is not None
    assert diagnostic["detection_to_recognition_elapsed_ms"] is None
    for cycle in summary["cycles"]:
        batches = [
            record for record in summary["batches"]
            if record["kind"] == cycle["kind"] and record["stage"] == "detection"
        ]
        assert cycle["intermediate_elapsed_ms"] == sum(
            record["intermediate_elapsed_ms"] for record in batches
        )
        assert batches[0]["image_indices"] == cycle["image_indices"]


def test_empty_input_skips_model_loading(debug_cycle, monkeypatch, capsys):
    """空文件夹正常保存零数量汇总，不初始化模型。"""
    def reject_loading():
        pytest.fail("空输入不应加载模型")

    monkeypatch.setattr(debug, "create_engine", reject_loading)
    summary = debug.run_debug(
        debug_cycle.input_directory, debug_cycle.output_directory,
    )
    assert summary["total"] == summary["failed"] == 0
    assert summary["batches"] == summary["cycles"] == []
    assert "DET、CLS、REC均未执行" in capsys.readouterr().err


def test_preparation_failure_keeps_original_image_numbers(debug_cycle, capsys):
    """准备失败图片不占 DET 批次，摘要保留来源序号。"""
    write_inputs(debug_cycle.input_directory, 3)
    (debug_cycle.input_directory / "002.bmp").write_bytes(b"invalid image")
    debug_cycle.models.classification_batches = [[create_classification(0)] * 2]
    summary = debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
        two_stage_det_enabled=True,
    )
    console = capsys.readouterr().err
    assert summary["success"] == 2 and summary["failed"] == 1
    assert summary["cycles"][0]["image_indices"] == [1, 3]
    assert "保留：001、003｜跳过：无" in console
    assert "处理完成：2张" in console
    assert "待复核：0张｜执行失败：1张" in console
    assert "图片002：首次" not in console
    assert "读取图片：失败" in console


def test_multiple_crops_count_calls_once_per_source(debug_cycle, monkeypatch, capsys):
    """每个原图的多裁剪耗时只汇总一次，首次共享批次不重复累计。"""
    for image_index in (1, 2):
        debug.write_image(
            debug_cycle.input_directory / f"{image_index:03d}.bmp",
            np.full((100, 1000, 3), image_index, dtype=np.uint8),
        )

    def detect(**arguments):
        polygons = (
            [create_polygon(100, 130), create_polygon(600, 630)]
            if len(arguments["input"]) == 2 else [create_polygon(10, 30)]
        )
        return [{"dt_polys": polygons} for image in arguments["input"]]

    monkeypatch.setattr(debug_cycle.engine.backend._detection, "predict", detect)
    debug_cycle.models.classification_batches = [[create_classification(0)] * 2]
    summary = debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
        two_stage_det_enabled=True,
    )
    console = capsys.readouterr().err
    assert "裁剪4→4（去重0）" in console
    assert "保留：001/区域1、001/区域2、002/区域1、002/区域2｜跳过：无" in console
    batch = summary["batches"][0]
    calls = summary["cycles"][0]["detection_calls"]
    assert batch["crop_count"] == batch["first_box_count"] == batch["region_count"] == 4
    assert len(calls) == 5
    assert batch["first_detection_elapsed_ms"] == calls[0]["elapsed_ms"]
    assert batch["second_detection_elapsed_ms"] == pytest.approx(
        sum(call["elapsed_ms"] for call in calls[1:])
    )
    assert batch["second_detection_elapsed_ms"] == pytest.approx(sum(
        read_result(debug_cycle.output_directory, image_index)["ocr"]["two_stage_det"][
            "second"
        ]["elapsed_ms"]
        for image_index in (1, 2)
    ))
