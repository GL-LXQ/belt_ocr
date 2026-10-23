"""验证裁剪去重诊断的落盘、跳过状态和调用统计。"""

import json

import numpy as np
import pytest

from ocr_debug import debug_ocr_image as debug
from src.ocr_pipeline.image_filters import EdgeFilterResult
from test_ocr_debug_cycle_orientation import (
    create_classification,
    debug_cycle,
    read_result,
    write_inputs,
)
from test_two_stage_detection import create_polygon


def test_debug_records_skipped_crops_and_actual_detection_calls(debug_cycle, capsys):
    # 为三张原图提供相同的两个内部文字组。
    write_inputs(debug_cycle.input_directory, 3)
    debug_cycle.engine.backend._det_crop_dedup_enabled = True
    debug_cycle.models.classification_batches = [[create_classification(0)] * 2]
    debug_cycle.models.polygons = {
        identifier: [create_polygon(40, 100), create_polygon(140, 180)]
        for identifier in range(1, 4)
    }
    summary = debug.run_debug(
        debug_cycle.input_directory,
        debug_cycle.output_directory,
        engine=debug_cycle.engine,
        two_stage_det_enabled=True,
    )

    # 汇总保留原始计划数，同时记录实际第二次 DET 调用数。
    assert len(debug_cycle.models.detection_calls) == 2
    batch = next(
        record for record in summary["batches"] if record["stage"] == "detection"
    )
    assert batch["crop_count"] == 3
    assert batch["second_detection_call_count"] == 1
    assert batch["crop_deduplication"]["discarded_count"] == 2
    console = capsys.readouterr().err
    assert "裁剪3→1（去重2）" in console
    assert "保留：001｜跳过：002、003" in console
    assert "参照：001（001.bmp） → 去重跳过：002（002.bmp）、003（003.bmp）" in console
    assert console.count("参照：") == 1
    assert "图片002（002.bmp）｜去重跳过" in console
    assert "图片003（003.bmp）｜去重跳过" in console
    assert "未检测到文字" not in console
    assert "处理完成：3张\n产生文字结果：1张\n去重跳过：2张" in console
    assert summary["completed_count"] == 3
    assert summary["text_result_count"] == 1
    assert summary["deduplication_skipped_count"] == 2

    # 各原图保存相同批次报告，被淘汰图不生成裁剪检测文件。
    for identifier in range(1, 4):
        result = read_result(debug_cycle.output_directory, identifier)
        information = result["ocr"]["two_stage_det"]
        assert information["crop_deduplication"] == batch["crop_deduplication"]
        crop = information["crops"][0]
        if identifier == 1:
            assert crop["status"] == "success"
            assert crop["deduplication"]["retained"]
            assert information["second"]["box_count"] == 2
        else:
            assert result["ocr"]["deduplication_skipped"]
            assert not result["ocr"]["has_text_result"]
            assert crop["status"] == "skipped_duplicate"
            assert not crop["deduplication"]["retained"]
            assert information["second"]["elapsed_ms"] == 0
            assert information["second"]["box_count"] == 0
            assert "input_image" not in crop

    # 汇总 JSON 与返回数据保持一致。
    saved = json.loads(
        (debug_cycle.output_directory / "summary.json").read_text(encoding="utf-8")
    )
    assert saved == summary


def test_partial_deduplication_keeps_image_in_text_results(
    debug_cycle, monkeypatch, capsys,
):
    """同图部分区域去重不计为整图跳过，显示各自裁剪编号。"""
    for identifier in (1, 2):
        debug.write_image(
            debug_cycle.input_directory / f"{identifier:03d}.bmp",
            np.full((100, 1000, 3), identifier, dtype=np.uint8),
        )
    debug_cycle.engine.backend._det_crop_dedup_enabled = True
    debug_cycle.models.classification_batches = [[create_classification(0)] * 2]

    # 首次检测生成一个可去重双组区域和一个保守保留的单组区域。
    def detect(**arguments):
        polygons = (
            [create_polygon(40, 80), create_polygon(120, 160), create_polygon(600, 640)]
            if len(arguments["input"]) == 2 else [create_polygon(10, 30)]
        )
        return [{"dt_polys": polygons} for image in arguments["input"]]

    monkeypatch.setattr(debug_cycle.engine.backend._detection, "predict", detect)
    summary = debug.run_debug(
        debug_cycle.input_directory, debug_cycle.output_directory,
        engine=debug_cycle.engine, two_stage_det_enabled=True,
    )
    console = capsys.readouterr().err
    assert "裁剪4→3（去重1）" in console
    assert "保留：001/区域1、001/区域2、002/区域2｜跳过：002/区域1" in console
    assert (
        "参照：001（001.bmp）/区域1 → 去重跳过：002（002.bmp）/区域1"
    ) in console
    assert "部分去重：跳过1/2个区域" in console
    assert "图片002（002.bmp）｜1条" in console
    assert summary["completed_count"] == summary["text_result_count"] == 2
    assert summary["deduplication_skipped_count"] == 0
    result = read_result(debug_cycle.output_directory, 2)
    assert not result["ocr"]["deduplication_skipped"]


def test_full_folder_summary_separates_completed_text_and_skipped(
    debug_cycle, monkeypatch, capsys,
):
    """模拟34张输入及独立淘汰组，核对16张文字结果和18张去重跳过。"""
    write_inputs(debug_cycle.input_directory, 34)
    excluded_numbers = {15, 16, 20}
    formal_numbers = [
        number for number in range(1, 35) if number not in excluded_numbers
    ]
    debug_cycle.engine.backend._det_crop_dedup_enabled = True
    debug_cycle.models.classification_batches = [[create_classification(0)] * 2] * 2

    # 正常组每批保留3、4、4、3类，淘汰组单独保留2类。
    group_numbers = {}
    for batch_index, class_count in enumerate((3, 4, 4, 3)):
        batch_numbers = formal_numbers[batch_index * 8:batch_index * 8 + 8]
        for position, number in enumerate(batch_numbers):
            group_numbers[number] = position % class_count
    group_numbers.update({15: 0, 16: 1, 20: 0})
    for number, group_number in group_numbers.items():
        width = 20 + group_number * 10
        debug_cycle.models.polygons[number] = [
            create_polygon(40, 40 + width), create_polygon(80 + width, 100 + width),
        ]

    # 使用不同于图片编号的文件名，边缘初筛只淘汰指定原图。
    for path in debug_cycle.input_directory.iterdir():
        path.rename(path.with_name(f"camera_{path.stem}.bmp"))
    monkeypatch.setattr(
        debug, "analyze_edge_text",
        lambda image, debug_path: EdgeFilterResult(
            int(image[0, 0, 0]) in excluded_numbers,
            (0, 100), 240, 100, .03, 7, 2., 10, 20, 10, 30, 0, 0, [],
        ),
    )
    summary = debug.run_debug(
        debug_cycle.input_directory, debug_cycle.output_directory,
        engine=debug_cycle.engine, two_stage_det_enabled=True,
    )
    console = capsys.readouterr().err
    assert "通过初筛：31张｜边缘淘汰：3张" in console
    assert (
        "边缘淘汰图片：015（camera_015.bmp）、016（camera_016.bmp）、"
        "020（camera_020.bmp）"
    ) in console
    assert console.index("边缘淘汰图片：") < console.index("准备失败：")
    assert "输入3张：015、016、020" in console
    assert "图片001（camera_001.bmp）｜2条" in console
    assert "图片004（camera_004.bmp）｜去重跳过" in console
    assert (
        "参照：001（camera_001.bmp） → 去重跳过："
        "004（camera_004.bmp）、007（camera_007.bmp）"
    ) in console
    assert (
        "参照：009（camera_009.bmp） → 去重跳过：013（camera_013.bmp）"
    ) in console
    assert "第4/4批｜7张" in console
    assert "第一次：31张，4次调用，62框，" in console
    assert "第二次：31个候选 → 14次调用，28框" in console
    assert "裁剪3→2（去重1），第二次DET：4框" in console
    assert "处理完成：34张\n产生文字结果：16张\n去重跳过：18张" in console
    assert "待复核：0张｜执行失败：0张" in console
    assert "未检测到文字" not in console
    assert summary["success"] == summary["completed_count"] == 34
    assert summary["text_result_count"] == 16
    assert summary["deduplication_skipped_count"] == 18
    assert len(debug_cycle.models.detection_calls) == 5 + 16
    assert len(debug_cycle.models.classification_calls) == 2

    # 单独调试组保留自己的001类，不受正常组的去重结果影响。
    discarded = [item for item in summary["images"] if item["deduplication_skipped"]]
    assert len(discarded) == 18
    assert next(item for item in summary["images"] if item["image_index"] == 15)[
        "has_text_result"
    ]
    assert console.index("【正常周期汇总】") < console.index("【初筛淘汰图片 · 单独调试】")


@pytest.mark.parametrize("keep_count", [1, 2])
def test_deduplication_references_actual_selected_images(
    debug_cycle, monkeypatch, capsys, keep_count,
):
    """选优保留后面的原图时，列出实际保留项及全部保留名额。"""
    write_inputs(debug_cycle.input_directory, 3)
    debug_cycle.engine.backend._det_crop_dedup_enabled = True
    debug_cycle.engine.backend._det_crop_dedup_keep_count = keep_count
    debug_cycle.models.classification_batches = [[create_classification(0)] * 2]

    # 三张图片宽度一致，后面的图片具有更高的检测分数。
    def detect(**arguments):
        return [
            {
                "dt_polys": [create_polygon(40, 100), create_polygon(140, 180)],
                "dt_scores": [0.7 + int(image[0, 0, 0]) * 0.05] * 2,
            }
            for image in arguments["input"]
        ]

    monkeypatch.setattr(debug_cycle.engine.backend._detection, "predict", detect)
    debug.run_debug(
        debug_cycle.input_directory, debug_cycle.output_directory,
        engine=debug_cycle.engine, two_stage_det_enabled=True,
    )
    console = capsys.readouterr().err
    retained = "003（003.bmp）" if keep_count == 1 else "002（002.bmp）、003（003.bmp）"
    skipped = "001（001.bmp）、002（002.bmp）" if keep_count == 1 else "001（001.bmp）"
    assert f"参照：{retained} → 去重跳过：{skipped}\n" in console
    assert console.count("参照：") == 1
