"""验证整周期 OCR 入口和分批传输协议。"""

import asyncio
import logging
import multiprocessing
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from src.exceptions import OcrAbortedError, OcrProcessError
from src.ocr_pipeline.config import OcrPipelineConfig, ROIConfig
from src.ocr_pipeline.ocr_engine import BeltOCREngine
from src.ocr_pipeline.ocr_subprocess import OcrProcess
import src.ocr_pipeline.ocr_worker as worker_module
from src.ocr_pipeline.types import OCRLine, TextOrientationUnknownError


def build_preprocessed_images(count):
    """构造带原始帧编号、像素和坐标元数据的增强图片。"""
    images = []
    for identifier in range(count):
        image = np.full((20, 40, 3), identifier, dtype=np.uint8)
        metadata = {
            "roi_width": 40,
            "roi_height": 20,
            "off_x": identifier,
            "off_y": 7,
            "scale_x": 2.0,
            "scale_y": 2.0,
            "output_scale_x": 1.5,
            "output_scale_y": 2.0,
            "source_path": None,
        }
        images.append((f"frame-{identifier}", 40, 20, 3, image.tobytes(), metadata))
    return images


def receive_cycle(connection, image_batch_size):
    """接收整轮图片，并在每批收齐后发送接收确认。"""
    kind, request_id, cycle_id, image_count = connection.recv()
    assert kind == "recognize"
    received_frames = []
    for batch_start in range(0, image_count, image_batch_size):
        batch_end = min(batch_start + image_batch_size, image_count)
        for frame_index in range(batch_start, batch_end):
            header = connection.recv()
            pixels = connection.recv_bytes()
            received_frames.append((header, pixels))
        connection.send(("received", request_id, batch_end))
    return request_id, cycle_id, received_frames


@pytest.fixture
def create_protocol_manager():
    """使用真实 Pipe 和受控对端创建 OCR 通信管理器。"""
    resources = []

    def create_manager(callback, *, image_batch_size=2):
        parent_connection, child_connection = multiprocessing.Pipe()
        manager = OcrProcess(Path("unused.yaml"), image_batch_size=image_batch_size)
        manager._connection = parent_connection
        manager._ready = True
        errors = []

        # 在独立线程运行受控对端，并记录意外异常。
        def run_protocol():
            try:
                callback(child_connection)
            except (EOFError, BrokenPipeError):
                pass
            except BaseException as error:
                errors.append(error)
            finally:
                child_connection.close()

        thread = threading.Thread(target=run_protocol, daemon=True)
        thread.start()
        resources.append((manager, thread, errors))
        return manager, errors

    yield create_manager

    # 关闭父端并等待所有受控对端退出。
    for manager, thread, errors in resources:
        manager.request_abort()
        manager._connection.close()
        thread.join(2)
        assert not thread.is_alive()
        assert errors == []


@pytest.mark.parametrize("image_count", [0, 1, 2, 5])
def test_cycle_sends_all_batches_before_receiving_ordered_results(
    create_protocol_manager, image_count
):
    images = build_preprocessed_images(image_count)
    observed_requests = []

    # 模拟先接收全部批次，再按输入帧顺序输出整周期结果。
    def serve_cycle(connection):
        request_id, cycle_id, received_frames = receive_cycle(connection, 2)
        observed_requests.append((request_id, cycle_id, received_frames))
        for header, pixels in received_frames:
            frame_id = header[1]
            connection.send(("image", request_id, frame_id, {"frame": frame_id}))
        connection.send(("complete", request_id, len(received_frames)))

    manager, errors = create_protocol_manager(serve_cycle)
    with manager.request("machine-a", "cycle-a", 3):
        results = manager.recognize_prepared_images(images)

    # 核对增强图协议、像素和坐标信息与原始输入逐项对应。
    expected_frames = [
        (("preprocessed", *image[:4], image[5]), image[4]) for image in images
    ]
    assert results == [{"frame": image[0]} for image in images]
    assert observed_requests[0][:2] == (1, "cycle-a")
    assert observed_requests[0][2] == expected_frames
    assert manager._communication_finished.is_set()
    assert manager.failure is None
    assert errors == []


@pytest.mark.parametrize("mismatch", ["ack_request", "ack_count", "frame", "request"])
def test_protocol_rejects_mismatched_request_and_frame(
    create_protocol_manager, mismatch
):
    # 分别替换接收确认和逐图结果中的身份。
    def serve_invalid_cycle(connection):
        kind, request_id, cycle_id, image_count = connection.recv()
        header = connection.recv()
        connection.recv_bytes()
        returned_id = request_id + (mismatch == "ack_request")
        received_count = image_count + (mismatch == "ack_count")
        connection.send(("received", returned_id, received_count))
        if mismatch.startswith("ack"):
            return
        returned_frame = "other-frame" if mismatch == "frame" else header[1]
        returned_id = request_id + (mismatch == "request")
        connection.send(("image", returned_id, returned_frame, {"blocks": []}))

    manager, errors = create_protocol_manager(serve_invalid_cycle)
    with manager.request("machine-a", "cycle-a", 3):
        with pytest.raises(OcrProcessError, match="不匹配"):
            manager.recognize_prepared_images(build_preprocessed_images(1))
    assert manager.failure is not None
    assert manager._communication_finished.is_set()




@pytest.mark.parametrize("after_acknowledgement", [False, True])
def test_worker_model_failure_keeps_original_traceback(
    create_protocol_manager, after_acknowledgement
):
    traceback_text = "Traceback\nRuntimeError: DET 推理失败\n"

    # 在图片接收阶段或完整周期推理阶段发送真实故障协议。
    def serve_failed_cycle(connection):
        kind, request_id, cycle_id, image_count = connection.recv()
        connection.recv()
        connection.recv_bytes()
        if after_acknowledgement:
            connection.send(("received", request_id, image_count))
        connection.send(("error", request_id, traceback_text))

    manager, errors = create_protocol_manager(serve_failed_cycle)
    with manager.request("machine-a", "cycle-a", 3):
        with pytest.raises(OcrProcessError, match="DET 推理失败") as information:
            manager.recognize_prepared_images(build_preprocessed_images(1))
    assert information.value.traceback_text == traceback_text
    assert str(information.value) == "OCR 执行故障：RuntimeError: DET 推理失败"
    assert information.value.phase == "execution"
    assert information.value.cycle_id == "cycle-a"
    assert manager._communication_finished.is_set()


@pytest.mark.parametrize("wait_for_result", [False, True])
def test_abort_and_close_release_blocked_cycle_wait(
    create_protocol_manager, wait_for_result
):
    waiting = threading.Event()

    # 在批次接收确认或周期结果位置暂停对端。
    def serve_waiting_cycle(connection):
        kind, request_id, cycle_id, image_count = connection.recv()
        connection.recv()
        connection.recv_bytes()
        if wait_for_result:
            connection.send(("received", request_id, image_count))
        waiting.set()
        connection.recv()

    manager, errors = create_protocol_manager(serve_waiting_cycle)

    async def run_cancelled_cycle():
        # 保留真实异步执行线程，并在取消后主动关闭管理器。
        with manager.request("machine-a", "cycle-a", 3):
            task = asyncio.create_task(
                manager.run_operation(
                    manager.recognize_prepared_images, build_preprocessed_images(1)
                )
            )
            assert await asyncio.to_thread(waiting.wait, 1)
            task.cancel()
            manager.request_abort()
            await manager.close_async()
            with pytest.raises(OcrAbortedError):
                await task

    asyncio.run(run_cancelled_cycle())
    assert manager.operation.finished.is_set()
    assert manager._communication_finished.is_set()
    assert manager.failure is None


def test_closed_peer_finishes_cycle_without_deadlock(create_protocol_manager):
    def serve_closed_cycle(connection):
        receive_cycle(connection, 2)

    manager, errors = create_protocol_manager(serve_closed_cycle)
    with manager.request("machine-a", "cycle-a", 3):
        with pytest.raises(OcrProcessError) as information:
            manager.recognize_prepared_images(build_preprocessed_images(5))
    assert manager._communication_finished.is_set()
    assert any(name in information.value.traceback_text for name in ("EOFError", "BrokenPipeError"))
    assert "_receive_worker_message" in information.value.traceback_text
    assert manager.failure is information.value
    assert information.value.phase == "execution"
    assert information.value.machine_id == "machine-a"
    assert information.value.cycle_id == "cycle-a"


@pytest.mark.parametrize("wait_for_result", [False, True])
def test_cycle_deadline_remains_model_failure_before_acknowledgement_or_results(
    create_protocol_manager, wait_for_result
):
    # 在接收确认或整周期推理结果位置模拟对端挂起。
    def serve_stalled_cycle(connection):
        kind, request_id, cycle_id, image_count = connection.recv()
        connection.recv()
        connection.recv_bytes()
        if wait_for_result:
            connection.send(("received", request_id, image_count))
        connection.recv()

    manager, errors = create_protocol_manager(serve_stalled_cycle)
    failures = []
    manager.on_failure = failures.append
    with manager.request("machine-a", "cycle-a", 0.1):
        with pytest.raises(OcrProcessError, match="硬执行期限") as information:
            manager.recognize_prepared_images(build_preprocessed_images(1))

    # 超时仍上报执行故障，并释放通信等待和对端线程。
    assert information.value.timed_out is True
    assert str(information.value) == "OCR 执行故障：OCR 超过硬执行期限"
    assert information.value.phase == "execution"
    assert information.value.machine_id == "machine-a"
    assert information.value.cycle_id == "cycle-a"
    assert failures == [information.value]
    assert manager._communication_finished.is_set()
    manager.close()
    manager._connection.close()


def test_worker_debug_logs_reach_existing_parent_logger(
    create_protocol_manager, caplog
):
    logger_name = "src.ocr_pipeline.backends.paddle_ocr"
    caplog.set_level(logging.DEBUG, logger=logger_name)

    def serve_logged_cycle(connection):
        request_id, cycle_id, frames = receive_cycle(connection, 2)
        connection.send(
            ("log", request_id, logger_name, logging.DEBUG, "文字组判向 direction=180")
        )
        connection.send(("image", request_id, frames[0][0][1], {"blocks": []}))
        connection.send(("complete", request_id, len(frames)))

    manager, errors = create_protocol_manager(serve_logged_cycle)
    with manager.request("machine-a", "cycle-a", 3):
        manager.recognize_prepared_images(build_preprocessed_images(1))
    record = next(
        record for record in caplog.records
        if record.getMessage() == "文字组判向 direction=180"
    )
    assert record.request_id == 1
    assert record.cycle_id == "cycle-a"
    assert record.machine_id == "machine-a"


@pytest.fixture
def create_worker_connection(monkeypatch):
    """启动真实 Worker 收发线程，并在测试结束时关闭连接。"""
    import src.ocr_pipeline.config as configuration_module
    import src.ocr_pipeline.ocr_engine as engine_module

    resources = []

    # 替换进程握手和标准输出，保留真实 Worker 请求处理。
    monkeypatch.setattr(
        worker_module, "wait_for_parent_release", lambda connection: True
    )
    monkeypatch.setattr(worker_module, "sys", SimpleNamespace(stdout=None, stderr=None))
    pipeline_logger = logging.getLogger("src.ocr_pipeline")
    monkeypatch.setattr(pipeline_logger, "level", pipeline_logger.level)
    monkeypatch.setattr(pipeline_logger, "propagate", pipeline_logger.propagate)

    def create_connection(configuration, engine_type):
        """替换模型初始化并返回已完成握手的 Worker 通信连接。"""
        monkeypatch.setattr(configuration_module, "load_ocr_pipeline_config", lambda path: configuration)
        monkeypatch.setattr(engine_module, "BeltOCREngine", engine_type)

        # 建立双向管道并在线程中运行真实 Worker。
        parent_connection, child_connection = multiprocessing.Pipe()
        thread = threading.Thread(
            target=worker_module.run_ocr_worker,
            args=(child_connection, "unused.yaml"),
            daemon=True,
        )
        resources.append((parent_connection, thread))
        thread.start()

        # 在限定时间内接收完整初始化握手。
        for message in [
            ("initializing", "导入推理依赖"),
            ("initializing", "初始化推理模型"),
            ("ready",),
        ]:
            assert parent_connection.poll(2)
            assert parent_connection.recv() == message
        return parent_connection

    yield create_connection

    # 关闭父端并确认 Worker 不再等待下一次请求。
    for parent_connection, thread in resources:
        parent_connection.close()
        thread.join(2)
        assert not thread.is_alive()


@pytest.mark.parametrize(
    ("image_count", "channel_count"), [(0, 3), (1, 1), (1, 3), (1, 4), (5, 3)]
)
def test_actual_worker_calls_engine_once_for_entire_cycle(
    create_worker_connection, image_count, channel_count
):
    engine_calls = []
    configuration = OcrPipelineConfig(roi=ROIConfig(x=0, y=0, w=40, h=20))
    configuration.ocr.image_batch_size = 2

    class SimulatedEngine:
        _prepare_image = Mock(side_effect=AssertionError("Worker 不得重复增强图片"))

        def __init__(self, configuration):
            pass

        def process_preprocessed_cycle(self, images):
            engine_calls.append(images)
            return [{"index": index} for index in range(len(images))]

    connection = create_worker_connection(configuration, SimulatedEngine)
    images = build_preprocessed_images(image_count)
    expected_images = []
    connection.send(("recognize", 1, "cycle-a", image_count))

    # 按批发送增强图，并保留完整像素和坐标信息用于逐项核对。
    for identifier, payload in enumerate(images):
        frame_id, width, height = payload[:3]
        metadata = payload[5]
        image = np.arange(height * width * channel_count, dtype=np.uint8)
        image += identifier
        image = image.reshape(height, width, channel_count)

        # 提交当前帧对应的图像头、像素字节和坐标信息。
        expected_images.append((image, metadata))
        connection.send(
            ("preprocessed", frame_id, width, height, channel_count, metadata)
        )
        connection.send_bytes(image.tobytes())

        # 每批只返回接收确认，收齐周期之前不得开始推理。
        received_count = identifier + 1
        if received_count % 2 == 0 or received_count == image_count:
            assert connection.poll(2)
            assert connection.recv() == ("received", 1, received_count)
            if received_count < image_count:
                assert engine_calls == []

    # 整周期入口只执行一次，结果仍按原帧顺序返回。
    for identifier in range(image_count):
        assert connection.poll(2)
        assert connection.recv() == (
            "image", 1, f"frame-{identifier}", {"index": identifier}
        )
    assert connection.poll(2)
    assert connection.recv() == ("complete", 1, image_count)
    assert len(engine_calls) == 1
    SimulatedEngine._prepare_image.assert_not_called()

    # 重建图片必须保留原始像素、通道维度和对应的坐标元数据。
    assert len(engine_calls[0]) == image_count
    for actual, expected in zip(engine_calls[0], expected_images):
        np.testing.assert_array_equal(actual[0], expected[0])
        assert actual[1] == expected[1]


@pytest.mark.parametrize(
    ("header", "pixel_count", "message_fragment"),
    [
        (("frame-0", 8, 4), 32, "头信息格式错误"),
        (("raw", "frame-0", 8, 4, 3, {}), 96, "头信息格式错误"),
        (("preprocessed", "frame-0", 8, 4, 3), 96, "头信息格式错误"),
        (("preprocessed", "frame-0", 8, 4, 3, {}, None), 96, "头信息格式错误"),
        (["preprocessed", "frame-0", 8, 4, 3, {}], 96, "头信息格式错误"),
        (None, 96, "头信息格式错误"),
        (("preprocessed", "frame-0", 0, 4, 3, {}), 0, "尺寸"),
        (("preprocessed", "frame-0", 8, -1, 3, {}), 0, "尺寸"),
        (("preprocessed", "frame-0", 8, 4, 0, {}), 0, "通道"),
        (("preprocessed", "frame-0", 8, 4, 2, {}), 64, "通道"),
        (("preprocessed", "frame-0", 8, 4, 3, {}), 95, "字节长度"),
        (("preprocessed", "frame-0", 8, 4, 3, {}), 97, "字节长度"),
    ],
)
def test_actual_worker_rejects_old_headers_and_invalid_preprocessed_payloads(
    create_worker_connection, header, pixel_count, message_fragment
):
    configuration = OcrPipelineConfig(roi=ROIConfig(x=0, y=0, w=40, h=20))

    class SimulatedEngine:
        process_preprocessed_cycle = Mock()
        _prepare_image = Mock()

        def __init__(self, configuration):
            pass

    # 向真实 Worker 提交旧协议或无效增强图载荷。
    connection = create_worker_connection(configuration, SimulatedEngine)
    connection.send(("recognize", 7, "cycle-invalid", 1))
    connection.send(header)
    connection.send_bytes(bytes(pixel_count))

    # 错误必须在限定时间内返回，不能进入预处理或模型推理。
    assert connection.poll(2)
    kind, request_id, traceback_text = connection.recv()
    assert (kind, request_id) == ("error", 7)
    assert "ValueError:" in traceback_text
    assert message_fragment in traceback_text
    SimulatedEngine._prepare_image.assert_not_called()
    SimulatedEngine.process_preprocessed_cycle.assert_not_called()


def test_actual_worker_reuses_engine_across_three_isolated_cycle_requests(monkeypatch):
    import src.ocr_pipeline.backends as backend_module
    import src.ocr_pipeline.config as configuration_module

    configuration = OcrPipelineConfig(roi=ROIConfig(x=0, y=0, w=40, h=20))
    configuration.ocr.image_batch_size = 2
    configuration.filters.discard_edge_lines = False
    initializations = []
    cycle_calls = []
    logger_name = "src.ocr_pipeline.backends.paddle_ocr_backend"

    class RecordingCycleBackend:
        """记录每轮像素来源，并按当前输入生成独立结果和日志。"""

        def __init__(self, configuration):
            initializations.append(self)

        def predict_cycle(self, images):
            cycle_number = int(images[0][0, 1, 0])
            direction = int(images[0][0, 0, 0])
            pixel_values = [int(image[0, 0, 0]) for image in images]
            cycle_markers = [int(image[0, 1, 0]) for image in images]
            cycle_calls.append((cycle_number, pixel_values, cycle_markers))

            # 输出当前周期调试日志和按图片顺序排列的文字行。
            logging.getLogger(logger_name).debug(
                "文字组判向 direction=%s cycle=%s", direction, cycle_number
            )
            return [
                [
                    OCRLine(
                        f"cycle-{cycle_number}:{direction}:{pixel_value}",
                        [4, 6, 24, 18],
                        0.98,
                    )
                ]
                for pixel_value in pixel_values
            ]

    # 保留真实 Engine，仅替换模型后端、配置读取和进程握手。
    monkeypatch.setattr(backend_module, "PaddleOCRBackend", RecordingCycleBackend)
    monkeypatch.setattr(configuration_module, "load_ocr_pipeline_config", lambda path: configuration)
    monkeypatch.setattr(
        worker_module, "wait_for_parent_release", lambda connection: True
    )
    monkeypatch.setattr(worker_module, "sys", SimpleNamespace(stdout=None, stderr=None))
    pipeline_logger = logging.getLogger("src.ocr_pipeline")
    monkeypatch.setattr(pipeline_logger, "level", pipeline_logger.level)
    monkeypatch.setattr(pipeline_logger, "propagate", pipeline_logger.propagate)
    parent_connection, child_connection = multiprocessing.Pipe()
    thread = threading.Thread(
        target=worker_module.run_ocr_worker,
        args=(child_connection, "unused.yaml"),
        daemon=True,
    )
    thread.start()

    try:
        assert parent_connection.recv() == ("initializing", "导入推理依赖")
        assert parent_connection.recv() == ("initializing", "初始化推理模型")
        assert parent_connection.recv() == ("ready",)

        # 连续三轮复用相同帧编号，并用像素分别标记周期和图片顺序。
        cycle_directions = [(180, 5), (0, 3), (180, 5)]
        for cycle_number, (direction, image_count) in enumerate(cycle_directions, 1):
            parent_connection.send(
                ("recognize", cycle_number, f"cycle-{cycle_number}", image_count)
            )
            images = build_preprocessed_images(image_count)
            for identifier, payload in enumerate(images):
                frame_id, width, height, channels, pixels, metadata = payload
                image = np.full((height, width, channels), direction + identifier)
                image = image.astype(np.uint8)
                image[0, 1, 0] = cycle_number
                parent_connection.send(
                    ("preprocessed", frame_id, width, height, channels, metadata)
                )
                parent_connection.send_bytes(image.tobytes())

                # 各传输批次仅确认接收，不提前调用本轮周期推理。
                received_count = identifier + 1
                if received_count % 2 == 0 or received_count == image_count:
                    assert parent_connection.recv() == (
                        "received", cycle_number, received_count
                    )
                    if received_count < image_count:
                        assert len(cycle_calls) == cycle_number - 1

            # 日志身份和每张图片结果都必须属于当前请求。
            assert parent_connection.recv() == (
                "log", cycle_number, logger_name, logging.DEBUG,
                f"文字组判向 direction={direction} cycle={cycle_number}",
            )
            for identifier in range(image_count):
                kind, request_id, frame_id, result = parent_connection.recv()
                assert (kind, request_id, frame_id) == (
                    "image", cycle_number, f"frame-{identifier}"
                )
                line = result["blocks"][0]["lines"][0]
                assert line["text"] == (
                    f"cycle-{cycle_number}:{direction}:{direction + identifier}"
                )
                assert result["image_path"] is None
            assert parent_connection.recv() == ("complete", cycle_number, image_count)
            assert len(initializations) == 1

        assert cycle_calls == [
            (1, [180, 181, 182, 183, 184], [1] * 5),
            (2, [0, 1, 2], [2] * 3),
            (3, [180, 181, 182, 183, 184], [3] * 5),
        ]
    finally:
        parent_connection.close()
        thread.join(2)
        assert not thread.is_alive()


@pytest.mark.parametrize("failure", [None, "unknown", "model", "count"])
def test_engine_cycle_preserves_coordinates_and_business_failure_boundary(failure):
    calls = []

    class SimulatedBackend:
        def predict_cycle(self, images):
            calls.append(images)
            if failure == "unknown":
                raise TextOrientationUnknownError
            if failure == "model":
                raise RuntimeError("DET 执行失败")
            if failure == "count":
                return []
            return [
                [OCRLine("ABC", [4, 6, 24, 18], 0.98)],
                [OCRLine("DEF", [4, 6, 24, 18], 0.97)],
            ]

    configuration = OcrPipelineConfig(roi=ROIConfig(x=0, y=0, w=40, h=20))
    configuration.filters.discard_edge_lines = False
    engine = BeltOCREngine(configuration, backend=SimulatedBackend())
    images = build_preprocessed_images(2)
    preprocessed_images = [
        (np.frombuffer(image[4], np.uint8).reshape(20, 40, 3), image[5])
        for image in images
    ]

    # 普通方向不确定转换为复核结果，模型故障和结果缺失继续抛错。
    if failure in ("model", "count"):
        with pytest.raises(RuntimeError):
            engine.process_preprocessed_cycle(preprocessed_images)
    else:
        results = engine.process_preprocessed_cycle(preprocessed_images)
        if failure == "unknown":
            assert results == [
                {
                    "image_path": None,
                    "blocks": [],
                    "review_reason": "无法确定文字方向",
                }
            ] * 2
        else:
            assert results[0]["blocks"][0]["lines"][0] == {
                "text": "ABC",
                "bbox": [3, 20, 18, 32],
                "confidence": 0.98,
            }
            assert results[1]["blocks"][0]["lines"][0]["text"] == "DEF"
    assert len(calls) == 1


def test_cycle_ipc_transmits_diagnostics_when_sink_provided(create_protocol_manager):
    """验证传入 diagnostics_sink 时发送 5 元组并接收诊断载荷，身份不匹配时报错。"""
    observed_request = []
    expected_payload = {
        "orientation": {
            "direction": 0,
            "status": "reliable",
        },
        "per_frame_detection": {
            "frame-0": {
                "first_polygons": [],
            },
        },
        "timing": {
            "first_det_ms": 12.5,
        },
    }

    # 正常对端接收 5 元组并在 complete 之前回传 diagnostics 消息。
    def serve_with_diagnostics(connection):
        request = connection.recv()
        observed_request.append(request)
        kind, request_id, cycle_id, image_count, collect_diagnostics = request
        assert kind == "recognize"
        assert collect_diagnostics is True
        header = connection.recv()
        connection.recv_bytes()
        connection.send(("received", request_id, image_count))
        connection.send(("image", request_id, header[1], {"blocks": []}))
        connection.send(("diagnostics", request_id, expected_payload))
        connection.send(("complete", request_id, image_count))

    manager, errors = create_protocol_manager(serve_with_diagnostics)
    sink = {}
    with manager.request("machine-a", "cycle-diag", 3):
        results = manager.recognize_prepared_images(build_preprocessed_images(1), diagnostics_sink=sink)

    assert results == [{"blocks": []}]
    assert observed_request == [("recognize", 1, "cycle-diag", 1, True)]
    assert sink == {**expected_payload, "sent_frame_ids": ["frame-0"]}
    assert errors == []

    # 诊断消息请求编号不匹配时必须拒绝。
    def serve_mismatched_diagnostics(connection):
        _, request_id, _, image_count, _ = connection.recv()
        header = connection.recv()
        connection.recv_bytes()
        connection.send(("received", request_id, image_count))
        connection.send(("image", request_id, header[1], {"blocks": []}))
        connection.send(("diagnostics", request_id + 1, expected_payload))
        connection.send(("complete", request_id, image_count))

    bad_manager, _ = create_protocol_manager(serve_mismatched_diagnostics)
    with bad_manager.request("machine-a", "cycle-diag-bad", 3):
        with pytest.raises(OcrProcessError, match="诊断返回身份或格式不匹配"):
            bad_manager.recognize_prepared_images(build_preprocessed_images(1), diagnostics_sink={})


def test_diagnostics_capture_only_sent_frames(create_protocol_manager, monkeypatch):
    """第二张在发送像素时断管，诊断只登记第一张。"""
    def receive_first_frame(connection):
        _, request_id, _, _, _ = connection.recv()
        connection.recv()
        connection.recv_bytes()
        connection.send(("received", request_id, 1))
        connection.recv()
        connection.recv_bytes()

    manager, _ = create_protocol_manager(receive_first_frame, image_batch_size=1)
    images = build_preprocessed_images(2)
    send_bytes = manager._connection.send_bytes

    def send_first_frame(pixels):
        if pixels == images[1][4]:
            raise BrokenPipeError("图片发送中断")
        send_bytes(pixels)

    monkeypatch.setattr(manager._connection, "send_bytes", send_first_frame)
    diagnostics = {}
    with manager.request("machine-a", "cycle-a", 3):
        with pytest.raises(OcrProcessError, match="图片发送中断"):
            manager.recognize_prepared_images(images, diagnostics_sink=diagnostics)
    assert diagnostics["sent_frame_ids"] == ["frame-0"]


def test_actual_worker_collects_and_restores_cycle_diagnostics(create_worker_connection):
    """验证真实 Worker 还原检测与分组坐标，区分合并组、扩边裁剪和整图兜底。"""
    configuration = OcrPipelineConfig(roi=ROIConfig(x=0, y=0, w=40, h=20))
    configuration.ocr.image_batch_size = 4

    class DiagnosticEngine:
        def __init__(self, config):
            self.config = config

        def process_preprocessed_cycle(self, images, *, diagnostic_callback=None):
            assert diagnostic_callback is not None
            # 第一帧合并两个有效组，第二帧零框后使用整图兜底，第三帧没有阶段产物。
            diagnostic_callback({
                "stage": "detection_pass",
                "pass_name": "first",
                "status": "success",
                "elapsed_ms": 18.4,
                "image_indices": [0, 1],
                "polygons_by_image": [
                    [
                        [[4, 4], [20, 4], [20, 12], [4, 12]],
                        [[22, 4], [28, 4], [28, 12], [22, 12]],
                        [[30, 6], [36, 6], [36, 10], [30, 10]],
                    ],
                    [],
                ],
            })
            diagnostic_callback({
                "stage": "detection_crop_plan",
                "image_index": 0,
                "plan": {
                    "initial_groups": [
                        {
                            "x_min": 4.0,
                            "y_min": 4.0,
                            "x_max": 20.0,
                            "y_max": 12.0,
                            "first_box_indices": [0],
                        },
                        {
                            "x_min": 22.0,
                            "y_min": 4.0,
                            "x_max": 28.0,
                            "y_max": 12.0,
                            "first_box_indices": [1],
                        },
                    ],
                    "filtered_initial_groups": [
                        {
                            "x_min": 30.0,
                            "y_min": 6.0,
                            "x_max": 36.0,
                            "y_max": 10.0,
                            "first_box_indices": [2],
                        },
                    ],
                    "crop_groups": [
                        {
                            "x_min": 4.0,
                            "x_max": 28.0,
                            "first_box_indices": [0, 1],
                        },
                    ],
                    "crops": [
                        {
                            "crop_index": 0,
                            "crop_x1": 2,
                            "crop_x2": 32,
                        },
                        {
                            "crop_index": 1,
                            "crop_x1": 12,
                            "crop_x2": 32,
                        },
                    ],
                    "full_image_fallback": False,
                    "parameters": {
                        "det_initial_group_gap_px": 25,
                        "det_crop_group_gap_px": 300,
                        "det_crop_margin_px": 40,
                    },
                },
            })
            diagnostic_callback({
                "stage": "detection_crop_plan",
                "image_index": 1,
                "plan": {
                    "initial_groups": [],
                    "filtered_initial_groups": [],
                    "crop_groups": [],
                    "crops": [{"crop_x1": 0, "crop_x2": images[1][0].shape[1]}],
                    "full_image_fallback": True,
                },
            })

            # 发送文字组判向结果，帧 0 参与 3 组档投票并被选为代表，帧 1 弃权。
            diagnostic_callback({
                "stage": "orientation",
                "status": "reliable",
                "direction": 0,
                "image_index": 0,
                "elapsed_ms": 1.6,
                "reason": None,
                "candidates": [
                    {
                        "image_index": 0,
                        "group_count": 3,
                        "groups": [
                            {"width": 120.0},
                            {"width": 60.0},
                            {"width": 50.0},
                        ],
                        "height_difference": 2.5,
                        "width_difference": None,
                        "direction": 0,
                        "reason": None,
                    },
                    {
                        "image_index": 1,
                        "group_count": 0,
                        "groups": [],
                        "height_difference": 0.0,
                        "width_difference": None,
                        "direction": None,
                        "reason": "有效文字组不足两个",
                    },
                ],
            })

            # 第一组拆出的上框参与合并，下框随后因高宽比被跳过。
            split_source = [[2, 0], [8, 0], [8, 20], [2, 20]]
            upper_line = [[2, 0], [8, 0], [8, 8], [2, 8]]
            tall_line = [[2, 10], [8, 10], [8, 20], [2, 20]]
            right_fragment = [[10, 0], [18, 0], [18, 8], [10, 8]]
            diagnostic_callback({
                "stage": "detection_pass",
                "pass_name": "second",
                "status": "success",
                "elapsed_ms": 22.6,
                "image_indices": [0],
                "crop_index": 0,
                "preprocessing": {
                    "inverse_transform": [
                        [1.0, 0.0, 2.0],
                        [0.0, 1.0, 4.0],
                    ],
                },
                "polygons_by_image": [[split_source, right_fragment]],
            })
            diagnostic_callback({
                "stage": "second_detection_box_split",
                "image_index": 0,
                "crop_index": 0,
                "raw_polygons": [split_source, right_fragment],
                "polygons": [upper_line, tall_line, right_fragment],
                "source_box_indices": [0, 0, 1],
                "split_box_count": 1,
                "trimmed_box_count": 0,
                "trimmed_source_box_indices": [],
            })
            diagnostic_callback({
                "stage": "second_detection_box_merge",
                "image_index": 0,
                "crop_index": 0,
                "raw_polygons": [upper_line, tall_line, right_fragment],
                "polygons": [
                    [[2, 0], [18, 0], [18, 8], [2, 8]],
                    tall_line,
                ],
                "source_box_indices": [[0, 2], [1]],
            })

            # 第二组复用局部来源 0，削边和原样通过均为一进一出。
            trimmed_source = [[2, 2], [8, 2], [8, 14], [2, 14]]
            trimmed_line = [[2, 6], [8, 6], [8, 14], [2, 14]]
            unchanged_line = [[10, 6], [18, 6], [18, 14], [10, 14]]
            diagnostic_callback({
                "stage": "detection_pass",
                "pass_name": "second",
                "status": "success",
                "elapsed_ms": 3.2,
                "image_indices": [0],
                "crop_index": 1,
                "preprocessing": {"inverse_transform": [[1, 0, 12], [0, 1, 2]]},
                "polygons_by_image": [[trimmed_source, unchanged_line]],
            })
            diagnostic_callback({
                "stage": "second_detection_box_split",
                "image_index": 0,
                "crop_index": 1,
                "raw_polygons": [trimmed_source, unchanged_line],
                "polygons": [trimmed_line, unchanged_line],
                "source_box_indices": [0, 1],
                "split_box_count": 0,
                "trimmed_box_count": 1,
                "trimmed_source_box_indices": [0],
            })
            diagnostic_callback({
                "stage": "detection_final",
                "image_index": 0,
                "summary": {
                    "candidates": [
                        {
                            "polygon": [[4, 4], [20, 4], [20, 12], [4, 12]],
                            "source_box_indices": [0, 2],
                        },
                    ],
                    "skipped_boxes": [
                        {
                            "crop_index": 0,
                            "polygon": tall_line,
                            "ratio": 10 / 6,
                        },
                    ],
                },
            })
            diagnostic_callback({
                "stage": "detection_pass",
                "pass_name": "second",
                "status": "success",
                "elapsed_ms": 0.0,
                "image_indices": [1],
                "crop_index": 0,
                "preprocessing": {"inverse_transform": [[1, 0, 0], [0, 1, 0]]},
                "polygons_by_image": [[]],
            })
            diagnostic_callback({
                "stage": "second_detection_box_split",
                "image_index": 1,
                "crop_index": 0,
                "raw_polygons": [],
                "polygons": [],
                "source_box_indices": [],
                "split_box_count": 0,
                "trimmed_box_count": 0,
                "trimmed_source_box_indices": [],
            })
            diagnostic_callback({
                "stage": "detection_final",
                "image_index": 1,
                "summary": {"candidates": [], "skipped_boxes": []},
            })
            diagnostic_callback({
                "stage": "cycle_timing",
                "recognition_started": True,
                "recognition_elapsed_ms": 31.2,
            })
            return [{"blocks": []} for _ in images]

    connection = create_worker_connection(configuration, DiagnosticEngine)
    images = build_preprocessed_images(3)
    connection.send(("recognize", 1, "cycle-diag-worker", 3, True))
    for frame_id, width, height, channels, pixels, metadata in images:
        connection.send(("preprocessed", frame_id, width, height, channels, metadata))
        connection.send_bytes(pixels)
    assert connection.recv() == ("received", 1, 3)
    assert connection.recv() == ("image", 1, "frame-0", {"blocks": []})
    assert connection.recv() == ("image", 1, "frame-1", {"blocks": []})
    assert connection.recv() == ("image", 1, "frame-2", {"blocks": []})

    kind, request_id, payload = connection.recv()
    assert (kind, request_id) == ("diagnostics", 1)
    assert connection.recv() == ("complete", 1, 3)

    # 核对元数据 (scale=2, off_x=0/1, off_y=7, output_scale=(1.5, 2.0)) 还原后的坐标。
    frame0_det = payload["per_frame_detection"]["frame-0"]
    assert frame0_det["first_polygons"] == [
        [[3, 18], [15, 18], [15, 26], [3, 26]],
        [[16, 18], [21, 18], [21, 26], [16, 26]],
        [[22, 20], [27, 20], [27, 24], [22, 24]],
    ]
    assert frame0_det["initial_groups"] == [
        {
            "bbox": [3, 18, 15, 26],
            "width": 12,
            "height": 8,
            "box_count": 1,
        },
        {
            "bbox": [16, 18, 21, 26],
            "width": 5,
            "height": 8,
            "box_count": 1,
        },
    ]
    assert frame0_det["filtered_initial_groups"] == [
        {
            "bbox": [22, 20, 27, 24],
            "width": 5,
            "height": 4,
            "box_count": 1,
        },
    ]
    assert frame0_det["crops"] == [
        {
            "x1": 2,
            "x2": 24,
            "width": 22,
        },
        {"x1": 9, "x2": 24, "width": 15},
    ]
    assert frame0_det["crop_groups"] == [{"x1": 3, "x2": 21, "width": 18, "box_count": 2}]
    assert frame0_det["group_parameters"] == {
        "initial_group_gap_px": 25,
        "crop_group_gap_px": 300,
        "crop_margin_px": 40,
    }
    assert frame0_det["second_detection_completed"] is True
    assert frame0_det["second_raw_polygons"] == [
        [[3, 18], [8, 18], [8, 38], [3, 38]],
        [[9, 18], [15, 18], [15, 26], [9, 26]],
        [[10, 18], [15, 18], [15, 30], [10, 30]],
        [[16, 22], [22, 22], [22, 30], [16, 30]],
    ]
    assert frame0_det["second_split_changes"] == [
        {
            "kind": "split",
            "source_polygon": [[3, 18], [8, 18], [8, 38], [3, 38]],
            "output_polygons": [
                [[3, 18], [8, 18], [8, 26], [3, 26]],
                [[3, 28], [8, 28], [8, 38], [3, 38]],
            ],
        },
        {
            "kind": "trimmed",
            "source_polygon": [[10, 18], [15, 18], [15, 30], [10, 30]],
            "output_polygons": [[[10, 22], [15, 22], [15, 30], [10, 30]]],
        },
    ]
    assert frame0_det["second_boxes"] == [
        {
            "polygon": [[3, 18], [15, 18], [15, 26], [3, 26]],
            "merged": True,
            "source_count": 2,
        },
    ]
    assert len(frame0_det["second_merge_sources"]) == 2
    assert frame0_det["second_merge_sources"][0] == [[3, 18], [8, 18], [8, 26], [3, 26]]
    assert frame0_det["second_skipped_boxes"] == [
        {
            "polygon": [[3, 28], [8, 28], [8, 38], [3, 38]],
            "ratio": 1.67,
        },
    ]
    frame1_det = payload["per_frame_detection"]["frame-1"]
    assert frame1_det["full_image_fallback"] is True
    assert frame1_det["crop_groups"] == []
    assert frame1_det["crops"] == [{"x1": 2, "x2": 32, "width": 30}]
    assert frame1_det["second_detection_completed"] is True
    assert frame1_det["second_raw_polygons"] == []
    assert frame1_det["second_split_changes"] == []
    assert frame1_det["second_boxes"] == []
    frame2_det = payload["per_frame_detection"]["frame-2"]
    assert "crop_groups" not in frame2_det
    assert frame2_det["second_detection_completed"] is False
    assert "second_raw_polygons" not in frame2_det
    assert "second_split_changes" not in frame2_det

    # 核对判向摘要和阶段耗时。
    assert payload["orientation"]["direction"] == 0
    assert payload["orientation"]["selected_frame_id"] == "frame-0"
    assert payload["orientation"]["voting_group_count"] == 3
    assert payload["orientation"]["votes"] == {"0": 1, "180": 0}
    assert payload["orientation"]["candidates"][0]["voted"] is True
    assert payload["orientation"]["candidates"][0]["is_selected"] is True
    assert payload["orientation"]["candidates"][1]["voted"] is False
    assert payload["orientation"]["candidates"][1]["reason"] == "有效文字组不足两个"
    assert payload["timing"] == {
        "first_det_ms": 18.4,
        "orientation_ms": 1.6,
        "second_det_ms": 25.8,
        "rec_ms": 31.2,
    }
