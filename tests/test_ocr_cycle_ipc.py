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
from src.ocr_pipeline.config import AppConfig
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


@pytest.mark.parametrize("mismatch", ["request", "cycle", "payload_cycle"])
def test_diagnostics_reject_other_request_or_cycle(create_protocol_manager, mismatch):
    # 在正常逐图结果后发送归属错误的独立 CLS 载荷。
    def serve_cycle(connection):
        request_id, cycle_id, received_frames = receive_cycle(connection, 2)
        for header, pixels in received_frames:
            connection.send(("image", request_id, header[1], {"blocks": []}))
        connection.send((
            "cls_diagnostics",
            request_id + (mismatch == "request"),
            "other-cycle" if mismatch == "cycle" else cycle_id,
            {
                "cycle_id": "other-cycle" if mismatch == "payload_cycle" else cycle_id,
                "rounds": [],
            },
        ))

    manager, errors = create_protocol_manager(serve_cycle)
    diagnostics = {}
    with manager.request("machine-a", "cycle-a", 3):
        with pytest.raises(OcrProcessError, match="CLS 诊断请求或周期身份不匹配"):
            manager.recognize_prepared_images(build_preprocessed_images(1), diagnostics)
    assert diagnostics == {}


@pytest.mark.parametrize("after_acknowledgement", [False, True])
def test_worker_model_failure_keeps_original_traceback(
    create_protocol_manager, after_acknowledgement
):
    traceback_text = "Traceback\nRuntimeError: CLS 推理失败\n"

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
        with pytest.raises(OcrProcessError, match="CLS 推理失败") as information:
            manager.recognize_prepared_images(build_preprocessed_images(1))
    assert information.value.traceback_text == traceback_text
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
        with pytest.raises(OcrProcessError):
            manager.recognize_prepared_images(build_preprocessed_images(5))
    assert manager._communication_finished.is_set()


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
            ("log", request_id, logger_name, logging.DEBUG, "CLS calls=1 direction=180")
        )
        connection.send(("image", request_id, frames[0][0][1], {"blocks": []}))
        connection.send(("complete", request_id, len(frames)))

    manager, errors = create_protocol_manager(serve_logged_cycle)
    with manager.request("machine-a", "cycle-a", 3):
        manager.recognize_prepared_images(build_preprocessed_images(1))
    record = next(
        record for record in caplog.records
        if record.getMessage() == "CLS calls=1 direction=180"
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
        monkeypatch.setattr(
            configuration_module, "load_config", lambda path: configuration
        )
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
    configuration = AppConfig()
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
    configuration = AppConfig()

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

    configuration = AppConfig()
    configuration.ocr.image_batch_size = 2
    configuration.filters.discard_edge_lines = False
    initializations = []
    cycle_calls = []
    logger_name = "src.ocr_pipeline.backends.paddle_ocr_backend"

    class RecordingCycleBackend:
        """记录每轮像素来源，并按当前输入生成独立结果和日志。"""

        def __init__(self, configuration, *, edge_margin_px):
            initializations.append(self)

        def predict_cycle(self, images):
            cycle_number = int(images[0][0, 1, 0])
            direction = int(images[0][0, 0, 0])
            pixel_values = [int(image[0, 0, 0]) for image in images]
            cycle_markers = [int(image[0, 1, 0]) for image in images]
            cycle_calls.append((cycle_number, pixel_values, cycle_markers))

            # 输出当前周期调试日志和按图片顺序排列的文字行。
            logging.getLogger(logger_name).debug(
                "CLS calls=1 direction=%s cycle=%s", direction, cycle_number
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
    monkeypatch.setattr(configuration_module, "load_config", lambda path: configuration)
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
                f"CLS calls=1 direction={direction} cycle={cycle_number}",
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
                raise RuntimeError("CLS 执行失败")
            if failure == "count":
                return []
            return [
                [OCRLine("ABC", [4, 6, 24, 18], 0.98)],
                [OCRLine("DEF", [4, 6, 24, 18], 0.97)],
            ]

    configuration = AppConfig()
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
                    "review_reason": "无法确定文字方向。",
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
