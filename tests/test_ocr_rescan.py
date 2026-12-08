"""验证重扫的双向选图、正式票数以及 OCR 进程边界。"""

import asyncio
from functools import partial
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2
import numpy as np
import pytest

from src.exceptions import OcrAbortedError, OcrProcessError
from src.ocr_pipeline import ocr_engine, rescan
from src.ocr_pipeline.ocr_subprocess import OcrProcess, RescanImageError
from src.ocr_pipeline.ocr_worker import run_ocr_worker
from src.ocr_pipeline.rescan import select_rescan_text
from src.ocr_pipeline.types import OCRLine, RescanResult
from test_two_stage_detection import create_polygon


LONG_CODE = "ABCDEFGHI"


class SimulatedRescanBackend:
    """通过图像角点区分方向并模拟一检和正式识别。"""

    def detect_rescan_batch(self, images):
        assert len(images) <= 8
        plans = []
        for image in images:
            marker = int(image[0, 0, 0])
            opposite_marker = int(image[-1, -1, 0])
            if marker == 229:
                sleep(0.5)
            if marker == 230:
                sleep(2)
            if marker == 240:
                raise RuntimeError("模型执行失败")
            has_noise = 254 in (marker, opposite_marker)
            has_text = marker == 255 and opposite_marker != 0 and not has_noise
            polygons = [True] if has_text or has_noise else []
            plans.append((polygons, {"crops": [{}] if has_text else []}))
        return plans

    def recognize_rescan_batch(self, images, plans):
        assert 0 < len(images) == len(plans) <= 8
        recognized = []
        for image, (_, plan) in zip(images, plans):
            assert plan["crops"]
            assert image[0, 0, 0] == 255
            marker = int(image[-1, -1, 0])
            if marker == 229:
                sleep(0.5)
            lines = [
                OCRLine(text="1234567A", bbox=[4, 5, 11, 9], confidence=0.96),
            ]
            if marker != 2:
                lines.extend([
                    OCRLine(text=LONG_CODE, bbox=[13, 5, 24, 9], confidence=0.97),
                    OCRLine(text="001", bbox=[26, 5, 33, 9], confidence=0.95),
                ])
            recognized.append(lines)
        return recognized


class SimulatedRescanEngine(ocr_engine.BeltOCREngine):
    """仅替换推理模型，保留真实预处理和结果整理。"""

    def __init__(self, configuration):
        super().__init__(configuration, SimulatedRescanBackend())


def run_test_rescan_worker(connection, configuration_path, *, final_selection=select_rescan_text):
    ocr_engine.BeltOCREngine = SimulatedRescanEngine
    rescan.select_rescan_text = final_selection
    run_ocr_worker(connection, configuration_path)


def run_edge_rescan_worker(connection, configuration_path, *, reverse_polygons, keep_reverse):
    """替换 PaddleOCR 模型，在真实重扫子进程中检查推理调用。"""
    forward_polygons = [create_polygon(20, 100), create_polygon(700, 780)]
    detection_results = [[{"dt_polys": forward_polygons}], [{"dt_polys": reverse_polygons}]]
    if keep_reverse:
        detection_results.append([{"dt_polys": [
            create_polygon(45, 100, 210, 230), create_polygon(139, 158, 210, 230),
        ]}])
    detection = SimpleNamespace(predict=Mock(side_effect=detection_results))
    recognition = SimpleNamespace(predict=Mock(return_value=[
        {"rec_text": LONG_CODE, "rec_score": 0.99}, {"rec_text": "1234567A", "rec_score": 0.99},
    ]))
    paddle_models = SimpleNamespace(
        TextDetection=Mock(return_value=detection),
        TextRecognition=Mock(return_value=recognition),
    )

    def check_model_calls(directions, minimum_confidence):
        assert detection.predict.call_count == 2 + int(keep_reverse)
        assert recognition.predict.call_count == int(keep_reverse)
        forward, reverse = detection.predict.call_args_list[:2]
        assert forward.kwargs["input"][0][0, 0, 0] == 1
        assert reverse.kwargs["input"][0][0, 0, 0] == 255
        assert not directions[0]
        assert [frame["frame_id"] for frame in directions[1]] == (["0"] if keep_reverse else [])
        return select_rescan_text(directions, minimum_confidence)

    with patch.dict("sys.modules", {"paddleocr": paddle_models}), patch.object(
        rescan, "select_rescan_text", check_model_calls,
    ):
        run_ocr_worker(connection, configuration_path)


def check_streamed_frames(directions, minimum_confidence, *, frame_count):
    forward, reverse = directions
    assert not forward
    if reverse:
        assert [frame["frame_id"] for frame in reverse] == [str(index) for index in range(frame_count)]
    return select_rescan_text(directions, minimum_confidence)


def delay_final_selection(directions, minimum_confidence):
    sleep(0.8)
    return select_rescan_text(directions, minimum_confidence)


def return_invalid_source_indices(directions, minimum_confidence, *, frame_indices):
    return RescanResult((LONG_CODE, "1234567A"), frame_indices)


@pytest.fixture
def worker_config(tmp_path: Path) -> Path:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "roi:\n  x: 0\n  y: 0\n  w: 40\n  h: 30\npreprocess:\n  enabled: false\n",
        encoding="utf-8",
    )
    return config_path


def encode_frame(marker: int, *, height: int = 30, width: int = 40) -> bytes:
    image = np.zeros((height, width, 3), dtype=np.uint8)
    image[0, 0] = marker
    image[-1, -1] = 255
    encoded, buffer = cv2.imencode(".png", image)
    assert encoded
    return buffer.tobytes()


def make_recognized_frames(frames):
    return [
        {
            "frame_id": str(index),
            "blocks": [{"lines": [
                {"text": text, "bbox": [column * 45, 0, column * 45 + 40, 20], "confidence": confidence}
                for column, (text, confidence) in enumerate(lines)
            ]}],
        }
        for index, lines in enumerate(frames)
    ]


@pytest.mark.parametrize(
    "first, second, expected",
    [
        (
            [[(LONG_CODE, .99), ("1234567A", .99), ("100", .99)]],
            [[(LONG_CODE, .99), ("1234567A", .99), ("001", .99)]],
            None,
        ),
        (
            [[("1234567A", .99), ("100", .99), ("15", .99)] for _ in range(3)],
            [[(LONG_CODE, .95), ("1234567A", .95)]],
            RescanResult((LONG_CODE, "1234567A"), (0,)),
        ),
        (
            [[(LONG_CODE, .99), ("100", .99), ("15", .99)] for _ in range(3)],
            [[(LONG_CODE, .95), ("1234567A", .95)]],
            RescanResult((LONG_CODE, "1234567A"), (0,)),
        ),
        (
            [[(LONG_CODE, .99), ("1234567A", .99)] for _ in range(3)],
            [[(LONG_CODE, .95), ("1234567A", .95), ("001", .95)]],
            RescanResult((LONG_CODE, "1234567A", "001"), (0,)),
        ),
        (
            [[(LONG_CODE, .99), ("1234567A", .99), ("100", .99)]],
            [[(LONG_CODE, .95), ("1234567A", .95), ("001", .95)] for _ in range(2)],
            RescanResult((LONG_CODE, "1234567A", "001"), (0,)),
        ),
        (
            [[(LONG_CODE, .99), ("1234567A", .99), ("100", .99)]],
            [[(LONG_CODE, .95), ("1234567A", .95), ("001", .95)]],
            RescanResult((LONG_CODE, "1234567A", "100"), (0,)),
        ),
        ([[("1234567A", .99)]], [], None),
        ([[("100", .99)]], [[("001", .98)]], None),
    ],
    ids=["tie", "missing-long", "missing-serial", "categories", "votes", "confidence", "serial-only", "no-serial"],
)
def test_scores_whole_direction_with_real_final_selection(first, second, expected):
    directions = make_recognized_frames(first), make_recognized_frames(second)
    assert select_rescan_text(directions, 0.9) == expected
    assert select_rescan_text(directions[::-1], 0.9) == expected


def test_rescan_selects_highest_confidence_source_frame_for_each_formal_line():
    winning = make_recognized_frames([
        [(LONG_CODE, .94), ("1234567A", .99), ("001", .98)],
        [(LONG_CODE, .95), ("1234567A", .96), ("001", .97)],
        [(LONG_CODE, .99), ("1234567A", .95), ("001", .96)],
    ])
    losing = make_recognized_frames([[("1234567A", .99), ("002", .99)]])
    assert select_rescan_text((losing, winning), .9) == RescanResult((LONG_CODE, "1234567A", "001"), (2, 0))


@pytest.mark.asyncio
async def test_rescan_recovers_rotated_only_frames_and_reuses_single_process(worker_config):
    frame_count = 70
    launch_worker = partial(
        run_test_rescan_worker, final_selection=partial(check_streamed_frames, frame_count=frame_count),
    )
    worker = OcrProcess(worker_config, worker=launch_worker)
    await worker.run_operation(worker.initialize)
    process_id = worker.process_id
    requested = []
    image_bytes = encode_frame(1)

    def read_frame(index):
        requested.append(index)
        return image_bytes

    try:
        result = await worker.run_operation(worker.rescan_cycle, "machine", "cycle-1", frame_count, read_frame, 4.0)
        assert requested == list(range(frame_count))
        assert result == RescanResult((LONG_CODE, "1234567A", "001"), (0,))
        result = await worker.run_operation(
            worker.rescan_cycle, "machine", "cycle-zero", 1, lambda _: encode_frame(0), 3.0,
        )
        assert result is None
        assert worker.process_id == process_id
    finally:
        await worker.close_async()


@pytest.mark.asyncio
async def test_rescan_excludes_noise_boxes_before_second_detection(worker_config):
    worker = OcrProcess(worker_config, worker=run_test_rescan_worker)
    await worker.run_operation(worker.initialize)
    frame_count = 65
    text_index = 32
    text_image = encode_frame(1)
    noise_image = encode_frame(254)
    requested = []

    def read_frame(index):
        requested.append(index)
        return text_image if index == text_index else noise_image

    try:
        # 小框仍会被一检看到，但只有旋转后的文字帧能进入二检。
        result = await worker.run_operation(worker.rescan_cycle, "machine", "noise", frame_count, read_frame, 4.0)
        assert result == RescanResult((LONG_CODE, "1234567A", "001"), (text_index,))
        assert requested == list(range(frame_count))
        assert await worker.run_operation(
            worker.rescan_cycle, "machine", "cycle-serial-only", 1, lambda _: encode_frame(2), 3.0,
        ) is None
    finally:
        await worker.close_async()


@pytest.mark.asyncio
@pytest.mark.parametrize("frame_indices", [(), (-1,), (1,)], ids=["empty", "negative", "past-end"])
async def test_rescan_rejects_invalid_source_indices_from_worker(worker_config, frame_indices):
    launch_worker = partial(
        run_test_rescan_worker, final_selection=partial(return_invalid_source_indices, frame_indices=frame_indices),
    )
    worker = OcrProcess(worker_config, worker=launch_worker)
    try:
        await worker.run_operation(worker.initialize)
        with pytest.raises(OcrProcessError, match="来源帧索引无效"):
            await worker.run_operation(worker.rescan_cycle, "machine", "cycle", 1, lambda _: encode_frame(1), 2.0)
    finally:
        await worker.close_async()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reverse_polygons, expected",
    [
        ([create_polygon(70, 150), create_polygon(1274, 1278, 5, 10)], RescanResult((LONG_CODE, "1234567A"), (0,))),
        ([create_polygon(1160, 1250)], None),
    ],
    ids=["reverse-kept", "both-directions-excluded"],
)
async def test_rescan_excludes_edge_frames_per_direction(worker_config, reverse_polygons, expected):
    launch_worker = partial(run_edge_rescan_worker, reverse_polygons=reverse_polygons, keep_reverse=bool(expected))
    worker = OcrProcess(worker_config, worker=launch_worker)
    image_bytes = encode_frame(1, height=80, width=1280)
    try:
        await worker.run_operation(worker.initialize)
        result = await worker.run_operation(worker.rescan_cycle, "machine", "edge", 1, lambda _: image_bytes, 4.0)
        assert result == expected
    finally:
        await worker.close_async()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["decode", "read"])
async def test_bad_cycle_keeps_worker_ready(worker_config, failure):
    worker = OcrProcess(worker_config, worker=run_test_rescan_worker)
    await worker.run_operation(worker.initialize)
    process_id = worker.process_id
    image_bytes = encode_frame(1)
    requested = []

    def read_frame(index):
        requested.append(index)
        if index == 8:
            if failure == "read":
                raise FileNotFoundError("证据图已移走")
            return b"invalid"
        return image_bytes

    try:
        # 第二批遇到坏图时放弃第一批的累计结果，空白周期不能继承旧结果。
        with pytest.raises(RescanImageError, match="第 9 张证据图片"):
            await worker.run_operation(worker.rescan_cycle, "machine", "bad-cycle", 9, read_frame, 2.0)
        assert requested == list(range(9))
        assert not worker.failure
        result = await worker.run_operation(
            worker.rescan_cycle, "machine", "empty-cycle", 1, lambda _: encode_frame(0), 2.0,
        )
        assert result is None
        result = await worker.run_operation(worker.rescan_cycle, "machine", "next-cycle", 1, lambda _: image_bytes, 2.0)
        assert result == RescanResult((LONG_CODE, "1234567A", "001"), (0,))
        assert worker.process_id == process_id
    finally:
        await worker.close_async()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "model", "stop"])
async def test_rescan_clears_process_after_fatal_error_or_stop(worker_config, failure):
    worker = OcrProcess(worker_config, worker=run_test_rescan_worker)
    await worker.run_operation(worker.initialize)
    started = Event()
    image_bytes = encode_frame(240 if failure == "model" else 230)

    def read_frame(_):
        started.set()
        return image_bytes

    try:
        timeout = 0.2 if failure == "timeout" else 3.0
        task = asyncio.create_task(
            worker.run_operation(worker.rescan_cycle, "machine", "cycle", 1, read_frame, timeout),
        )
        if failure == "stop":
            assert await asyncio.to_thread(started.wait, 1.0)
            worker.request_abort()
            with pytest.raises(OcrAbortedError):
                await task
        else:
            with pytest.raises(OcrProcessError) as error:
                await task
            assert error.value.timed_out is (failure == "timeout")
            assert error.value.cycle_id == "cycle"
    finally:
        await worker.close_async()
    assert worker._process is None


@pytest.mark.asyncio
async def test_multiple_batches_renew_deadline_after_each_completed_batch(worker_config):
    worker = OcrProcess(worker_config, worker=run_test_rescan_worker)
    await worker.run_operation(worker.initialize)
    fast_image = encode_frame(1)
    slow_image = encode_frame(229)
    frame_count = 9
    timeout = 1.6
    requested = []

    def read_frame(index):
        requested.append(index)
        return slow_image if index in (0, 8) else fast_image

    try:
        started = monotonic()
        result = await worker.run_operation(worker.rescan_cycle, "machine", "cycle", frame_count, read_frame, timeout)
        assert monotonic() - started > timeout
        assert requested == list(range(frame_count))
        assert result == RescanResult((LONG_CODE, "1234567A", "001"), (0,))
    finally:
        await worker.close_async()


@pytest.mark.asyncio
async def test_first_detection_and_recognition_share_batch_deadline(worker_config):
    worker = OcrProcess(worker_config, worker=run_test_rescan_worker)
    await worker.run_operation(worker.initialize)
    image_bytes = encode_frame(229)
    reads = []

    def read_frame(index):
        reads.append(index)
        return image_bytes

    try:
        # 两个阶段分别在期限内，合计超过同一批的期限。
        with pytest.raises(OcrProcessError) as error:
            await worker.run_operation(worker.rescan_cycle, "machine", "cycle", 1, read_frame, 0.85)
        assert reads == [0]
        assert error.value.timed_out
    finally:
        await worker.close_async()


@pytest.mark.asyncio
async def test_final_selection_uses_last_batch_deadline(worker_config):
    launch_worker = partial(run_test_rescan_worker, final_selection=delay_final_selection)
    worker = OcrProcess(worker_config, worker=launch_worker)
    await worker.run_operation(worker.initialize)
    image_bytes = encode_frame(229)

    try:
        # 双方向识别约一秒，随后终选耗时也计入同一批期限。
        with pytest.raises(OcrProcessError) as error:
            await worker.run_operation(worker.rescan_cycle, "machine", "cycle", 1, lambda _: image_bytes, 1.45)
        assert error.value.timed_out
    finally:
        await worker.close_async()


@pytest.mark.asyncio
async def test_later_batch_deadline_covers_parent_read(worker_config):
    worker = OcrProcess(worker_config, worker=run_test_rescan_worker)
    await worker.run_operation(worker.initialize)
    image_bytes = encode_frame(1)
    requested = []

    def read_frame(index):
        requested.append(index)
        if index == 8:
            sleep(0.9)
        return image_bytes

    try:
        with pytest.raises(OcrProcessError) as error:
            await worker.run_operation(worker.rescan_cycle, "machine", "cycle", 9, read_frame, 0.6)
        assert requested == list(range(9))
        assert error.value.timed_out
    finally:
        await worker.close_async()
    assert worker._process is None
