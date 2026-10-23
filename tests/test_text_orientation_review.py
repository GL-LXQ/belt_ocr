"""验证方向未知结果沿用人工复核、原始证据和数据库保存流程。"""

import asyncio
import json
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from src.camera.hikrobot_sdk import CameraFrame, PIXEL_TYPE_MONO8
from src.config_util import AppConfig, MachineConfig
from src.database import Database, initialize_database_schema
from src.enums import CycleState, EventType, FrequencyState, OCRState
from src.exceptions import OCRProcessingError
from src.models import Cycle, CycleFrame, FrequencyMeasurement
from src.ocr_pipeline.types import PreparedOCRFrame
from src.repo.cycle_record_repo import CycleRecordRepo
from src.runtime.machine_runtime import CycleContext, MachineRuntime
from src.text_recognizer import PreparedFrameSelection, TextRecognizer


@pytest.fixture
def recognizer(tmp_path):
    """使用独立配置初始化识别器，只替换不启动模型的进程池。"""
    # 在临时目录写入默认 OCR 配置。
    configuration_directory = tmp_path / "config"
    configuration_directory.mkdir()
    (configuration_directory / "config.yaml").write_text("{}", encoding="utf-8")

    # 使用模拟进程池保留真实识别和复核流程。
    worker_pool = SimpleNamespace(has_pending_operation=Mock(return_value=False))
    return TextRecognizer(configuration_directory, ocr_pool=worker_pool)


@pytest.fixture
def review_runtime(tmp_path, recognizer):
    """创建真实临时数据库，并保留真实证据保存流程。"""
    # 初始化本测试独占的配置和 SQLite 数据库。
    configuration = AppConfig(
        database_path=tmp_path / "orientation.db",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
    )
    initialize_database_schema(configuration.database_path)
    database = Database(configuration)
    failures = []

    def create_machine(machine_id):
        # 用原始像素标记编码结果，逐张核对最终保存的证据归属。
        camera = SimpleNamespace(
            encode_image=Mock(
                side_effect=lambda camera_frame, image_format: camera_frame.image_bytes
            )
        )
        machine_configuration = MachineConfig(
            machine_id, f"机器{machine_id}", f"CAMERA{machine_id}", "FREQUENCY"
        )
        return MachineRuntime(
            machine_config=machine_configuration,
            config=configuration,
            camera=camera,
            frequency_adapter=SimpleNamespace(active_cycle_id=None),
            text_recognizer=recognizer,
            database=database,
            publish_event=AsyncMock(),
            notify_cycle_progress=None,
            on_system_failure=failures.append,
            state_changed=asyncio.Event(),
        )

    yield SimpleNamespace(
        configuration=configuration,
        database=database,
        failures=failures,
        create_machine=create_machine,
    )
    database.close()


def create_cycle_frames(machine_id, cycle_id, pixel_offset=0):
    """创建五张带独立原始像素和周期身份的相机帧。"""
    frames = []
    for frame_number in range(1, 6):
        # 为每张原始图片分配可区分的像素和相机编号。
        camera_frame = CameraFrame(
            camera_serial=f"CAMERA{machine_id}",
            frame_number=frame_number,
            device_timestamp=0,
            host_timestamp=0,
            received_monotonic=1.0,
            width=2,
            height=2,
            pixel_type=PIXEL_TYPE_MONO8,
            lost_packet_count=0,
            image_bytes=bytes([pixel_offset + frame_number]) * 4,
        )

        # 保留本周期的采集身份、原始顺序和原始图像引用。
        frames.append(
            CycleFrame(
                cycle_id=cycle_id,
                capture_id=f"capture-{cycle_id}",
                camera_serial=camera_frame.camera_serial,
                frame_id=f"frame-{frame_number}",
                captured_at="2026-10-20T03:00:00+00:00",
                captured_monotonic=1.0,
                camera_frame=camera_frame,
            )
        )
    return tuple(frames)


def prepare_selection(frames):
    """只将两张抽选帧作为 OCR 输入，保留全部原始帧供复核。"""
    selected_frames = frames[1:3]
    prepared_frames = tuple(
        PreparedOCRFrame(
            original_frame=frame,
            enhanced_image=np.full((2, 2), 200, dtype=np.uint8),
            roi_width=2,
            roi_height=2,
            off_x=0,
            off_y=0,
            scale_x=1.0,
            scale_y=1.0,
            output_scale_x=1.0,
            output_scale_y=1.0,
        )
        for frame in selected_frames
    )
    return PreparedFrameSelection(selected_frames, prepared_frames)


def create_closed_cycle(machine, cycle_id, result):
    """登记现场已关闭、频率成功且 OCR 已返回的待保存周期。"""
    # 保持正常现场关闭条件和成功频率结果。
    cycle = Cycle(
        cycle_id=cycle_id,
        machine_id=machine.machine_config.machine_id,
        camera_serial=machine.machine_config.camera_serial,
        frequency_meter_serial="FREQUENCY",
        capture_id=f"capture-{cycle_id}",
        start_time="2026-10-20T03:00:00+00:00",
        capture_start_time=1.0,
        capture_stop_time=2.0,
        ocr_state=OCRState.COMPLETED,
        ocr_result=result,
        frequency_state=FrequencyState.SUCCESS,
    )
    cycle.final_frequency = FrequencyMeasurement(cycle_id, "FREQUENCY", 50.0)
    cycle.measurement_frequencies.append(cycle.final_frequency)

    # 将周期交给原有 Runtime 保存入口。
    context = CycleContext(cycle)
    machine.cycle_contexts[cycle_id] = context
    return context


def recognize_unknown_orientation(recognizer, frames, synchronize=None):
    """使用真实识别结果整理流程，模拟 Worker 返回方向未知。"""
    selection = prepare_selection(frames)

    def recognize_images(images):
        # 核对提交的图片编号仍按抽选顺序排列。
        assert [image[0] for image in images] == [
            frame.frame_id for frame in selection
        ]
        if synchronize is not None:
            synchronize.wait(timeout=5)

        # 使用 Engine 约定的方向未知返回结构。
        return [
            {
                "image_path": None,
                "blocks": [],
                "review_reason": "无法确定文字方向。",
            }
            for image in images
        ]

    worker = SimpleNamespace(recognize_prepared_images=recognize_images)
    return recognizer.recognize_qualified_frames(
        worker, frames[0].cycle_id, frames, selection
    )


def test_unknown_orientation_skips_text_selection_and_keeps_all_frames(
    recognizer, monkeypatch
):
    # 禁止方向未知时调用文字终选。
    select_text = Mock(side_effect=AssertionError("方向未知时不应执行文字终选"))
    monkeypatch.setattr(recognizer, "generate_final_text_and_images", select_text)
    frames = create_cycle_frames("1", "cycle-1")

    # 通过真实识别入口处理只包含两张抽选图的模型结果。
    result = recognize_unknown_orientation(recognizer, frames)

    # 正式文字为空，复核原因准确，五张原始帧全部保留。
    assert result.recognized_lines == ()
    assert result.recognized_confidences == ()
    assert result.selected_frames == ()
    assert result.line_frame_ids == ()
    assert result.review_reason == "无法确定文字方向。"
    assert result.review_frames is frames
    select_text.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["orientation_unknown", "no_text", "success"])
async def test_cycle_result_passes_diagnostics_to_existing_storage(
    recognizer, review_runtime, monkeypatch, outcome,
):
    # 为三个业务出口准备同一周期的独立诊断载荷。
    machine = review_runtime.create_machine("1")
    frames = create_cycle_frames("1", "cycle-1")
    selection = prepare_selection(frames)
    recognizer.save_cls_diagnostics = True
    diagnostics = {
        "machine_id": "1",
        "cycle_id": "cycle-1",
        "direction": None if outcome == "orientation_unknown" else 0,
        "reason": "可靠方向发生冲突。" if outcome == "orientation_unknown" else None,
        "rounds": [{
            "call_number": 1,
            "candidate_count": 1,
            "candidates": [{
                "input_path": "round_01/candidate_01.png",
                "image": np.full((3, 8, 3), 125, dtype=np.uint8),
                "confidence": 0.987654321,
            }],
        }],
    }

    # 模拟已通过 IPC 核对身份的周期结果，保留真实识别器整理流程。
    def recognize_images(images, cls_diagnostics):
        cls_diagnostics.update(diagnostics)
        return [
            {
                "blocks": [],
                "review_reason": "无法确定文字方向。" if outcome == "orientation_unknown" else None,
            }
            for image in images
        ]

    final_text = ("BELT123456",) if outcome == "success" else ()
    select_text = Mock(return_value=(final_text, selection[:1], ((frames[1].frame_id,),), None, (0.99,)))
    monkeypatch.setattr(recognizer, "generate_final_text_and_images", select_text)
    worker = SimpleNamespace(recognize_prepared_images=recognize_images)
    result = recognizer.recognize_qualified_frames(worker, "cycle-1", frames, selection)
    assert result.cls_diagnostics["cycle_id"] == "cycle-1"
    if outcome == "orientation_unknown":
        select_text.assert_not_called()

    # 经过真实后台证据保存和数据库写入，三个出口均保留 CLS 文件。
    context = create_closed_cycle(machine, "cycle-1", result)
    await machine.try_finalize_cycle_result(context.cycle)
    await context.result_storage_task
    await asyncio.sleep(0)
    record = CycleRecordRepo(review_runtime.configuration.database_path).get_record("cycle-1")
    directory = Path(record["evidence_directory"])
    report = json.loads((directory / "cls/results.json").read_text(encoding="utf-8"))
    assert report["machine_id"] == "1"
    assert report["cycle_id"] == "cycle-1"
    assert report["direction"] == diagnostics["direction"]
    assert report["rounds"][0]["candidates"][0]["confidence"] == 0.987654321
    assert (directory / "cls/round_01/candidate_01.png").is_file()
    assert record["needs_review"] == (outcome != "success")
    assert context.cycle.state == CycleState.COMMITTED


@pytest.mark.parametrize(
    "invalid_results, expected_error",
    [
        (
            [{"blocks": [], "review_reason": "无法确定文字方向。"}],
            "模型识别结果数量与图片数量不一致",
        ),
        (
            [
                {"review_reason": "无法确定文字方向。"},
                {"blocks": []},
            ],
            "模型单图结果缺少 blocks 列表",
        ),
        (
            [
                {"blocks": [], "review_reason": "无法确定文字方向。"},
                {"blocks": [{"lines": [{"confidence": 0.9}]}]},
            ],
            "模型文字行缺少 text 字符串",
        ),
    ],
)
def test_unknown_orientation_does_not_hide_invalid_worker_results(
    recognizer, invalid_results, expected_error
):
    # 方向复核标记不能绕过原有模型结果结构校验。
    frames = create_cycle_frames("1", "cycle-1")
    worker = SimpleNamespace(
        recognize_prepared_images=Mock(return_value=invalid_results)
    )
    with pytest.raises(OCRProcessingError, match=expected_error):
        recognizer.recognize_qualified_frames(
            worker, "cycle-1", frames, prepare_selection(frames)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("image_format", ["jpg", "bmp"])
async def test_unknown_orientation_preserves_all_evidence_and_commits_review(
    recognizer, review_runtime, image_format
):
    # 通过真实识别器为两张抽选图生成五张原图的复核结果。
    machine = review_runtime.create_machine("1")
    machine.config = replace(machine.config, evidence_image_format=image_format)
    frames = create_cycle_frames("1", "cycle-1")
    result = recognize_unknown_orientation(recognizer, frames)
    context = create_closed_cycle(machine, "cycle-1", result)

    # 运行真实后台保存和 SQLite 写入。
    await machine.try_finalize_cycle_result(context.cycle)
    await context.result_storage_task
    await asyncio.sleep(0)
    repository = CycleRecordRepo(review_runtime.configuration.database_path)
    record = repository.get_record("cycle-1")

    # 数据库保留空文字、准确复核原因和正常频率。
    assert json.loads(record["recognized_lines"]) == []
    assert record["needs_review"] == 1
    assert record["review_reason"] == "无法确定文字方向。"
    assert record["final_frequency_hz"] == 50.0
    assert context.cycle.state == CycleState.COMMITTED

    # 五张证据逐一使用所属周期原始相机帧编码。
    directory = Path(record["evidence_directory"])
    assert {image.name for image in directory.iterdir()} == {
        f"{frame.frame_id}.{image_format}" for frame in frames
    }
    for frame, encoding_call in zip(frames, machine.camera.encode_image.call_args_list):
        assert encoding_call.args == (frame.camera_frame,)
        assert encoding_call.kwargs == {"image_format": image_format}
        evidence_path = directory / f"{frame.frame_id}.{image_format}"
        assert evidence_path.read_bytes() == frame.camera_frame.image_bytes
    assert machine.camera.encode_image.call_count == len(frames)
    assert context.cycle.ocr_result is None
    assert "cycle-1" not in machine.cycle_contexts
    assert review_runtime.failures == []


@pytest.mark.asyncio
async def test_parallel_machine_cycles_keep_review_results_and_evidence_isolated(
    recognizer, review_runtime
):
    # 两台机器的两个周期复用相同帧编号，原始像素分别不同。
    contexts = []
    synchronize = Barrier(4)
    for machine_number in (1, 2):
        machine = review_runtime.create_machine(str(machine_number))
        for cycle_number in (1, 2):
            cycle_id = f"cycle-{machine_number}-{cycle_number}"
            pixel_offset = machine_number * 20 + cycle_number * 5
            frames = create_cycle_frames(str(machine_number), cycle_id, pixel_offset)
            contexts.append((machine, cycle_id, frames))

    # 并行整理四轮模型结果，保证共享识别器没有周期结果残留。
    results = await asyncio.gather(
        *(
            asyncio.to_thread(
                recognize_unknown_orientation, recognizer, frames, synchronize
            )
            for machine, cycle_id, frames in contexts
        )
    )
    storage_tasks = []
    for (machine, cycle_id, frames), result in zip(contexts, results):
        assert result.review_frames is frames
        context = create_closed_cycle(machine, cycle_id, result)
        await machine.try_finalize_cycle_result(context.cycle)
        storage_tasks.append(context.result_storage_task)
    await asyncio.gather(*storage_tasks)

    # 每个数据库记录和证据目录仅包含本机器、本周期的原始帧。
    repository = CycleRecordRepo(review_runtime.configuration.database_path)
    directories = set()
    for machine, cycle_id, frames in contexts:
        record = repository.get_record(cycle_id)
        assert record["machine_id"] == machine.machine_config.machine_id
        assert json.loads(record["recognized_lines"]) == []
        assert record["review_reason"] == "无法确定文字方向。"
        directory = Path(record["evidence_directory"])
        assert directory.parts[-2:] == (machine.machine_config.machine_id, cycle_id)
        for frame in frames:
            evidence_path = directory / f"{frame.frame_id}.jpg"
            assert evidence_path.read_bytes() == frame.camera_frame.image_bytes
        assert len(list(directory.iterdir())) == len(frames)
        directories.add(directory)
    assert len(directories) == 4
    assert review_runtime.failures == []


@pytest.mark.asyncio
@pytest.mark.parametrize("has_qualified_frames", [True, False])
async def test_model_failure_and_no_qualified_images_keep_existing_behavior(
    recognizer, review_runtime, monkeypatch, has_qualified_frames
):
    # 准备可控图片整理结果，保留真实 Runtime OCR 结果事件。
    machine = review_runtime.create_machine("1")
    frames = create_cycle_frames("1", "cycle-1")
    selection = (
        prepare_selection(frames)
        if has_qualified_frames else PreparedFrameSelection((), ())
    )
    monkeypatch.setattr(
        recognizer, "prepare_frames_for_ocr", Mock(return_value=(frames, selection))
    )
    context = create_closed_cycle(machine, "cycle-1", None)

    async def run_operation(callback, *arguments):
        return callback(*arguments)

    # 模拟真正的 CLS 推理故障，禁止转换为普通人工复核。
    worker = SimpleNamespace(
        process_id=123,
        recognize_prepared_images=Mock(
            side_effect=OCRProcessingError("CLS 推理失败")
        ),
        run_operation=run_operation,
    )

    @asynccontextmanager
    async def acquire_worker():
        assert has_qualified_frames
        yield worker

    monkeypatch.setattr(recognizer, "acquire_ocr_access", acquire_worker)
    monkeypatch.setattr(recognizer, "request_ocr", lambda *arguments: nullcontext())
    camera_frames = tuple(frame.camera_frame for frame in frames)
    await machine.run_ocr_pipeline(context.cycle, camera_frames)

    # 初筛空结果继续正常复核，真正的模型故障继续发送 OCR_FAILED。
    event = machine.publish_event.await_args.args[0]
    if has_qualified_frames:
        assert event.event_type == EventType.OCR_FAILED
        assert event.payload == "CLS 推理失败"
        assert event.traceback_text is not None
        assert context.ocr_result_pending is False
    else:
        assert event.event_type == EventType.OCR_COMPLETED
        assert event.payload.review_reason == "初筛后没有合格图片"
        assert event.payload.review_frames is frames
        worker.recognize_prepared_images.assert_not_called()
    assert review_runtime.failures == []
