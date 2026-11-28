"""验证 macOS MVS 原生绑定的结构布局与 C 函数参数传递。"""

import ctypes
from pathlib import Path
from unittest.mock import Mock

import pytest

from src.camera import mvs_macos
from src.camera.hikrobot_sdk import MvsSdk, PIXEL_TYPE_MONO8
from src.exceptions import MvsError


@pytest.mark.parametrize(("name", "size", "alignment", "offsets"), [
    ("MV_CC_DEVICE_INFO", 636, 4, {"nTLayerType": 12, "SpecialInfo": 32}),
    ("MV_CC_DEVICE_INFO_LIST", 2056, 8, {"pDeviceInfo": 8}),
    ("MV_GIGE_DEVICE_INFO", 216, 4, {"chModelName": 52, "chSerialNumber": 164}),
    ("MV_USB3_DEVICE_INFO", 540, 4, {"chModelName": 140, "chSerialNumber": 396}),
    ("MVCC_INTVALUE_EX", 96, 8, {"nMax": 8, "nMin": 16, "nInc": 24}),
    ("MVCC_FLOATVALUE", 28, 4, {"fMax": 4, "fMin": 8}),
    ("MVCC_ENUMVALUE", 280, 4, {"nSupportValue": 8}),
    ("MV_FRAME_OUT_INFO_EX", 264, 8, {
        "enPixelType": 8, "nFrameNum": 16, "nHostTimeStamp": 32, "nFrameLen": 40, "nLostPacket": 104,
        "nExtendWidth": 120, "nExtendHeight": 124, "nFrameLenEx": 128,
    }),
    ("MV_FRAME_OUT", 336, 8, {"pBufAddr": 0, "stFrameInfo": 8, "nRes": 272}),
    ("MV_SAVE_IMAGE_PARAM_EX3", 72, 8, {
        "enPixelType": 16, "nWidth": 24, "pImageBuffer": 32, "nImageLen": 40, "nBufferSize": 44,
    }),
])
def test_macos_structures_match_native_header_layout(name, size, alignment, offsets):
    """用官方 macOS 头文件编译得到的 64 位 ABI 校验 ctypes 布局。"""
    structure = getattr(mvs_macos, name)
    assert ctypes.sizeof(structure) == size
    assert ctypes.alignment(structure) == alignment
    for field, offset in offsets.items():
        assert getattr(structure, field).offset == offset


@pytest.fixture
def native_binding(monkeypatch):
    """用可检查参数和返回码的模拟动态库加载真实适配器。"""
    library = Mock()
    library.MV_CC_GetSDKVersion.return_value = 0x04070000
    loader = Mock(return_value=library)
    monkeypatch.setattr(mvs_macos, "CDLL", loader)
    library_path = Path("test-MvCameraControl")
    binding = mvs_macos.load_macos_binding(library_path)
    assert Path(loader.call_args.args[0]) == library_path
    return binding, library


def test_macos_binding_refuses_unknown_abi_before_initializing(monkeypatch):
    """框架版本未匹配时，在 SDK 初始化或结构体写入前报告原因。"""
    library = Mock()
    library.MV_CC_GetSDKVersion.return_value = 0x04080000
    monkeypatch.setattr(mvs_macos, "CDLL", Mock(return_value=library))
    with pytest.raises(MvsError, match=r"MVS 4\.7.*4\.8\.0\.0"):
        mvs_macos.load_macos_binding(Path("test-MvCameraControl"))
    library.MV_CC_Initialize.assert_not_called()
    library.MV_CC_EnumDevices.assert_not_called()


def test_macos_binding_reports_missing_framework(monkeypatch):
    """加载失败时带上框架路径和系统错误，供调试页定位。"""
    monkeypatch.setattr(mvs_macos, "CDLL", Mock(side_effect=OSError("not loadable")))
    with pytest.raises(MvsError, match="test-MvCameraControl.*not loadable"):
        mvs_macos.load_macos_binding(Path("test-MvCameraControl"))


def test_macos_functions_register_native_argument_widths_and_pointers(native_binding):
    """固定关键函数的指针、布尔和整数位宽，避免使用 ctypes 默认整数转换。"""
    binding, library = native_binding
    parameters = binding.parameters
    assert library.MV_CC_GetSDKVersion.argtypes == []
    assert library.MV_CC_GetSDKVersion.restype is ctypes.c_uint32
    signatures = {
        "MV_CC_Initialize": (),
        "MV_CC_Finalize": (),
        "MV_CC_EnumDevices": (ctypes.c_uint32, ctypes.POINTER(parameters.MV_CC_DEVICE_INFO_LIST)),
        "MV_CC_CreateHandle": (ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(parameters.MV_CC_DEVICE_INFO)),
        "MV_CC_OpenDevice": (ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint16),
        "MV_CC_GetIntValueEx": (ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(parameters.MVCC_INTVALUE_EX)),
        "MV_CC_SetIntValueEx": (ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int64),
        "MV_CC_GetFloatValue": (ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(parameters.MVCC_FLOATVALUE)),
        "MV_CC_SetFloatValue": (ctypes.c_void_p, ctypes.c_char_p, ctypes.c_float),
        "MV_CC_GetBoolValue": (ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_bool)),
        "MV_CC_SetBoolValue": (ctypes.c_void_p, ctypes.c_char_p, ctypes.c_bool),
        "MV_CC_GetEnumValue": (ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(parameters.MVCC_ENUMVALUE)),
        "MV_CC_SetEnumValueByString": (ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p),
        "MV_CC_GetImageBuffer": (ctypes.c_void_p, ctypes.POINTER(parameters.MV_FRAME_OUT), ctypes.c_uint32),
        "MV_CC_FreeImageBuffer": (ctypes.c_void_p, ctypes.POINTER(parameters.MV_FRAME_OUT)),
        "MV_CC_SaveImageEx3": (ctypes.c_void_p, ctypes.POINTER(parameters.MV_SAVE_IMAGE_PARAM_EX3)),
    }
    for name, arguments in signatures.items():
        function = getattr(library, name)
        assert tuple(function.argtypes) == arguments, name
        assert function.restype is ctypes.c_int, name


def test_macos_sdk_enumerates_gige_and_usb_from_native_device_pointers(native_binding):
    """正式 SDK 封装直接读取真实 ctypes 指针指向的 GigE 和 USB3 描述。"""
    binding, library = native_binding
    parameters = binding.parameters
    gigabit = parameters.MV_CC_DEVICE_INFO(nTLayerType=parameters.MV_GIGE_DEVICE)
    usb = parameters.MV_CC_DEVICE_INFO(nTLayerType=parameters.MV_USB_DEVICE)
    for info, model, serial in (
        (gigabit.SpecialInfo.stGigEInfo, b"Belt GigE", b"G001"),
        (usb.SpecialInfo.stUsb3VInfo, b"Belt USB3", b"U001"),
    ):
        info_address = ctypes.addressof(info)
        ctypes.memmove(info_address + type(info).chModelName.offset, model, len(model))
        ctypes.memmove(info_address + type(info).chSerialNumber.offset, serial, len(serial))

    def enumerate_devices(mask, list_pointer):
        assert mask == 5
        devices = ctypes.cast(list_pointer, ctypes.POINTER(parameters.MV_CC_DEVICE_INFO_LIST)).contents
        devices.nDeviceNum = 2
        devices.pDeviceInfo[0] = ctypes.pointer(gigabit)
        devices.pDeviceInfo[1] = ctypes.pointer(usb)
        return 0

    library.MV_CC_Initialize.return_value = 0
    library.MV_CC_Finalize.return_value = 0
    library.MV_CC_EnumDevices.side_effect = enumerate_devices
    sdk = MvsSdk(binding)
    try:
        _, devices = sdk.enumerate_devices()
        assert devices == [
            {"index": 0, "transport_type": 1, "transport": "GigE", "serial": "G001", "model": "Belt GigE"},
            {"index": 1, "transport_type": 4, "transport": "USB3", "serial": "U001", "model": "Belt USB3"},
        ]
    finally:
        sdk.close()
    library.MV_CC_Initialize.assert_called_once_with()
    library.MV_CC_Finalize.assert_called_once_with()


def test_macos_binding_passes_native_handle_and_reuses_frame_buffer_pointer(native_binding):
    """核对原生句柄生命周期、节点参数转换，以及取帧和还帧使用同一结构。"""
    binding, library = native_binding
    parameters = binding.parameters
    camera = binding.camera_class()
    device = parameters.MV_CC_DEVICE_INFO(nTLayerType=parameters.MV_USB_DEVICE)
    handle_address = 0x123456789

    def create_handle(output_handle, device_pointer):
        assert ctypes.cast(device_pointer, ctypes.POINTER(parameters.MV_CC_DEVICE_INFO)).contents.nTLayerType == 4
        ctypes.cast(output_handle, ctypes.POINTER(ctypes.c_void_p)).contents.value = handle_address
        return 0

    library.MV_CC_CreateHandle.side_effect = create_handle
    library.MV_CC_OpenDevice.return_value = 0
    assert camera.MV_CC_CreateHandle(device) == 0
    assert camera.MV_CC_OpenDevice(3, 0) == 0
    handle, access, key = library.MV_CC_OpenDevice.call_args.args
    assert handle.value == handle_address and (access, key) == (3, 0)

    def read_integer(received_handle, name, output):
        assert received_handle.value == handle_address and name == b"WidthMax"
        ctypes.cast(output, ctypes.POINTER(parameters.MVCC_INTVALUE_EX)).contents.nCurValue = 2**33 + 4
        return 0

    library.MV_CC_GetIntValueEx.side_effect = read_integer
    integer = parameters.MVCC_INTVALUE_EX()
    assert camera.MV_CC_GetIntValueEx("WidthMax", integer) == 0
    assert integer.nCurValue == 2**33 + 4

    library.MV_CC_SetEnumValueByString.return_value = 0
    assert camera.MV_CC_SetEnumValueByString("PixelFormat", "Mono8") == 0
    library.MV_CC_SetEnumValueByString.assert_called_once_with(handle, b"PixelFormat", b"Mono8")

    def read_bool(received_handle, name, output):
        assert received_handle.value == handle_address and name == b"StrobeEnable"
        ctypes.cast(output, ctypes.POINTER(ctypes.c_bool)).contents.value = True
        return 0

    library.MV_CC_GetBoolValue.side_effect = read_bool
    enabled = ctypes.c_bool()
    assert camera.MV_CC_GetBoolValue("StrobeEnable", enabled) == 0 and enabled.value
    denial = ctypes.c_int32(0x80000106).value
    library.MV_CC_SetBoolValue.return_value = denial
    assert camera.MV_CC_SetBoolValue("StrobeEnable", False) == denial
    library.MV_CC_SetBoolValue.assert_called_once_with(handle, b"StrobeEnable", False)

    image = (ctypes.c_ubyte * 4)(0, 32, 128, 255)
    frame = parameters.MV_FRAME_OUT()

    def get_frame(received_handle, output, timeout):
        assert received_handle.value == handle_address and timeout == 25
        native_frame = ctypes.cast(output, ctypes.POINTER(parameters.MV_FRAME_OUT)).contents
        assert ctypes.addressof(native_frame) == ctypes.addressof(frame)
        native_frame.pBufAddr = ctypes.cast(image, ctypes.POINTER(ctypes.c_ubyte))
        native_frame.stFrameInfo.enPixelType = PIXEL_TYPE_MONO8
        native_frame.stFrameInfo.nFrameLenEx = len(image)
        return 0

    def free_frame(received_handle, output):
        assert received_handle.value == handle_address
        native_frame = ctypes.cast(output, ctypes.POINTER(parameters.MV_FRAME_OUT)).contents
        assert ctypes.addressof(native_frame) == ctypes.addressof(frame)
        return 0

    library.MV_CC_GetImageBuffer.side_effect = get_frame
    library.MV_CC_FreeImageBuffer.side_effect = free_frame
    assert camera.MV_CC_GetImageBuffer(frame, 25) == 0
    assert ctypes.string_at(frame.pBufAddr, frame.stFrameInfo.nFrameLenEx) == bytes(image)
    assert camera.MV_CC_FreeImageBuffer(frame) == 0

    encoded = (ctypes.c_ubyte * 16)()
    image_parameters = parameters.MV_SAVE_IMAGE_PARAM_EX3(
        pData=ctypes.cast(image, ctypes.POINTER(ctypes.c_ubyte)),
        nDataLen=len(image),
        enPixelType=PIXEL_TYPE_MONO8,
        nWidth=2,
        nHeight=2,
        pImageBuffer=ctypes.cast(encoded, ctypes.POINTER(ctypes.c_ubyte)),
        nBufferSize=len(encoded),
    )

    def encode_frame(received_handle, output):
        assert received_handle.value == handle_address
        native_parameters = ctypes.cast(output, ctypes.POINTER(parameters.MV_SAVE_IMAGE_PARAM_EX3)).contents
        assert (native_parameters.nWidth, native_parameters.nHeight) == (2, 2)
        assert ctypes.string_at(native_parameters.pData, native_parameters.nDataLen) == bytes(image)
        ctypes.memmove(native_parameters.pImageBuffer, b"encoded", 7)
        native_parameters.nImageLen = 7
        return 0

    library.MV_CC_SaveImageEx3.side_effect = encode_frame
    assert camera.MV_CC_SaveImageEx3(image_parameters) == 0
    assert bytes(encoded[:image_parameters.nImageLen]) == b"encoded"

    def close_handle(received_handle):
        assert received_handle.value == handle_address
        return 0

    library.MV_CC_CloseDevice.side_effect = close_handle
    library.MV_CC_DestroyHandle.side_effect = close_handle
    assert camera.MV_CC_CloseDevice() == 0
    assert camera.MV_CC_DestroyHandle() == 0
    assert [record[0] for record in library.mock_calls[-2:]] == ["MV_CC_CloseDevice", "MV_CC_DestroyHandle"]
