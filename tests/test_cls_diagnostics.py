"""验证生产 CLS 诊断从模型调用、IPC 到周期证据保存的完整流程。"""

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
import numpy as np
import pytest
from pydantic import ValidationError

from src.evidence_storage import save_cls_diagnostics
from src.ocr_pipeline.cls_diagnostics import ClassificationDiagnosticsCollector
from src.ocr_pipeline.config import AppConfig, load_config
from src.ocr_pipeline.ocr_engine import BeltOCREngine
from src.ocr_pipeline.ocr_subprocess import OcrProcess
from src.runtime.machine_runtime import MachineRuntime
from test_evidence_transaction import create_cycle_record
from test_ocr_cycle_ipc import build_preprocessed_images, create_worker_connection
from test_text_orientation_backend import (
    create_classification,
    create_polygon,
    simulated_backend,
)


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    "score_batches, image_count, confirmed",
    [
        ([[0.987654321, 0.99]], 6, True),
        ([[0.99, 0.5], [0.95]], 6, True),
        ([[0.99, 0.5], [0.5], [0.98]], 6, True),
        ([[0.5, 0.5], [0.5, 0.5], [0.99, 0.98]], 6, True),
        ([[0.5, 0.5], [0.5, 0.5], [0.5, 0.5]], 6, False),
        ([[0.99, 0.5]], 2, False),
        ([], 1, False),
    ],
)
def test_production_diagnostics_match_actual_inputs_across_cycles(
    tmp_path, monkeypatch, create_worker_connection, simulated_backend,
    enabled, score_batches, image_count, confirmed,
):
    # 使用真实 Worker、引擎和 IPC，仅替换三个模型的推理实现。
    configuration = AppConfig()
    configuration.ocr.save_cls_diagnostics = enabled
    configuration.ocr.image_batch_size = 2
    models = simulated_backend.models
    polygon = create_polygon(left=4, top=4, width=25, height=10)
    models.polygons = {index: [polygon] for index in range(image_count)}
    # 线程模拟 Worker 时隔离父端日志，保留真实诊断和结果通信。
    monkeypatch.setattr(
        "src.ocr_pipeline.ocr_worker.WorkerLogHandler", lambda connection: logging.NullHandler()
    )
    connection = create_worker_connection(configuration, BeltOCREngine)
    manager = OcrProcess(Path("unused.yaml"), image_batch_size=2)
    manager._connection = connection
    manager._ready = True

    # 禁止生产诊断触发 DET 调试事件或提前编码图片。
    monkeypatch.setattr(
        simulated_backend.backend.__class__, "_select_detection_crops",
        Mock(side_effect=AssertionError("单次 DET 不应产生两阶段调试")),
    )
    encode_image = Mock(wraps=cv2.imencode)
    monkeypatch.setattr(cv2, "imencode", encode_image)
    if not enabled:
        monkeypatch.setattr(
            ClassificationDiagnosticsCollector, "__init__",
            Mock(side_effect=AssertionError("关闭开关时不得收集 CLS 图片")),
        )

    # 同一 Worker 连续服务不同机器和周期，核对方向与载荷隔离。
    for direction in (0, 180):
        machine_id = f"machine-{direction}"
        cycle_id = f"cycle-{direction}"
        models.classification_calls.clear()
        models.recognition_calls.clear()
        models.classification_batches = [
            [create_classification(direction, score) for score in scores]
            for scores in score_batches
        ]
        diagnostics = {} if enabled else None
        images = build_preprocessed_images(image_count)
        encode_image.reset_mock()
        with manager.request(machine_id, cycle_id, 5):
            results = manager.recognize_prepared_images(images, diagnostics)
        encode_image.assert_not_called()
        assert len(models.classification_calls) == len(score_batches)
        assert bool(models.recognition_calls) == confirmed
        assert all("cls_diagnostics" not in result for result in results)
        if not confirmed:
            assert all(result["review_reason"] == "无法确定文字方向。" for result in results)

        # 只在开关开启时写入周期证据，保存真实执行过的轮次。
        directory = tmp_path / machine_id / cycle_id
        if not enabled:
            assert not directory.exists()
            continue
        save_cls_diagnostics(directory, diagnostics, machine_id, cycle_id)
        report = json.loads((directory / "cls/results.json").read_text(encoding="utf-8"))
        assert report["machine_id"] == machine_id
        assert report["cycle_id"] == cycle_id
        assert report["direction"] == (direction if confirmed else None)
        assert bool(report["reason"]) != confirmed
        assert report["cls_calls"] == len(score_batches)
        assert len(list((directory / "cls").glob("round_*"))) == len(score_batches)

        # 将每张 PNG、坐标和原始置信度与实际模型输入逐项对应。
        observed_sources = []
        for round_number, (record, call, scores) in enumerate(zip(
            report["rounds"], models.classification_calls, score_batches
        ), start=1):
            assert record["call_number"] == round_number
            assert record["candidate_count"] == len(call[0]) == len(scores)
            assert record["elapsed_ms"] >= 0
            for candidate, input_image, score in zip(record["candidates"], call[0], scores):
                image_index = candidate["image_index"]
                assert candidate["frame_id"] == f"frame-{image_index}"
                assert candidate["line_index"] == 0
                assert candidate["confidence"] == score
                assert candidate["reliable"] == (score >= 0.90)
                assert candidate["direction"] == direction
                expected_polygon = polygon.astype(float).copy()
                expected_polygon[:, 0] = (expected_polygon[:, 0] / 2 + image_index) * 1.5
                expected_polygon[:, 1] = (expected_polygon[:, 1] / 2 + 7) * 2
                np.testing.assert_array_equal(candidate["original_polygon"], expected_polygon)
                saved_image = cv2.imdecode(np.frombuffer(
                    (directory / "cls" / candidate["input_path"]).read_bytes(), dtype=np.uint8
                ), cv2.IMREAD_UNCHANGED)
                np.testing.assert_array_equal(saved_image, input_image)
                observed_sources.append((image_index, candidate["line_index"]))
        assert len(set(observed_sources)) == len(observed_sources)


@pytest.mark.parametrize("value", ['"true"', '"false"', "1", "0", "null"])
def test_diagnostic_configuration_rejects_non_boolean_yaml(tmp_path, value):
    configuration_path = tmp_path / "config.yaml"
    configuration_path.write_text(f"ocr:\n  save_cls_diagnostics: {value}\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        load_config(configuration_path)


@pytest.mark.parametrize("content, expected", [("{}", False), ("true", True), ("false", False)])
def test_diagnostic_configuration_default_and_explicit_boolean(tmp_path, content, expected):
    configuration_path = tmp_path / "config.yaml"
    configuration_path.write_text(
        content if content == "{}" else f"ocr:\n  save_cls_diagnostics: {content}\n",
        encoding="utf-8",
    )
    assert load_config(configuration_path).ocr.save_cls_diagnostics is expected


@pytest.mark.parametrize("failure_stage", ["encoding", "writing", "identity", "existing"])
def test_diagnostic_save_failure_preserves_business_record_and_existing_evidence(
    tmp_path, monkeypatch, caplog, failure_stage,
):
    # 准备已存在的普通证据及待保存周期结果。
    directory = tmp_path / "evidence"
    directory.mkdir()
    original_path = directory / "original.jpg"
    original_path.write_bytes(b"original")
    record = create_cycle_record(directory)
    runtime = MachineRuntime.__new__(MachineRuntime)
    runtime.config = SimpleNamespace(evidence_image_format="jpg")
    runtime.camera = SimpleNamespace(encode_image=Mock())
    runtime.database = SimpleNamespace(write_cycle_record=Mock())
    diagnostics = {
        "machine_id": record.machine_id,
        "cycle_id": record.cycle_id,
        "rounds": [{
            "candidates": [{
                "image": np.ones((4, 6, 3), dtype=np.uint8),
                "input_path": "round_01/candidate_01.png",
            }],
        }],
    }

    # 分别触发编码、写入、归属核对或已有目录冲突。
    if failure_stage == "encoding":
        monkeypatch.setattr(cv2, "imencode", Mock(side_effect=RuntimeError("编码失败")))
    elif failure_stage == "writing":
        monkeypatch.setattr(
            "src.evidence_storage.save_evidence_image", Mock(side_effect=OSError("磁盘已满"))
        )
    elif failure_stage == "identity":
        diagnostics["cycle_id"] = "other-cycle"
    else:
        (directory / "cls").mkdir()
        (directory / "cls/results.json").write_bytes(b"existing")

    # 诊断失败不得撤销数据库结果，也不能删除或覆盖已有证据。
    runtime.save_evidence_images_and_cycle_record(record, (), diagnostics)
    runtime.database.write_cycle_record.assert_called_once_with(record)
    assert original_path.read_bytes() == b"original"
    assert "CLS 诊断保存失败" in caplog.text
    if failure_stage == "existing":
        assert (directory / "cls/results.json").read_bytes() == b"existing"
    else:
        assert not (directory / "cls").exists()


def test_collector_failure_does_not_escape_to_orientation_logic(caplog):
    collector = ClassificationDiagnosticsCollector("cycle-1", [], [])
    collector.collect_event({
        "stage": "classification_input",
        "call_number": 1,
        "regions": [SimpleNamespace(image_index=0)],
    })
    assert "CLS 诊断收集失败" in caplog.text


def test_reliable_conflict_saves_both_scores_before_review(tmp_path, simulated_backend):
    from src.ocr_pipeline.types import TextOrientationUnknownError

    # 模型返回两个可靠但相反的方向，保留真实裁剪图与全部分数。
    models = simulated_backend.models
    models.classification_batches = [[
        create_classification(0, 0.987654321), create_classification(180, 0.976543219),
    ]]
    image = np.zeros((100, 240, 3), dtype=np.uint8)
    metadata = {
        "scale_x": 1.0,
        "scale_y": 1.0,
        "off_x": 0,
        "off_y": 0,
        "output_scale_x": 1.0,
        "output_scale_y": 1.0,
    }
    collector = ClassificationDiagnosticsCollector(
        "cycle-conflict", ["frame-1", "frame-2"], [(image, metadata)] * 2
    )
    with pytest.raises(TextOrientationUnknownError):
        simulated_backend.backend.predict_cycle(
            [image, image], classification_callback=collector.collect_event
        )

    # 方向冲突立即复核，已完成的一轮仍可正常保存。
    collector.diagnostics["machine_id"] = "machine-1"
    save_cls_diagnostics(tmp_path, collector.diagnostics, "machine-1", "cycle-conflict")
    report = json.loads((tmp_path / "cls/results.json").read_text(encoding="utf-8"))
    assert report["direction"] is None
    assert report["reason"] == "可靠方向发生冲突。"
    assert report["cls_calls"] == 1
    assert [candidate["confidence"] for candidate in report["rounds"][0]["candidates"]] == [
        0.987654321, 0.976543219,
    ]
    assert len(list((tmp_path / "cls").rglob("*.png"))) == 2
    assert models.recognition_calls == []
