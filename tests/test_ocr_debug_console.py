"""验证新判向流程的控制台顺序、复核提示和命令行入口。"""

import sys
from unittest.mock import Mock

import pytest

from ocr_debug import debug_ocr_image as debug
from test_ocr_debug_cycle_orientation import debug_cycle, write_inputs
from test_two_stage_detection import create_polygon


@pytest.mark.parametrize("verbose", [False, True])
def test_console_reports_orientation_before_second_detection_and_recognition(
    debug_cycle, capsys, verbose
):
    write_inputs(debug_cycle.input_directory, 2)
    debug.run_debug(
        debug_cycle.input_directory, debug_cycle.output_directory,
        engine=debug_cycle.engine, verbose=verbose,
    )
    console = capsys.readouterr().err
    assert console.index("【文字组判向】") < console.index("裁剪2→2")
    assert console.index("裁剪2→2") < console.index("【REC】")
    assert "图片001｜2组" in console
    assert "CLS" not in console
    log = (debug_cycle.output_directory / "debug.log").read_text(encoding="utf-8")
    assert "选图规则" in log
    assert "整组高度和位置" in log


def test_console_explains_rejected_groups_and_skipped_models(debug_cycle, capsys):
    write_inputs(debug_cycle.input_directory, 1)
    debug_cycle.models.polygons = {1: [create_polygon(40, 100)]}
    debug.run_debug(
        debug_cycle.input_directory, debug_cycle.output_directory,
        engine=debug_cycle.engine,
    )
    console = capsys.readouterr().err
    assert "待复核" in console
    assert "第二次DET和REC已跳过" in console
    assert "【REC】" not in console
    assert "第一次：1张，1次调用，1框" in console
    assert "第二次：1个候选 → 0次调用" in console


@pytest.mark.parametrize("failed_count", [0, 1])
@pytest.mark.parametrize("input_is_roi", [False, True])
def test_main_preserves_output_and_exit_status(monkeypatch, tmp_path, failed_count, input_is_roi):
    output = tmp_path / "指定输出"
    arguments = ["debug_ocr_image.py", "--output", str(output)]
    if input_is_roi:
        arguments.append("--input-is-roi")
    monkeypatch.setattr(sys, "argv", arguments)
    run_debug = Mock(return_value={"failed": failed_count})
    monkeypatch.setattr(debug, "run_debug", run_debug)
    assert debug.main() == int(failed_count > 0)
    run_debug.assert_called_once_with(debug.DEFAULT_INPUT_PATH, output, verbose=False, input_is_roi=input_is_roi)


def test_model_initialization_failure_is_logged_and_reraised(debug_cycle, monkeypatch):
    write_inputs(debug_cycle.input_directory, 1)
    monkeypatch.setattr(debug, "create_engine", Mock(side_effect=RuntimeError("加载失败")))
    with pytest.raises(RuntimeError, match="加载失败"):
        debug.run_debug(debug_cycle.input_directory, debug_cycle.output_directory)
    log = (debug_cycle.output_directory / "debug.log").read_text(encoding="utf-8")
    assert "OCR引擎初始化失败" in log
