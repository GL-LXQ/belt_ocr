"""验证证据编码的 SDK 参数、输出长度和 BMP 无损内容。"""

import ctypes
import threading
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image
import pytest

from src.camera.camera import Camera
from src.camera.hikrobot_sdk import CameraFrame, MvsCamera, PIXEL_TYPE_MONO8
from src.exceptions import MvsError


@pytest.fixture
def simulated_encoder():
    """创建接收原始像素并返回完整图片文件的模拟 SDK。"""
    # 提供 SDK 编码参数和两种输出格式标识。
    binding = SimpleNamespace(
        parameters=SimpleNamespace(
            MV_SAVE_IMAGE_PARAM_EX3=lambda: SimpleNamespace(nImageLen=0),
            MV_Image_Jpeg=2,
            MV_Image_Bmp=1,
        ),
        errors=SimpleNamespace(MV_OK=0),
    )
    handle = SimpleNamespace(MV_CC_SaveImageEx3=Mock())
    camera = MvsCamera(binding, handle, "CAMERA-1")
    observations = []

    def save_image(parameters):
        # 记录原始帧信息和同设备编码锁状态。
        source_pixels = ctypes.string_at(parameters.pData, parameters.nDataLen)
        observations.append((parameters, source_pixels, camera.encoding_lock.locked()))
        dimensions = (parameters.nWidth, parameters.nHeight)
        image = Image.frombytes("L", dimensions, source_pixels)

        # 模拟 SDK 按请求格式生成文件并写入输出缓存。
        encoded_image = BytesIO()
        if parameters.enImageType == binding.parameters.MV_Image_Jpeg:
            image.save(encoded_image, format="JPEG", quality=parameters.nJpgQuality)
        else:
            image.save(encoded_image, format="BMP")
        image_data = encoded_image.getvalue()
        assert len(image_data) <= parameters.nBufferSize
        ctypes.memmove(parameters.pImageBuffer, image_data, len(image_data))
        parameters.nImageLen = len(image_data)
        return 0

    handle.MV_CC_SaveImageEx3.side_effect = save_image
    return SimpleNamespace(camera=camera, handle=handle, observations=observations)


def create_camera_frame(width=5, height=7):
    """构造包含细节变化的 Mono8 原始相机帧。"""
    return CameraFrame(
        camera_serial="CAMERA-1",
        frame_number=123,
        device_timestamp=456,
        host_timestamp=789,
        received_monotonic=1.0,
        width=width,
        height=height,
        pixel_type=PIXEL_TYPE_MONO8,
        lost_packet_count=0,
        image_bytes=bytes(pixel_index % 256 for pixel_index in range(width * height)),
    )


@pytest.mark.parametrize("image_format", [None, "jpg", "bmp"])
def test_encoding_uses_requested_sdk_format_and_original_frame(
    simulated_encoder, image_format
):
    """默认与显式 JPG 均使用质量 85，BMP 返回完整无损像素。"""
    # 分别调用默认格式和显式指定格式的编码入口。
    camera_frame = create_camera_frame()
    if image_format is None:
        image_data = simulated_encoder.camera.encode_image(camera_frame)
    else:
        image_data = simulated_encoder.camera.encode_image(camera_frame, image_format)
    parameters, source_pixels, encoding_locked = simulated_encoder.observations[0]

    # SDK 接收原始尺寸、像素类型、原始字节和固定插值设置。
    assert source_pixels == camera_frame.image_bytes
    assert (parameters.nWidth, parameters.nHeight) == (5, 7)
    assert parameters.enPixelType == PIXEL_TYPE_MONO8
    assert parameters.nDataLen == len(camera_frame.image_bytes)
    assert parameters.iMethodValue == 1
    assert encoding_locked is True
    assert len(image_data) == parameters.nImageLen
    simulated_encoder.handle.MV_CC_SaveImageEx3.assert_called_once()

    # 核对文件格式；BMP 不填写 JPG 质量参数并保持所有原始像素。
    with Image.open(BytesIO(image_data)) as image:
        assert image.size == (camera_frame.width, camera_frame.height)
        if image_format == "bmp":
            assert image.format == "BMP"
            assert image_data.startswith(b"BM")
            assert image.tobytes() == camera_frame.image_bytes
            assert parameters.enImageType == 1
            assert not hasattr(parameters, "nJpgQuality")
        else:
            assert image.format == "JPEG"
            assert image_data.startswith(b"\xff\xd8")
            assert parameters.enImageType == 2
            assert parameters.nJpgQuality == 85


@pytest.mark.parametrize("width,height", [(1, 2501), (2, 2300), (3, 1701), (1280, 8)])
def test_bmp_buffer_contains_row_padding_palette_and_complete_output(
    simulated_encoder, width, height
):
    """窄长图片和常规图片的缓存均容纳 BMP 行对齐及文件头。"""
    camera_frame = create_camera_frame(width, height)
    image_data = simulated_encoder.camera.encode_image(camera_frame, "bmp")
    parameters = simulated_encoder.observations[0][0]

    # 核对灰度和 RGB 输出所需的行对齐空间。
    grayscale_row_bytes = ((width + 3) // 4) * 4
    color_row_bytes = ((width * 3 + 3) // 4) * 4
    assert parameters.nBufferSize >= grayscale_row_bytes * height + 1078
    assert parameters.nBufferSize >= color_row_bytes * height + 54
    assert int.from_bytes(image_data[2:6], "little") == len(image_data)
    with Image.open(BytesIO(image_data)) as image:
        assert image.tobytes() == camera_frame.image_bytes


@pytest.mark.parametrize("image_format", ["jpg", "bmp"])
def test_sdk_encoding_failure_is_reported_without_format_fallback(
    simulated_encoder, image_format
):
    """SDK 失败直接抛出原故障，不改用另一种编码格式。"""
    simulated_encoder.handle.MV_CC_SaveImageEx3.side_effect = None
    simulated_encoder.handle.MV_CC_SaveImageEx3.return_value = 0x80000001

    with pytest.raises(MvsError, match=f"{image_format.upper()}.*80000001"):
        simulated_encoder.camera.encode_image(create_camera_frame(), image_format)
    simulated_encoder.handle.MV_CC_SaveImageEx3.assert_called_once()
    assert not simulated_encoder.camera.encoding_lock.locked()


@pytest.mark.parametrize("image_format", ["jpg", "bmp"])
@pytest.mark.parametrize("invalid_length", ["empty", "overflow"])
def test_invalid_sdk_output_length_is_rejected(
    simulated_encoder, image_format, invalid_length
):
    """SDK 返回空内容或超出缓存的长度时拒绝读取图片。"""
    def return_invalid_length(parameters):
        parameters.nImageLen = (
            0 if invalid_length == "empty" else parameters.nBufferSize + 1
        )
        return 0

    simulated_encoder.handle.MV_CC_SaveImageEx3.side_effect = return_invalid_length
    with pytest.raises(MvsError, match="图片长度无效"):
        simulated_encoder.camera.encode_image(create_camera_frame(), image_format)
    simulated_encoder.handle.MV_CC_SaveImageEx3.assert_called_once()


@pytest.mark.parametrize("image_format", ["jpg", "bmp"])
def test_camera_adapter_forwards_frame_and_format(image_format):
    """相机适配器将同一原始帧和格式直接交给 SDK。"""
    camera = Camera.__new__(Camera)
    camera.sdk_camera = SimpleNamespace(encode_image=Mock(return_value=b"encoded"))
    camera_frame = create_camera_frame()

    assert camera.encode_image(camera_frame, image_format) == b"encoded"
    camera.sdk_camera.encode_image.assert_called_once_with(
        camera_frame, image_format=image_format
    )


def test_close_waits_for_sdk_encoding_and_rejects_late_work(simulated_encoder):
    """关闭等待在途编码，迟到的编码不会再调用已销毁的句柄。"""
    camera = simulated_encoder.camera
    frame = create_camera_frame()
    encoding_started = threading.Event()
    allow_encoding = threading.Event()
    close_started = threading.Event()
    save_image = camera.handle.MV_CC_SaveImageEx3.side_effect

    # 在 SDK 编码中暂停，启动并发关闭。
    def encode_while_open(parameters):
        encoding_started.set()
        assert allow_encoding.wait(2)
        camera.handle.MV_CC_CloseDevice.assert_not_called()
        return save_image(parameters)

    def close_camera():
        close_started.set()
        camera.close()

    camera.handle.MV_CC_SaveImageEx3.side_effect = encode_while_open
    camera.handle.MV_CC_CloseDevice = Mock(return_value=0)
    camera.handle.MV_CC_DestroyHandle = Mock(return_value=0)
    with ThreadPoolExecutor(max_workers=2) as pool:
        encoding = pool.submit(camera.encode_image, frame)
        assert encoding_started.wait(2)
        closing = pool.submit(close_camera)
        assert close_started.wait(2)
        allow_encoding.set()
        assert encoding.result()
        closing.result()

    # 关闭后拒绝新的编码请求。
    with pytest.raises(MvsError, match="相机已关闭"):
        camera.encode_image(frame)
    camera.handle.MV_CC_SaveImageEx3.assert_called_once()
    camera.handle.MV_CC_DestroyHandle.assert_called_once()
