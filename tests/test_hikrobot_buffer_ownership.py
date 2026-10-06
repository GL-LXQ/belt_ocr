"""验证 SDK 图像缓存所有权和读取、清理错误分类。"""

import ctypes
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import src.camera.hikrobot_sdk as hikrobot_sdk


class FrameInformation(ctypes.Structure):
    """提供真实内存中的测试帧元数据。"""

    _fields_ = [
        ("nFrameLenEx", ctypes.c_uint64),
        ("nFrameLen", ctypes.c_uint32),
        ("nFrameNum", ctypes.c_uint32),
        ("nDevTimeStampHigh", ctypes.c_uint32),
        ("nDevTimeStampLow", ctypes.c_uint32),
        ("nHostTimeStamp", ctypes.c_uint64),
        ("nExtendWidth", ctypes.c_uint32),
        ("nWidth", ctypes.c_uint16),
        ("nExtendHeight", ctypes.c_uint32),
        ("nHeight", ctypes.c_uint16),
        ("enPixelType", ctypes.c_uint32),
        ("nLostPacket", ctypes.c_uint32),
    ]


class FrameOutput(ctypes.Structure):
    """提供测试用 SDK 输出缓存结构体。"""

    _fields_ = [
        ("pBufAddr", ctypes.POINTER(ctypes.c_ubyte)),
        ("stFrameInfo", FrameInformation),
    ]


def create_frame_camera():
    """创建不加载任何驱动的测试相机。

    Args:
        无外部参数。

    Returns:
        返回示例：
            (
                camera,  # 包含假绑定的 MvsCamera
                handle,  # 记录 SDK 调用的假句柄
                storage,  # 保持有效的四像素缓存
            )
    """
    # 准备四个像素和合法帧元数据。
    storage = (ctypes.c_ubyte * 4)(1, 2, 3, 4)
    handle = Mock()
    information = FrameInformation(4, 4, 7, 1, 2, 3, 0, 2, 0, 2, hikrobot_sdk.PIXEL_TYPE_MONO8, 0)

    def acquire_frame(frame_buffer, timeout_ms):
        """向调用方返回本测试持有的图像缓存。

        Args:
            frame_buffer: 待写入的帧输出。
            timeout_ms: 接口等待参数。

        Returns:
            0  # 取帧成功
        """
        frame_buffer.pBufAddr = ctypes.cast(storage, ctypes.POINTER(ctypes.c_ubyte))
        frame_buffer.stFrameInfo = information
        return 0

    # 安装假 SDK 方法，不接触 DLL 或设备。
    handle.MV_CC_GetImageBuffer.side_effect = acquire_frame
    handle.MV_CC_FreeImageBuffer.return_value = 0
    binding = SimpleNamespace(
        parameters=SimpleNamespace(MV_FRAME_OUT=FrameOutput),
        errors=SimpleNamespace(MV_OK=0, MV_E_NODATA=1),
    )
    return hikrobot_sdk.MvsCamera(binding, handle, "fake-camera"), handle, storage


def test_buffer_returned_once_and_pixels_survive_reuse():
    """归还后复用 SDK 缓存不能改变已经复制的帧。

    Args:
        无外部参数。

    Returns:
        None  # 像素副本和缓存归还次数正确
    """
    camera, handle, storage = create_frame_camera()
    frame = camera.read_frame(threading.Event(), 10)
    handle.MV_CC_FreeImageBuffer.assert_called_once()
    assert handle.MV_CC_GetImageBuffer.call_args.args[0] is handle.MV_CC_FreeImageBuffer.call_args.args[0]
    storage[:] = [8, 8, 8, 8]
    assert frame.image_bytes == b"\x01\x02\x03\x04"
    assert camera.received_frame_count == 1


@pytest.mark.parametrize("return_code", [1, 3])
def test_unsuccessful_acquisition_never_frees_buffer(return_code):
    """未取得缓存时不调用归还接口。

    Args:
        return_code: 无数据或取帧失败的返回码。

    Returns:
        None  # 未调用归还方法，未增加取得帧数
    """
    camera, handle, storage = create_frame_camera()
    handle.MV_CC_GetImageBuffer.side_effect = None
    handle.MV_CC_GetImageBuffer.return_value = return_code
    if return_code == 1:
        assert camera.read_frame(threading.Event(), 10) is None
    else:
        with pytest.raises(hikrobot_sdk.MvsError):
            camera.read_frame(threading.Event(), 10)
    handle.MV_CC_FreeImageBuffer.assert_not_called()
    assert camera.received_frame_count == 0


@pytest.mark.parametrize("primary_kind", ["none", "memory", "invalid_buffer"])
@pytest.mark.parametrize("cleanup_kind", ["success", "return_code", "unknown_exception"])
def test_read_and_cleanup_error_precedence(primary_kind, cleanup_kind, monkeypatch):
    """核对读取和清理错误的完整分类矩阵。

    Args:
        primary_kind: 成功、内存不足或 SDK 返回空缓存。
        cleanup_kind: 归还成功、SDK 错误码或未知绑定异常。
        monkeypatch: 替换内存复制函数的 pytest 工具。

    Returns:
        None  # 保留合适的异常身份和分类，只归还一次
    """
    # 设置读取故障和缓存归还故障。
    camera, handle, storage = create_frame_camera()
    primary_error = MemoryError("image-copy allocation failure")
    cleanup_error = RuntimeError("unexpected SDK binding cleanup failure")
    if primary_kind == "memory":
        monkeypatch.setattr(hikrobot_sdk.ctypes, "string_at", Mock(side_effect=primary_error))
    elif primary_kind == "invalid_buffer":
        original_acquire = handle.MV_CC_GetImageBuffer.side_effect

        def acquire_invalid_buffer(frame_buffer, timeout_ms):
            """将合法测试帧替换为空指针缓存。

            Args:
                frame_buffer: 待写入的测试输出。
                timeout_ms: 接口等待参数。

            Returns:
                0  # SDK 报告取得图像
            """
            original_acquire(frame_buffer, timeout_ms)
            frame_buffer.pBufAddr = ctypes.POINTER(ctypes.c_ubyte)()
            return 0

        handle.MV_CC_GetImageBuffer.side_effect = acquire_invalid_buffer
    if cleanup_kind == "return_code":
        handle.MV_CC_FreeImageBuffer.return_value = 2
    elif cleanup_kind == "unknown_exception":
        handle.MV_CC_FreeImageBuffer.side_effect = cleanup_error

    # 未知清理异常优先，其余清理错误不得覆盖读取首因。
    if cleanup_kind == "unknown_exception":
        expected_type = RuntimeError
        expected_error = cleanup_error
    elif primary_kind == "memory":
        expected_type = MemoryError
        expected_error = primary_error
    elif primary_kind == "invalid_buffer" or cleanup_kind == "return_code":
        expected_type = hikrobot_sdk.MvsError
        expected_error = None
    else:
        expected_type = None
        expected_error = None
    if expected_type is None:
        assert camera.read_frame(threading.Event(), 10).image_bytes == bytes(storage)
    else:
        with pytest.raises(expected_type) as raised:
            camera.read_frame(threading.Event(), 10)
        if expected_error is not None:
            assert raised.value is expected_error
        elif primary_kind == "invalid_buffer":
            assert str(raised.value) == "SDK 返回空图像缓存"
    handle.MV_CC_FreeImageBuffer.assert_called_once()
    assert camera.received_frame_count == 1


def test_stop_requested_never_acquires_buffer():
    """停止信号已设置时不再取得或归还缓存。

    Args:
        无外部参数。

    Returns:
        None  # 两个 SDK 缓存方法均未调用
    """
    camera, handle, storage = create_frame_camera()
    stop_requested = threading.Event()
    stop_requested.set()
    assert camera.read_frame(stop_requested, 10) is None
    handle.MV_CC_GetImageBuffer.assert_not_called()
    handle.MV_CC_FreeImageBuffer.assert_not_called()


@pytest.mark.asyncio
async def test_lower_buffer_failure_reaches_system_callback(
    monkeypatch,
    capture_executor,
):
    """真实交付流程不能把内存不足转换为单机采集失败事件。

    Args:
        capture_executor: 测试共用的采集专用线程池。
        monkeypatch: pytest 临时替换工具。

    Returns:
        None  # 原始内存异常送达全局故障回调，采集锁已释放
    """
    import asyncio
    import time
    from unittest.mock import AsyncMock
    import src.camera.camera as camera_module

    # 为真实相机适配器准备假 SDK。
    sdk_camera, handle, storage = create_frame_camera()
    for method_name in ("MV_CC_StartGrabbing", "MV_CC_ClearImageBuffer", "MV_CC_StopGrabbing"):
        getattr(handle, method_name).return_value = 0
    primary_error = MemoryError("image-copy allocation failure")
    monkeypatch.setattr(hikrobot_sdk.ctypes, "string_at", Mock(side_effect=primary_error))
    handle.MV_CC_FreeImageBuffer.return_value = 2

    # 使用真实采集线程、交付任务和故障回调。
    publish_event = AsyncMock()
    system_failure = Mock()
    camera = camera_module.Camera(
        "1",
        "测试皮带机",
        1000,
        10,
        publish_event,
        system_failure,
        capture_executor=capture_executor,
    )
    camera.sdk_camera = sdk_camera
    capture_task, delivery_task = camera.start_capture("audit-cycle", time.monotonic())
    await asyncio.gather(delivery_task, return_exceptions=True)
    await asyncio.sleep(0)

    # 不得发送局部失败事件或丢失全局故障。
    publish_event.assert_not_awaited()
    system_failure.assert_called_once_with(primary_error)
    handle.MV_CC_FreeImageBuffer.assert_called_once()
    handle.MV_CC_StopGrabbing.assert_called_once()
    assert capture_task.capture_finished.is_set()
    assert not sdk_camera.capture_lock.locked()
