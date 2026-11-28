"""管理海康调试取流、硬件参数和预览租约。"""

from collections import deque
from concurrent.futures import Future
from datetime import datetime
from pathlib import Path
import logging
import math
import threading
import time

import cv2

from src.camera.hikrobot_sdk import (
    OPTIONAL_NODE_ERROR_CODES,
    PIXEL_TYPE_MONO8,
    CameraFrame,
    convert_mono8_frame_to_array,
    load_mvs_sdk,
)
from src.capture_fps import validate_capture_fps
from src.config_util import MIN_MOTION_HEIGHT, load_config, validate_motion_band
from src.debug.belt_samples import BeltBurst
from src.debug.frequency_camera import LEASE_SECONDS, write_sample
from src.exceptions import CameraParameterError, ConfigurationValidationError, ConflictError, MvsError, ValidationError
from src.runtime.hardware_lock import HardwareOwnershipLock


logger = logging.getLogger(__name__)
MIN_FRAME_WAIT = 3
Region = tuple[int, int, int, int]
MotionBand = tuple[int, int]


def frame_wait_seconds(exposure_us: float, target_fps: float | None, resulting_fps: float | None) -> float:
    """按当前曝光和较慢的有效帧率，给连续取流预留三个周期。"""
    timeout = max(MIN_FRAME_WAIT, 3 * exposure_us / 1_000_000)
    for rate in (target_fps, resulting_fps):
        if rate is not None and math.isfinite(rate) and rate > 0:
            timeout = max(timeout, 3 / rate)
    return timeout


class BeltPreview:
    """让同一线程独占 SDK，向页面和写盘线程分发已复制的原始图。"""

    def __init__(self, directory, configuration, sdk_factory, owner, serial, roi, motion_band, target_fps):
        self.directory = directory
        self.configuration = configuration
        self.sdk_factory = sdk_factory
        self.owner = owner
        self.serial = serial
        self.roi = roi
        self.motion_band = motion_band
        self.roi_target_fps = target_fps
        self.mode = "full"
        self.target_fps = None
        self.readback_fps = None
        self.fps_range = None
        self.resulting_frame_rate = None
        self.optics = {}
        self.exposure_us = 0.0
        self.optics_warnings = {}
        self.fps_warning = ""
        self.saved_roi_warning = ""
        self.latest = None
        self.frame_times = deque(maxlen=32)
        self.counters = {}
        self.burst = None

        # 硬件读写只在取流线程，状态供预览和连拍入口短暂持锁读取。
        self.lock = threading.Lock()
        self.lease = threading.Condition(self.lock)
        self.commands = deque()
        self.last_seen = time.monotonic()
        self.lease_pinned = False
        self.stopped = threading.Event()
        self.ready = Future()
        self.error = ""
        self.cleanup_error = ""
        self.ownership = HardwareOwnershipLock()
        self.timeout_ms = min(100, max(1, int(configuration.camera_timeout_ms)))
        self.worker = threading.Thread(target=self.run, name="belt-preview")

    def run(self) -> None:
        """初始化、取流和关闭 SDK，整个生命周期保持设备所有权。"""
        sdk = None
        failure = None
        try:
            self.ownership.acquire()
            sdk = self.sdk_factory(self.configuration.mvs_development_directory, self.configuration.mvs_dll_directory)
            self.sdk = sdk
            self.camera = sdk.open_camera(self.serial, pixel_format="Mono8", image_region=None)
            self.geometry = self.camera.sensor_geometry
            self.full_region = (0, 0, self.geometry["width"], self.geometry["height"])
            self.output_region = self.full_region

            # 旧库参数过期时保留全幅预览，页面可以重新框选后再保存。
            if self.roi is not None:
                try:
                    self.validate_region(self.roi)
                    self.validate_band(self.roi, self.motion_band)
                except ValidationError as error:
                    self.saved_roi_warning = f"已保存的皮带 ROI 或位移条带不可用，请重新框选：{error}"
                    self.roi = self.motion_band = None

            warnings, _ = self.apply_optics(self.system_optics(), formal=True)
            self.readback_fps, self.fps_range, self.resulting_frame_rate = self.configure_rate(None)
            self.optics = self.read_optics(warnings)
            self.optics_warnings = warnings
            timeout = frame_wait_seconds(self.exposure_us, self.target_fps, self.resulting_frame_rate)
            self.record_frame(self.start_stream(self.full_region, timeout))
            last_frame_at = self.latest.received_monotonic
            with self.lock:
                self.last_seen = time.monotonic()
                self.ready.set_result(self.status())

            while not self.stopped.is_set():
                with self.lock:
                    if not self.lease_pinned and time.monotonic() - self.last_seen > LEASE_SECONDS:
                        self.error = "调试预览租约已到期。"
                        self.stopped.set()
                        break
                    command = self.commands.popleft() if self.commands else None
                if command is not None:
                    operation, arguments, pending = command
                    command_started = time.monotonic()
                    try:
                        pending.set_result(operation(*arguments))
                    except (MvsError, ValidationError, ConflictError) as error:
                        pending.set_exception(error)
                        if self.stopped.is_set() or self.camera.faulted or not self.camera.grabbing:
                            raise
                    except BaseException as error:
                        pending.set_exception(error)
                        raise
                    # 命令占用 SDK 线程期间无法取帧；成功重开流则从新首帧起算。
                    command_finished = time.monotonic()
                    command_duration = command_finished - command_started
                    last_frame_at = max(self.latest.received_monotonic, last_frame_at + command_duration)
                    with self.lock:
                        self.last_seen = time.monotonic()

                frame = self.read_frame(self.output_region)
                if frame is not None:
                    last_frame_at = frame.received_monotonic
                elif not self.stopped.is_set() and time.monotonic() - last_frame_at >= self.frame_timeout:
                    raise MvsError(f"相机连续 {self.frame_timeout:g} 秒未输出有效帧，调试预览已停止。")
                self.record_frame(frame)
        except Exception as error:
            failure = error
            self.error = str(error)
            logger.warning("皮带调试预览结束，序列号 %s：%s", self.serial, error)
        finally:
            # 停止接收命令，再等连续样本写完，最后释放 SDK 与设备锁。
            with self.lease:
                self.stopped.set()
                pending_commands = list(self.commands)
                self.commands.clear()
                self.lease.wait_for(lambda: not self.lease_pinned)
                burst = self.burst
            for _, _, pending in pending_commands:
                pending.set_exception(ConflictError(self.error or "调试预览已结束。"))
            if burst is not None:
                burst.request_stop(self.error)
                burst.worker.join()
            try:
                if sdk is not None:
                    sdk.close()
            except Exception as error:
                self.cleanup_error = str(error)
                logger.exception("皮带调试预览清理失败，保留设备锁")
            else:
                self.ownership.release()
            finally:
                if not self.ready.done():
                    self.ready.set_exception(failure or ConflictError("调试预览已结束。"))

    def read_frame(self, region: Region) -> CameraFrame | None:
        frame = self.camera.read_frame(self.stopped, self.timeout_ms)
        if frame is not None and (frame.pixel_type != PIXEL_TYPE_MONO8 or (frame.width, frame.height) != region[2:]):
            raise MvsError("设备返回的图像与已确认的 Mono8 输出区域不一致。")
        return frame

    def start_stream(self, region: Region, timeout: float) -> CameraFrame:
        """启动连续取流，等到与本次设置匹配的首帧。"""
        self.camera.start_grabbing()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self.stopped.is_set():
            frame = self.read_frame(region)
            if frame is not None:
                self.frame_timeout = timeout
                return frame
        raise MvsError(f"相机未在 {timeout:g} 秒内输出首帧。")

    def record_frame(self, frame: CameraFrame | None) -> None:
        counters = {
            "lost_packet_count": self.camera.lost_packet_count,
            "bad_frame_count": self.camera.abnormal_image_count,
            "packet_loss_frame_count": self.camera.packet_loss_frame_count,
            "invalid_payload_frame_count": self.camera.invalid_payload_frame_count,
        }
        with self.lock:
            self.counters = counters
            if frame is not None:
                self.latest = frame
                self.frame_times.append(frame.received_monotonic)
            burst = self.burst
            if burst is not None and burst.worker.is_alive():
                burst.offer(frame, counters)

    def touch(self) -> None:
        """在状态锁内刷新租约，已经过期的预览拒绝新命令。"""
        if self.stopped.is_set():
            raise ConflictError(self.error or "调试预览已结束。")
        self.last_seen = time.monotonic()

    def ensure_idle(self) -> None:
        """在状态锁内检查连拍期间禁止的操作。"""
        if self.burst is not None and self.burst.worker.is_alive():
            raise ConflictError("请先停止连拍再执行此操作。")

    def dispatch(self, operation, *arguments):
        """把硬件操作交给取流线程，等待该次操作的结果。"""
        pending = Future()
        with self.lock:
            self.touch()
            self.ensure_idle()
            self.commands.append((operation, arguments, pending))
        try:
            return pending.result()
        except MvsError as error:
            raise ConflictError(str(error)) from error

    def status(self) -> dict:
        """在状态锁内汇总本次预览的设置、接收速率与样本进度。"""
        timestamps = self.frame_times
        elapsed = timestamps[-1] - timestamps[0] if len(timestamps) > 1 else 0
        fps = (len(timestamps) - 1) / elapsed if elapsed > 0 else 0
        warnings = [*self.optics_warnings.values()]
        if self.fps_warning:
            warnings.append(self.fps_warning)
        return {
            "serial": self.serial,
            "mode": self.mode,
            "width": self.output_region[2],
            "height": self.output_region[3],
            "roi": self.roi,
            "motion_band": self.motion_band,
            "geometry": self.geometry,
            "target_fps": self.target_fps,
            "roi_target_fps": self.roi_target_fps,
            "readback_fps": self.readback_fps,
            "fps_range": self.fps_range,
            "fps": round(fps, 1),
            "resulting_frame_rate": self.resulting_frame_rate,
            "lost_packet_count": self.counters["lost_packet_count"],
            "bad_frame_count": self.counters["bad_frame_count"],
            "mean_brightness": None,
            "optics": self.optics.copy(),
            "warnings": warnings,
            "saved_roi_warning": self.saved_roi_warning,
            "burst": self.burst.get_status() if self.burst is not None else None,
        }

    def get_status(self) -> dict:
        """返回状态并续租，供页面确认硬件参数和连拍进度。"""
        with self.lock:
            self.touch()
            return self.status()

    def get_frame(self) -> tuple[bytes, dict]:
        """按页面拉取节奏编码 JPEG 和计算亮度，取流线程只保留原始帧。"""
        with self.lock:
            self.touch()
            frame = self.latest
            state = self.status()
        image = convert_mono8_frame_to_array(frame)
        state["mean_brightness"] = round(cv2.mean(image)[0], 1)
        success, jpeg = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 88])
        if not success:
            raise ConflictError("无法编码预览画面。")
        return jpeg.tobytes(), state

    def validate_region(self, roi: Region) -> None:
        """按传感器尺寸和实际节点步进检查编辑后的绝对 ROI。"""
        x, y, width, height = roi
        for name, value in zip(("x", "y", "width", "height"), roi):
            limits = self.geometry["nodes"][name]
            minimum, maximum, step = limits["min"], limits["max"], limits["inc"]
            if type(value) is not int or not minimum <= value <= maximum or (value - minimum) % step:
                raise ValidationError(f"ROI {name} 须在 {minimum}～{maximum} 内并按 {step} px 步进。", field=f"roi_{name}")
        if height < MIN_MOTION_HEIGHT:
            raise ValidationError(f"皮带相机 ROI 高度至少为 {MIN_MOTION_HEIGHT} px。", field="roi_height")
        if x + width > self.geometry["width"] or y + height > self.geometry["height"]:
            raise ValidationError("皮带 ROI 超出相机传感器范围。")

    @staticmethod
    def validate_band(roi: Region, motion_band: MotionBand | None) -> None:
        """复用正式运行的绝对行号和 32 px 条带校验。"""
        if motion_band is None:
            raise ValidationError("请框选位移条带。")
        try:
            validate_motion_band(*motion_band, roi[1], roi[3])
        except ConfigurationValidationError as error:
            raise ValidationError(str(error), field=error.field) from error

    @staticmethod
    def validate_fps(target_fps: float) -> float:
        try:
            return validate_capture_fps(target_fps)
        except ValueError as error:
            raise ValidationError(str(error), field="target_fps") from error

    def configure_rate(self, target_fps: float | None) -> tuple[float | None, dict | None, float | None]:
        """应用固定帧率并严格读回，或在全幅恢复自由运行。"""
        if target_fps is None:
            self.camera.set_frame_rate_control(False)
            readback = None
        else:
            readback = self.camera.prepare_capture_fps(target_fps)
        fps_range = self.read_rate_range(target_fps is None)
        resulting = self.camera.resulting_frame_rate
        if target_fps is None:
            resulting = self.camera.read_resulting_frame_rate(None)
        return readback, fps_range, resulting

    def read_rate_range(self, unrestricted: bool, *, keep_previous: bool = False) -> dict | None:
        """自由跑时如有需要，在停流状态暂时启用节点读取允许范围。"""
        fallback = self.fps_range if keep_previous else None
        try:
            limits = self.camera.read_float_parameter("AcquisitionFrameRate")
        except CameraParameterError:
            if self.camera.faulted:
                raise
            if not unrestricted or self.camera.grabbing:
                return fallback
            try:
                self.camera.set_frame_rate_control(True)
            except CameraParameterError:
                if self.camera.faulted:
                    raise
                self.camera.set_frame_rate_control(False)
                return fallback
            try:
                limits = self.camera.read_float_parameter("AcquisitionFrameRate")
            except CameraParameterError:
                if self.camera.faulted:
                    raise
                return fallback
            finally:
                self.camera.set_frame_rate_control(False)
        return {"min": limits["min"], "max": limits["max"]}

    def set_mode(self, mode: str, roi: Region | None, motion_band: MotionBand | None, target_fps: float | None) -> dict:
        """停流切换全幅或硬件 ROI，失败时恢复上一套可用设置。"""
        return self.dispatch(self.change_mode, mode, roi, motion_band, target_fps)

    def change_mode(self, mode, roi, motion_band, target_fps) -> dict:
        if mode == "roi":
            if roi is None:
                raise ValidationError("请先框选皮带 ROI。")
            self.validate_region(roi)
            self.validate_band(roi, motion_band)
            target_fps = self.validate_fps(self.roi_target_fps if target_fps is None else target_fps)
            region = roi
        else:
            # 返回全幅释放帧率限制，同时保留上一套选框。
            region = self.full_region
            target_fps = None
            roi, motion_band = self.roi, self.motion_band
        return self.change_stream(mode, region, roi, motion_band, target_fps)

    def set_fps(self, target_fps: float | None) -> dict:
        """立即试用输入帧率，只有全幅允许恢复自由运行。"""
        return self.dispatch(self.change_fps, target_fps)

    def change_fps(self, target_fps: float | None) -> dict:
        if target_fps is None:
            if self.mode != "full":
                raise ValidationError("ROI 实测模式须填写固定帧率。", field="target_fps")
        else:
            target_fps = self.validate_fps(target_fps)
        return self.change_stream(self.mode, self.output_region, self.roi, self.motion_band, target_fps)

    def change_stream(self, mode, region, roi, motion_band, target_fps) -> dict:
        self.camera.stop_grabbing()
        try:
            if region != self.output_region:
                self.camera.configure_image_region(region)
            readback, fps_range, resulting = self.configure_rate(target_fps)
            warnings = self.optics_warnings.copy()
            optics = self.read_optics(warnings)
            frame = self.start_stream(region, frame_wait_seconds(self.exposure_us, target_fps, resulting))
        except MvsError as error:
            if not self.camera.faulted:
                try:
                    self.restore_stream(region)
                except MvsError as restore_error:
                    # 无法恢复原画面时关闭预览，向请求方保留最初的失败原因。
                    self.error = str(error)
                    self.stopped.set()
                    logger.warning("皮带相机 %s 恢复预览失败：%s", self.serial, restore_error)
            raise

        with self.lock:
            self.mode = mode
            self.output_region = region
            self.roi, self.motion_band = roi, motion_band
            self.target_fps = target_fps
            if mode == "roi":
                self.roi_target_fps = target_fps
            self.readback_fps = readback
            self.fps_range = fps_range
            self.resulting_frame_rate = resulting
            self.fps_warning = ""
            self.optics, self.optics_warnings = optics, warnings
            self.latest = frame
            self.frame_times.clear()
            self.frame_times.append(frame.received_monotonic)
            return self.status()

    def restore_stream(self, attempted_region: Region) -> None:
        """恢复上次输出区域，未获确认的帧率设置保留警告。"""
        self.camera.stop_grabbing()
        if attempted_region != self.output_region:
            self.camera.configure_image_region(self.output_region)

        readback, fps_range, resulting = None, None, None
        warning = ""
        if self.target_fps is not None and self.readback_fps is None:
            warning = f"原固定帧率 {self.target_fps:g} FPS 未通过硬件校验，当前帧率设置未确认。"
        else:
            try:
                readback, fps_range, resulting = self.configure_rate(self.target_fps)
            except CameraParameterError as error:
                if self.camera.faulted:
                    raise
                warning = f"原帧率设置未能重新确认：{error}"

        # 参数失败仍可取流。用新画面重置接收帧率，避免将停流时间计入实测。
        timeout = frame_wait_seconds(self.exposure_us, self.target_fps, resulting)
        frame = self.start_stream(self.output_region, timeout)
        if warning:
            fps_range = self.read_rate_range(unrestricted=False)
        with self.lock:
            self.readback_fps = readback
            self.fps_range = fps_range
            self.resulting_frame_rate = resulting
            self.fps_warning = warning
            self.latest = frame
            self.frame_times.clear()
            self.frame_times.append(frame.received_monotonic)

    def system_optics(self) -> dict:
        """取预览打开时的正式参数，恢复时使用同一份配置。"""
        config = self.configuration
        return {
            "exposure_us": config.camera_exposure_time_us,
            "gain_db": config.camera_gain,
            "strobe_line": (config.camera_line_selector, config.camera_line_mode, config.camera_line_source),
            "strobe_enabled": config.camera_strobe_enabled,
        }

    def apply_optics(self, changes: dict, *, formal: bool) -> tuple[dict, bool]:
        """独立应用每项光学设置，设备拒绝时保留画面与原始节点错误。"""
        warnings = self.optics_warnings.copy()
        setters = {
            "exposure_us": self.camera.set_manual_exposure,
            "gain_db": self.camera.set_manual_gain,
            "strobe_line": self.camera.set_strobe_line,
            "strobe_enabled": self.camera.set_strobe if formal else self.set_temporary_strobe,
        }
        restart = False
        for field, target in changes.items():
            if target is None or (field == "strobe_enabled" and formal and "strobe_line" in warnings):
                continue
            arguments = target if field == "strobe_line" else (target,)
            try:
                try:
                    setters[field](*arguments)
                except CameraParameterError as error:
                    # 取流中锁定的节点短暂停流后只重试一次。
                    if not self.camera.grabbing or error.error_code not in OPTIONAL_NODE_ERROR_CODES:
                        raise
                    self.camera.stop_grabbing()
                    restart = True
                    setters[field](*arguments)
            except CameraParameterError as error:
                if self.camera.faulted:
                    raise
                suffix = "。此项拒绝会阻止正式监测连接，请核对相机配置。" if formal else ""
                warnings[field] = f"{error}{suffix}"
            else:
                warnings.pop(field, None)
                # 可选的回读节点不可用时，按设备最后接受的曝光计算等待时间。
                if field == "exposure_us":
                    self.exposure_us = target
        return warnings, restart

    def read_optics(self, warnings: dict) -> dict:
        """读取当前模式、帧率下生效的光学值与范围。"""
        readings = {}
        for field, reader, arguments in (
            ("exposure_us", self.camera.read_float_parameter, ("ExposureTime",)),
            ("gain_db", self.camera.read_float_parameter, ("Gain",)),
            ("strobe_enabled", self.camera.read_strobe, ()),
        ):
            key = f"{field}_readback"
            try:
                readings[field] = reader(*arguments)
            except CameraParameterError as error:
                if self.camera.faulted:
                    raise
                readings[field] = None
                warnings[key] = str(error)
            else:
                warnings.pop(key, None)
                if field == "exposure_us":
                    self.exposure_us = readings[field]["value"]

        return readings

    def set_temporary_strobe(self, enabled: bool) -> None:
        """先确认所操作的线路，临时试调不覆盖线路配置告警。"""
        self.camera.set_strobe_line(self.configuration.camera_line_selector, None, None)
        self.camera.set_strobe(enabled)

    def set_optics(self, exposure_us=None, gain_db=None, strobe_enabled=None, restore=False) -> dict:
        """试调曝光、增益和频闪，或重新应用系统配置。"""
        if restore:
            changes = self.system_optics()
        else:
            changes = {"exposure_us": exposure_us, "gain_db": gain_db, "strobe_enabled": strobe_enabled}
        return self.dispatch(self.change_optics, changes, restore)

    def change_optics(self, changes: dict, restore: bool) -> dict:
        optics_warnings, restart = self.apply_optics(changes, formal=restore)
        warning = ""
        try:
            target_fps = self.target_fps
            if target_fps is None:
                readback = None
                resulting = self.camera.read_resulting_frame_rate(None)
            else:
                readback = self.camera.prepare_capture_fps(target_fps)
                resulting = self.camera.resulting_frame_rate
            fps_range = self.read_rate_range(target_fps is None, keep_previous=True)
        except CameraParameterError as error:
            if self.camera.faulted:
                raise
            warning = str(error)
            readback, resulting = None, None
            fps_range = self.read_rate_range(self.target_fps is None, keep_previous=True)
        optics = self.read_optics(optics_warnings)
        timeout = frame_wait_seconds(self.exposure_us, target_fps, resulting)
        if restart:
            try:
                frame = self.start_stream(self.output_region, timeout)
            except MvsError as error:
                self.error = str(error)
                self.stopped.set()
                raise
        with self.lock:
            self.frame_timeout = timeout
            self.optics = optics
            self.optics_warnings = optics_warnings
            self.readback_fps = readback
            self.fps_range = fps_range
            self.resulting_frame_rate = resulting
            self.fps_warning = warning
            if restart:
                self.latest = frame
                self.frame_times.clear()
                self.frame_times.append(frame.received_monotonic)
            return self.status()

    def save_snapshot(self) -> str:
        """保存当前模式的一张原始 Mono8 PNG。"""
        with self.lock:
            self.touch()
            frame = self.latest
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"{datetime.now():%Y%m%d_%H%M%S_%f}.png"
        write_sample(path, convert_mono8_frame_to_array(frame))
        return str(path)

    def start_burst(self, roi: Region | None, motion_band: MotionBand | None) -> dict:
        """在独立线程开始写盘，并将当前模式原图交给有界队列。"""
        with self.lock:
            self.touch()
            self.ensure_idle()
            if self.mode == "roi":
                if roi is not None and roi != self.output_region:
                    raise ConflictError("连拍参数中的 ROI 与当前硬件 ROI 不一致。")
                roi = self.output_region
                motion_band = self.motion_band if motion_band is None else motion_band
            elif roi is not None:
                self.validate_region(roi)
            if motion_band is not None:
                if roi is None:
                    raise ValidationError("位移条带须随皮带 ROI 提交。")
                self.validate_band(roi, motion_band)
            parameters = {
                "serial": self.serial,
                "mode": self.mode,
                "width": self.output_region[2],
                "height": self.output_region[3],
                "roi": roi,
                "motion_band": motion_band,
                "optics": self.optics.copy(),
                "target_fps": self.target_fps,
                "readback_fps": self.readback_fps,
                "resulting_frame_rate": self.resulting_frame_rate,
            }
            self.lease_pinned = True
        try:
            directory = self.directory / f"{datetime.now():%Y%m%d_%H%M%S_%f}"
            burst = BeltBurst(directory, parameters, self.counters)
            with self.lock:
                self.burst = burst
                stopped = self.stopped.is_set()
            if stopped:
                burst.request_stop(self.error)
                burst.worker.join()
                raise ConflictError(self.error or "调试预览已结束。")
            return burst.get_status()
        finally:
            with self.lease:
                self.lease_pinned = False
                self.last_seen = time.monotonic()
                self.lease.notify()

    def stop_burst(self) -> dict | None:
        """停止继续接收样本，等待连续前段和参数文件写完。"""
        with self.lock:
            self.touch()
            burst = self.burst
        if burst is not None:
            burst.request_stop()
            burst.worker.join()
            return burst.get_status()
        return None

    def write_machine(
        self, operation, roi: Region, motion_band: MotionBand, save_fps: bool, replace_roi: bool,
    ) -> dict:
        """固定预览租约，用已确认的硬件状态执行单次机台写入。

        Args:
            operation: 单机参数写入操作。
            roi: 画布或当前硬件的采集区域。
            motion_band: 位移条带的绝对行号。
            save_fps: 是否同时写入硬件确认的固定帧率。
            replace_roi: 是否写入 ROI 与位移条带。

        Returns:
            已保存的机台参数。
        """
        with self.lock:
            self.touch()
            self.ensure_idle()
            if save_fps:
                if self.mode != "roi" or self.readback_fps is None:
                    raise ConflictError("仅能写入 ROI 实测模式下已通过硬件读回的固定帧率。")
                if roi != self.output_region:
                    raise ConflictError("准备写入的 ROI 与当前硬件实测 ROI 不一致。")
                target_fps = self.target_fps
            else:
                target_fps = None
                self.validate_region(roi)
            self.lease_pinned = True
        try:
            result = operation(roi, motion_band, target_fps)
            if replace_roi:
                with self.lock:
                    self.saved_roi_warning = ""
                    if self.mode == "full" or roi == self.output_region:
                        self.roi, self.motion_band = tuple(result["roi"]), tuple(result["motion_band"])
            return result
        finally:
            with self.lease:
                self.lease_pinned = False
                self.last_seen = time.monotonic()
                self.lease.notify()


class BeltCameraDebug:
    """在宿主命令锁下管理唯一的皮带相机调试预览。"""

    def __init__(self, directory: Path, configuration_loader=load_config, sdk_factory=load_mvs_sdk):
        self.configuration_directory = directory
        self.directory = (directory / "../camera_debug/belt_samples").resolve()
        self.configuration_loader = configuration_loader
        self.sdk_factory = sdk_factory
        self.preview: BeltPreview | None = None
        self.retained_ownership = None
        self.cleanup_error = ""

    def check_cleanup(self) -> None:
        """MVS 释放失败时保留设备所有权，阻止再次初始化或启动监测。"""
        error = self.cleanup_error or (self.preview.cleanup_error if self.preview is not None else "")
        if error:
            raise ConflictError(f"海康相机调试资源清理失败，请重启服务后再操作：{error}")

    def read_configuration(self):
        """读取正式相机配置，将外部配置错误交给调试页。"""
        try:
            return self.configuration_loader(self.configuration_directory)
        except ConfigurationValidationError as error:
            raise ValidationError(str(error), field=error.field) from error
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise ValidationError(f"无法读取相机系统配置：{error}") from error

    def list_devices(self) -> list[dict]:
        """在独占锁内枚举，活动预览直接复用其 SDK。"""
        self.check_cleanup()
        preview = self.preview
        if preview is not None and not preview.stopped.is_set():
            _, devices = preview.dispatch(lambda: preview.sdk.enumerate_devices())
            return devices
        self.close_preview()
        self.check_cleanup()
        configuration = self.read_configuration()
        ownership = HardwareOwnershipLock()
        ownership.acquire()
        sdk = None
        try:
            sdk = self.sdk_factory(configuration.mvs_development_directory, configuration.mvs_dll_directory)
            _, devices = sdk.enumerate_devices()
            return devices
        finally:
            try:
                if sdk is not None:
                    sdk.close()
            except Exception as error:
                self.cleanup_error = str(error)
                self.retained_ownership = ownership
                self.check_cleanup()
            else:
                ownership.release()

    def open_preview(self, owner, serial, roi=None, motion_band=None, target_fps=80) -> dict:
        """从传感器全幅和系统光学参数打开相机，等待第一帧。"""
        self.assert_switchable()
        self.close_preview()
        self.check_cleanup()
        configuration = self.read_configuration()
        preview = BeltPreview(
            self.directory, configuration, self.sdk_factory, owner, serial, roi, motion_band, target_fps,
        )
        self.preview = preview
        preview.worker.start()
        try:
            return preview.ready.result()
        except Exception:
            self.close_preview(owner)
            raise

    def assert_switchable(self) -> None:
        if self.preview is not None:
            with self.preview.lock:
                self.preview.ensure_idle()
        self.check_cleanup()

    def get_preview(self, owner: str) -> BeltPreview:
        """只接受当前页面预览的编号。"""
        if self.preview is None or self.preview.owner != owner:
            raise ConflictError("调试预览已结束。")
        return self.preview

    def close_preview(self, owner: str | None = None) -> None:
        """结束该页面的取流和样本写盘，等待设备释放。"""
        preview = self.preview
        if preview is not None and (owner is None or preview.owner == owner):
            preview.stopped.set()
            preview.worker.join()
            if preview.cleanup_error:
                self.cleanup_error = preview.cleanup_error
                self.retained_ownership = preview.ownership
            self.preview = None
