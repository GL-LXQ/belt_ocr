"""验证默认控制台按真实执行顺序显示诊断结果。"""

import sys

import numpy as np
import pytest

from ocr_debug import debug_ocr_image as debug
from src.ocr_pipeline.config import GammaStep, GrayscaleStep, PreprocessConfig
from src.ocr_pipeline.image_filters import NoTextFilterResult

# 复用真实周期引擎和模拟模型，控制台测试不维护另一套推理流程。
from test_ocr_debug_cycle_orientation import (
    create_classification,
    create_polygon,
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
    classification_predict = debug_cycle.engine.backend._orientation.predict

    def verify_saved_inputs_before_classification(**arguments):
        # 模型开始推理前，检测图和实际分类输入图都已经保存。
        for identifier, image in enumerate(arguments["input"], start=1):
            directory = (
                debug_cycle.output_directory
                / f"image_{identifier:03d}_{identifier:03d}"
            )
            assert (directory / "det/det_result.png").is_file()
            saved_crop = debug.read_image(directory / "det/first_det_crops/crop_01.png")
            saved_input = debug.read_image(directory / "cls/input_01.png")
            np.testing.assert_array_equal(saved_crop, image)
            np.testing.assert_array_equal(saved_input, image)
        return classification_predict(**arguments)

    def verify_orientation_log_before_recognition(**arguments):
        log = (debug_cycle.output_directory / "debug.log").read_text(
            encoding="utf-8"
        )
        assert "结果：确定本周期方向为180°" in log
        assert "【REC第1批】" not in log
        return recognition_predict(**arguments)

    monkeypatch.setattr(
        debug_cycle.engine.backend._orientation,
        "predict",
        verify_saved_inputs_before_classification,
    )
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
    assert "正式组" not in console
    log = (debug_cycle.output_directory / "debug.log").read_text(encoding="utf-8")

    # 两张图片先完成准备，再执行一次正式组周期。
    assert_messages_in_order(console, [
        "【OCR调试启动】",
        "【图片准备】",
        "【正常OCR · DET】",
        "第1/1批｜2张｜DET",
        "【DET汇总】",
        "【CLS】方向180°｜可靠2/2｜1次",
        "【REC】",
        "【正常OCR · 结果】",
        "图片001（001.bmp）",
        "BELT001",
        "【正常周期汇总】",
        "【调试完成】",
    ])
    assert "图片：2张｜单次DET｜设备：CPU" in console
    assert "疑似文字连通域8个" in log
    assert "疑似文字连通域8个" not in console
    assert "左侧0个，右侧0个" in log
    assert "左侧0个，右侧0个" not in console
    assert "可靠性阈值：0.90" in log
    assert "可靠性阈值：0.90" not in console
    assert "处理完成：2张\n产生文字结果：2张\n去重跳过：0张" in console
    assert "待复核：0张｜执行失败：0张" in console
    assert log.count("DET裁剪图：已保存1张") == 2
    assert console.count("【CLS】") == 1
    for identifier in (1, 2):
        assert log.count(
            f"候选{identifier}：图片{identifier:03d}·框1，"
            "已保存 cls/input_01.png"
        ) == 1
    assert "result.json" in log and "summary.json" in console
    assert "已保存 cls/" not in console and "原始文字1" not in console
    assert "debug.log" in console
    assert "中间处理耗时" not in console
    assert "周期首批DET框解析完成" not in console
    assert "second_detection_elapsed_ms" not in summary["batches"][0]
    assert "'raw_lines':" not in console and '"images": [' not in console
    assert captured.out == ""
    assert summary["success"] == 2
    assert len(debug_cycle.models.classification_calls) == 1
    assert read_result(debug_cycle.output_directory, 1)["steps"][0][
        "elapsed_ms"
    ] > 0

    # 新增文件仅放在所属图片下，JSON 继续使用简单相对路径。
    assert not (debug_cycle.output_directory / "det").exists()
    assert not (debug_cycle.output_directory / "cls").exists()
    for identifier in (1, 2):
        result = read_result(debug_cycle.output_directory, identifier)
        assert result["ocr"]["detection_image"] == "det/det_result.png"
        assert result["ocr"]["det_crops"] == ["det/first_det_crops/crop_01.png"]
        assert result["ocr"]["cls_inputs"] == ["cls/input_01.png"]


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
    log = (debug_cycle.output_directory / "debug.log").read_text(encoding="utf-8")

    assert_messages_in_order(console, [
        "【图片准备】",
        "第1/3批｜8张｜DET",
        "第2/3批｜8张｜DET",
        "第3/3批｜8张｜DET",
        "【CLS】",
        "【REC】",
        "第1/3批｜输入8框",
        "第2/3批｜输入8框",
        "第3/3批｜输入8框",
    ])
    assert console.count("【CLS】") == 1
    assert summary["formal_detection_batch_count"] == 3
    assert summary["formal_recognition_call_count"] == 3
    assert len(debug_cycle.models.detection_calls) == 3
    assert len(debug_cycle.models.recognition_calls) == 3
    assert len(debug_cycle.models.classification_calls) == 1

    # 未选为分类候选的图片只保存 DET 裁剪图。
    for identifier in range(1, 25):
        result = read_result(debug_cycle.output_directory, identifier)
        assert result["ocr"]["det_crops"] == ["det/first_det_crops/crop_01.png"]
        assert result["ocr"]["cls_inputs"] == (
            ["cls/input_01.png"] if identifier <= 2 else []
        )
        if identifier > 2:
            directory = (
                debug_cycle.output_directory
                / f"image_{identifier:03d}_{identifier:03d}"
            )
            assert not (directory / "cls").exists()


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
    log = (debug_cycle.output_directory / "debug.log").read_text(encoding="utf-8")
    step_names = [
        step["name"]
        for step in read_result(debug_cycle.output_directory, 1)["steps"]
    ]
    assert "grayscale" not in step_names
    assert ("gamma" in step_names) is enabled
    assert "灰度化：完成" not in console
    if enabled:
        assert "Gamma校正：完成" in log
    else:
        assert "未启用" in log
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
    log = (debug_cycle.output_directory / "debug.log").read_text(encoding="utf-8")
    assert_messages_in_order(log, [
        "【CLS第1轮】",
        "不可靠",
        "【CLS第2轮",
        "180°",
        "CLS调用：2次",
        "【REC第1批】",
    ])
    assert "触发补充CLS：" in log
    assert f"【CLS】方向180°｜可靠2/{sum(expected_sizes)}｜2次" in console
    assert [
        len(call[0]) for call in debug_cycle.models.classification_calls
    ] == expected_sizes

    # 两轮各展示一次输入及保存文件，按来源图片分别编号。
    selected_count = sum(expected_sizes)
    assert console.count("【CLS】") == 1
    assert log.count("【CLS第1轮】") == log.count("【CLS第2轮】") == 1
    assert log.count("已保存 cls/input_01.png") == selected_count
    for identifier in range(1, 5):
        result = read_result(debug_cycle.output_directory, identifier)
        assert result["ocr"]["cls_inputs"] == (
            ["cls/input_01.png"] if identifier <= selected_count else []
        )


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
    log = (debug_cycle.output_directory / "debug.log").read_text(encoding="utf-8")

    assert "【CLS】待复核" in console
    assert "REC已跳过" in console
    assert "【REC】" not in console
    assert "OCR执行失败" not in console
    if scenario == "no_boxes":
        assert "未检测到文字" in console
    assert summary["failed"] == 0
    assert summary["review_required"] == image_count
    assert debug_cycle.models.recognition_calls == []
    assert read_result(debug_cycle.output_directory, 1)["ocr"]["raw_lines"] == []

    # 无框时仍有检测标注图，只有实际执行分类的场景保存输入图。
    for identifier in range(1, image_count + 1):
        result = read_result(debug_cycle.output_directory, identifier)
        directory = (
            debug_cycle.output_directory
            / f"image_{identifier:03d}_{identifier:03d}"
        )
        assert (directory / "det/det_result.png").is_file()
        assert result["ocr"]["det_crops"] == (
            [] if scenario == "no_boxes" else ["det/first_det_crops/crop_01.png"]
        )
        assert result["ocr"]["cls_inputs"] == (
            ["cls/input_01.png"] if scenario == "conflict" else []
        )
        if scenario != "conflict":
            assert not (directory / "cls").exists()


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
    log = (debug_cycle.output_directory / "debug.log").read_text(encoding="utf-8")
    assert "OCR执行失败" in console
    assert "模拟CLS推理异常" in console
    assert "结果：无法确定文字方向。" not in console
    assert "【REC第" not in console
    assert summary["failed"] == 2 and summary["review_required"] == 0

    # CLS 抛出异常后，模型收到的输入仍与已经保存的图片完全一致。
    assert console.count("【CLS】执行失败") == 1
    assert log.count("已保存 cls/input_01.png") == 2
    submitted_images = debug_cycle.models.classification_calls[0][0]
    for identifier, image in enumerate(submitted_images, start=1):
        result = read_result(debug_cycle.output_directory, identifier)
        directory = (
            debug_cycle.output_directory
            / f"image_{identifier:03d}_{identifier:03d}"
        )
        assert result["ocr"]["det_crops"] == ["det/first_det_crops/crop_01.png"]
        assert result["ocr"]["cls_inputs"] == ["cls/input_01.png"]
        np.testing.assert_array_equal(
            debug.read_image(directory / "cls/input_01.png"), image
        )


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
    log = (debug_cycle.output_directory / "debug.log").read_text(encoding="utf-8")

    assert_messages_in_order(console, [
        "【正常OCR · DET】",
        "【CLS】",
        "【REC】",
        "图片002（002.bmp）｜识别后无有效文字",
        "【初筛淘汰图片 · 单独调试】",
        "输入2张：001、003",
        "CLS：方向180°",
        "REC：输入2框",
    ])
    assert "BELT002" in log and "BELT001" in log
    assert "图片初筛淘汰，单独执行调试OCR" in log
    assert "通过初筛：2张｜边缘淘汰：0张｜无字淘汰：2张" in console
    assert "边缘淘汰图片：" not in console
    assert "产生文字结果：0张" in console
    assert "正式组" not in console and "正式组" not in log
    assert summary["formal_qualified_count"] == summary["diagnostic_image_count"] == 2
    result = read_result(debug_cycle.output_directory, 2)
    assert result["ocr"]["raw_lines"][0]["text"] == "BELT002"
    assert result["ocr"]["lines"] == []

    # 两个组复用周期内部索引，保存时仍映射到正确的原图目录。
    selected_identifiers = (2, 4, 1, 3)
    submitted_images = [
        image
        for call in debug_cycle.models.classification_calls
        for image in call[0]
    ]
    for identifier, image in zip(selected_identifiers, submitted_images):
        directory = (
            debug_cycle.output_directory
            / f"image_{identifier:03d}_{identifier:03d}"
        )
        assert read_result(debug_cycle.output_directory, identifier)["ocr"][
            "cls_inputs"
        ] == ["cls/input_01.png"]
        np.testing.assert_array_equal(
            debug.read_image(directory / "cls/input_01.png"), image
        )


def test_multiple_regions_keep_original_pixels_and_supplemental_sequence(
    debug_cycle, monkeypatch, capsys
):
    """同图多个有效裁剪保留原始像素，补判继续编号且跳过未选框。"""
    write_inputs(debug_cycle.input_directory, 1)
    models = debug_cycle.models
    polygon = create_polygon() - np.array([0, 5], dtype=np.float32)
    models.polygons[1] = [
        polygon + np.array([0, region_index * 14], dtype=np.float32)
        for region_index in range(5)
    ]
    models.polygons[1].append(np.full((4, 2), [180, 90], dtype=np.float32))
    models.classification_batches = [
        [create_classification(180, 0.5)] * 2,
        [create_classification(180)] * 2,
    ]

    # 捕获后端实际生成的有效区域，核对保存内容时不重新裁剪。
    detected_regions = []
    detect_regions = debug_cycle.engine.backend._detect_regions

    def record_detected_regions(images, timing=None):
        regions = detect_regions(images, timing)
        detected_regions.extend(regions)
        return regions

    monkeypatch.setattr(
        debug_cycle.engine.backend, "_detect_regions", record_detected_regions
    )
    summary = debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    console = capsys.readouterr().err
    log = (debug_cycle.output_directory / "debug.log").read_text(encoding="utf-8")

    # 仅有效区域有裁剪文件，分类只保存实际提交的前四个区域。
    directory = debug_cycle.output_directory / "image_001_001"
    result = read_result(debug_cycle.output_directory, 1)
    assert result["ocr"]["det_crops"] == [
        f"det/first_det_crops/crop_{crop_number:02d}.png" for crop_number in range(1, 6)
    ]
    assert result["ocr"]["cls_inputs"] == [
        f"cls/input_{input_number:02d}.png" for input_number in range(1, 5)
    ]
    assert len(list((directory / "det/first_det_crops").glob("crop_*.png"))) == 5
    assert len(list((directory / "cls").glob("input_*.png"))) == 4
    for relative_path, region in zip(result["ocr"]["det_crops"], detected_regions):
        np.testing.assert_array_equal(
            debug.read_image(directory / relative_path), region.image
        )

    # CLS 保存原方向，REC 按原有方向判定统一旋转后识别。
    submitted_images = [
        image for call in models.classification_calls for image in call[0]
    ]
    for relative_path, image in zip(result["ocr"]["cls_inputs"], submitted_images):
        np.testing.assert_array_equal(
            debug.read_image(directory / relative_path), image
        )
    np.testing.assert_array_equal(
        models.recognition_calls[0][0][0],
        np.rot90(detected_regions[0].image, 2),
    )

    # 首次和补判各输出一次保存信息，文件编号跨轮次延续。
    assert log.count("DET裁剪图：已保存5张") == 1
    assert console.count("【CLS】方向180°｜可靠2/4｜2次") == 1
    assert log.count("【CLS第1轮】") == log.count("【CLS第2轮】") == 1
    for input_number in range(1, 5):
        assert log.count(f"已保存 cls/input_{input_number:02d}.png") == 1
    assert summary["success"] == 1
    assert len(models.detection_calls) == len(models.recognition_calls) == 1
    assert [len(call[0]) for call in models.classification_calls] == [2, 2]


def test_repeated_run_clears_old_crops_and_inputs_in_chinese_directory(debug_cycle):
    """中文输出目录重复运行时清理旧裁剪图及不再执行的分类输入。"""
    write_inputs(debug_cycle.input_directory, 1)
    output_directory = debug_cycle.output_directory / "中文调试结果"
    models = debug_cycle.models
    polygon = create_polygon()
    models.polygons[1] = [polygon, polygon + [0, 30]]
    models.classification_batches = [[create_classification(0)] * 2]
    first_summary = debug.run_debug(
        debug_cycle.input_directory,
        output_directory,
        engine=debug_cycle.engine,
    )

    # 首次运行同一图片提供两个候选并保存完整调试文件。
    directory = output_directory / "image_001_001"
    assert first_summary["success"] == 1
    assert (directory / "det/first_det_crops/crop_02.png").is_file()
    assert (directory / "cls/input_02.png").is_file()
    assert (directory / "ocr_result.png").is_file()

    # 下次只剩一个有效区域，方向复核时不残留首次的图片和记录。
    models.polygons[1] = [polygon]
    second_summary = debug.run_debug(
        debug_cycle.input_directory,
        output_directory,
        engine=debug_cycle.engine,
    )
    result = read_result(output_directory, 1)
    assert second_summary["review_required"] == 1
    assert result["ocr"]["det_crops"] == ["det/first_det_crops/crop_01.png"]
    assert result["ocr"]["cls_inputs"] == []
    assert (directory / "det/det_result.png").is_file()
    assert (directory / "det/first_det_crops/crop_01.png").is_file()
    assert not (directory / "det/first_det_crops/crop_02.png").exists()
    assert not (directory / "cls").exists()
    assert (directory / "ocr_result.png").is_file()
    assert len(models.detection_calls) == 2
    assert len(models.classification_calls) == len(models.recognition_calls) == 1


@pytest.mark.parametrize("failed_count", [0, 1])
@pytest.mark.parametrize(
    "detection_arguments, enabled",
    [([], True), (["--no-two-stage-det"], False)],
)
def test_main_preserves_exit_status_without_printing_summary(
    monkeypatch, capsys, failed_count, detection_arguments, enabled
):
    """命令行保留退出状态和参数，末尾不再打印整份汇总JSON。"""
    calls = []

    def record_debug_run(input_path, output_root, *, verbose, two_stage_det_enabled):
        calls.append((input_path, output_root, verbose, two_stage_det_enabled))
        return {"failed": failed_count, "images": [{"text": "JSON_SENTINEL"}]}

    monkeypatch.setattr(debug, "run_debug", record_debug_run)
    monkeypatch.setattr(
        sys,
        "argv",
        ["debug_ocr_image.py", "--input", "example.bmp", "--verbose"]
        + detection_arguments,
    )
    assert debug.main() == (1 if failed_count else 0)
    assert calls == [("example.bmp", None, True, enabled)]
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
    assert "【DET第" not in console
    assert not debug.logger.handlers
