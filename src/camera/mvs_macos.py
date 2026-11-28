"""对接 macOS 海康 MVS 4.7 框架的公开 C 接口。"""

from ctypes import (
    CDLL,
    POINTER,
    Structure,
    Union,
    byref,
    c_bool,
    c_char_p,
    c_float,
    c_int,
    c_int64,
    c_ubyte,
    c_uint,
    c_uint64,
    c_ushort,
    c_void_p,
)
from pathlib import Path
from types import SimpleNamespace

from src.exceptions import MvsError


class MV_GIGE_DEVICE_INFO(Structure):
    _fields_ = [
        ("nIpCfgOption", c_uint),
        ("nIpCfgCurrent", c_uint),
        ("nCurrentIp", c_uint),
        ("nCurrentSubNetMask", c_uint),
        ("nDefultGateWay", c_uint),
        ("chManufacturerName", c_ubyte * 32),
        ("chModelName", c_ubyte * 32),
        ("chDeviceVersion", c_ubyte * 32),
        ("chManufacturerSpecificInfo", c_ubyte * 48),
        ("chSerialNumber", c_ubyte * 16),
        ("chUserDefinedName", c_ubyte * 16),
        ("nNetExport", c_uint),
        ("nReserved", c_uint * 4),
    ]


class MV_USB3_DEVICE_INFO(Structure):
    _fields_ = [
        ("CrtlInEndPoint", c_ubyte),
        ("CrtlOutEndPoint", c_ubyte),
        ("StreamEndPoint", c_ubyte),
        ("EventEndPoint", c_ubyte),
        ("idVendor", c_ushort),
        ("idProduct", c_ushort),
        ("nDeviceNumber", c_uint),
        ("chDeviceGUID", c_ubyte * 64),
        ("chVendorName", c_ubyte * 64),
        ("chModelName", c_ubyte * 64),
        ("chFamilyName", c_ubyte * 64),
        ("chDeviceVersion", c_ubyte * 64),
        ("chManufacturerName", c_ubyte * 64),
        ("chSerialNumber", c_ubyte * 64),
        ("chUserDefinedName", c_ubyte * 64),
        ("nbcdUSB", c_uint),
        ("nDeviceAddress", c_uint),
        ("nReserved", c_uint * 2),
    ]


class DeviceSpecialInfo(Union):
    _fields_ = [
        ("stGigEInfo", MV_GIGE_DEVICE_INFO),
        ("stUsb3VInfo", MV_USB3_DEVICE_INFO),
        # 其余传输类型不参与枚举，保留最大联合体成员 MV_GENTL_VIR_DEVICE_INFO 的大小。
        ("otherTransport", c_ubyte * 604),
    ]


class MV_CC_DEVICE_INFO(Structure):
    _fields_ = [
        ("nMajorVer", c_ushort),
        ("nMinorVer", c_ushort),
        ("nMacAddrHigh", c_uint),
        ("nMacAddrLow", c_uint),
        ("nTLayerType", c_uint),
        ("nDevTypeInfo", c_uint),
        ("nReserved", c_uint * 3),
        ("SpecialInfo", DeviceSpecialInfo),
    ]


class MV_CC_DEVICE_INFO_LIST(Structure):
    _fields_ = [
        ("nDeviceNum", c_uint),
        ("pDeviceInfo", POINTER(MV_CC_DEVICE_INFO) * 256),
    ]


class MVCC_ENUMVALUE(Structure):
    _fields_ = [
        ("nCurValue", c_uint),
        ("nSupportedNum", c_uint),
        ("nSupportValue", c_uint * 64),
        ("nReserved", c_uint * 4),
    ]


class MVCC_INTVALUE_EX(Structure):
    _fields_ = [
        ("nCurValue", c_int64),
        ("nMax", c_int64),
        ("nMin", c_int64),
        ("nInc", c_int64),
        ("nReserved", c_uint * 16),
    ]


class MVCC_FLOATVALUE(Structure):
    _fields_ = [
        ("fCurValue", c_float),
        ("fMax", c_float),
        ("fMin", c_float),
        ("nReserved", c_uint * 4),
    ]


class MV_FRAME_OUT_INFO_EX(Structure):
    _fields_ = [
        ("nWidth", c_ushort),
        ("nHeight", c_ushort),
        # macOS 头文件中的像素枚举含负值和大于 INT32_MAX 的值，占 8 字节。
        ("enPixelType", c_int64),
        ("nFrameNum", c_uint),
        ("nDevTimeStampHigh", c_uint),
        ("nDevTimeStampLow", c_uint),
        ("nReserved0", c_uint),
        ("nHostTimeStamp", c_int64),
        ("nFrameLen", c_uint),
        ("nSecondCount", c_uint),
        ("nCycleCount", c_uint),
        ("nCycleOffset", c_uint),
        ("fGain", c_float),
        ("fExposureTime", c_float),
        ("nAverageBrightness", c_uint),
        ("nRed", c_uint),
        ("nGreen", c_uint),
        ("nBlue", c_uint),
        ("nFrameCounter", c_uint),
        ("nTriggerIndex", c_uint),
        ("nInput", c_uint),
        ("nOutput", c_uint),
        ("nOffsetX", c_ushort),
        ("nOffsetY", c_ushort),
        ("nChunkWidth", c_ushort),
        ("nChunkHeight", c_ushort),
        ("nLostPacket", c_uint),
        ("nUnparsedChunkNum", c_uint),
        # 未使用的指针联合体保留头文件中的 int64_t 对齐成员。
        ("UnparsedChunkList", c_int64),
        ("nExtendWidth", c_uint),
        ("nExtendHeight", c_uint),
        ("nFrameLenEx", c_uint64),
        ("nExtraType", c_uint),
        ("nSubImageNum", c_uint),
        ("SubImageList", c_int64),
        ("UserPtr", c_int64),
        ("nFirstLineEncoderCount", c_uint),
        ("nLastLineEncoderCount", c_uint),
        ("nReserved", c_uint * 24),
    ]


class MV_FRAME_OUT(Structure):
    _fields_ = [
        ("pBufAddr", POINTER(c_ubyte)),
        ("stFrameInfo", MV_FRAME_OUT_INFO_EX),
        ("nRes", c_uint * 16),
    ]


class MV_SAVE_IMAGE_PARAM_EX3(Structure):
    _fields_ = [
        ("pData", POINTER(c_ubyte)),
        ("nDataLen", c_uint),
        ("enPixelType", c_int64),
        ("nWidth", c_uint),
        ("nHeight", c_uint),
        ("pImageBuffer", POINTER(c_ubyte)),
        ("nImageLen", c_uint),
        ("nBufferSize", c_uint),
        ("enImageType", c_uint),
        ("nJpgQuality", c_uint),
        ("iMethodValue", c_uint),
        ("nReserved", c_uint * 3),
    ]


def load_macos_binding(library_path: Path) -> SimpleNamespace:
    """加载操作系统已安装的相机框架，返回项目使用的 SDK 绑定。

    Args:
        library_path: MvCameraControl.framework 的二进制文件路径。

    Returns:
        SDK 的相机类、公开结构体和返回码常量。
    """
    try:
        library = CDLL(str(library_path))
    except OSError as error:
        raise MvsError(
            f"无法加载 macOS 海康 MVS 框架 {library_path}。"
            f"请安装海康 MVS 4.7 系列 macOS SDK，或核对系统配置中的动态库目录。{error}"
        ) from error

    # 确认结构体版本后才允许调用会写入缓冲区的 C 接口。
    try:
        read_version = library.MV_CC_GetSDKVersion
    except AttributeError as error:
        raise MvsError(f"macOS 海康 MVS 框架缺少 MV_CC_GetSDKVersion：{library_path}") from error
    read_version.argtypes = []
    read_version.restype = c_uint
    version = read_version()
    if version >> 16 != 0x0407:
        version_text = ".".join(str(part) for part in version.to_bytes(4, "big"))
        raise MvsError(
            f"macOS 海康 SDK 需要 MVS 4.7 系列，当前版本为 {version_text}。请核对已安装框架。"
        )

    # 按厂商头文件登记句柄、参数指针和有符号返回值。
    signatures = {
        "MV_CC_Initialize": [],
        "MV_CC_Finalize": [],
        "MV_CC_EnumDevices": [c_uint, POINTER(MV_CC_DEVICE_INFO_LIST)],
        "MV_CC_CreateHandle": [POINTER(c_void_p), POINTER(MV_CC_DEVICE_INFO)],
        "MV_CC_OpenDevice": [c_void_p, c_uint, c_ushort],
        "MV_CC_CloseDevice": [c_void_p],
        "MV_CC_DestroyHandle": [c_void_p],
        "MV_CC_GetIntValueEx": [c_void_p, c_char_p, POINTER(MVCC_INTVALUE_EX)],
        "MV_CC_SetIntValueEx": [c_void_p, c_char_p, c_int64],
        "MV_CC_SetIntValue": [c_void_p, c_char_p, c_uint],
        "MV_CC_SetEnumValueByString": [c_void_p, c_char_p, c_char_p],
        "MV_CC_GetEnumValue": [c_void_p, c_char_p, POINTER(MVCC_ENUMVALUE)],
        "MV_CC_GetFloatValue": [c_void_p, c_char_p, POINTER(MVCC_FLOATVALUE)],
        "MV_CC_SetFloatValue": [c_void_p, c_char_p, c_float],
        "MV_CC_GetBoolValue": [c_void_p, c_char_p, POINTER(c_bool)],
        "MV_CC_SetBoolValue": [c_void_p, c_char_p, c_bool],
        "MV_CC_StartGrabbing": [c_void_p],
        "MV_CC_StopGrabbing": [c_void_p],
        "MV_CC_ClearImageBuffer": [c_void_p],
        "MV_CC_GetImageBuffer": [c_void_p, POINTER(MV_FRAME_OUT), c_uint],
        "MV_CC_FreeImageBuffer": [c_void_p, POINTER(MV_FRAME_OUT)],
        "MV_CC_GetOptimalPacketSize": [c_void_p],
        "MV_CC_SetImageNodeNum": [c_void_p, c_uint],
        "MV_CC_SaveImageEx3": [c_void_p, POINTER(MV_SAVE_IMAGE_PARAM_EX3)],
    }
    for name, arguments in signatures.items():
        try:
            operation = getattr(library, name)
        except AttributeError as error:
            raise MvsError(f"macOS 海康 MVS 框架缺少 {name}：{library_path}") from error
        operation.argtypes = arguments
        operation.restype = c_int

    class MacosCamera:
        """将项目使用的 Python 调用约定转换为原生 C 调用。"""

        MV_CC_Initialize = staticmethod(library.MV_CC_Initialize)
        MV_CC_Finalize = staticmethod(library.MV_CC_Finalize)

        def __init__(self):
            self.handle = c_void_p()

        @staticmethod
        def MV_CC_EnumDevices(transport, device_list):
            return library.MV_CC_EnumDevices(transport, byref(device_list))

        def MV_CC_CreateHandle(self, device):
            return library.MV_CC_CreateHandle(byref(self.handle), byref(device))

        def MV_CC_OpenDevice(self, access_mode, switchover_key):
            return library.MV_CC_OpenDevice(self.handle, access_mode, switchover_key)

        def MV_CC_CloseDevice(self):
            return library.MV_CC_CloseDevice(self.handle)

        def MV_CC_DestroyHandle(self):
            return library.MV_CC_DestroyHandle(self.handle)

        def MV_CC_GetIntValueEx(self, name, parameter):
            return library.MV_CC_GetIntValueEx(self.handle, name.encode(), byref(parameter))

        def MV_CC_SetIntValueEx(self, name, value):
            return library.MV_CC_SetIntValueEx(self.handle, name.encode(), value)

        def MV_CC_SetIntValue(self, name, value):
            return library.MV_CC_SetIntValue(self.handle, name.encode(), value)

        def MV_CC_SetEnumValueByString(self, name, value):
            return library.MV_CC_SetEnumValueByString(self.handle, name.encode(), value.encode())

        def MV_CC_GetEnumValue(self, name, parameter):
            return library.MV_CC_GetEnumValue(self.handle, name.encode(), byref(parameter))

        def MV_CC_GetFloatValue(self, name, parameter):
            return library.MV_CC_GetFloatValue(self.handle, name.encode(), byref(parameter))

        def MV_CC_SetFloatValue(self, name, value):
            return library.MV_CC_SetFloatValue(self.handle, name.encode(), value)

        def MV_CC_GetBoolValue(self, name, parameter):
            return library.MV_CC_GetBoolValue(self.handle, name.encode(), byref(parameter))

        def MV_CC_SetBoolValue(self, name, value):
            return library.MV_CC_SetBoolValue(self.handle, name.encode(), value)

        def MV_CC_StartGrabbing(self):
            return library.MV_CC_StartGrabbing(self.handle)

        def MV_CC_StopGrabbing(self):
            return library.MV_CC_StopGrabbing(self.handle)

        def MV_CC_ClearImageBuffer(self):
            return library.MV_CC_ClearImageBuffer(self.handle)

        def MV_CC_GetImageBuffer(self, frame, timeout_ms):
            return library.MV_CC_GetImageBuffer(self.handle, byref(frame), timeout_ms)

        def MV_CC_FreeImageBuffer(self, frame):
            return library.MV_CC_FreeImageBuffer(self.handle, byref(frame))

        def MV_CC_GetOptimalPacketSize(self):
            return library.MV_CC_GetOptimalPacketSize(self.handle)

        def MV_CC_SetImageNodeNum(self, count):
            return library.MV_CC_SetImageNodeNum(self.handle, count)

        def MV_CC_SaveImageEx3(self, parameters):
            return library.MV_CC_SaveImageEx3(self.handle, byref(parameters))

    return SimpleNamespace(
        camera_class=MacosCamera,
        parameters=SimpleNamespace(
            MV_CC_DEVICE_INFO=MV_CC_DEVICE_INFO,
            MV_CC_DEVICE_INFO_LIST=MV_CC_DEVICE_INFO_LIST,
            MV_GIGE_DEVICE=0x00000001,
            MV_USB_DEVICE=0x00000004,
            MVCC_ENUMVALUE=MVCC_ENUMVALUE,
            MVCC_FLOATVALUE=MVCC_FLOATVALUE,
            MVCC_INTVALUE_EX=MVCC_INTVALUE_EX,
            MV_FRAME_OUT=MV_FRAME_OUT,
            MV_SAVE_IMAGE_PARAM_EX3=MV_SAVE_IMAGE_PARAM_EX3,
            MV_Image_Bmp=1,
            MV_Image_Jpeg=2,
        ),
        errors=SimpleNamespace(MV_OK=0, MV_E_NODATA=0x80000007, MV_E_ABNORMAL_IMAGE=0x8000000B),
    )
