"""验证文字终选、方向未知和文字冲突的证据及数据库保存流程。"""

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
from src.frequency_adapter import FrequencyAdapter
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
    (configuration_directory / "config.yaml").write_text(
        "roi:\n  x: 0\n  y: 0\n  w: 1280\n  h: 224\n",
        encoding="utf-8",
    )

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
        publish_event = AsyncMock()
        return MachineRuntime(
            machine_config=machine_configuration,
            config=configuration,
            camera=camera,
            frequency_adapter=FrequencyAdapter(machine_configuration, configuration, publish_event),
            text_recognizer=recognizer,
            database=database,
            publish_event=publish_event,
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


def create_cycle_frames(machine_id, cycle_id, pixel_offset=0, *, captured_times=(1.0,) * 5):
    """创建五张带独立原始像素和周期身份的相机帧。"""
    frames = []
    for frame_number, captured_monotonic in enumerate(captured_times, start=1):
        # 为每张原始图片分配可区分的像素和相机编号。
        camera_frame = CameraFrame(
            camera_serial=f"CAMERA{machine_id}",
            frame_number=frame_number,
            device_timestamp=0,
            host_timestamp=0,
            received_monotonic=captured_monotonic,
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
                captured_monotonic=captured_monotonic,
                camera_frame=camera_frame,
            )
        )
    return tuple(frames)


def prepare_selection(frames):
    """只将第二、三张抽选帧作为 OCR 输入。"""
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
                "review_reason": "无法确定文字方向",
            }
            for image in images
        ]

    worker = SimpleNamespace(recognize_prepared_images=recognize_images)
    return recognizer.recognize_qualified_frames(
        worker, frames[0].cycle_id, frames, selection
    )


def test_unknown_orientation_skips_text_selection_and_keeps_review_union(
    recognizer, monkeypatch
):
    # 禁止方向未知时调用文字终选。
    select_text = Mock(side_effect=AssertionError("方向未知时不应执行文字终选"))
    monkeypatch.setattr(recognizer, "generate_final_text_and_images", select_text)
    frames = create_cycle_frames("1", "cycle-1", captured_times=(10.0, 13.0, 13.5, 13.9, 14.1))
    # 窗外另一张同号原图未送检，不应因帧号相同而补入。
    frames = (*frames[:-1], replace(frames[-1], frame_id=frames[2].frame_id))

    # 通过真实识别入口处理只包含两张抽选图的模型结果。
    result = recognize_unknown_orientation(recognizer, frames)

    # 保留窗内第一、二张和跨窗送检的第三张，第二张只出现一次。
    assert result.recognized_lines == ()
    assert result.recognized_confidences == ()
    assert result.selected_frames == ()
    assert result.line_frame_ids == ()
    assert result.review_reason == "无法确定文字方向"
    assert result.review_frames == frames[:3]
    select_text.assert_not_called()




@pytest.mark.parametrize(
    "invalid_results, expected_error",
    [
        (
            [{"blocks": [], "review_reason": "无法确定文字方向"}],
            "模型识别结果数量与图片数量不一致",
        ),
        (
            [
                {"review_reason": "无法确定文字方向"},
                {"blocks": []},
            ],
            "模型单图结果缺少 blocks 列表",
        ),
        (
            [
                {"blocks": [], "review_reason": "无法确定文字方向"},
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
    assert record["review_reason"] == "无法确定文字方向"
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


def create_ocr_line(text, confidence, left, top=0):
    """构造有原图坐标的模拟识别行。"""
    return {
        "text": text,
        "confidence": confidence,
        "bbox": [left, top, left + 40, top + 20],
    }


def test_column_tie_preserves_serial_in_other_column_without_review(recognizer):
    # 第二张图的两种文字在同一列打平，另一列的编号正常入选。
    frames = create_cycle_frames("1", "cycle-1")
    worker = SimpleNamespace(recognize_prepared_images=Mock(return_value=[
        {
            "blocks": [{"lines": [
                create_ocr_line("ABCDEFGHI", 0.95, 160),
                create_ocr_line("1234567A", 0.9, 80),
                create_ocr_line("001", 0.95, 0),
            ]}],
        },
        {
            "blocks": [{"lines": [
                create_ocr_line("14", 0.99, 80),
                create_ocr_line("007", 0.99, 80, 40),
                create_ocr_line("1234568B", 0.99, 0),
            ]}],
        },
    ]))

    result = recognizer.recognize_qualified_frames(worker, "cycle-1", frames, prepare_selection(frames))

    # 两张图均提供有效证据，仅缺少 2 位候选。
    assert result.recognized_lines == ("ABCDEFGHI", "1234567A", "1234568B", "001")
    assert result.selected_frames == (frames[1], frames[2])
    assert result.review_reason is None
    assert result.review_frames == ()


@pytest.mark.asyncio
async def test_tied_votes_save_winner_and_only_official_evidence(recognizer, review_runtime):
    # 两张抽选图中的 3 位文字票数并列，其余类别各有可靠结果。
    machine = review_runtime.create_machine("1")
    frames = create_cycle_frames("1", "cycle-1")
    worker = SimpleNamespace(recognize_prepared_images=Mock(return_value=[
        {
            "blocks": [{"lines": [
                create_ocr_line("ABCDEFGHI", 0.95, 0),
                create_ocr_line("1234567A", 0.9, 60),
                create_ocr_line("001", 0.95, 120),
                create_ocr_line("14", 0.95, 180),
            ]}],
        },
        {
            "blocks": [{"lines": [create_ocr_line("007", 0.99, 120)]}],
        },
    ]))

    # 通过正式识别入口整理投票结果，不增加 Worker 推理调用。
    result = recognizer.recognize_qualified_frames(worker, "cycle-1", frames, prepare_selection(frames))
    assert worker.recognize_prepared_images.call_count == 1
    assert result.recognized_lines == ("ABCDEFGHI", "1234567A", "007", "14")
    assert result.recognized_confidences == (0.95, 0.9, 0.99, 0.95)
    assert result.line_frame_ids == (("frame-2",), ("frame-2",), ("frame-3",), ("frame-2",))
    assert result.selected_frames == (frames[1], frames[2])
    assert result.review_frames == ()

    # 使用真实 Runtime 写入正式文字和对应证据。
    context = create_closed_cycle(machine, "cycle-1", result)
    await machine.try_finalize_cycle_result(context.cycle)
    await context.result_storage_task
    await asyncio.sleep(0)
    record = CycleRecordRepo(review_runtime.configuration.database_path).get_record("cycle-1")

    # 正常记录保存平票胜出文字。
    assert json.loads(record["recognized_lines"]) == ["ABCDEFGHI", "1234567A", "007", "14"]
    assert record["needs_review"] == 0
    assert record["review_reason"] is None
    assert context.cycle.state == CycleState.COMMITTED
    assert review_runtime.failures == []

    # 仅保存两张提供正式文字的图片。
    directory = Path(record["evidence_directory"])
    expected_names = {f"{frame.frame_id}.jpg" for frame in result.selected_frames}
    assert {image.name for image in directory.iterdir()} == expected_names
    for frame in result.selected_frames:
        assert (directory / f"{frame.frame_id}.jpg").read_bytes() == frame.camera_frame.image_bytes


@pytest.mark.asyncio
@pytest.mark.parametrize("image_format", ["jpg", "bmp"])
@pytest.mark.parametrize("has_tied_votes", [False, True])
async def test_eight_character_sources_survive_result_and_evidence_storage(
    recognizer,
    review_runtime,
    image_format,
    has_tied_votes,
):
    # 两张抽选图分别提供不连续的八位编号，合计七个不同编号。
    machine = review_runtime.create_machine("1")
    machine.config = replace(machine.config, evidence_image_format=image_format)
    frames = create_cycle_frames("1", "cycle-1")
    first_lines = [(f"{number:07d}A", 0.9) for number in (10, 30, 50, 70)]
    second_lines = [(f"{number:07d}A", 0.95) for number in (20, 40, 60)]

    # 其他三类在第二张抽选图提供更高分，按场景制造三位文字并列。
    first_lines.extend([("ABCDEFGHI", 0.91), ("001", 0.91), ("14", 0.91)])
    second_short_text = "007" if has_tied_votes else "001"
    second_lines.extend([
        ("ABCDEFGHI", 0.95), (second_short_text, 0.95), ("14", 0.95),
    ])

    # 模拟一次 Worker 返回，保留真实终选和结果整理流程。
    left_by_length = {
        8: 60,
        3: 120,
        2: 180,
    }
    image_results = []
    for lines in (first_lines, second_lines):
        image_results.append({
            "blocks": [{"lines": [
                create_ocr_line(text, confidence, left_by_length.get(len(text), 0), index * 24)
                for index, (text, confidence) in enumerate(lines)
            ]}],
        })
    worker = SimpleNamespace(recognize_prepared_images=Mock(return_value=image_results))
    result = recognizer.recognize_qualified_frames(
        worker,
        "cycle-1",
        frames,
        prepare_selection(frames),
    )

    # 核对六个编号升序输出，其他类别与逐行置信度保持对应。
    expected_numbers = tuple(f"{number:07d}A" for number in range(10, 70, 10))
    expected_short_texts = (second_short_text, "14")
    expected_lines = ("ABCDEFGHI", *expected_numbers, *expected_short_texts)
    assert result.recognized_lines == expected_lines
    assert result.recognized_confidences == (
        (0.95,) + (0.9, 0.95) * 3 + (0.95,) * len(expected_short_texts)
    )
    assert worker.recognize_prepared_images.call_count == 1

    # 按正式文字顺序去重证据，第七个编号仅用于检索。
    assert result.line_frame_ids == (
        (("frame-3",),)
        + (("frame-2",), ("frame-3",)) * 3
        + (("frame-3",),) * len(expected_short_texts)
    )
    assert result.selected_frames == (frames[2], frames[1])
    assert result.review_frames == ()
    assert result.review_reason is None
    assert result.backup_lines == ("0000070A",)

    # 执行真实后台证据写入及 SQLite 保存。
    context = create_closed_cycle(machine, "cycle-1", result)
    await machine.try_finalize_cycle_result(context.cycle)
    await context.result_storage_task
    await asyncio.sleep(0)
    repository = CycleRecordRepo(review_runtime.configuration.database_path)
    record = repository.get_record("cycle-1")

    # 核对数据库文字顺序和复核状态。
    assert json.loads(record["recognized_lines"]) == list(expected_lines)
    assert record["needs_review"] == 0
    assert record["review_reason"] is None
    assert json.loads(record["backup_lines"]) == ["0000070A"]
    assert context.cycle.state == CycleState.COMMITTED
    assert review_runtime.failures == []

    # 核对保存文件的原始像素、编码顺序及次数。
    saved_frames = result.selected_frames
    directory = Path(record["evidence_directory"])
    assert {image.name for image in directory.iterdir()} == {
        f"{frame.frame_id}.{image_format}" for frame in saved_frames
    }
    assert machine.camera.encode_image.call_count == len(saved_frames)
    for frame, encoding_call in zip(
        saved_frames, machine.camera.encode_image.call_args_list
    ):
        assert encoding_call.args == (frame.camera_frame,)
        assert encoding_call.kwargs == {"image_format": image_format}
        evidence_path = directory / f"{frame.frame_id}.{image_format}"
        assert evidence_path.read_bytes() == frame.camera_frame.image_bytes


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
        assert result.review_frames == frames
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
        assert record["review_reason"] == "无法确定文字方向"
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

    # 模拟真正的 DET 推理故障，禁止转换为普通人工复核。
    worker = SimpleNamespace(
        process_id=123,
        recognize_prepared_images=Mock(
            side_effect=OCRProcessingError("DET 推理失败")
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
        assert event.payload == "DET 推理失败"
        assert event.traceback_text is not None
        assert context.ocr_result_pending is False
    else:
        assert event.event_type == EventType.OCR_COMPLETED
        assert event.payload.review_reason == "初筛无合格图片"
        assert event.payload.review_frames == frames
        worker.recognize_prepared_images.assert_not_called()
    assert review_runtime.failures == []


@pytest.mark.parametrize(
    "image_results, expected_lines, expected_reason",
    [
        (
            [
                {"blocks": []},
                {"blocks": []},
            ],
            (),
            "未识别出有效文字",
        ),
        (
            [
                {"blocks": [{"lines": [create_ocr_line("ABCDEFGHI", 0.95, 0)]}]},
                {"blocks": [{"lines": [create_ocr_line("BCDEFGHIJ", 0.95, 0)]}]},
            ],
            ("ABCDEFGHI",),
            "缺少 8位",
        ),
    ],
    ids=["all_missing", "only_long_text"],
)
def test_final_review_without_serial_preserves_available_text(
    recognizer,
    image_results,
    expected_lines,
    expected_reason,
):
    # 通过正式识别入口区分全空和仅有长文本。
    frames = create_cycle_frames("1", "cycle-empty-final")
    worker = SimpleNamespace(recognize_prepared_images=Mock(return_value=image_results))
    result = recognizer.recognize_qualified_frames(
        worker,
        "cycle-empty-final",
        frames,
        prepare_selection(frames),
    )

    # 两种文字终选复核都保留三秒内的原图。
    assert result.recognized_lines == expected_lines
    assert result.review_frames == frames
    assert result.review_reason == expected_reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "image_results, expected_reason, expected_frame_indices",
    [
        (
            [
                {"blocks": []},
                {"blocks": []},
            ],
            "未识别出有效文字；缺少频率",
            (0, 1, 2, 3, 4),
        ),
        (
            [
                {"blocks": [{"lines": [create_ocr_line("ABCDEFGHI", 0.95, 0)]}]},
                {"blocks": [{"lines": [create_ocr_line("BCDEFGHIJ", 0.95, 0)]}]},
            ],
            "缺少 8位；缺少频率",
            (0, 1, 2, 3, 4),
        ),
        (
            [
                {
                    "blocks": [{"lines": [
                        create_ocr_line("ABCDEFGHI", 0.95, 0),
                        create_ocr_line("1234567A", 0.95, 60),
                        create_ocr_line("001", 0.95, 120),
                    ]}],
                },
                {
                    "blocks": [{"lines": [create_ocr_line("007", 0.95, 120)]}],
                },
            ],
            "缺少频率",
            (1,),
        ),
    ],
    ids=["all_missing_and_no_freq", "serial_missing_and_no_freq", "serial_present_and_no_freq"],
)
async def test_runtime_combines_ocr_and_missing_frequency_review_reasons(
    recognizer,
    review_runtime,
    image_results,
    expected_reason,
    expected_frame_indices,
):
    # 构造带真实 OCR 复核结果且缺少最终频率的已关闭周期。
    machine = review_runtime.create_machine("1")
    frames = create_cycle_frames("1", "cycle-combined")
    worker = SimpleNamespace(recognize_prepared_images=Mock(return_value=image_results))
    result = recognizer.recognize_qualified_frames(
        worker,
        "cycle-combined",
        frames,
        prepare_selection(frames),
    )
    context = create_closed_cycle(machine, "cycle-combined", result)
    context.cycle.final_frequency = None
    context.cycle.measurement_frequencies.clear()
    context.cycle.frequency_state = FrequencyState.FAILED
    context.frequency_image = np.zeros((2, 2), dtype=np.uint8)

    # 保存周期记录并核对合并后的复核原因顺序与格式。
    await machine.try_finalize_cycle_result(context.cycle)
    await context.result_storage_task
    await asyncio.sleep(0)
    record = CycleRecordRepo(review_runtime.configuration.database_path).get_record("cycle-combined")
    assert record["needs_review"] == 1
    assert record["review_reason"] == expected_reason
    directory = Path(record["evidence_directory"])
    assert {path.stem for path in directory.glob("*.jpg")} == {
        frames[index].frame_id for index in expected_frame_indices
    }
    assert (directory / "frequency" / "frequency.jpg").is_file()
    assert review_runtime.failures == []


@pytest.mark.asyncio
@pytest.mark.parametrize("with_serial", [False, True])
async def test_backup_only_frame_follows_existing_evidence_policy(recognizer, review_runtime, with_serial):
    machine = review_runtime.create_machine("1")
    frames = create_cycle_frames("1", "backup-evidence")
    official_lines = [create_ocr_line("BELT0000A", 0.99, 0)]
    if with_serial:
        official_lines.append(create_ocr_line("1234567A", 0.95, 80))

    # 第二张合格图只贡献落选长文本。
    worker = SimpleNamespace(recognize_prepared_images=Mock(return_value=[
        {"blocks": [{"lines": official_lines}]},
        {"blocks": [{"lines": [create_ocr_line("BELT0000B", 0.97, 0)]}]},
    ]))
    result = recognizer.recognize_qualified_frames(worker, "backup-evidence", frames, prepare_selection(frames))
    assert result.selected_frames == (frames[1],)
    assert result.backup_lines == ("BELT0000B",)

    # 保存周期并核对实际证据文件。
    context = create_closed_cycle(machine, "backup-evidence", result)
    await machine.try_finalize_cycle_result(context.cycle)
    await context.result_storage_task
    record = CycleRecordRepo(review_runtime.configuration.database_path).get_record("backup-evidence")
    assert json.loads(record["backup_lines"]) == ["BELT0000B"]
    assert bool(record["needs_review"]) == (not with_serial)
    expected_frames = (frames[1],) if with_serial else frames
    directory = Path(record["evidence_directory"])
    assert {path.stem for path in directory.glob("*.jpg")} == {frame.frame_id for frame in expected_frames}
