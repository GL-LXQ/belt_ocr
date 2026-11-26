"""提供底层相机取帧模拟，供采集和机器运行流程测试使用。"""

import asyncio
import ctypes
import time
from collections import deque
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.camera import camera as camera_module
from src.camera import hikrobot_sdk as sdk_module
from src.camera.hikrobot_sdk import MvsCamera, PIXEL_TYPE_MONO8
from src.runtime import system_runtime as runtime_module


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
        "ExposureTime": 80.0,
    }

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
        latest_image = None
        measurement_pending = False

        def __init__(self, machine, config, publish_event):
            pass

        async def open(self, vision):
            pass

        async def listen_measurements(self):
            await asyncio.Event().wait()

        async def close(self):
            pass

        def snapshot(self):
            return None

        def start_cycle(self, cycle_id, ignore_start, snapshot=None, *, discard_previous=False):
            pass

        def capture_baseline(self, cycle_id, snapshot=None):
            pass

        def finish_cycle(self, cycle_id):
            pass

        def detect_close_value(self, cycle_id, snapshot=None):
            return None

    # 替换实拍模板和频率相机，保留实际监测启动顺序。
    monkeypatch.setattr(runtime_module, "FrequencyVision", Mock())
    monkeypatch.setattr(runtime_module, "FrequencyAdapter", IdleFrequencyCamera)
