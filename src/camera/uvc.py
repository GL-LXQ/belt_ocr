"""按机台保存的位置找到频率相机，读取最新画面。"""

import hashlib
import json
import logging
import math
import re
import subprocess
import sys
import time
from dataclasses import dataclass

import cv2
import numpy as np


logger = logging.getLogger(__name__)


class FrequencyCameraError(RuntimeError):
    """表示找不到相机、打不开相机或读不到画面。"""


@dataclass(frozen=True)
class UvcDevice:
    """记录一台相机在系统里的位置。"""

    name: str
    binding: str  # 填入机器管理的固定标识。
    index: int  # 本次打开相机用的编号，拔插后可能改变。
    backend: int  # OpenCV 在当前系统上使用的相机接口。


def read_windows_locations(instance_ids: list[str]) -> dict[str, str]:
    """查出每台 Windows 相机插在哪个 USB 口。

    Args:
        instance_ids: Windows 给这些 USB 设备的编号。

    Returns:
        字典的键是设备编号，值是查到的 USB 端口路径。
    """
    # 用 PowerShell 向 Windows 查询设备位置。
    script = r"""
$ErrorActionPreference = 'Stop'
$result = @{}
foreach ($instance in (ConvertFrom-Json ([Console]::In.ReadToEnd()))) {
    $node = $instance
    while ($node -like 'USB\VID_*') {
        # 读取这个设备在 Windows 中登记的位置。
        $lookup = @{ InstanceId = $node; ErrorAction = 'SilentlyContinue' }
        $location = Get-PnpDeviceProperty @lookup -KeyName DEVPKEY_Device_LocationPaths

        # 从位置列表中取出一条包含 USB 插口的路径。
        $path = @($location.Data | Where-Object { $_ -match '#USB\(' } | Sort-Object)[0]
        if ($path) { $result[$instance] = $path; break }

        # 摄像头接口本身没写位置时，继续查它所属的 USB 设备。
        if ($node -notmatch '^(USB\\VID_[0-9A-F]{4}&PID_[0-9A-F]{4})&MI_[0-9A-F]{2}\\') { break }
        $parentPrefix = $Matches[1] + '\'
        $parent = (Get-PnpDeviceProperty @lookup -KeyName DEVPKEY_Device_Parent).Data

        # 只沿用厂商和型号编号都相同的上一级设备。
        if (!$parent -or !$parent.StartsWith($parentPrefix, [StringComparison]::OrdinalIgnoreCase)) { break }
        $node = $parent
    }
}

# 把查到的位置交回 Python。
ConvertTo-Json -InputObject $result -Compress
"""

    # 从标准输入把设备编号交给脚本。
    try:
        response = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            input=json.dumps(instance_ids),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=True,
        )

        # 把脚本输出的 JSON 读成字典。
        return json.loads(response.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise FrequencyCameraError("无法查询 Windows USB 端口位置，请刷新设备。") from error


def discover_uvc_devices() -> list[UvcDevice]:
    """列出当前能按固定标识找到的相机。

    Args:
        无。

    Returns:
        每一项包含相机名称、固定标识和这次打开相机用的编号。
    """
    if sys.platform == "darwin":
        import AVFoundation as av

        # 先让 macOS 处理刚发生的设备插拔。
        av.NSRunLoop.currentRunLoop().runUntilDate_(av.NSDate.dateWithTimeIntervalSinceNow_(0))

        # 收集普通摄像头以及同时提供声音和画面的设备。
        cameras = list(av.AVCaptureDevice.devicesWithMediaType_(av.AVMediaTypeVideo))
        cameras.extend(av.AVCaptureDevice.devicesWithMediaType_(av.AVMediaTypeMuxed))

        # 按 OpenCV 4.10 使用的 uniqueID 顺序给相机编号。
        return [
            UvcDevice(str(camera.localizedName()), f"avf:{camera.uniqueID()}", index, cv2.CAP_AVFOUNDATION)
            for index, camera in enumerate(sorted(cameras, key=lambda device: device.uniqueID()))
        ]

    if sys.platform != "win32":
        raise FrequencyCameraError("频率相机采集支持 Windows 和 macOS。")

    from cv2_enumerate_cameras import enumerate_cameras

    # 从每台摄像头的 Windows 路径中取出 USB 设备编号。
    interfaces = []
    for camera in enumerate_cameras(cv2.CAP_DSHOW):
        match = re.search(r"(usb)#(vid_[^#]+)#([^#]+)#\{", camera.path or "", re.IGNORECASE)
        if match:
            instance = "\\".join(match.groups()).upper()
            interfaces.append((camera, instance))

    # 一次查出这些设备各自占用的 USB 插口。
    locations = read_windows_locations([instance for _, instance in interfaces]) if interfaces else {}

    # 用插口路径生成可填入机器管理的标识。
    devices = []
    for camera, instance in interfaces:
        location = locations.get(instance)
        if location:
            binding = f"usb:{location.upper()}"

            # 超过字段的 200 字符上限时，换成同一路径每次都会算出的短标识。
            if len(binding) > 200:
                binding = "usb:" + hashlib.sha256(binding.encode()).hexdigest()

            devices.append(UvcDevice(camera.name, binding, camera.index, cv2.CAP_DSHOW))
        else:
            logger.warning("无法取得摄像头 %s 的 USB 端口位置", camera.name)
    return devices


def select_macos_format(binding: str, width: int, height: int) -> None:
    """为 macOS 相机挑选指定尺寸的拍摄档位。

    Args:
        binding: 设备列表中以 avf: 开头的相机标识。
        width: 目标像素宽度。
        height: 目标像素高度。

    Returns:
        无返回值。没有可用档位或系统不允许修改时，沿用当前设置。
    """
    import AVFoundation as av
    from CoreMedia import CMFormatDescriptionGetMediaSubType, CMVideoFormatDescriptionGetDimensions

    # 用固定标识找到对应的 macOS 相机。
    device = av.AVCaptureDevice.deviceWithUniqueID_(binding.removeprefix("avf:"))
    if device is None:
        raise FrequencyCameraError(f"{binding}：设备已断开。")

    # 只保留宽和高都符合要求的档位。
    choices = []
    for option in device.formats():
        description = option.formatDescription()
        size = CMVideoFormatDescriptionGetDimensions(description)
        if (size.width, size.height) == (width, height):
            # 记下该档位的图片格式和最高帧率，供下面挑选。
            subtype = CMFormatDescriptionGetMediaSubType(description).to_bytes(4, "big")
            maximum = max((value.maxFrameRate() for value in option.videoSupportedFrameRateRanges()), default=0)
            choices.append((subtype.lower() in (b"mjpg", b"jpeg", b"dmb1"), maximum, option))

    # 优先选 JPEG，同类档位里挑拍得最快的。
    if choices:
        selected = max(choices, key=lambda choice: choice[:2])[2]

        # 需要换档时，先向 macOS 申请修改权限。
        if device.activeFormat() != selected:
            locked, error = device.lockForConfiguration_(None)
            if locked:
                try:
                    device.setActiveFormat_(selected)
                finally:
                    # 改完就把设置权限还给系统。
                    device.unlockForConfiguration()
            else:
                logger.warning("相机格式由 macOS 自动协商：%s", error)


class UvcCapture:
    """从一台已打开的相机读取原始 BGR 画面。"""

    def __init__(
        self,
        device: UvcDevice,
        width: int,
        height: int,
        exposure: int,
        fps: float | None,
        *,
        strict_exposure: bool = True,
    ):
        """为一次拍摄打开相机。

        Args:
            device: 设备列表里选中的相机。
            width: 请求的画面宽度，单位是像素。
            height: 请求的画面高度，单位是像素。
            exposure: 要写入相机的整数曝光值。
            fps: 每秒向调用方返回几张图，传 None 时每读到一张就返回。
            strict_exposure: Windows 正式监测时为真，曝光设不上就报错。

        Returns:
            无返回值。相机保存在当前对象里。
        """
        self.device = device
        self.strict_exposure = strict_exposure

        # 算出两次返回画面之间要隔多少秒。
        self.interval = 1 / fps if fps else 0
        self.next_delivery = None

        # 用这次查到的编号打开相机。
        self.capture = cv2.VideoCapture(device.index, device.backend)
        try:
            if not self.capture.isOpened():
                raise FrequencyCameraError("无法打开摄像头，请检查连接、系统摄像头权限及占用情况。")

            # 给相机设置拍摄格式。
            self.configure_format(width, height)

            # 读取驱动实际送出的第一张图。
            success, frame = self.capture.read()
            if not success or frame is None:
                raise FrequencyCameraError("无法取得首帧。")

            # 用图片本身的宽高检查相机是否退回了别的分辨率。
            actual_height, actual_width = frame.shape[:2]
            if (actual_width, actual_height) != (width, height):
                raise FrequencyCameraError(f"请求分辨率 {width}×{height}，首帧实际为 {actual_width}×{actual_height}。")

            # 等第一张图出来再设曝光，部分驱动启动时会重置它。
            self.set_exposure(exposure)
        except BaseException:
            self.release()
            raise

    def configure_format(self, width: int, height: int) -> None:
        """让相机按指定格式出图。

        Args:
            width: 请求的像素宽度。
            height: 请求的像素高度。

        Returns:
            无返回值。Windows 驱动无法使用 MJPG 时抛出 FrequencyCameraError。
        """
        if self.device.backend == cv2.CAP_AVFOUNDATION:
            select_macos_format(self.device.binding, width, height)

        # 先告诉相机使用 MJPG 格式。
        mjpg = cv2.VideoWriter_fourcc(*"MJPG")
        self.capture.set(cv2.CAP_PROP_FOURCC, mjpg)

        # 再设置每张图的宽和高。
        self.capture.set(cv2.CAP_PROP_FRAME_WIDTH, width)
        self.capture.set(cv2.CAP_PROP_FRAME_HEIGHT, height)

        # Windows 改尺寸后如果丢了 MJPG，在新尺寸上再设一次。
        if self.device.backend == cv2.CAP_DSHOW and self.capture.get(cv2.CAP_PROP_FOURCC) != mjpg:
            self.capture.set(cv2.CAP_PROP_FOURCC, mjpg)
            if self.capture.get(cv2.CAP_PROP_FOURCC) != mjpg:
                raise FrequencyCameraError(f"摄像头未能以 MJPG 格式打开 {width}×{height}。")

    def set_exposure(self, target: int) -> None:
        """给相机设置手动曝光。

        Args:
            target: 要写入相机的整数曝光值，例如 -6。

        Returns:
            无返回值。readback 是驱动报告的值，exposure_warning 是给页面的提示。
        """
        # 先切到手动模式，DirectShow 把 0 和 0.25 都当作手动。
        manual = self.capture.set(cv2.CAP_PROP_AUTO_EXPOSURE, 0)

        # 最后写入目标曝光，避免再次切模式时把它改回去。
        applied = self.capture.set(cv2.CAP_PROP_EXPOSURE, target)

        # 读取驱动报告的曝光值。
        actual = self.capture.get(cv2.CAP_PROP_EXPOSURE)
        directshow = self.device.backend == cv2.CAP_DSHOW
        self.exposure = target

        # Windows 保留驱动给出的有效数字，macOS 拒写时将读数记为 None。
        self.readback = actual if math.isfinite(actual) and (directshow or applied) else None

        # 相机确认手动模式和目标值后，清除先前的提示。
        if manual and applied and self.readback == target:
            self.exposure_warning = ""
            return

        # Windows 正式监测需要用设定的曝光拍摄，设不上就报错。
        readback = "不可用" if self.readback is None else f"{self.readback:g}"
        if directshow and self.strict_exposure:
            raise FrequencyCameraError(f"无法锁定手动曝光 {target}，驱动回读 {readback}。")

        # 仍可拍摄时，把目标值和读到的值写进提示。
        self.exposure_warning = f"驱动未确认手动曝光 {target}，回读 {readback}，当前画面仍可预览。"
        logger.warning("%s：%s", self.device.name, self.exposure_warning)

    def read(self) -> tuple[bool, np.ndarray | None]:
        """按设定的间隔返回相机最新的一张图。

        Args:
            无。

        Returns:
            成功时返回 (True, BGR 图片)，读不到时返回 (False, None)。
        """
        # 算出这次最早可以返回图片的时间。
        deadline = self.next_delivery
        started = time.monotonic()
        if deadline is None or started >= deadline:
            deadline = started + self.interval

        # 等待期间持续读取相机，把排队的旧画面读过去。
        while True:
            try:
                success, frame = self.capture.read()
            except cv2.error:
                success, frame = False, None
            now = time.monotonic()

            # 读不到图就把失败结果交给上层。
            if not success or frame is None:
                return (
                    False,
                    None,
                )

            # 到时间时保留刚读到的这一张。
            if now >= deadline:
                break

        # 安排下次返回图片的时间，跳过已经错过的时段。
        if self.interval:
            missed_tick = now - deadline >= self.interval
            self.next_delivery = (now if missed_tick else deadline) + self.interval
        return (
            True,
            frame,
        )

    def release(self) -> None:
        """关闭本次打开的相机。

        Args:
            无。

        Returns:
            无返回值。其他页面或监测此后可以重新打开相机。
        """
        self.capture.release()


def open_bound_camera(
    binding: str,
    width: int,
    height: int,
    exposure: int,
    fps: float | None = None,
    *,
    strict_exposure: bool = True,
) -> UvcCapture:
    """用保存的固定标识打开对应的摄像头。

    Args:
        binding: 从调试页复制的相机标识。
        width: 目标像素宽度。
        height: 目标像素高度。
        exposure: 要设置的整数曝光值。
        fps: 每秒返回几张图，省略时每读到一张就返回。
        strict_exposure: 为真时，Windows 相机无法确认曝光就报错。

    Returns:
        可调用 read() 取图、release() 关闭的相机。
    """
    # 在当前设备列表中查找这个标识。
    matches = [device for device in discover_uvc_devices() if device.binding == binding]
    if len(matches) != 1:
        detail = "设备未连接或绑定标识无效" if not matches else "设备位置重复，请重新检查 USB 端口"
        raise FrequencyCameraError(f"{binding}：{detail}。")

    # 按这次查到的系统编号打开相机。
    device = matches[0]
    try:
        capture = UvcCapture(device, width, height, exposure, fps, strict_exposure=strict_exposure)
    except cv2.error as error:
        raise FrequencyCameraError(f"{binding}：摄像头初始化失败，{error}") from error

    # 打开后再查一次，防止中途拔插导致编号换到别台相机。
    try:
        if [item for item in discover_uvc_devices() if item.binding == binding] != [device]:
            raise FrequencyCameraError(f"{binding}：设备位置发生变化，请刷新设备。")
    except BaseException:
        capture.release()
        raise
    return capture
