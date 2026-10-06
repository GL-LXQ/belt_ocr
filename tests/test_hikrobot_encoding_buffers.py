"""验证同步 SDK 编码缓存的生命周期和独立所有权。"""

import ctypes
import gc
import weakref
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import src.camera.hikrobot_sdk as hikrobot_sdk


class SaveImageParameters(ctypes.Structure):
    """提供测试用图像编码参数。"""

    _fields_ = [
        ("pData", ctypes.POINTER(ctypes.c_ubyte)),
        ("nDataLen", ctypes.c_uint32),
        ("enPixelType", ctypes.c_uint32),
        ("nWidth", ctypes.c_uint32),
        ("nHeight", ctypes.c_uint32),
        ("pImageBuffer", ctypes.POINTER(ctypes.c_ubyte)),
        ("nBufferSize", ctypes.c_uint32),
        ("enImageType", ctypes.c_uint32),
        ("nJpgQuality", ctypes.c_uint32),
        ("iMethodValue", ctypes.c_uint32),
        ("nImageLen", ctypes.c_uint32),
    ]



def prepare_encoder():
    """创建含真实 ctypes 图像的纯假编码器。

    Args:
        无外部参数。

    Returns:
        返回示例：
            (
                camera,  # 使用假绑定的相机对象
                handle,  # 记录同步 SDK 调用的假句柄
                frame,  # 不依赖采集缓存的独立帧
            )
    """
    # 建立真实 ctypes 编码参数和假句柄。
    handle = Mock()
    binding = SimpleNamespace(
        parameters=SimpleNamespace(MV_SAVE_IMAGE_PARAM_EX3=SaveImageParameters, MV_Image_Jpeg=2),
        errors=SimpleNamespace(MV_OK=0),
    )
    camera = hikrobot_sdk.MvsCamera(binding, handle, "fake-camera")

    # 提供已经脱离 SDK 采集缓存的原始帧。
    frame = hikrobot_sdk.CameraFrame(
        camera_serial="fake-camera",
        frame_number=1,
        device_timestamp=1,
        host_timestamp=1,
        received_monotonic=1.0,
        width=2,
        height=2,
        pixel_type=hikrobot_sdk.PIXEL_TYPE_MONO8,
        lost_packet_count=0,
        image_bytes=b"\x01\x02\x03\x04",
    )
    return camera, handle, frame



def test_encoded_bytes_and_input_have_independent_ownership(monkeypatch):
    """SDK 复用输入输出指针后，原始帧和已返回 JPG 字节保持不变。

    Args:
        monkeypatch: pytest 临时替换工具。

    Returns:
        None  # 编码输入、编码输出和程序返回值互不共享可写内存
    """
    camera, handle, frame = prepare_encoder()
    retained_parameters = []
    retained_buffers = []
    original_cast = hikrobot_sdk.ctypes.cast

    def retain_cast_buffer(source, destination_type):
        """为测试保留数组，允许返回后安全改写其内容。

        Args:
            source: ctypes 数组或其 byref 地址。
            destination_type: 目标指针类型。

        Returns:
            pointer  # 原始 ctypes.cast 返回的指针
        """
        owner = source if isinstance(source, ctypes.Array) else getattr(source, "_obj", None)
        if isinstance(owner, ctypes.Array):
            retained_buffers.append(owner)
        return original_cast(source, destination_type)

    monkeypatch.setattr(hikrobot_sdk.ctypes, "cast", retain_cast_buffer)
    encoded_image = b"\xff\xd8data\xff\xd9"

    def save_image(parameters):
        """通过调用方缓冲区写入一张测试图片。

        Args:
            parameters: 包含输入输出指针的 ctypes 结构。

        Returns:
            0  # 编码成功
        """
        assert camera.encoding_lock.locked()
        assert ctypes.string_at(parameters.pData, parameters.nDataLen) == frame.image_bytes
        retained_parameters.append(parameters)
        ctypes.memmove(parameters.pImageBuffer, encoded_image, len(encoded_image))
        parameters.nImageLen = len(encoded_image)
        return 0

    # 由测试保存数组强引用，编码返回后仍可安全改写。
    handle.MV_CC_SaveImageEx3.side_effect = save_image
    result = camera.encode_image(frame)
    parameters = retained_parameters[0]
    assert len(retained_buffers) == 2
    parameters.pData[0] = 9
    parameters.pImageBuffer[0] = 0
    assert frame.image_bytes == b"\x01\x02\x03\x04"
    assert result == encoded_image
    assert not camera.encoding_lock.locked()



@pytest.mark.parametrize("failure", ["return_code", "unknown_exception"])
def test_encoding_failure_releases_lock(failure):
    """编码失败不会遗留编码互斥锁。

    Args:
        failure: SDK 错误码或未知绑定异常。

    Returns:
        None  # 异常保持分类，编码锁已归还
    """
    camera, handle, frame = prepare_encoder()
    if failure == "return_code":
        handle.MV_CC_SaveImageEx3.return_value = 3
        error_type = hikrobot_sdk.MvsError
    else:
        handle.MV_CC_SaveImageEx3.side_effect = RuntimeError("binding failed")
        error_type = RuntimeError
    with pytest.raises(error_type):
        camera.encode_image(frame)
    assert not camera.encoding_lock.locked()



def test_encoding_buffers_release_at_return_without_gc(monkeypatch):
    """同步编码全程持有缓存，返回后无需 GC 才释放工作区。

    Args:
        monkeypatch: pytest 临时替换工具。

    Returns:
        None  # SDK 调用中两块缓存有效，返回时两块缓存均已释放
    """
    camera, handle, frame = prepare_encoder()
    original_cast = hikrobot_sdk.ctypes.cast
    buffer_references = []

    def observe_buffer_cast(source, destination_type):
        """只记录数组弱引用，不延长缓存生命周期。

        Args:
            source: ctypes 数组或其 byref 地址。
            destination_type: 目标指针类型。

        Returns:
            pointer  # 原始 ctypes.cast 返回的指针
        """
        owner = source if isinstance(source, ctypes.Array) else getattr(source, "_obj", None)
        if isinstance(owner, ctypes.Array):
            buffer_references.append(weakref.ref(owner))
        return original_cast(source, destination_type)

    def save_image(parameters):
        """在收集垃圾后验证输入输出缓冲区仍有效。

        Args:
            parameters: 本次图像编码参数。

        Returns:
            0  # 编码成功
        """
        gc.collect()
        assert len(buffer_references) == 2
        assert all(reference() is not None for reference in buffer_references)
        assert ctypes.string_at(parameters.pData, parameters.nDataLen) == frame.image_bytes
        ctypes.memmove(parameters.pImageBuffer, b"\xff\xd8\xff\xd9", 4)
        parameters.nImageLen = 4
        return 0

    # 不让 Mock 调用历史保留参数和输入输出数组。
    monkeypatch.setattr(hikrobot_sdk.ctypes, "cast", observe_buffer_cast)
    handle.MV_CC_SaveImageEx3 = save_image
    result = camera.encode_image(frame)
    assert result == b"\xff\xd8\xff\xd9"
    assert all(reference() is None for reference in buffer_references)
