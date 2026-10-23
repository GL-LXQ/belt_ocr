"""验证裁剪去重诊断的落盘、跳过状态和调用统计。"""

import json

from ocr_debug import debug_ocr_image as debug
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
    assert capsys.readouterr().err.count("裁剪0张（去重淘汰1张）") == 2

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
