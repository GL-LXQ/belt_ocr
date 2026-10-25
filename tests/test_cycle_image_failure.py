"""验证单周期图片处理失败不影响健康 Worker 和其他机器保存结果。"""

import asyncio
import json
import sqlite3
import time
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from src import text_recognizer as recognizer_module
from src.camera.hikrobot_sdk import CameraFrame, PIXEL_TYPE_MONO8
from src.enums import CycleState, OCRState
from src.exceptions import OcrAbortedError, OcrProcessError, OCRProcessingError
from src.models import Cycle
from src.ocr_pipeline import ocr_worker_pool as pool_module
from src.ocr_pipeline.image_preprocess import ImagePreprocessor
from src.ocr_pipeline.ocr_subprocess import OcrProcess
from src.repo.cycle_record_repo import CycleRecordRepo
from src.runtime.machine_runtime import CycleContext
from test_runtime_ocr_recovery import recovery_runtime


def serve_image_worker(connection, config_path):
    """通过真实子进程返回固定文字，替代 GPU 模型推理。"""
    try:
        assert connection.recv() == ("start",)
        connection.send(("ready",))
        while True:
            # 接收当前周期的一张测试图片。
            kind, request_id, cycle_id, image_count = connection.recv()
            assert kind == "recognize" and image_count == 1
            header = connection.recv()
            connection.recv_bytes()
            connection.send(("received", request_id, image_count))

            # 返回四类文字和本轮请求身份。
            lines = [
                {"text": text, "confidence": 0.99}
                for text in ("BATCH20261025", "2926214D", "834", "23")
            ]
            result = {"blocks": [{"lines": lines}]}
            connection.send(("image", request_id, header[1], result))
            connection.send(("complete", request_id, image_count))
    except (EOFError, BrokenPipeError):
        pass
    finally:
        connection.close()


@pytest_asyncio.fixture
async def image_runtime(recovery_runtime, monkeypatch, tmp_path):
    """使用三个真实 Worker、真实周期处理和数据库，仅替换硬件与推理。"""
    runtime = recovery_runtime
    runtime.runtime_loop = asyncio.get_running_loop()
    recognizer = runtime.text_recognizer
    recognizer.roi_config = SimpleNamespace(enabled=False)
    recognizer.preprocessor = ImagePreprocessor(SimpleNamespace(enabled=False))
    recognizer.frame_debug_enabled = False

    # 保留图片准备及增强，只固定初筛通过结果。
    for operation_name in ("analyze_no_text_frame", "analyze_edge_text"):
        monkeypatch.setattr(
            recognizer_module, operation_name,
            lambda image: SimpleNamespace(excluded=False),
        )

    # 工厂记录全部创建行为，检测健康 Worker 是否被额外重建。
    factory = Mock(side_effect=partial(OcrProcess, worker=serve_image_worker))
    monkeypatch.setattr(pool_module, "OcrProcess", factory)
    pool = pool_module.OcrWorkerPool(tmp_path / "unused.yaml", 3)
    recognizer.ocr_pool = pool
    pool.set_failure_handler(runtime.post_ocr_failure)
    pool.set_recovery_handlers(runtime.update_ocr_availability, runtime.save_worker_failure)
    await pool.initialize_async()
    runtime.worker_factory = factory

    # 运行真实事件消费和保存流程，相机编码使用受控字节。
    listeners = []
    for machine_id, machine in runtime.machines.items():
        runtime.database.machine_repo.insert(
            f"机器{machine_id}", f"CAM{machine_id}", f"FREQ{machine_id}"
        )
        machine.camera.encode_image = Mock(return_value=b"encoded-evidence")
        listeners.append(asyncio.create_task(machine.listen_events()))
    try:
        yield runtime
    finally:
        # 等待故障审计和退出任务结束，再回收监听任务和子进程。
        if runtime.shutdown_task is not None:
            await runtime.shutdown_task
        if runtime.system_failure_audit_task is not None:
            await runtime.system_failure_audit_task
        for listener in listeners:
            listener.cancel()
        await asyncio.gather(*listeners, return_exceptions=True)
        await pool.close_async()


def start_image_processing(runtime, machine_id, cycle_id):
    """为已完成采集并收到 CLOSE 的周期启动真实图片处理。"""
    machine = runtime.machines[machine_id]
    cycle = Cycle(
        cycle_id=cycle_id,
        machine_id=machine_id,
        camera_serial=f"CAM{machine_id}",
        frequency_meter_serial=f"FREQ{machine_id}",
        capture_id=f"capture-{cycle_id}",
        start_time="2026-10-25T00:00:00+00:00",
        capture_start_time=time.monotonic(),
        capture_stop_time=time.monotonic(),
        ocr_state=OCRState.RUNNING,
    )

    # 每个周期使用独立帧编号和原始图片。
    frame = CameraFrame(
        camera_serial=cycle.camera_serial,
        frame_number=1,
        device_timestamp=1,
        host_timestamp=1,
        received_monotonic=time.monotonic(),
        width=2,
        height=2,
        pixel_type=PIXEL_TYPE_MONO8,
        lost_packet_count=0,
        image_bytes=b"\x80" * 4,
    )
    context = CycleContext(cycle)
    machine.cycle_contexts[cycle_id] = context
    task = asyncio.create_task(machine.run_ocr_pipeline(cycle, (frame,)))
    context.recognition_task = task
    task.add_done_callback(
        lambda finished: machine.handle_recognition_task_finished(finished, cycle_id)
    )
    return cycle, task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stage, error_type",
    [("prepare", ValueError), ("enhance", RuntimeError), ("result", TypeError)],
)
async def test_image_failure_isolated_from_other_cycles(
    image_runtime, monkeypatch, stage, error_type
):
    """一台机器处理失败只记一次异常，其他机器及下一周期继续识别和保存。"""
    runtime = image_runtime
    recognizer = runtime.text_recognizer
    pool = recognizer.ocr_pool
    original_workers = tuple(pool.workers)
    process_ids = tuple(worker.process_id for worker in original_workers)
    operation_names = {
        "prepare": "create_cycle_frame",
        "enhance": "_enhance_frame_for_ocr",
        "result": "generate_final_text_and_images",
    }
    operation_name = operation_names[stage]
    original_operation = getattr(recognizer, operation_name)
    error_message = f"本周期{stage}处理失败"

    def fail_selected_cycle(*arguments):
        # 只让机器 1 的首轮处理失败，其他周期执行原有逻辑。
        if stage == "prepare":
            cycle_id = arguments[0]
        elif stage == "enhance":
            cycle_id = arguments[0].original_frame.cycle_id
        else:
            cycle_id = arguments[1][0].cycle_id
        if cycle_id == "failed-cycle":
            raise error_type(error_message)
        return original_operation(*arguments)

    monkeypatch.setattr(recognizer, operation_name, fail_selected_cycle)
    cycles_and_tasks = [
        start_image_processing(runtime, machine_id, cycle_id)
        for machine_id, cycle_id in (
            ("1", "failed-cycle"), ("2", "normal-2"), ("3", "normal-3")
        )
    ]
    await asyncio.gather(*(task for cycle, task in cycles_and_tasks))
    await runtime.wait_until_idle(5)

    # 故障周期只保存一次异常，堆栈保留实际抛错位置。
    failed_cycle = cycles_and_tasks[0][0]
    assert failed_cycle.state == CycleState.FAILED
    events = runtime.database.abnormal_event_repo.list_events()
    assert len(events) == 1
    assert events[0]["cycle_id"] == "failed-cycle"
    assert events[0]["machine_id"] == "1"
    assert error_message in events[0]["detail"]
    event = runtime.database.abnormal_event_repo.get_event(events[0]["abnormal_event_id"])
    assert f"{error_type.__name__}: {error_message}" in event["traceback_text"]
    assert "fail_selected_cycle" in event["traceback_text"]

    # 重复失败处理不新增异常，也不创建故障周期的正式结果。
    await runtime.machines["1"].handle_cycle_failure(failed_cycle, error_message)
    repository = CycleRecordRepo(runtime.config.database_path)
    assert len(runtime.database.abnormal_event_repo.list_events()) == 1
    assert repository.get_record("failed-cycle") is None

    # 其他两台机器识别结果和各自证据图片均已保存。
    for cycle, task in cycles_and_tasks[1:]:
        record = repository.get_record(cycle.cycle_id)
        assert cycle.state == CycleState.COMMITTED
        assert record["machine_id"] == cycle.machine_id
        assert json.loads(record["recognized_lines"]) == [
            "BATCH20261025", "2926214D", "834", "23"
        ]
        evidence_paths = tuple(Path(record["evidence_directory"]).glob("*.jpg"))
        assert len(evidence_paths) == 1
        assert evidence_paths[0].read_bytes() == b"encoded-evidence"

    # 失败机器下一周期也能使用原有 Worker 完成保存。
    next_cycle, next_task = start_image_processing(runtime, "1", "next-cycle")
    await next_task
    await runtime.wait_until_idle(5)
    assert next_cycle.state == CycleState.COMMITTED
    assert repository.get_record("next-cycle") is not None
    assert tuple(pool.workers) == original_workers
    assert tuple(worker.process_id for worker in pool.workers) == process_ids
    assert pool._healthy_workers == set(original_workers)
    assert runtime.worker_factory.call_count == 3
    assert not pool._recovery_tasks
    assert runtime.failure is None and runtime.shutdown_task is None
    assert runtime.accepting_signals and not runtime.ocr_paused


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["memory", "database"])
async def test_shared_failure_still_stops_monitoring(
    image_runtime, monkeypatch, failure_stage
):
    """内存不足和数据库保存失败仍进入全局停止流程。"""
    runtime = image_runtime
    error = (
        MemoryError("内存不足")
        if failure_stage == "memory" else sqlite3.OperationalError("数据库无法写入")
    )
    if failure_stage == "memory":
        monkeypatch.setattr(
            runtime.text_recognizer, "create_cycle_frame", Mock(side_effect=error)
        )
    else:
        monkeypatch.setattr(runtime.database, "write_cycle_record", Mock(side_effect=error))

    # 保留真实全局故障入口，只替换硬件退出任务。
    monkeypatch.setattr(runtime, "_shutdown_system_and_release_resources", AsyncMock())
    cycle, task = start_image_processing(runtime, "1", "global-failure-cycle")
    await asyncio.gather(task, return_exceptions=True)
    async with asyncio.timeout(5):
        while runtime.failure is None:
            await asyncio.sleep(0.01)
    assert runtime.failure is error
    assert not runtime.accepting_signals
    assert runtime.text_recognizer.ocr_pool._stopping
    assert all(worker._abort.is_set() for worker in runtime.text_recognizer.ocr_pool.workers)


@pytest.mark.parametrize(
    "error",
    [MemoryError("内存不足"), OcrProcessError("进程故障"), OcrAbortedError("停止")],
)
def test_result_processing_preserves_existing_error_types(monkeypatch, error):
    """结果处理边界保留全局故障、进程故障和主动停止的原始异常。"""
    recognizer = recognizer_module.TextRecognizer.__new__(recognizer_module.TextRecognizer)
    monkeypatch.setattr(recognizer, "recognize_prepared_images", Mock(side_effect=error))
    selection = recognizer_module.PreparedFrameSelection((), ())
    with pytest.raises(type(error)) as captured:
        recognizer.recognize_qualified_frames(None, "cycle-1", (), selection)
    assert captured.value is error


@pytest.mark.parametrize("error", [RuntimeError("增强失败"), MemoryError("内存不足")])
def test_incremental_enhancement_classifies_only_cycle_errors(monkeypatch, error):
    """逐帧初筛后的独立增强入口隔离本周期错误，内存不足仍向外抛出。"""
    recognizer = recognizer_module.TextRecognizer.__new__(recognizer_module.TextRecognizer)
    monkeypatch.setattr(recognizer, "_enhance_frame_for_ocr", Mock(side_effect=error))
    stats = recognizer_module.FrameProcessingStats(1)
    expected_type = MemoryError if isinstance(error, MemoryError) else OCRProcessingError
    with pytest.raises(expected_type) as captured:
        recognizer.select_and_enhance_frames([(1, object())], stats)
    if isinstance(error, MemoryError):
        assert captured.value is error
    else:
        assert captured.value.__cause__ is error
        assert str(captured.value) == "图片抽帧和增强失败：增强失败"
