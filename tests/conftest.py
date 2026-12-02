"""提供机台接口、模拟相机和机器运行流程共用的测试环境。"""

import asyncio
import ctypes
import time
from collections import deque
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.camera import camera as camera_module
from src.camera import hikrobot_sdk as sdk_module
from src.camera.hikrobot_sdk import MvsCamera, MvsSdk, PIXEL_TYPE_MONO8
from src.frequency_adapter import FrequencySnapshot
from src.runtime import runtime_host as host_module
from src.runtime import system_runtime as runtime_module


@pytest.fixture
def machine_client(tmp_path, monkeypatch):
    """通过实际机台接口访问隔离的 SQLite 主库。"""
    (tmp_path / "config.yaml").write_text(
        "application: {database_path: main.sqlite3, evidence_directory: evidence}\n"
        "camera: {mvs_development_directory: sdk, capture_timeout_ms: 5000}\n"
        "roi: {x: 0, y: 436, w: 1280, h: 192}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(host_module, "HardwareOwnershipLock", nullcontext)
    token = "c" * 32
    application = create_app(tmp_path, token=token)
    with TestClient(
        application,
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 1),
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        yield client


@pytest.fixture
def simulated_sdk(monkeypatch):
    """创建记录参数写入和资源释放调用的模拟相机 SDK。"""
    # 为相机句柄的初始化、取流和关闭操作设置成功返回码。
    handle = Mock()
    for operation_name in (
        "MV_CC_CreateHandle",
        "MV_CC_OpenDevice",
        "MV_CC_SetImageNodeNum",
        "MV_CC_SetEnumValueByString",
        "MV_CC_SetBoolValue",
        "MV_CC_SetFloatValue",
        "MV_CC_StartGrabbing",
        "MV_CC_ClearImageBuffer",
        "MV_CC_StopGrabbing",
        "MV_CC_CloseDevice",
        "MV_CC_DestroyHandle",
    ):
        getattr(handle, operation_name).return_value = 0

    # 提供 SDK 初始化入口和设备信息结构类型。
    camera_class = Mock(return_value=handle)
    camera_class.MV_CC_Initialize.return_value = 0
    camera_class.MV_CC_Finalize.return_value = 0
    binding = SimpleNamespace(
        camera_class=camera_class,
        parameters=SimpleNamespace(MV_CC_DEVICE_INFO=ctypes.c_int, MV_GIGE_DEVICE=1, MVCC_ENUMVALUE=SimpleNamespace),
        errors=SimpleNamespace(MV_OK=0),
    )
    sdk = MvsSdk(binding)

    # 模拟从设备读取当前实际像素格式。
    handle.pixel_type = PIXEL_TYPE_MONO8

    def read_pixel_format(name, parameter):
        assert name == "PixelFormat"
        parameter.nCurValue = handle.pixel_type
        return 0

    handle.MV_CC_GetEnumValue.side_effect = read_pixel_format

    # 模拟设备保留上一轮的区域，并随尺寸更新偏移范围。
    handle.image_parameters = {
        "Width": 640,
        "Height": 100,
        "OffsetX": 320,
        "OffsetY": 200,
    }
    binding.parameters.MVCC_INTVALUE_EX = SimpleNamespace

    def read_integer(name, parameter):
        limits = {
            "Width": (32, 1280 - handle.image_parameters["OffsetX"], 4),
            "Height": (32, 1024 - handle.image_parameters["OffsetY"], 4),
            "OffsetX": (0, 1280 - handle.image_parameters["Width"], 4),
            "OffsetY": (0, 1024 - handle.image_parameters["Height"], 4),
        }
        parameter.nMin, parameter.nMax, parameter.nInc = limits[name]
        parameter.nCurValue = handle.image_parameters[name]
        return 0

    def write_integer(name, value):
        handle.image_parameters[name] = value
        return 0

    handle.MV_CC_GetIntValueEx.side_effect = read_integer
    handle.MV_CC_SetIntValueEx.side_effect = write_integer

    # 返回一台 USB 设备，跳过与帧率无关的网络包配置。
    information = ctypes.c_int(1)
    device_list = SimpleNamespace(pDeviceInfo=[ctypes.pointer(information)])
    devices = [{
        "index": 0,
        "serial": "CAM001",
        "transport_type": 4,
    }]
    monkeypatch.setattr(sdk, "enumerate_devices", lambda: (device_list, devices))
    try:
        yield sdk, handle
    finally:
        sdk.close()


@pytest.fixture
def simulated_frame_source(monkeypatch):
    """模拟 SDK 返回码和图像缓存，保留真实 MvsCamera 取帧逻辑。"""
    # 设置实际 SDK 错误码和待返回的取帧结果。
    errors = SimpleNamespace(
        MV_OK=0,
        MV_E_NODATA=0x80000007,
        MV_E_ABNORMAL_IMAGE=0x8000000B,
    )
    source = SimpleNamespace(
        errors=errors,
        return_codes=deque(),
        default_return_code=errors.MV_OK,
        elapsed_ms=0,
        read_count=0,
        frame_metadata={},
        rate_enabled=True,
    )

    # 每次读取推进十毫秒，只替换采集模块使用的时钟。
    started_at = time.monotonic()
    capture_clock = SimpleNamespace(
        monotonic=lambda: started_at + source.elapsed_ms / 1000,
    )
    monkeypatch.setattr(camera_module, "time", capture_clock)
    monkeypatch.setattr(sdk_module, "time", capture_clock)

    # 保留像素缓存，供真实 read_frame 复制图像字节。
    source.pixel_buffer = (ctypes.c_ubyte * 4)(0, 64, 128, 255)

    def receive_image_buffer(frame_buffer, timeout_ms):
        """按序返回 SDK 错误码，成功时填写图像地址和元数据。"""
        # 推进单次读取耗时并选取返回码。
        source.elapsed_ms += 10
        source.read_count += 1
        return_code = (
            source.return_codes.popleft()
            if source.return_codes else source.default_return_code
        )
        if return_code != errors.MV_OK:
            return return_code

        # 填写成功帧的尺寸、像素格式和时间戳。
        frame_buffer.pBufAddr = ctypes.addressof(source.pixel_buffer)
        frame_buffer.stFrameInfo = SimpleNamespace(
            nFrameLenEx=4,
            nFrameLen=4,
            nFrameNum=source.read_count,
            nDevTimeStampHigh=0,
            nDevTimeStampLow=source.read_count,
            nHostTimeStamp=source.read_count,
            nExtendWidth=2,
            nWidth=2,
            nExtendHeight=2,
            nHeight=2,
            enPixelType=PIXEL_TYPE_MONO8,
            nLostPacket=0,
        )
        # 将指定帧替换为丢包或异常长度的数据。
        for name, value in source.frame_metadata.get(source.read_count, {}).items():
            setattr(frame_buffer.stFrameInfo, name, value)
        return errors.MV_OK

    # 只替换 SDK 句柄入口，启动、读取和停流仍经过业务代码。
    source.handle = SimpleNamespace(
        MV_CC_StartGrabbing=Mock(return_value=errors.MV_OK),
        MV_CC_ClearImageBuffer=Mock(return_value=errors.MV_OK),
        MV_CC_GetImageBuffer=Mock(side_effect=receive_image_buffer),
        MV_CC_FreeImageBuffer=Mock(return_value=errors.MV_OK),
        MV_CC_StopGrabbing=Mock(return_value=errors.MV_OK),
        MV_CC_SetBoolValue=Mock(return_value=errors.MV_OK),
        MV_CC_SetEnumValueByString=Mock(return_value=errors.MV_OK),
    )
    source.parameter_values = {
        "AcquisitionFrameRate": 100.0,
        "ResultingFrameRate": 98.0,
        "ExposureTime": 80.0,
    }

    # 返回当前设备的帧率开关状态。
    def read_switch(name, enabled):
        enabled.value = source.rate_enabled
        return errors.MV_OK

    source.handle.MV_CC_GetBoolValue = Mock(side_effect=read_switch)

    # 保留真实帧率封装，模拟设备参数读写和范围。
    def read_frame_rate(name, parameter):
        parameter.fCurValue = source.parameter_values[name]
        parameter.fMin = 1.0
        parameter.fMax = 1000.0
        return errors.MV_OK

    def write_frame_rate(name, value):
        source.parameter_values[name] = value
        return errors.MV_OK

    source.handle.MV_CC_GetFloatValue = Mock(side_effect=read_frame_rate)
    source.handle.MV_CC_SetFloatValue = Mock(side_effect=write_frame_rate)
    binding = SimpleNamespace(
        errors=errors,
        parameters=SimpleNamespace(MV_FRAME_OUT=SimpleNamespace, MVCC_FLOATVALUE=SimpleNamespace),
    )
    source.camera = MvsCamera(binding, source.handle, "CAM1")
    return source


@pytest.fixture
def idle_frequency_camera(monkeypatch):
    """启动测试中模拟在线的频率相机，等待正常停止。"""
    class IdleFrequencyCamera:
        is_black = False
        online = False
        measurement_pending = False

        def __init__(self, machine, config, publish_event):
            self.active_cycle_id = None

        async def open(self, vision):
            self.online = True

        async def listen_measurements(self):
            await asyncio.Event().wait()

        async def close(self):
            self.online = False

        def snapshot(self):
            return FrequencySnapshot(
                None, None, self.is_black, self.measurement_pending, cycle_id=self.active_cycle_id, captured_at=None,
            )

        def start_cycle(self, cycle_id, ignore_start, snapshot=None, *, discard_previous=False):
            self.active_cycle_id = cycle_id

        def capture_baseline(self, cycle_id, snapshot=None):
            pass

        def finish_cycle(self, cycle_id):
            if self.active_cycle_id == cycle_id:
                self.active_cycle_id = None

        def detect_close_value(self, cycle_id, snapshot):
            return None

    # 替换实拍模板和频率相机，保留实际监测启动顺序。
    monkeypatch.setattr(runtime_module, "FrequencyVision", Mock())
    monkeypatch.setattr(runtime_module, "FrequencyAdapter", IdleFrequencyCamera)
