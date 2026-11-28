"""验证皮带连拍按模式保存原始像素并只保留连续帧。"""

import json
from pathlib import Path
from threading import Event, Semaphore
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from ocr_debug.debug_displacement_filter import run_displacement_debug
from src.camera.hikrobot_sdk import CameraFrame, PIXEL_TYPE_MONO8
from src.debug import belt_samples


COUNTERS = {"lost_packet_count": 20, "bad_frame_count": 7}


def make_frame(number: int, value: int) -> CameraFrame:
    return CameraFrame("BELT001", number, 0, 0, 0, 16, 48, PIXEL_TYPE_MONO8, 0, bytes([value]) * (16 * 48))


def start_burst(directory: Path, mode: str = "roi") -> belt_samples.BeltBurst:
    return belt_samples.BeltBurst(directory, {
        "serial": "BELT001",
        "mode": mode,
        "width": 16,
        "height": 48,
        "roi": [0, 0, 16, 48] if mode == "roi" else [4, 8, 12, 32],
        "motion_band": [8, 40],
        "target_fps": 160 if mode == "roi" else None,
        "readback_fps": 160 if mode == "roi" else None,
        "optics": {"exposure_us": {"value": 80}, "gain_db": {"value": 0}, "strobe_enabled": True},
    }, COUNTERS)


def read_samples(burst: belt_samples.BeltBurst) -> tuple[list[np.ndarray], dict]:
    burst.worker.join(timeout=2)
    assert not burst.get_status()["active"]
    images = [
        cv2.imdecode(np.frombuffer(path.read_bytes(), dtype=np.uint8), cv2.IMREAD_UNCHANGED)
        for path in sorted(burst.directory.glob("*.png"))
    ]
    metadata = json.loads((burst.directory / "parameters.json").read_text(encoding="utf-8"))
    assert metadata["frame_count"] == len(images) == burst.get_status()["frame_count"]
    assert metadata["error"] == burst.get_status()["error"]
    return images, metadata


def test_roi_burst_writes_every_frame_including_frame_counter_wrap(tmp_path, monkeypatch):
    monkeypatch.setattr(belt_samples, "BURST_LIMIT", 3)
    burst = start_burst(tmp_path / "roi")
    for number, value in zip([0xFFFFFFFF, 0, 1, 2], [10, 20, 30, 40]):
        burst.offer(make_frame(number, value), COUNTERS)

    images, metadata = read_samples(burst)
    assert [int(image[0, 0]) for image in images] == [10, 20, 30]
    assert all(image.shape == (48, 16) and image.dtype == np.uint8 for image in images)
    assert metadata["target_fps"] == metadata["readback_fps"] == 160
    assert metadata["serial"] == "BELT001"
    assert metadata["received_fps"] > 0
    assert metadata["bad_frame_count"] == metadata["lost_packet_count"] == 0
    assert metadata["error"] == ""


def test_roi_burst_at_160_fps_saves_up_to_600_frames_in_sequence(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=10.0)
    monkeypatch.setattr(belt_samples, "time", SimpleNamespace(monotonic=lambda: clock.now))
    available = Semaphore(16)
    write_sample = belt_samples.write_sample

    def write_and_signal(path, image):
        write_sample(path, image)
        available.release()

    monkeypatch.setattr(belt_samples, "write_sample", write_and_signal)
    burst = start_burst(tmp_path / "fast")

    try:
        for number in range(1, 602):
            assert available.acquire(timeout=2)
            clock.now = 10.0 + number / 160
            burst.offer(make_frame(number, number % 256), COUNTERS)
    finally:
        burst.request_stop()

    images, metadata = read_samples(burst)
    assert [int(image[0, 0]) for image in images] == [number % 256 for number in range(1, 601)]
    assert metadata["received_fps"] == 160
    assert metadata["elapsed_seconds"] == 3.75
    assert metadata["error"] == ""


def test_full_burst_keeps_full_image_and_uses_sample_interval(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=10.0)
    monkeypatch.setattr(belt_samples, "time", SimpleNamespace(monotonic=lambda: clock.now))
    burst = start_burst(tmp_path / "full", "full")

    for index, elapsed in enumerate((0.0, 0.025, 0.055, 0.09, 0.12), 1):
        clock.now = 10.0 + elapsed
        burst.offer(make_frame(index, index * 10), COUNTERS)
    burst.request_stop()

    images, metadata = read_samples(burst)
    assert [int(image[0, 0]) for image in images] == [10, 30, 50]
    assert all(image.shape == (48, 16) for image in images)
    assert metadata["roi"] == [4, 8, 12, 32]
    assert metadata["elapsed_seconds"] == 0.12
    assert metadata["received_fps"] == pytest.approx(5 / 0.12, abs=0.001)


def test_burst_ends_at_deadline_without_camera_frames(tmp_path, monkeypatch):
    monkeypatch.setattr(belt_samples, "BURST_SECONDS", 0.03)
    images, metadata = read_samples(start_burst(tmp_path / "idle"))
    assert not images
    assert metadata["elapsed_seconds"] == 0.03


@pytest.mark.parametrize("fault", ["bad_frame", "sequence_gap"])
def test_roi_burst_aborts_at_camera_gap(tmp_path, fault):
    burst = start_burst(tmp_path / fault)
    burst.offer(make_frame(1, 100), COUNTERS)
    if fault == "bad_frame":
        burst.offer(None, {"lost_packet_count": 24, "bad_frame_count": 8})
    else:
        burst.offer(make_frame(3, 200), COUNTERS)
    burst.offer(make_frame(4, 240), {"lost_packet_count": 30, "bad_frame_count": 9})

    images, metadata = read_samples(burst)
    assert [int(image[0, 0]) for image in images] == [100]
    if fault == "bad_frame":
        assert "坏帧" in metadata["error"]
        assert (metadata["bad_frame_count"], metadata["lost_packet_count"]) == (1, 4)
    else:
        assert "帧号不连续" in metadata["error"]
        assert metadata["bad_frame_count"] == metadata["lost_packet_count"] == 0


def test_full_queue_reports_immediately_and_saves_only_accepted_prefix(tmp_path, monkeypatch):
    writing = Event()
    release_writer = Event()
    write_sample = belt_samples.write_sample

    def slow_write(path, image):
        if not writing.is_set():
            writing.set()
            assert release_writer.wait(2)
        write_sample(path, image)

    monkeypatch.setattr(belt_samples, "MAX_PENDING_FRAMES", 1)
    monkeypatch.setattr(belt_samples, "write_sample", slow_write)
    burst = start_burst(tmp_path / "overflow")

    try:
        burst.offer(make_frame(1, 10), COUNTERS)
        assert writing.wait(2)
        burst.offer(make_frame(2, 20), COUNTERS)
        burst.offer(make_frame(3, 30), COUNTERS)
        assert burst.get_status()["frame_count"] == 0
        assert "写盘队列已满" in burst.get_status()["error"]
        burst.offer(make_frame(4, 40), COUNTERS)
    finally:
        release_writer.set()

    images, metadata = read_samples(burst)
    assert [int(image[0, 0]) for image in images] == [10, 20]
    assert "写盘队列已满" in metadata["error"]


def test_disk_failure_stops_without_waiting_for_another_frame(tmp_path, monkeypatch):
    write_sample = belt_samples.write_sample

    def fail_second_write(path, image):
        if path.name == "0002.png":
            raise OSError("磁盘空间不足")
        write_sample(path, image)

    monkeypatch.setattr(belt_samples, "write_sample", fail_second_write)
    burst = start_burst(tmp_path / "disk-full")
    burst.offer(make_frame(1, 10), COUNTERS)
    burst.offer(make_frame(2, 20), COUNTERS)

    images, metadata = read_samples(burst)
    assert len(images) == 1
    assert "磁盘空间不足" in metadata["error"]


@pytest.mark.parametrize("mode", ["full", "roi"])
def test_offline_displacement_accepts_exported_folder(tmp_path, monkeypatch, mode):
    monkeypatch.setattr(belt_samples, "BURST_LIMIT", 1)
    burst = start_burst(tmp_path / "samples", mode)
    burst.offer(make_frame(1, 120), COUNTERS)
    _, metadata = read_samples(burst)
    x, y, width, height = metadata["roi"]
    top, bottom = metadata["motion_band"]
    config = tmp_path / "replay.yaml"
    config.write_text(
        f"roi: {{x: {x}, y: {y}, w: {width}, h: {height}}}\n"
        f"camera:\n  displacement_filter: {{motion_roi_top: {top}, motion_roi_bottom: {bottom}}}\n",
        encoding="utf-8",
    )

    report = run_displacement_debug(
        [burst.directory], tmp_path / "report", configuration_path=config, input_is_roi=mode == "roi",
    )
    assert report["summary"]["image_count"] == 1
    assert report["frames"][0]["roi_size"] == [width, height]
    assert report["frames"][0]["roi_offset"] == [x, y]
