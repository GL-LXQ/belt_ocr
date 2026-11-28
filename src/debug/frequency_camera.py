"""为频率相机调试页提供预览、截图和连拍。"""

import json
import logging
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

from src.camera.uvc import FrequencyCameraError, open_bound_camera
from src.config_util import FREQUENCY_ROI_FIELDS, validate_frequency_region
from src.exceptions import ConfigurationValidationError, ConflictError, HardwareOwnershipError, ValidationError
from src.runtime.hardware_lock import HardwareOwnershipLock


logger = logging.getLogger(__name__)
DEBUG_SIZES = ((640, 480), (1280, 720), (1920, 1080))
BURST_FPS = 20
BURST_SECONDS = 30
BURST_LIMIT = 600
LEASE_SECONDS = 12
Region = tuple[int, int, int, int]  # 从原图左上角算起，依次为左、上、宽、高。


def crop_sample(frame: np.ndarray, roi: Region | None) -> np.ndarray:
    """取出选框里的原图像素。

    Args:
        frame: 相机读到的一整张 BGR 图片。
        roi: 选框的左、上、宽、高，单位是像素。None 表示全图。

    Returns:
        全图或选中的那块图。选框超出画面时报错。
    """
    if roi is None:
        return frame

    # 用这张图的实际宽高检查选框。
    height, width = frame.shape[:2]
    try:
        left, top, columns, rows = validate_frequency_region(dict(zip(FREQUENCY_ROI_FIELDS, roi)), (width, height))
    except ConfigurationValidationError as error:
        raise ValidationError(str(error)) from error

    # 图片数组先按行取上下范围，再按列取左右范围。
    return frame[top:top + rows, left:left + columns]


def write_sample(path: Path, image: np.ndarray) -> None:
    """把相机的原始像素存为无损 PNG。

    Args:
        path: 最终的 PNG 文件路径。
        image: 要保存的全图或选区。

    Returns:
        无返回值。写完后可以在 path 找到整张图片。
    """
    # 以 PNG 的零压缩级别生成图片。
    success, encoded = cv2.imencode(".png", image, [cv2.IMWRITE_PNG_COMPRESSION, 0])
    if not success:
        raise OSError("PNG 编码失败。")

    # 先把图片写到同目录的临时文件。
    temporary = path.with_suffix(".part")
    try:
        temporary.write_bytes(memoryview(encoded))

        # 写完整后才换成最终文件名。
        temporary.replace(path)
    finally:
        # 清掉写入失败时留下的半张图。
        temporary.unlink(missing_ok=True)


class SampleBurst:
    """在后台把一次连拍的图片存到同一个目录。"""

    def __init__(self, preview: "DebugPreview", roi: Region | None, directory: Path, settings: dict):
        """准备一次后台连拍。

        Args:
            preview: 提供最新相机画面的预览。
            roi: 这批图共用的选框，None 表示全图。
            directory: 本批 PNG 的目录。
            settings: 开拍时的相机标识、尺寸、曝光和选框。

        Returns:
            无返回值。启动 worker 后才开始写图。
        """
        # 记住这批图片的来源和保存设置。
        self.preview = preview
        self.roi = roi
        self.directory = directory
        self.settings = settings

        # 从零开始记录本批的进度。
        self.count = 0
        self.error = ""
        self.started = time.monotonic()
        self.elapsed = 0.0

        # 准备专门写 PNG 的线程。
        self.stop_event = threading.Event()
        self.stop_reason = ""
        self.worker = threading.Thread(target=self.collect_samples, name="frequency-png")

    def request_stop(self, reason: str = "") -> None:
        """在预览锁内交付停拍原因，再唤醒写盘线程。"""
        with self.preview.lock:
            if not self.stop_event.is_set():
                self.stop_reason = reason
                self.stop_event.set()

    def collect_samples(self) -> None:
        """按每秒约 20 张的速度保存新画面。

        Args:
            无。本批的保存设置已在开始连拍时记下。

        Returns:
            无返回值。图片和 parameters.json 放在本批目录内。
        """
        # 记下这批连拍最晚何时结束。
        deadline = self.started + BURST_SECONDS
        next_sample = self.started
        last_sequence = 0

        # 等待下一张图时，拍满 600 张或收到停拍通知就结束。
        try:
            while self.count < BURST_LIMIT and not self.stop_event.wait(max(0.0, next_sample - time.monotonic())):
                # 到 30 秒就停拍，即使还没拍满 600 张。
                now = time.monotonic()
                if now >= deadline:
                    break

                # 从预览线程取出最近一张图。
                with self.preview.lock:
                    sequence, stamp, frame = self.preview.latest

                # 相机还没送来新图时，跳过已经保存的那张。
                if sequence != last_sequence:
                    # 同一批图片必须保持开始连拍时的尺寸。
                    if list(frame.shape[1::-1]) != self.settings["resolution"]:
                        raise FrequencyCameraError("实际分辨率改变，本次连拍已停止。")

                    # 用序号和毫秒时间戳给下一张图片命名。
                    filename = f"{self.count + 1:04d}_{stamp}.png"

                    # 写入本批选定的画面范围。
                    write_sample(self.directory / filename, crop_sample(frame, self.roi))

                    # 成功写完才把这张算进总数。
                    self.count += 1
                    last_sequence = sequence

                # 从下一个可用时间继续拍，跳过写盘时错过的间隔。
                next_sample = min(deadline, max(next_sample + 1 / BURST_FPS, time.monotonic()))
        except (OSError, cv2.error, FrequencyCameraError, ValidationError) as error:
            self.error = f"连拍中止：{error}"
            logger.warning("%s", self.error)
        finally:
            # 整理这次连拍实际保存的张数和耗时。
            with self.preview.lock:
                self.stop_event.set()
                self.error = " ".join(filter(None, (self.stop_reason, self.error)))
            self.elapsed = time.monotonic() - self.started
            parameters = {
                **self.settings,
                "frame_count": self.count,
                "elapsed_seconds": round(self.elapsed, 3),
                "error": self.error,
            }

            # 先把参数写到同目录的临时文件。
            try:
                metadata = self.directory / "parameters.json"
                pending = metadata.with_suffix(".tmp")
                pending.write_text(json.dumps(parameters, ensure_ascii=False, indent=2), encoding="utf-8")

                # 写完才换成正式文件名 parameters.json。
                pending.replace(metadata)
            except OSError as error:
                self.error = f"{self.error} 无法保存连拍参数：{error}".strip()
                logger.error("%s", self.error)

    def get_status(self) -> dict:
        """读取这次连拍的进度。

        Args:
            无。

        Returns:
            active 表示是否还在拍，frame_count 是已保存张数，另外附有目录和错误提示。
        """
        return {
            "active": self.worker.is_alive(),
            "frame_count": self.count,
            "directory": str(self.directory),
            "error": self.error,
        }


class DebugPreview:
    """用一个后台线程读相机，页面和连拍共用它读到的最新图片。"""

    def __init__(self, owner: str, binding: str, size: tuple[int, int], exposure: int, directory: Path):
        """为页面准备一次预览。

        Args:
            owner: 页面给这次预览起的编号。
            binding: 所选相机的固定标识。
            size: 拍摄宽度和高度，单位是像素。
            exposure: 页面要求的整数曝光值。
            directory: 用来保存截图和连拍的样本目录。

        Returns:
            无返回值。启动 worker 后才开始读图。
        """
        # 记住这次预览的页面编号和相机设置。
        self.owner = owner
        self.binding = binding
        self.size = size
        self.directory = directory

        # 分开记录页面想要的曝光和相机报告的曝光。
        self.exposure = exposure
        self.applied_exposure = exposure
        self.exposure_version = 0
        self.applied_version = 0
        self.readback = None
        self.exposure_warning = ""

        # 用同一把锁保护最新图片及其拍摄记录。
        self.lock = threading.Lock()
        self.latest = None
        self.frame_times = deque(maxlen=32)

        # 记下页面上次联系后台的时间。
        self.last_seen = time.monotonic()

        # 首张图有了结果就设置 ready，包括打开失败的情况。
        self.ready = threading.Event()

        # 用 stopped 通知读图线程结束。
        self.stopped = threading.Event()
        self.error = ""

        # 准备负责从相机读图的线程。
        self.burst: SampleBurst | None = None
        self.worker = threading.Thread(target=self.capture_frames, name="frequency-preview")

    def capture_frames(self) -> None:
        """在后台持续更新调试页使用的最新图片。

        Args:
            无。使用打开预览时选定的相机。

        Returns:
            无返回值。第一张图或打开失败的结果通过 ready 通知等待的页面。
        """
        capture = None
        try:
            # 先取得设备锁，避免另一个进程同时占用相机。
            with HardwareOwnershipLock():
                try:
                    # 用调试模式打开相机，驱动拒绝曝光时仍可看画面。
                    capture = open_bound_camera(self.binding, *self.size, self.exposure, strict_exposure=False)
                    self.last_seen = time.monotonic()
                    sequence = 0

                    while not self.stopped.is_set():
                        # 页面太久没发请求时结束预览。
                        with self.lock:
                            if time.monotonic() - self.last_seen > LEASE_SECONDS:
                                break
                            target = self.exposure
                            version = self.exposure_version

                        # 打开相机已应用初始档位；新请求即使数值相同也须重新设置、回读。
                        if version != self.applied_version:
                            capture.set_exposure(target)

                        # 从相机读下一张图。
                        success, frame = capture.read()
                        if not success:
                            if self.stopped.is_set():
                                break
                            raise FrequencyCameraError("摄像头已断开或取帧失败，请刷新设备。")

                        # 记下新图的编号和拍摄时间。
                        sequence += 1
                        with self.lock:
                            self.latest = (sequence, time.time_ns() // 1_000_000, frame)
                            self.frame_times.append(time.monotonic())

                            # 记下读这张图时使用的曝光设置。
                            self.applied_exposure = target
                            self.applied_version = version
                            self.readback = capture.readback
                            self.exposure_warning = capture.exposure_warning

                        # 通知等待首张图的页面可以继续了。
                        self.ready.set()
                except Exception as error:
                    self.error = str(error)
                finally:
                    # 把当前预览标为已停止。
                    with self.lock:
                        self.stopped.set()
                        burst = self.burst

                    # 等连拍线程把最后的图片和参数写完。
                    if burst:
                        burst.request_stop(self.error)
                        burst.worker.join()

                    # 归还这次预览打开的相机。
                    if capture:
                        capture.release()
        except Exception as error:
            # 记下页面可以显示的失败原因。
            reason = "监测运行中，请先停止监测" if isinstance(error, HardwareOwnershipError) else str(error)
            self.error = f"{self.error} {reason}".strip()
        finally:
            if self.error:
                logger.warning("频率调试预览结束：%s", self.error)
            # 打开失败也要唤醒正在等第一张图的页面。
            self.stopped.set()
            self.ready.set()

    def touch(self) -> None:
        """更新页面上次联系后台的时间。

        Args:
            无。

        Returns:
            无返回值。如果预览已经关闭，会报出关闭原因。
        """
        if self.stopped.is_set():
            raise ConflictError(self.error or "调试预览已结束。")
        self.last_seen = time.monotonic()

    def get_frame(self) -> tuple[bytes, dict]:
        """给页面准备一张预览图。

        Args:
            无。

        Returns:
            第一项是整张图的 JPEG 数据，第二项是这张图的读数和连拍进度。
        """
        # 从同一次拍摄记录中取图。
        with self.lock:
            self.touch()
            _, _, frame = self.latest

            # 按最近几张图的拍摄间隔计算实际帧率。
            times = self.frame_times
            elapsed = times[-1] - times[0] if len(times) > 1 else 0
            fps = (len(times) - 1) / elapsed if elapsed > 0 else 0

            # 整理这张图要带给页面的读数。
            state = {
                "width": frame.shape[1],
                "height": frame.shape[0],
                "fps": round(fps, 1),
                "exposure": self.applied_exposure,
                "exposure_version": self.applied_version,
                "target_exposure_version": self.exposure_version,
                "readback": self.readback,
                "exposure_warning": self.exposure_warning,
                "burst": self.burst.get_status() if self.burst else None,
            }

        # 把整张图转成预览用的 JPEG。
        success, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 88])
        if not success:
            raise ConflictError("无法编码预览画面。")
        return (
            jpeg.tobytes(),
            state,
        )

    def set_exposure(self, target: int) -> int:
        """把新曝光留给相机线程在下一次读图前设置。

        Args:
            target: 页面输入的整数曝光值。

        Returns:
            本次目标版本号，随下一张应用成功或带驱动告警的预览图确认。
        """
        with self.lock:
            self.touch()
            if self.burst and self.burst.worker.is_alive():
                raise ConflictError("请先停止连拍再调整曝光。")
            self.exposure = target
            self.exposure_version += 1
            return self.exposure_version

    def save_snapshot(self, roi: Region | None) -> str:
        """把当前画面保存为一张 PNG。

        Args:
            roi: 要保存的选框，None 表示保存全图。

        Returns:
            写好的 PNG 文件的完整路径。
        """
        # 取得最新的原图。
        with self.lock:
            self.touch()
            _, _, frame = self.latest

        # 如果样本目录被移走，在拍摄前重新建好。
        self.directory.mkdir(parents=True, exist_ok=True)

        # 用当前时间给截图命名。
        path = self.directory / f"{datetime.now():%Y%m%d_%H%M%S_%f}.png"

        # 按选框保存原图里的像素。
        write_sample(path, crop_sample(frame, roi))
        return str(path)

    def start_burst(self, roi: Region | None) -> dict:
        """开始一批新的连拍。

        Args:
            roi: 本批要保存的选框，None 表示全图。

        Returns:
            本批的目录、是否还在拍和已保存的张数。
        """
        with self.lock:
            self.touch()

            # 上一批还在拍时拒绝重复开始。
            if self.burst and self.burst.worker.is_alive():
                raise ConflictError("连拍已经开始。")

            # 等相机线程处理完新的曝光值才能开拍。
            if self.applied_version != self.exposure_version:
                raise ConflictError("正在应用曝光，请在回读更新后开始连拍。")

            # 按当前图片的实际尺寸检查选框。
            _, _, frame = self.latest
            crop_sample(frame, roi)

            # 为这次连拍单独建一个以时间命名的目录。
            directory = self.directory / f"{datetime.now():%Y%m%d_%H%M%S_%f}"
            directory.mkdir(parents=True)

            # 保留开始拍摄时的参数，结束时写进 JSON。
            settings = {
                "binding": self.binding,
                "resolution": list(frame.shape[1::-1]),
                "exposure": self.applied_exposure,
                "exposure_readback": self.readback,
                "roi": roi,
            }

            # 让后台线程开始按这组参数存图。
            self.burst = SampleBurst(self, roi, directory, settings)
            self.burst.worker.start()
            return self.burst.get_status()

    def stop_burst(self) -> dict | None:
        """停止当前连拍。

        Args:
            无。

        Returns:
            图片和参数都写好后的连拍进度，还没开始过连拍时为 None。
        """
        with self.lock:
            self.touch()
            burst = self.burst

        # 在预览锁外等连拍线程写完手头的图片。
        if burst:
            burst.request_stop()
            burst.worker.join()
            return burst.get_status()
        return None


class FrequencyCameraDebug:
    """记住当前打开的那一次预览。"""

    def __init__(self, configuration_directory: Path):
        """用配置文件所在的目录定位频率相机的样本目录。"""
        self.directory = (configuration_directory / "../camera_debug/frequency_samples").resolve()
        self.preview: DebugPreview | None = None

    def get_preview(self, owner: str) -> DebugPreview:
        """按页面编号找到当前预览。

        Args:
            owner: 页面打开预览时使用的编号。

        Returns:
            这个页面的预览对象。编号已过期时提示预览已结束。
        """
        if self.preview is None or self.preview.owner != owner:
            raise ConflictError("调试预览已结束。")
        return self.preview

    def assert_switchable(self) -> None:
        """连拍期间禁止打开其他设备或更换分辨率。"""
        preview = self.preview
        if preview:
            with preview.lock:
                if preview.burst and preview.burst.worker.is_alive():
                    raise ConflictError("连拍期间不能切换摄像头或分辨率。")

    def open_preview(self, owner: str, binding: str, size: tuple[int, int], exposure: int) -> dict:
        """为页面打开指定的相机。

        Args:
            owner: 页面给这次预览起的编号。
            binding: 从设备列表选中的相机标识。
            size: 请求的画面宽度和高度。
            exposure: 要写入相机的整数曝光值。

        Returns:
            实际画面大小和当前设备标识。
        """
        # 检查所选分辨率是否属于页面提供的三档。
        if size not in DEBUG_SIZES:
            raise ValidationError("调试分辨率仅支持 640×480、1280×720 或 1920×1080。")

        # 连拍还在进行时拒绝切换设备。
        if self.preview:
            self.assert_switchable()
            # 开新预览前先关掉旧相机。
            self.close_preview()

        # 准备频率相机的样本目录。
        self.directory.mkdir(parents=True, exist_ok=True)

        # 启动这台相机的读图线程。
        preview = DebugPreview(owner, binding, size, exposure, self.directory)
        self.preview = preview
        preview.worker.start()

        # 等第一张图有结果，再判断相机有没有成功打开。
        preview.ready.wait()
        if preview.stopped.is_set():
            preview.worker.join()
            self.preview = None
            raise ConflictError(preview.error or "摄像头未能交付首帧。")

        # 把相机实际读到的宽高发给页面。
        _, _, frame = preview.latest
        return {
            "width": frame.shape[1],
            "height": frame.shape[0],
            "binding": binding,
        }

    def close_preview(self, owner: str | None = None) -> None:
        """关闭指定编号的预览。

        Args:
            owner: 页面打开预览时的编号。传 None 时关闭当前预览。

        Returns:
            无返回值。成功关闭时，连拍和读图线程都已结束。
        """
        preview = self.preview

        # 旧页面迟到的关闭请求不能关掉新页面的相机。
        if preview and (owner is None or owner == preview.owner):
            preview.stopped.set()
            preview.worker.join()
            self.preview = None
