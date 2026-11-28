"""将皮带相机连拍的原始帧交给独立线程写盘。"""

from collections import deque
import json
import logging
from pathlib import Path
import threading
import time

import cv2

from src.camera.hikrobot_sdk import CameraFrame, convert_mono8_frame_to_array
from src.debug.frequency_camera import write_sample


logger = logging.getLogger(__name__)
BURST_SECONDS = 5
BURST_LIMIT = 600
FULL_SAMPLE_INTERVAL = 1 / 20
MAX_PENDING_FRAMES = 32
MAX_PENDING_BYTES = 64 * 1024 * 1024


class BeltBurst:
    """以有界队列保存一批连续的硬件 ROI 帧或按节奏抽取的全幅帧。"""

    def __init__(self, directory: Path, parameters: dict, counters: dict[str, int]):
        """创建本批目录并启动 PNG 写盘线程。

        Args:
            directory: 本次连拍使用的独立目录。
            parameters: 开拍时的模式、尺寸、选区和设备读回。
            counters: 开拍时的相机累计坏帧与丢包计数。
        """
        directory.mkdir(parents=True)
        self.directory = directory
        self.parameters = parameters
        self.initial_counters = dict(counters)
        self.counters = dict(counters)
        self.hardware_roi = parameters["mode"] == "roi"
        self.size = (parameters["width"], parameters["height"])
        self.capacity = max(1, min(MAX_PENDING_FRAMES, MAX_PENDING_BYTES // (self.size[0] * self.size[1])))
        self.pending: deque[CameraFrame] = deque()
        self.changed = threading.Condition()
        self.started_at = time.monotonic()
        self.deadline = self.started_at + BURST_SECONDS
        self.next_sample = self.started_at
        self.finished_at: float | None = None
        self.last_frame_number: int | None = None
        self.received_count = 0
        self.accepted_count = 0
        self.written_count = 0
        self.error = ""
        self.worker = threading.Thread(target=self._write_frames, name="belt-png")
        self.worker.start()

    def offer(self, frame: CameraFrame | None, counters: dict[str, int]) -> None:
        """把新到的原始帧加入队列，同步更新本批坏帧与丢包统计。

        Args:
            frame: SDK 交付的原始帧。无数据或丢弃坏帧时为 None。
            counters: 本次取帧后相机累计坏帧与丢包计数。
        """
        with self.changed:
            if self.finished_at is not None:
                return
            now = time.monotonic()
            if now >= self.deadline:
                self._finish_capture(self.deadline)
                return

            bad_frame = counters["bad_frame_count"] > self.counters["bad_frame_count"]
            self.counters = dict(counters)
            if self.hardware_roi and bad_frame:
                self._finish_capture(now, "连拍中止：相机报告坏帧或丢包，已保留连续帧。")
                return
            if frame is None:
                return
            self.received_count += 1

            # 硬件 ROI 保留每张有效帧，遇到相机帧号跳变时结束本批。
            if not self.hardware_roi and now < self.next_sample:
                return
            if self.hardware_roi and self.last_frame_number is not None:
                expected_frame_number = (self.last_frame_number + 1) & 0xFFFFFFFF
                if frame.frame_number != expected_frame_number:
                    self._finish_capture(now, "连拍中止：相机帧号不连续，已保留连续帧。")
                    return

            if (frame.width, frame.height) != self.size:
                self._finish_capture(now, "连拍中止：相机实际分辨率改变。")
                return
            if len(self.pending) >= self.capacity:
                self._finish_capture(now, "连拍中止：写盘队列已满，硬盘写入速度跟不上采集。")
                return

            # 取帧线程只交付原始帧，编码和文件操作都在写盘线程执行。
            self.pending.append(frame)
            self.accepted_count += 1
            self.last_frame_number = frame.frame_number
            self.next_sample = now + FULL_SAMPLE_INTERVAL
            if self.accepted_count == BURST_LIMIT:
                self._finish_capture(now)
            else:
                self.changed.notify()

    def _finish_capture(self, now: float, error: str = "") -> None:
        """在持有队列锁时停止收帧并唤醒写盘线程。"""
        if self.finished_at is None:
            self.finished_at = min(now, self.deadline)
        if error and not self.error:
            self.error = error
        self.changed.notify_all()

    def request_stop(self, error: str = "") -> None:
        """结束采样，让写盘线程保存已接受的连续前缀。"""
        with self.changed:
            if self.finished_at is None:
                self._finish_capture(time.monotonic(), error)

    def _write_frames(self) -> None:
        """按接收顺序保存 PNG，结束后写入采集参数和终止原因。"""
        try:
            while True:
                with self.changed:
                    while not self.pending and self.finished_at is None:
                        remaining = self.deadline - time.monotonic()
                        if remaining <= 0:
                            self._finish_capture(self.deadline)
                        else:
                            self.changed.wait(remaining)
                    if not self.pending:
                        break
                    frame = self.pending.popleft()

                # PNG 编码和文件写入不持有队列锁。
                path = self.directory / f"{self.written_count + 1:04d}.png"
                write_sample(path, convert_mono8_frame_to_array(frame))
                with self.changed:
                    self.written_count += 1
        except (OSError, cv2.error) as error:
            with self.changed:
                self._finish_capture(time.monotonic(), f"连拍中止：{error}")
                self.pending.clear()
        finally:
            self._write_parameters()
            if self.error:
                logger.warning("%s", self.error)

    def _write_parameters(self) -> None:
        """发布实际连拍时长、有效收帧速度和本批丢包计数。"""
        with self.changed:
            if self.finished_at is None:
                self._finish_capture(time.monotonic(), "连拍写盘线程意外结束。")
            elapsed = self.finished_at - self.started_at
            parameters = {
                **self.parameters,
                **{name: value - self.initial_counters[name] for name, value in self.counters.items()},
                "frame_count": self.written_count,
                "elapsed_seconds": round(elapsed, 3),
                "received_fps": round(self.received_count / elapsed, 3) if elapsed > 0 else 0,
                "error": self.error,
            }

        metadata = self.directory / "parameters.json"
        pending = metadata.with_suffix(".tmp")
        try:
            pending.write_text(json.dumps(parameters, ensure_ascii=False, indent=2), encoding="utf-8")
            pending.replace(metadata)
        except OSError as error:
            with self.changed:
                self.error = f"{self.error} 无法保存连拍参数：{error}".strip()

    def get_status(self) -> dict:
        """返回写盘是否仍在进行、已完成张数、保存目录和错误。"""
        with self.changed:
            return {
                "active": self.worker.is_alive(),
                "frame_count": self.written_count,
                "directory": str(self.directory),
                "error": self.error,
            }
