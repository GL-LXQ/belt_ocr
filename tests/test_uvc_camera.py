"""测试按插口找相机、设置曝光和按时取图。"""

import sys
from types import SimpleNamespace
from unittest.mock import Mock, call

import cv2
import numpy as np
import pytest

from src.camera import uvc
from src.config_util import MachineConfig
from src.frequency_adapter import open_uvc_camera
from test_frequency_adapter import make_configuration


def test_windows_binds_duplicate_factory_serials_by_port_after_reenumeration(monkeypatch):
    """检查两台出厂序列号相同的相机能否按插口分开。"""
    # 准备两台都叫 LRCP、序列号都是 SN0001 的相机。
    cameras = [
        SimpleNamespace(
            name="LRCP",
            serial="SN0001",
            index=index,
            path=rf"\\?\usb#vid_0c45&pid_6370&mi_00#6&abcd&0&000{index}#{{guid}}\global",
        )
        for index in range(2)
    ]

    # 让 Windows 设备列表返回这两台相机。
    monkeypatch.setattr(uvc.sys, "platform", "win32")
    enumerate_cameras = Mock(return_value=cameras)
    monkeypatch.setitem(sys.modules, "cv2_enumerate_cameras", SimpleNamespace(enumerate_cameras=enumerate_cameras))

    # 分别给它们指定不同的 USB 插口。
    instances = [f"USB\\VID_0C45&PID_6370&MI_00\\6&ABCD&0&000{index}" for index in range(2)]
    locations = {
        instance: f"PCIROOT(0)#PCI(1400)#USBROOT(0)#USB({index + 1})" for index, instance in enumerate(instances)
    }
    monkeypatch.setattr(uvc.subprocess, "run", Mock(return_value=SimpleNamespace(stdout=uvc.json.dumps(locations))))

    # 检查最终标识能区分插口。
    first, second = uvc.discover_uvc_devices()
    assert first.binding != second.binding
    assert "SN0001" not in first.binding
    assert uvc.json.loads(uvc.subprocess.run.call_args.kwargs["input"]) == instances
    assert enumerate_cameras.call_args == call(cv2.CAP_DSHOW)

    # 模拟重新插拔后系统把两台相机的编号对调。
    cameras[0].index, cameras[1].index = 1, 0
    factory = Mock()
    monkeypatch.setattr(uvc, "UvcCapture", factory)

    # 仍用原来的标识打开相机，检查打开的是新编号。
    uvc.open_bound_camera(first.binding, 640, 480, -6, 10)
    device, *settings = factory.call_args.args
    assert (device.index, device.binding, settings) == (1, first.binding, [640, 480, -6, 10])


def test_mac_inventory_matches_opencv_video_and_muxed_order(monkeypatch):
    """检查 Mac 上的相机编号和 OpenCV 打开相机的顺序是否一致。"""
    def make_device(name, identifier):
        return SimpleNamespace(localizedName=lambda: name, uniqueID=lambda: identifier)

    # 准备来自两类系统设备列表的相机。
    devices = {
        "video": [make_device("内置", "ABCD"), make_device("LRCP", "0x1234")],
        "muxed": [make_device("复用", "0x1111")],
    }

    # 让 AVFoundation 从这两张列表取设备。
    native = SimpleNamespace(
        NSRunLoop=Mock(),
        NSDate=Mock(),
        AVMediaTypeVideo="video",
        AVMediaTypeMuxed="muxed",
        AVCaptureDevice=SimpleNamespace(devicesWithMediaType_=devices.get),
    )
    monkeypatch.setattr(uvc.sys, "platform", "darwin")
    monkeypatch.setitem(sys.modules, "AVFoundation", native)

    # 检查合并后按设备 ID 得到的顺序。
    assert [(device.binding, device.index) for device in uvc.discover_uvc_devices()] == [
        ("avf:0x1111", 0), ("avf:0x1234", 1), ("avf:ABCD", 2),
    ]


@pytest.mark.parametrize("fps", [5, 10, 20])
def test_monitoring_drains_native_frames_and_locks_exposure_after_first_frame(monkeypatch, tmp_path, fps):
    """检查正式监测每次收到的都是最近拍到的图片。"""
    # 准备一台每秒拍 60 张图的模拟相机。
    device = uvc.UvcDevice("LRCP", "usb:PORT", 3, cv2.CAP_DSHOW)
    monkeypatch.setattr(uvc, "discover_uvc_devices", lambda: [device])
    driver = Mock()
    monkeypatch.setattr(cv2, "VideoCapture", Mock(return_value=driver))

    # 每读一张图，就让模拟时间向前走六十分之一秒。
    hardware = SimpleNamespace(count=0, exposure=0)
    monkeypatch.setattr(uvc, "time", SimpleNamespace(monotonic=lambda: 100 + hardware.count / 60))

    def read_frame():
        hardware.count += 1

        # 模拟相机在输出第一张图时丢掉先前设置的曝光。
        if hardware.count == 1:
            hardware.exposure = -2

        # 把图片编号写进像素，读图后就能认出是哪一张。
        return True, np.full((8, 10, 3), hardware.count, np.uint8)

    def set_property(key, value):
        if key == cv2.CAP_PROP_EXPOSURE:
            hardware.exposure = value
        return True

    # 把模拟驱动接到项目实际使用的取图函数上。
    driver.read.side_effect = read_frame
    driver.set.side_effect = set_property
    mjpg = cv2.VideoWriter_fourcc(*"MJPG")
    driver.get.side_effect = lambda key: mjpg if key == cv2.CAP_PROP_FOURCC else hardware.exposure

    # 从正式监测入口打开这台相机。
    machine = MachineConfig("1", "一号机", "hik", device.binding, frequency_exposure=-7)
    capture = open_uvc_camera(machine, make_configuration(tmp_path, camera_fps=fps))

    # 核对打开后设置格式、尺寸和曝光的先后顺序。
    cv2.VideoCapture.assert_called_once_with(3, cv2.CAP_DSHOW)
    assert driver.set.call_args_list == [
        call(cv2.CAP_PROP_FOURCC, mjpg),
        call(cv2.CAP_PROP_FRAME_WIDTH, 10),
        call(cv2.CAP_PROP_FRAME_HEIGHT, 8),
        call(cv2.CAP_PROP_AUTO_EXPOSURE, 0),
        call(cv2.CAP_PROP_EXPOSURE, -7),
    ]
    assert capture.readback == hardware.exposure == -7

    # 比较两张图的编号，检查间隔内的旧图已经被读过去。
    first = int(capture.read()[1][0, 0, 0])
    second = int(capture.read()[1][0, 0, 0])
    assert 60 / fps - 1 <= second - first <= 60 / fps + 1

    # 模拟拔线，检查上层能收到取图失败的结果。
    driver.read.side_effect = cv2.error("断连")
    assert capture.read() == (False, None)
    capture.release()
    driver.release.assert_called_once()


def test_mac_exposure_degrades_when_driver_refuses_control(monkeypatch, caplog):
    # 模拟 macOS 拒绝手动曝光却仍然送来图片。
    driver = Mock()
    driver.set.return_value = False
    driver.get.return_value = 0
    driver.read.return_value = (True, np.zeros((480, 640, 3), np.uint8))
    monkeypatch.setattr(cv2, "VideoCapture", lambda *args: driver)
    device = uvc.UvcDevice("LRCP", "avf:123", 0, cv2.CAP_AVFOUNDATION)
    monkeypatch.setattr(uvc, "select_macos_format", Mock())

    # 检查拒绝曝光设置后仍能读图。
    capture = uvc.UvcCapture(device, 640, 480, -6, None)
    assert capture.read()[0] and capture.readback is None
    assert "驱动未确认手动曝光" in caplog.text
    capture.release()


@pytest.mark.parametrize("manual, target, actual", [(False, -6, -6), (True, -14, -11)])
def test_monitoring_exposure_lock_failure_releases_driver(monkeypatch, manual, target, actual):
    # 分别模拟无法切手动模式、实际曝光与目标不同的情况。
    driver = Mock()
    driver.set.side_effect = lambda key, value: manual if key == cv2.CAP_PROP_AUTO_EXPOSURE else True
    driver.get.side_effect = lambda key: cv2.VideoWriter_fourcc(*"MJPG") if key == cv2.CAP_PROP_FOURCC else actual
    driver.read.return_value = (True, np.zeros((480, 640, 3), np.uint8))
    monkeypatch.setattr(cv2, "VideoCapture", lambda *args: driver)

    # 检查正式监测报错后归还了相机。
    with pytest.raises(uvc.FrequencyCameraError, match=f"无法锁定手动曝光 {target}，驱动回读 {actual}"):
        uvc.UvcCapture(uvc.UvcDevice("LRCP", "usb:PORT", 1, cv2.CAP_DSHOW), 640, 480, target, 10)
    driver.release.assert_called_once()


@pytest.mark.parametrize("recovered", [True, False])
def test_dshow_rechecks_mjpg_after_size_negotiation(monkeypatch, recovered):
    """检查 Windows 改尺寸后丢了 MJPG 时如何处理。"""
    # 让驱动第一次报告 YUY2，第二次按测试情况报告格式。
    mjpg = cv2.VideoWriter_fourcc(*"MJPG")
    raw = cv2.VideoWriter_fourcc(*"YUY2")
    driver = Mock()
    driver.get.side_effect = [raw, mjpg if recovered else raw, -6]
    driver.read.return_value = (True, np.zeros((720, 1280, 3), np.uint8))
    monkeypatch.setattr(cv2, "VideoCapture", lambda *args: driver)
    device = uvc.UvcDevice("LRCP", "usb:PORT", 3, cv2.CAP_DSHOW)

    if recovered:
        # 第二次设好 MJPG 后，可以正常用这台相机。
        capture = uvc.UvcCapture(device, 1280, 720, -6, 10)
        assert capture.readback == -6
        capture.release()
    else:
        # 仍然是 YUY2 时，在读第一张图之前报错。
        with pytest.raises(uvc.FrequencyCameraError, match="MJPG.*1280×720"):
            uvc.UvcCapture(device, 1280, 720, -6, 10)
        driver.read.assert_not_called()

    # 检查补设 MJPG 发生在设置尺寸之后。
    assert driver.set.call_args_list[:4] == [
        call(cv2.CAP_PROP_FOURCC, mjpg),
        call(cv2.CAP_PROP_FRAME_WIDTH, 1280),
        call(cv2.CAP_PROP_FRAME_HEIGHT, 720),
        call(cv2.CAP_PROP_FOURCC, mjpg),
    ]
    driver.release.assert_called_once()


def test_monitoring_rejects_fallback_size_with_machine_and_releases_driver(monkeypatch, tmp_path):
    """相机只给 640×480 的图时，要求 1080p 的机台应启动失败。"""
    # 让模拟相机报告正确的格式，却给出较小的图片。
    device = uvc.UvcDevice("LRCP", "usb:PORT", 3, cv2.CAP_DSHOW)
    monkeypatch.setattr(uvc, "discover_uvc_devices", lambda: [device])
    driver = Mock()
    driver.get.return_value = cv2.VideoWriter_fourcc(*"MJPG")
    driver.read.return_value = (True, np.zeros((480, 640, 3), np.uint8))
    monkeypatch.setattr(cv2, "VideoCapture", lambda *args: driver)

    # 从要求 1080p 的机台配置发起拍摄。
    machine = MachineConfig("1", "一号机", "hik", device.binding)
    config = make_configuration(tmp_path, camera_width=1920, camera_height=1080)

    with pytest.raises(uvc.FrequencyCameraError, match="一号机.*usb:PORT.*1920×1080.*640×480"):
        open_uvc_camera(machine, config)
    driver.release.assert_called_once()


@pytest.mark.parametrize("actual, expected", [(-8, -8), (float("nan"), None), (float("inf"), None)])
def test_debug_reports_exposure_readback_when_manual_mode_is_refused(monkeypatch, actual, expected):
    """调试中设置曝光失败时，仍然可以看画面。"""
    # 让驱动拒绝设置曝光，读数由本轮测试指定。
    driver = Mock()
    driver.set.side_effect = lambda key, value: key not in (cv2.CAP_PROP_AUTO_EXPOSURE, cv2.CAP_PROP_EXPOSURE)
    driver.get.side_effect = lambda key: cv2.VideoWriter_fourcc(*"MJPG") if key == cv2.CAP_PROP_FOURCC else actual
    driver.read.return_value = (True, np.zeros((480, 640, 3), np.uint8))
    monkeypatch.setattr(cv2, "VideoCapture", lambda *args: driver)
    device = uvc.UvcDevice("LRCP", "usb:PORT", 3, cv2.CAP_DSHOW)

    # 检查普通读数会保留，无效数字会变成 None。
    capture = uvc.UvcCapture(device, 640, 480, -8, None, strict_exposure=False)
    assert capture.readback == expected and capture.exposure_warning and capture.read()[0]
    capture.release()


def test_hotplug_and_ambiguous_bindings_fail_closed(monkeypatch):
    # 准备两条标识相同、系统编号不同的设备记录。
    first = uvc.UvcDevice("LRCP", "usb:PORT", 0, cv2.CAP_DSHOW)
    second = uvc.UvcDevice("LRCP", "usb:PORT", 1, cv2.CAP_DSHOW)
    factory = Mock()
    monkeypatch.setattr(uvc, "UvcCapture", factory)
    monkeypatch.setattr(uvc, "discover_uvc_devices", Mock(side_effect=[[first, second], [first], [second]]))

    # 一开始就查到两个匹配项时，哪一台都不应打开。
    with pytest.raises(uvc.FrequencyCameraError, match="位置重复"):
        uvc.open_bound_camera(first.binding, 640, 480, -6)
    factory.assert_not_called()

    # 打开前后设备编号变了，应关闭刚刚打开的相机。
    with pytest.raises(uvc.FrequencyCameraError, match="位置发生变化"):
        uvc.open_bound_camera(first.binding, 640, 480, -6)
    factory.return_value.release.assert_called_once()


@pytest.mark.parametrize("native_jpeg", [True, False])
def test_macos_chooses_native_resolution_and_compressed_or_fast_format(monkeypatch, native_jpeg):
    """检查 macOS 在指定尺寸下优先挑 JPEG，其次挑最高帧率。"""
    def make_format(width, height, subtype, fps):
        return SimpleNamespace(
            formatDescription=lambda: (width, height, subtype),
            videoSupportedFrameRateRanges=lambda: [SimpleNamespace(maxFrameRate=lambda: fps)],
        )

    # 给同一分辨率准备几个拍摄档位。
    slow = make_format(1920, 1080, b"yuvs", 5)
    fast = make_format(1920, 1080, b"420v", 60)
    jpeg = make_format(1920, 1080, b"dmb1", 30)

    # 模拟相机允许从当前慢速档换到另一个档位。
    device = Mock()
    device.formats.return_value = [slow, fast, make_format(640, 480, b"jpeg", 120)] + ([jpeg] if native_jpeg else [])
    device.activeFormat.return_value = slow
    device.lockForConfiguration_.return_value = True, None

    # 用这些测试档位代替系统相机返回的档位。
    native = SimpleNamespace(AVCaptureDevice=SimpleNamespace(deviceWithUniqueID_=lambda identifier: device))
    media = SimpleNamespace(
        CMVideoFormatDescriptionGetDimensions=lambda info: SimpleNamespace(width=info[0], height=info[1]),
        CMFormatDescriptionGetMediaSubType=lambda info: int.from_bytes(info[2], "big"),
    )
    monkeypatch.setitem(sys.modules, "AVFoundation", native)
    monkeypatch.setitem(sys.modules, "CoreMedia", media)

    # 核对最终选中的档位。
    uvc.select_macos_format("avf:port", 1920, 1080)
    device.setActiveFormat_.assert_called_once_with(jpeg if native_jpeg else fast)
    device.unlockForConfiguration.assert_called_once()
