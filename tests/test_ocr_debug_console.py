"""验证默认控制台按真实执行顺序显示诊断结果。"""

import sys

import pytest

from ocr_debug import debug_ocr_image as debug
from src.ocr_pipeline.config import GammaStep, GrayscaleStep, PreprocessConfig
from src.ocr_pipeline.image_filters import NoTextFilterResult

# 复用真实周期引擎和模拟模型，控制台测试不维护另一套推理流程。
from test_ocr_debug_cycle_orientation import (
    create_classification,
    debug_cycle,
    read_result,
    write_inputs,
)


def assert_messages_in_order(console, messages):
    """逐项检查指定消息在控制台中的先后顺序。"""
    previous_position = -1
    for message in messages:
        message_position = console.find(message, previous_position + 1)
        assert message_position > previous_position, message
        previous_position = message_position


def test_default_console_follows_actual_cycle_order(debug_cycle, capsys, monkeypatch):
    """默认模式显示完整阶段，并将共享分类结果放在识别前。"""
    write_inputs(debug_cycle.input_directory, 2)
    debug_cycle.models.classification_batches = [[create_classification(180)] * 2]
    recognition_predict = debug_cycle.engine.backend._recognition.predict

    def verify_orientation_log_before_recognition(**arguments):
        log = (debug_cycle.output_directory / "debug.log").read_text(
            encoding="utf-8"
        )
        assert "结果：确定本周期方向为180°" in log
        assert "【正式组·REC第1批】" not in log
        return recognition_predict(**arguments)

    monkeypatch.setattr(
        debug_cycle.engine.backend._recognition,
        "predict",
        verify_orientation_log_before_recognition,
    )
    summary = debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    captured = capsys.readouterr()
    console = captured.err

    # 两张图片先完成准备，再执行一次正式组周期。
    assert_messages_in_order(console, [
        "【图片001】",
        "01 读取图片",
        "02 ROI裁剪",
        "03 无字帧过滤",
        "04 边缘文字过滤",
        "05 图像增强",
        "06 模型输入",
        "【图片002】",
        "【正式组·DET第1批】",
        "【正式组·CLS第1轮】",
        "180°",
        "置信度0.990",
        "【正式组·REC第1批】",
        "BELT001",
        "【图片001·后处理】",
        "【图片001·结果保存】",
    ])
    assert "输入图片：2张" in console
    assert "疑似文字连通域8个" in console
    assert "左侧0个，右侧0个" in console
    assert "可靠性阈值：0.90" in console
    assert "CLS调用：1次" in console
    assert "DET耗时" in console and "REC调用耗时" in console
    assert "result.json" in console and "summary.json" in console
    assert "debug.log" in console
    assert "'raw_lines':" not in console and '"images": [' not in console
    assert captured.out == ""
    assert summary["success"] == 2
    assert len(debug_cycle.models.classification_calls) == 1
    assert read_result(debug_cycle.output_directory, 1)["steps"][0][
        "elapsed_ms"
    ] > 0


def test_folder_batches_share_one_classification_log(debug_cycle, capsys):
    """多批次只展示本周期一次分类，不重复执行模型。"""
    write_inputs(debug_cycle.input_directory, 24)
    debug_cycle.models.classification_batches = [[create_classification(0)] * 2]
    summary = debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    console = capsys.readouterr().err

    assert_messages_in_order(console, [
        "【图片024】",
        "【正式组·DET第1批】",
        "【正式组·DET第2批】",
        "【正式组·DET第3批】",
        "【正式组·CLS第1轮】",
        "【正式组·REC第1批】",
        "【正式组·REC第2批】",
        "【正式组·REC第3批】",
    ])
    assert console.count("【正式组·CLS第1轮】") == 1
    assert summary["formal_detection_batch_count"] == 3
    assert summary["formal_recognition_call_count"] == 3
    assert len(debug_cycle.models.detection_calls) == 3
    assert len(debug_cycle.models.recognition_calls) == 3
    assert len(debug_cycle.models.classification_calls) == 1


@pytest.mark.parametrize("enabled", [False, True])
def test_console_only_reports_enabled_enhancement_steps(debug_cycle, capsys, enabled):
    """停用的预处理步骤没有伪造完成日志或阶段文件。"""
    write_inputs(debug_cycle.input_directory, 2)
    debug_cycle.models.classification_batches = [[create_classification(0)] * 2]
    preprocessing = PreprocessConfig(
        enabled=enabled,
        steps=[GrayscaleStep(enabled=False), GammaStep(gamma=1.1)],
    )
    debug_cycle.engine.config.preprocess = preprocessing
    debug_cycle.engine.preprocessor.config = preprocessing
    debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    console = capsys.readouterr().err
    step_names = [
        step["name"]
        for step in read_result(debug_cycle.output_directory, 1)["steps"]
    ]
    assert "grayscale" not in step_names
    assert ("gamma" in step_names) is enabled
    assert "灰度化：完成" not in console
    if enabled:
        assert "Gamma校正：完成" in console
    else:
        assert "未启用" in console
        assert "Gamma校正：完成" not in console


@pytest.mark.parametrize(
    "first_scores, supplemental_scores, expected_sizes",
    [
        ([0.99, 0.5], [0.99], [2, 1]),
        ([0.5, 0.5], [0.99, 0.99], [2, 2]),
    ],
)
def test_console_explains_supplemental_classification(
    debug_cycle, capsys, first_scores, supplemental_scores, expected_sizes
):
    """补判显示真实候选、阈值和原因，并且最多执行一轮。"""
    write_inputs(debug_cycle.input_directory, 4)
    debug_cycle.models.classification_batches = [
        [create_classification(180, score) for score in first_scores],
        [create_classification(180, score) for score in supplemental_scores],
    ]
    debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    console = capsys.readouterr().err
    assert_messages_in_order(console, [
        "【正式组·CLS第1轮】",
        "不可靠",
        "【正式组·CLS第2轮",
        "180°",
        "CLS调用：2次",
        "【正式组·REC第1批】",
    ])
    assert "触发补充CLS：" in console and "可靠" in console
    assert [
        len(call[0]) for call in debug_cycle.models.classification_calls
    ] == expected_sizes


@pytest.mark.parametrize("scenario", ["single_box", "no_boxes", "conflict"])
def test_console_unknown_orientation_skips_recognition(debug_cycle, capsys, scenario):
    """无框、单框不足和可靠冲突均明确复核，不伪装成执行故障。"""
    image_count = 1 if scenario == "single_box" else 2
    write_inputs(debug_cycle.input_directory, image_count)
    if scenario == "no_boxes":
        debug_cycle.models.polygons = {1: [], 2: []}
    debug_cycle.models.classification_batches = [[
        create_classification(0), create_classification(180)
    ]]
    summary = debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    console = capsys.readouterr().err

    assert "结果：无法确定文字方向。" in console
    assert "REC已跳过" in console
    assert "【正式组·REC第" not in console
    assert "OCR执行失败" not in console
    if scenario == "no_boxes":
        assert "未检测到文字" in console
    assert summary["failed"] == 0
    assert summary["review_required"] == image_count
    assert debug_cycle.models.recognition_calls == []
    assert read_result(debug_cycle.output_directory, 1)["ocr"]["raw_lines"] == []


def test_console_model_failure_is_not_orientation_review(debug_cycle, capsys):
    """真实模型异常显示执行失败，不输出方向未知复核结果。"""
    write_inputs(debug_cycle.input_directory, 2)
    debug_cycle.models.classification_batches = [RuntimeError("模拟CLS推理异常")]
    summary = debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    console = capsys.readouterr().err
    assert "OCR执行失败" in console
    assert "模拟CLS推理异常" in console
    assert "结果：无法确定文字方向。" not in console
    assert "【正式组·REC第" not in console
    assert summary["failed"] == 2 and summary["review_required"] == 0


def test_console_groups_and_postprocessed_results_are_distinct(
    debug_cycle, monkeypatch, capsys
):
    """正式组与仅调试组独立展示，原始文字与过滤结果明确区分。"""
    write_inputs(debug_cycle.input_directory, 4)
    debug_cycle.models.classification_batches = [
        [create_classification(0)] * 2,
        [create_classification(180)] * 2,
    ]
    debug_cycle.engine.config.filters.min_confidence = 0.99
    monkeypatch.setattr(
        debug,
        "analyze_no_text_frame",
        lambda image: NoTextFilterResult(bool(image[0, 0, 0] % 2), 8, 5, [], None),
    )
    summary = debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    console = capsys.readouterr().err

    assert_messages_in_order(console, [
        "【正式组·DET第1批】",
        "【正式组·CLS第1轮】",
        "【正式组·REC第1批】",
        "BELT002",
        "【图片002·后处理】",
        "有效文字：0条",
        "【仅调试组·DET第1批】",
        "【仅调试组·CLS第1轮】",
        "【仅调试组·REC第1批】",
        "BELT001",
    ])
    assert "正式生产不会送入OCR" in console
    assert "仅调试组" in console
    assert summary["formal_qualified_count"] == summary["diagnostic_image_count"] == 2
    result = read_result(debug_cycle.output_directory, 2)
    assert result["ocr"]["raw_lines"][0]["text"] == "BELT002"
    assert result["ocr"]["lines"] == []


@pytest.mark.parametrize("failed_count", [0, 1])
def test_main_preserves_exit_status_without_printing_summary(
    monkeypatch, capsys, failed_count
):
    """命令行保留退出状态和参数，末尾不再打印整份汇总JSON。"""
    calls = []

    def record_debug_run(input_path, *, verbose):
        calls.append((input_path, verbose))
        return {"failed": failed_count, "images": [{"text": "JSON_SENTINEL"}]}

    monkeypatch.setattr(debug, "run_debug", record_debug_run)
    monkeypatch.setattr(
        sys,
        "argv",
        ["debug_ocr_image.py", "--input", "example.bmp", "--verbose"],
    )
    assert debug.main() == (1 if failed_count else 0)
    assert calls == [("example.bmp", True)]
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_model_initialization_failure_is_logged_and_reraised(
    tmp_path, monkeypatch, capsys
):
    """引擎加载失败记录真实故障并释放日志处理器。"""
    input_directory = tmp_path / "input"
    input_directory.mkdir()
    output_directory = tmp_path / "output"
    write_inputs(input_directory, 1)

    def fail_engine_creation():
        raise RuntimeError("模拟模型加载失败")

    monkeypatch.setattr(debug, "create_engine", fail_engine_creation)
    with pytest.raises(RuntimeError, match="模拟模型加载失败"):
        debug.run_debug(input_directory, output_directory)

    console = capsys.readouterr().err
    log = (output_directory / "debug.log").read_text(encoding="utf-8")
    assert "OCR引擎初始化失败" in console and "模拟模型加载失败" in console
    assert "OCR引擎初始化失败" in log and "模拟模型加载失败" in log
    assert "结果：无法确定文字方向。" not in console
    assert "【正式组·DET第" not in console
    assert not debug.logger.handlers
