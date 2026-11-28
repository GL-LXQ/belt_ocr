"""加载 MVS 官方绑定，管理相机取流、图像复制和设备关闭。"""

import ctypes
import importlib
import logging
import math
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from numpy.typing import NDArray
from src.exceptions import CameraParameterError, MvsError


PIXEL_TYPE_MONO8 = 0x01080001
CAPTURE_FPS_RELATIVE_TOLERANCE = 0.0001  # 帧率读回允许偏离目标值的比例
IMAGE_BUFFER_NODE_COUNT = 16  # 每台相机向 SDK 申请的图像缓存节点数
MVS_BINDING_RELATIVE_PATH = Path("Samples/Python/MvImport/MvCameraControl_class.py")
MVS_MAC_FRAMEWORK_DIRECTORY = Path("/Library/Frameworks/MvCameraControl.framework")
logger = logging.getLogger(__name__)

# 将参数访问失败与设备、传输故障分开处理。
CAPTURE_PARAMETER_ERROR_CODES = frozenset({
    0x80000001,  # 不支持的功能
    0x80000003,  # 当前调用顺序不支持
    0x80000004,  # 参数错误
    0x80000041,  # 设备未实现命令
    0x80000042,  # 设备参数无效或超范围
    0x80000043,  # 设备参数地址不存在
    0x80000044,  # 设备寄存器只读
    0x80000045,  # 设备寄存器地址未对齐
    0x80000046,  # 设备寄存器访问被拒绝
    0x80000047,  # 设备当前正忙
    0x8000004B,  # 设备拒绝参数
    0x8000004C,  # 当前配置不允许操作
    0x80000101,  # GenICam 参数非法
    0x80000102,  # GenICam 参数超范围
    0x80000103,  # GenICam 属性错误
    0x80000106,  # GenICam 节点访问条件不满足
    0x80000109,  # GenICam 节点不存在
    0x8000010A,  # GenICam 节点校验失败
    0x80000200,  # 设备不支持命令
    0x80000201,  # 设备参数地址不存在
    0x80000202,  # 设备参数地址不可写
    0x80000203,  # 设备参数访问被拒绝
})

# 允许设备缺少可选节点或限制其访问。
OPTIONAL_NODE_ERROR_CODES = CAPTURE_PARAMETER_ERROR_CODES | {
    0x80000008,  # 节点读取前置条件不满足
    0x80000100,  # GenICam 通用节点错误
    0x80000108,  # 节点类型转换失败
}


@dataclass(frozen=True)
class CameraFrame:
    """保存 SDK 原始帧元数据和独立图像像素字节。"""

    camera_serial: str  # 拍到本帧的相机序列号
    frame_number: int  # SDK 帧编号
    device_timestamp: int  # 设备原始时间戳
    host_timestamp: int  # SDK 主机时间戳
    received_monotonic: float  # 主机取到本帧的单调时间
    width: int  # 图像宽度
    height: int  # 图像高度
    pixel_type: int  # SDK 像素格式编号
    lost_packet_count: int  # SDK 报告的丢包数
    image_bytes: bytes  # 复制出的独立图像像素字节


def convert_mono8_frame_to_array(frame: CameraFrame) -> NDArray[np.uint8]:
    """将 Mono8 相机帧转换为二维灰度图数组。

    Args:
        frame: 包含 Mono8 原始字节和图像尺寸的相机帧。

    Returns:
        返回示例：
            np.array(
                [
                    [1, 2],  # 第一行像素
                    [3, 4],  # 第二行像素
                ],
                dtype=np.uint8,  # 单通道八位像素
            )
    """
    # 确认相机帧使用 Mono8 像素格式。
    if frame.pixel_type != PIXEL_TYPE_MONO8:
        raise ValueError(f"仅支持 Mono8 相机帧，收到像素格式: {frame.pixel_type}")

    # 核对原始字节数与图像尺寸。
    expected_length = frame.width * frame.height
    if len(frame.image_bytes) != expected_length:
        raise ValueError(
            f"Mono8 图像字节数与尺寸不符: 收到 {len(frame.image_bytes)}，预期 {expected_length}"
        )

    # 将原始字节恢复为二维灰度图。
    return np.frombuffer(frame.image_bytes, dtype=np.uint8).reshape(
        frame.height, frame.width
    )


@dataclass
class MvsCamera:
    """管理单台已打开相机和取流资源。"""

    binding: SimpleNamespace  # 官方绑定集合
    handle: object  # SDK 相机连接句柄
    serial: str  # 相机真实序列号
    closed: bool = False  # 设备是否已关闭
    faulted: bool = False  # 设备是否已出现故障
    grabbing: bool = False  # 设备是否处于取流状态
    received_frame_count: int = 0  # 已从 SDK 取得的帧数
    abnormal_image_count: int = 0  # 丢弃异常图像的累计张数
    capture_lock: object = field(default_factory=threading.Lock)  # 采集与关闭的独占锁
    encoding_lock: object = field(default_factory=threading.Lock)  # 同一设备编码的串行锁
    packet_loss_frame_count: int = 0  # 其中 SDK 明确报告丢包的张数
    lost_packet_count: int = 0  # 丢包帧报告的累计包数
    invalid_payload_frame_count: int = 0  # 其中 Mono8 字节数与尺寸不符的张数
    resulting_frame_rate: float | None = None  # 设备报告的预计输出帧率
    sensor_geometry: dict | None = None  # 全幅调试所用的节点范围

    def _read_integer_parameter(self, name: str):
        """读取整数节点的当前值、范围和步进。"""
        parameter = self.binding.parameters.MVCC_INTVALUE_EX()
        return_code = self.handle.MV_CC_GetIntValueEx(name, parameter) & 0xFFFFFFFF
        if return_code != self.binding.errors.MV_OK:
            raise MvsError(f"读取相机参数 {name} 失败，错误码：0x{return_code:08X}")
        return parameter

    def _set_integer_parameter(self, name: str, value: int) -> None:
        """按设备当前范围和步进校验并写入整数节点。"""
        # 每次写入前读取该节点当前允许的范围。
        parameter = self._read_integer_parameter(name)
        if parameter.nCurValue == value:
            return

        # 校验需要改动的节点值。
        if not parameter.nMin <= value <= parameter.nMax or (
            parameter.nInc > 0 and (value - parameter.nMin) % parameter.nInc != 0
        ):
            raise MvsError(
                f"相机参数 {name}={value} 不符合设备要求："
                f"范围 {parameter.nMin}～{parameter.nMax}，步进 {parameter.nInc}"
            )

        # 将通过校验的值写入设备。
        return_code = self.handle.MV_CC_SetIntValueEx(name, value) & 0xFFFFFFFF
        if return_code != self.binding.errors.MV_OK:
            raise MvsError(f"设置相机参数 {name} 失败，错误码：0x{return_code:08X}")

    def configure_image_region(self, image_region: tuple[int, int, int, int]) -> None:
        """在开始取流前设置输出区域，并读回确认。

        Args:
            image_region: 必填的 x、y、宽、高；全幅也使用明确的区域尺寸。

        Returns:
            None，设备设置失败或读回不一致时抛出 MvsError。
        """
        # 清除旧偏移，再调整输出尺寸。
        self._set_integer_parameter("OffsetX", 0)
        self._set_integer_parameter("OffsetY", 0)

        # 先写尺寸，再按新尺寸校验和写入偏移。
        offset_x, offset_y, width, height = image_region
        expected_parameters = {
            "Width": width,
            "Height": height,
            "OffsetX": offset_x,
            "OffsetY": offset_y,
        }
        for name, value in expected_parameters.items():
            self._set_integer_parameter(name, value)

        # 全部写完后逐项核对设备实际值。
        for name, value in expected_parameters.items():
            actual_value = self._read_integer_parameter(name).nCurValue
            if actual_value != value:
                raise MvsError(f"相机参数 {name} 读回不一致：要求 {value}，实际 {actual_value}")
        logger.info(
            "相机输出区域已确认，序列号：%s，X：%d，Y：%d，宽：%d，高：%d",
            self.serial,
            offset_x,
            offset_y,
            width,
            height,
        )

    def configure_sensor_region(self) -> dict:
        """探测选区节点范围，再把输出恢复到传感器全幅。"""
        self._set_integer_parameter("OffsetX", 0)
        self._set_integer_parameter("OffsetY", 0)
        width = self._read_integer_parameter("WidthMax").nCurValue
        height = self._read_integer_parameter("HeightMax").nCurValue

        # 全幅下 Offset 的最大值为零，先缩小尺寸再读取可用范围。
        node_ranges = {}
        for field, name in (("width", "Width"), ("height", "Height"), ("x", "OffsetX"), ("y", "OffsetY")):
            parameter = self._read_integer_parameter(name)
            node_ranges[field] = {"min": parameter.nMin, "max": parameter.nMax, "inc": max(1, parameter.nInc)}
            if field in ("width", "height"):
                self._set_integer_parameter(name, parameter.nMin)

        self.configure_image_region((0, 0, width, height))
        return {"width": width, "height": height, "nodes": node_ranges}

    def read_float_parameter(self, name: str) -> dict:
        """读取可编辑浮点节点的当前值、最小值和最大值。"""
        parameter = self.binding.parameters.MVCC_FLOATVALUE()
        return_code = self.handle.MV_CC_GetFloatValue(name, parameter)
        self._check_optics_result(return_code, "读取参数", name, "当前值")
        value, minimum, maximum = float(parameter.fCurValue), float(parameter.fMin), float(parameter.fMax)
        if not all(map(math.isfinite, (value, minimum, maximum))) or minimum > maximum:
            raise CameraParameterError("设备返回无效数值范围", "读取参数", name, "当前值")
        return {"value": value, "min": minimum, "max": maximum}

    def _check_optics_result(self, return_code: int, phase: str, name: str, value) -> None:
        """区分节点拒绝和设备通信故障。"""
        return_code &= 0xFFFFFFFF
        if return_code == self.binding.errors.MV_OK:
            return
        if return_code not in OPTIONAL_NODE_ERROR_CODES:
            self.faulted = True
        raise CameraParameterError("相机未接受操作", phase, name, value, return_code)

    def configure_manual_controls(self, exposure: bool, gain: bool) -> None:
        """切换所选的曝光和增益节点到手动模式。"""
        if exposure:
            return_code = self.handle.MV_CC_SetEnumValueByString("ExposureMode", "Timed") & 0xFFFFFFFF
            if return_code in OPTIONAL_NODE_ERROR_CODES:
                logger.debug("相机 %s 无法切换 ExposureMode=Timed，错误码：0x%08X", self.serial, return_code)
            else:
                self._check_optics_result(return_code, "切换定时曝光", "ExposureMode", "Timed")
            return_code = self.handle.MV_CC_SetEnumValueByString("ExposureAuto", "Off")
            self._check_optics_result(return_code, "关闭自动曝光", "ExposureAuto", "Off")
        if gain:
            return_code = self.handle.MV_CC_SetEnumValueByString("GainAuto", "Off")
            self._check_optics_result(return_code, "关闭自动增益", "GainAuto", "Off")

    def set_manual_exposure(self, exposure_us: float, *, configure_mode: bool = True) -> None:
        """设置曝光时间，按需关闭自动曝光。"""
        if configure_mode:
            self.configure_manual_controls(exposure=True, gain=False)
        return_code = self.handle.MV_CC_SetFloatValue("ExposureTime", exposure_us)
        self._check_optics_result(return_code, "设置曝光", "ExposureTime", exposure_us)

    def set_manual_gain(self, gain_db: float, *, configure_mode: bool = True) -> None:
        """设置增益，按需关闭自动增益。"""
        if configure_mode:
            self.configure_manual_controls(exposure=False, gain=True)
        return_code = self.handle.MV_CC_SetFloatValue("Gain", gain_db)
        self._check_optics_result(return_code, "设置增益", "Gain", gain_db)

    def set_strobe_line(self, line_selector: str | None, line_mode: str | None, line_source: str | None) -> None:
        """在频闪使能前配置输出线路。"""
        for name, target in (("LineSelector", line_selector), ("LineMode", line_mode), ("LineSource", line_source)):
            if target is not None:
                return_code = self.handle.MV_CC_SetEnumValueByString(name, target)
                self._check_optics_result(return_code, "设置频闪线路，请核对 LineSelector 和 LineMode", name, target)

    def read_strobe(self) -> bool:
        """读取当前输出线路的频闪开关。"""
        enabled = ctypes.c_bool()
        return_code = self.handle.MV_CC_GetBoolValue("StrobeEnable", enabled)
        self._check_optics_result(return_code, "读取频闪，请核对 LineMode", "StrobeEnable", "当前值")
        return enabled.value

    def set_strobe(self, enabled: bool, *, verify: bool = True) -> None:
        """设置当前输出线路的频闪开关，并按需确认读回。"""
        return_code = self.handle.MV_CC_SetBoolValue("StrobeEnable", enabled)
        self._check_optics_result(return_code, "设置频闪，请核对 LineMode", "StrobeEnable", enabled)
        if verify and self.read_strobe() != enabled:
            raise CameraParameterError("设备读回不一致", "校验频闪开关", "StrobeEnable", enabled)

    def configure_image_buffer(self) -> None:
        """在设备打开后、首次取流前申请 SDK 内部图像节点。

        Args:
            无外部参数。

        Returns:
            None，接口不受支持时使用 SDK 默认缓存。
        """
        # 旧绑定缺少缓存接口时保留驱动默认设置。
        try:
            return_code = self.handle.MV_CC_SetImageNodeNum(IMAGE_BUFFER_NODE_COUNT) & 0xFFFFFFFF
        except AttributeError as error:
            if error.name != "MV_CC_SetImageNodeNum":
                raise
            logger.warning("相机 %s 的绑定缺少 SetImageNodeNum，使用 SDK 默认图像缓存", self.serial)
            return

        # 设备不支持该接口时保留默认节点。
        if return_code in (0x80000001, 0x80000041, 0x80000200):
            logger.warning("相机 %s 不支持 SetImageNodeNum，使用 SDK 默认图像缓存，错误码：0x%08X", self.serial, return_code)
            return

        # 其他 SDK 错误终止本次连接。
        if return_code != self.binding.errors.MV_OK:
            raise MvsError(
                f"相机 {self.serial} 申请 {IMAGE_BUFFER_NODE_COUNT} 个图像节点失败（SetImageNodeNum），"
                f"错误码：0x{return_code:08X}"
            )

        # 记录本次连接请求的节点数。
        logger.info("相机 %s 已请求 %d 个 SDK 图像缓存节点", self.serial, IMAGE_BUFFER_NODE_COUNT)

    def _check_capture_parameter_result(
        self,
        return_code: int,
        phase: str,
        parameter_name: str,
        target_value: float | int | str | None,
    ) -> None:
        """检查参数操作返回码，并标记设备故障。"""
        return_code &= 0xFFFFFFFF
        if return_code == self.binding.errors.MV_OK:
            return

        # 将设备或通信错误标记为相机故障。
        if return_code not in CAPTURE_PARAMETER_ERROR_CODES:
            self.faulted = True
        raise CameraParameterError("相机未接受操作", phase, parameter_name, target_value, return_code)

    def set_frame_rate_control(self, target: bool) -> None:
        """切换设备帧率开关并确认读回。"""
        enable_name = "AcquisitionFrameRateEnable"
        enabled = ctypes.c_bool()
        return_code = self.handle.MV_CC_GetBoolValue(enable_name, enabled)
        self._check_capture_parameter_result(return_code, "读取帧率开关", enable_name, target)
        if enabled.value == target:
            return

        # 写入设备帧率开关。
        return_code = self.handle.MV_CC_SetBoolValue(enable_name, target)
        phase = "开启帧率控制" if target else "关闭帧率控制"
        self._check_capture_parameter_result(return_code, phase, enable_name, target)

        # 确认开关已经生效。
        return_code = self.handle.MV_CC_GetBoolValue(enable_name, enabled)
        self._check_capture_parameter_result(return_code, "读回帧率开关", enable_name, target)
        if enabled.value != target:
            message = "设备读回关闭" if target else "设备读回开启"
            raise CameraParameterError(message, "校验帧率开关", enable_name, target)

    def read_resulting_frame_rate(self, target_fps: float | None) -> float | None:
        """读取可选的设备预计输出帧率。"""
        self.resulting_frame_rate = None
        resulting = self.binding.parameters.MVCC_FLOATVALUE()
        return_code = self.handle.MV_CC_GetFloatValue("ResultingFrameRate", resulting) & 0xFFFFFFFF
        if return_code == self.binding.errors.MV_OK:
            if math.isfinite(resulting.fCurValue) and resulting.fCurValue > 0:
                self.resulting_frame_rate = float(resulting.fCurValue)
        elif return_code in OPTIONAL_NODE_ERROR_CODES:
            logger.debug("相机 %s 未取得 ResultingFrameRate，错误码：0x%08X", self.serial, return_code)
        else:
            self._check_capture_parameter_result(return_code, "读取设备预计帧率", "ResultingFrameRate", target_fps)
        return self.resulting_frame_rate

    def prepare_capture_fps(self, target_fps: float) -> float:
        """在已启用的帧率节点上确认本轮设定，记录设备预计输出帧率。

        Args:
            target_fps: 本机固定采集帧率。

        Returns:
            相机接受的设定值，单位 FPS。
        """
        # 先确认设备处于帧率控制模式。
        self.set_frame_rate_control(True)

        # 在当前曝光和区域下读取已启用节点的范围和设定值。
        parameter_name = "AcquisitionFrameRate"
        parameter = self.binding.parameters.MVCC_FLOATVALUE()
        return_code = self.handle.MV_CC_GetFloatValue(parameter_name, parameter)
        self._check_capture_parameter_result(return_code, "读取允许范围", parameter_name, target_fps)

        # 使用 SDK 接收的单精度值检查上下限。
        sdk_target = ctypes.c_float(target_fps).value
        if not (sdk_target > 0 and parameter.fMin <= sdk_target <= parameter.fMax):
            raise CameraParameterError(
                f"超出允许范围 [{parameter.fMin:g}, {parameter.fMax:g}]",
                "校验帧率",
                parameter_name,
                target_fps,
            )

        # 设备现值偏离目标时写入，再读取实际接受的帧率。
        allowed_error = target_fps * CAPTURE_FPS_RELATIVE_TOLERANCE
        if not math.isclose(parameter.fCurValue, target_fps, rel_tol=0, abs_tol=allowed_error):
            return_code = self.handle.MV_CC_SetFloatValue(parameter_name, sdk_target)
            self._check_capture_parameter_result(return_code, "写入帧率", parameter_name, target_fps)
            return_code = self.handle.MV_CC_GetFloatValue(parameter_name, parameter)
            self._check_capture_parameter_result(return_code, "读回帧率", parameter_name, target_fps)

        # 拒绝超出量化容差的读回值。
        accepted_fps = float(parameter.fCurValue)
        if not math.isclose(accepted_fps, target_fps, rel_tol=0, abs_tol=allowed_error):
            raise CameraParameterError(
                f"读回值不一致，设备读回 {accepted_fps:g}，允许偏差 {allowed_error:g} FPS",
                "校验读回帧率",
                parameter_name,
                target_fps,
            )

        # 单独记录设备预计输出帧率，可选节点不可用时留空。
        self.read_resulting_frame_rate(target_fps)

        # 将设定读回和设备预计帧率分别记入日志。
        resulting_text = "不可用" if self.resulting_frame_rate is None else f"{self.resulting_frame_rate:g} FPS"
        logger.info("相机 %s 帧率目标 %g FPS，读回 %g FPS，设备预计 %s", self.serial, target_fps, accepted_fps, resulting_text)
        return accepted_fps

    def start_grabbing(self) -> None:
        """启动本轮连续取流并清理历史缓存。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 相机已启动取流
        """
        # 设备已关闭或有故障时拒绝启动。
        if self.closed or self.faulted:
            raise MvsError(f"相机不可用：{self.serial}")

        # 启动连续取流，失败时标记设备故障。
        grabbing_started_at = time.monotonic()
        return_code = self.handle.MV_CC_StartGrabbing() & 0xFFFFFFFF
        grabbing_finished_at = time.monotonic()
        if return_code != self.binding.errors.MV_OK:
            self.faulted = True
            raise MvsError(f"启动相机采集失败（StartGrabbing），错误码：0x{return_code:08X}")

        self.grabbing = True

        # 清除启动时积存在主机 SDK 队列的图像。
        clearing_started_at = time.monotonic()
        try:
            return_code = self.handle.MV_CC_ClearImageBuffer() & 0xFFFFFFFF
            if return_code != self.binding.errors.MV_OK:
                raise MvsError(f"清空相机图像缓存失败（ClearImageBuffer），错误码：0x{return_code:08X}")
        except Exception:
            # 清空失败时停止已启动的流。
            self.faulted = True
            try:
                self.stop_grabbing()
            except MvsError:
                logger.exception("清空缓存失败后停止取流失败，相机序列号：%s", self.serial)
            raise
        clearing_finished_at = time.monotonic()

        # 两步成功后记录各自 SDK 调用耗时。
        logger.debug(
            "相机SDK启动完成，序列号：%s，启动取流：%.1fms，清空缓存：%.1fms",
            self.serial,
            (grabbing_finished_at - grabbing_started_at) * 1000,
            (clearing_finished_at - clearing_started_at) * 1000,
        )

    def read_frame(self, stop_requested: threading.Event, timeout_ms: int) -> CameraFrame | None:
        """取得一帧、复制图像及元数据，并在返回前释放 SDK Buffer。

        Args:
            stop_requested: 本轮停止信号，置位后不再发起取帧。
            timeout_ms: 单次 SDK 取帧等待上限，单位毫秒。

        Returns:
            返回示例：
                None  # 已停止、SDK 无数据或本帧图像异常
                CameraFrame(
                    camera_serial="CAM001",  # 相机序列号
                    frame_number=1,  # SDK 帧编号
                    device_timestamp=100,  # 原始设备时间戳
                    host_timestamp=200,  # SDK 主机时间戳
                    received_monotonic=1.5,  # 主机取到帧的单调时间
                    width=2,  # 图像宽度
                    height=1,  # 图像高度
                    pixel_type=17301505,  # SDK 像素格式编号
                    lost_packet_count=0,  # SDK 报告的丢包数
                    image_bytes=b"\x01\x02",  # 独立图像字节
                )
        """
        # 已收到停止通知时不再取帧。
        if stop_requested.is_set():
            return None

        # 使用官方结构体获取 SDK 内部图像缓存。
        frame_buffer = self.binding.parameters.MV_FRAME_OUT()
        return_code = self.handle.MV_CC_GetImageBuffer(frame_buffer, timeout_ms) & 0xFFFFFFFF

        # 无图像时返回空结果。
        if return_code == (self.binding.errors.MV_E_NODATA & 0xFFFFFFFF):
            return None

        # 累计异常图像次数，跳过本帧。
        if return_code == (self.binding.errors.MV_E_ABNORMAL_IMAGE & 0xFFFFFFFF):
            self.abnormal_image_count += 1
            return None

        # 其他 SDK 错误登记为设备故障。
        if return_code != self.binding.errors.MV_OK:
            self.faulted = True
            raise MvsError(f"读取相机图像失败（GetImageBuffer），错误码：0x{return_code:08X}")

        # 累计从 SDK 成功取得的帧数。
        self.received_frame_count += 1
        frame_error = None

        try:
            # 丢弃 SDK 已取得但报告丢包的帧。
            information = frame_buffer.stFrameInfo
            lost_packets = int(information.nLostPacket)
            if lost_packets > 0:
                self.abnormal_image_count += 1
                self.packet_loss_frame_count += 1
                self.lost_packet_count += lost_packets
                return None

            # 从绑定提供的扩展或基础字段读取图像布局。
            frame_length = int(getattr(information, "nFrameLenEx", 0) or information.nFrameLen)
            width = int(getattr(information, "nExtendWidth", 0) or information.nWidth)
            height = int(getattr(information, "nExtendHeight", 0) or information.nHeight)
            pixel_type = int(information.enPixelType)

            # 丢弃无法按初筛所需尺寸解码的 Mono8 数据。
            if pixel_type == PIXEL_TYPE_MONO8 and (width <= 0 or height <= 0 or frame_length != width * height):
                self.abnormal_image_count += 1
                self.invalid_payload_frame_count += 1
                return None

            # 缓存地址无效时按设备故障处理。
            if frame_length <= 0 or not frame_buffer.pBufAddr:
                self.faulted = True
                raise MvsError("SDK 返回空图像缓存")

            # 复制帧元数据，并通过 string_at 将图像复制为独立 bytes。
            frame = CameraFrame(
                camera_serial=self.serial,
                frame_number=int(information.nFrameNum),
                device_timestamp=(int(information.nDevTimeStampHigh) << 32) | int(information.nDevTimeStampLow),
                host_timestamp=int(information.nHostTimeStamp),
                received_monotonic=time.monotonic(),
                width=width,
                height=height,
                pixel_type=pixel_type,
                lost_packet_count=lost_packets,
                image_bytes=ctypes.string_at(frame_buffer.pBufAddr, frame_length),
            )
        except Exception as error:
            # 保存读取首因并继续抛出。
            frame_error = error
            raise
        finally:
            # 无论复制成功或失败，都归还本次取得的 SDK Buffer。
            try:
                return_code = self.handle.MV_CC_FreeImageBuffer(frame_buffer) & 0xFFFFFFFF
                if return_code != self.binding.errors.MV_OK:
                    raise MvsError(f"释放相机图像缓存失败（FreeImageBuffer），错误码：0x{return_code:08X}")
            except Exception as cleanup_error:
                # 归还失败时标记相机故障并记录清理异常。
                self.faulted = True
                logger.exception("相机图像缓存释放失败，相机序列号：%s", self.serial)

                # 已分类清理错误保留读取首因，未知清理错误仍交给系统处理。
                if frame_error is None or not isinstance(cleanup_error, MvsError):
                    raise

        return frame

    def encode_image(self, frame: CameraFrame, image_format: str = "jpg") -> bytes:
        """通过 MVS SDK 将独立原始帧编码成 JPG 或 BMP 图片。

        Args:
            frame: 已复制到程序内存的图像及像素格式信息。
            image_format: 本轮监测确定的保存格式，接受 jpg 或 bmp。

        Returns:
            bytes  # 当前配置格式的完整图片文件字节
        """
        # 复制当前帧的原始像素作为编码输入。
        source_buffer = (ctypes.c_ubyte * len(frame.image_bytes)).from_buffer_copy(
            frame.image_bytes
        )

        # 按每像素四字节预留行对齐空间，并预留 BMP 文件头和调色板空间。
        output_capacity = frame.width * frame.height * 4 + 2048
        output_buffer = (ctypes.c_ubyte * output_capacity)()

        # 填入原始图像地址、字节数、像素格式和尺寸。
        parameters = self.binding.parameters.MV_SAVE_IMAGE_PARAM_EX3()
        parameters.pData = ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_ubyte))
        parameters.nDataLen = len(frame.image_bytes)
        parameters.enPixelType = frame.pixel_type
        parameters.nWidth = frame.width
        parameters.nHeight = frame.height

        # 设置图片输出缓存和 Bayer 插值参数。
        parameters.pImageBuffer = ctypes.cast(
            output_buffer,
            ctypes.POINTER(ctypes.c_ubyte),
        )
        parameters.nBufferSize = output_capacity
        parameters.iMethodValue = 1

        # 按启动配置设置输出格式，仅 JPG 设置压缩质量。
        if image_format == "jpg":
            parameters.enImageType = self.binding.parameters.MV_Image_Jpeg
            parameters.nJpgQuality = 85
        else:
            parameters.enImageType = self.binding.parameters.MV_Image_Bmp

        # 串行执行同一设备的图片编码。
        with self.encoding_lock:
            if self.closed:
                raise MvsError(f"相机已关闭，无法编码图片：{self.serial}")
            return_code = self.handle.MV_CC_SaveImageEx3(parameters) & 0xFFFFFFFF

        # 编码失败时抛出异常。
        if return_code != self.binding.errors.MV_OK:
            raise MvsError(
                f"图像编码为 {image_format.upper()} 失败（SaveImageEx3），"
                f"错误码：0x{return_code:08X}"
            )

        # 检查 SDK 返回长度后再读取输出缓存。
        if not 0 < parameters.nImageLen <= output_capacity:
            raise MvsError(
                f"SaveImageEx3({image_format.upper()}) 返回的图片长度无效："
                f"{parameters.nImageLen}，缓存容量：{output_capacity}"
            )

        # 按 SDK 实际返回长度复制完整图片文件字节。
        return ctypes.string_at(output_buffer, parameters.nImageLen)

    def stop_grabbing(self) -> None:
        """停止相机取流并更新取流状态。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 相机已停止取流
        """
        # 未取流时直接返回。
        if not self.grabbing:
            return

        # 停止取流，失败时标记设备故障。
        return_code = self.handle.MV_CC_StopGrabbing() & 0xFFFFFFFF
        if return_code != self.binding.errors.MV_OK:
            self.faulted = True
            raise MvsError(f"停止相机采集失败（StopGrabbing），错误码：0x{return_code:08X}")

        self.grabbing = False

    def close(self) -> None:
        """等待采集线程退出，停止取流并关闭和销毁设备。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 设备资源已释放，失败时抛出 MvsError
        """
        # 等待采集和证据编码释放句柄后再关闭。
        with self.capture_lock, self.encoding_lock:
            # 已关闭的设备直接返回。
            if self.closed:
                return

            errors = []

            # 仍在取流时先停止取流。
            if self.grabbing:
                try:
                    self.stop_grabbing()
                except Exception as error:
                    errors.append(str(error))

            # 依次关闭设备与销毁句柄，收集失败原因。
            for operation in (self.handle.MV_CC_CloseDevice, self.handle.MV_CC_DestroyHandle):
                try:
                    return_code = operation() & 0xFFFFFFFF
                    if return_code != self.binding.errors.MV_OK:
                        errors.append(f"关闭相机或释放连接句柄失败（{operation.__name__}），错误码：0x{return_code:08X}")
                except Exception as error:
                    errors.append(str(error))

            self.closed = True

            # 存在清理错误时汇总抛出。
            if errors:
                raise MvsError("; ".join(errors))


class MvsSdk:
    """管理官方绑定、SDK 初始化和已打开的相机。"""

    def __init__(self, binding: SimpleNamespace) -> None:
        """初始化 SDK 并建立相机资源集合。

        Args:
            binding: 包含 camera_class、parameters、errors 的官方绑定集合。

        Returns:
            返回示例：
                None  # SDK 实例初始化完成
        """
        # 登记官方绑定、相机集合与关闭状态。
        self.binding = binding
        self.cameras: dict[str, MvsCamera] = {}
        self.open_cleanup_errors: list[str] = []
        self.closed = False

        # 初始化相机驱动，失败时抛出异常。
        return_code = binding.camera_class.MV_CC_Initialize() & 0xFFFFFFFF
        if return_code != binding.errors.MV_OK:
            raise MvsError(f"初始化相机驱动失败（Initialize），错误码：0x{return_code:08X}")

    def enumerate_devices(self) -> tuple[object, list[dict]]:
        """枚举 GigE 和 USB 相机并返回设备列表及可读身份。

        Args:
            无外部参数。

        Returns:
            返回示例：
                (
                    device_list,  # SDK 设备列表，打开设备时使用
                    [  # 可读设备信息
                        {
                            "index": 0,  # SDK 枚举下标
                            "serial": "CAM001",  # 相机序列号
                            "model": "MV-CU013-A0UM",  # 相机型号
                            "transport_type": 1,  # SDK 传输类型
                            "transport": "GigE",  # 页面显示的传输类型
                        },
                    ],
                )
        """
        # SDK 已关闭时拒绝枚举。
        if self.closed:
            raise MvsError("SDK 已关闭")

        # 按 GigE 与 USB 两类传输枚举设备。
        parameters = self.binding.parameters
        device_list = parameters.MV_CC_DEVICE_INFO_LIST()
        return_code = self.binding.camera_class.MV_CC_EnumDevices(
            parameters.MV_GIGE_DEVICE | parameters.MV_USB_DEVICE,
            device_list,
        ) & 0xFFFFFFFF

        # 枚举失败时抛出异常。
        if return_code != self.binding.errors.MV_OK:
            raise MvsError(f"查找相机设备失败（EnumDevices），错误码：0x{return_code:08X}")

        # 从设备结构体提取序列号和传输类型。
        devices = []
        for device_index in range(device_list.nDeviceNum):
            # 取出本台设备的 SDK 信息结构。
            information = ctypes.cast(
                device_list.pDeviceInfo[device_index],
                ctypes.POINTER(parameters.MV_CC_DEVICE_INFO),
            ).contents

            # 按传输类型读取设备身份。
            if information.nTLayerType == parameters.MV_GIGE_DEVICE:
                identity = information.SpecialInfo.stGigEInfo
                transport = "GigE"
            else:
                identity = information.SpecialInfo.stUsb3VInfo
                transport = "USB3"

            # 登记本台设备的可读身份。
            devices.append({
                "index": device_index,
                "serial": bytes(identity.chSerialNumber).split(b"\0", 1)[0].decode("utf-8"),
                "model": bytes(identity.chModelName).split(b"\0", 1)[0].decode("utf-8", errors="replace"),
                "transport_type": int(information.nTLayerType),
                "transport": transport,
            })

        return (
            device_list,
            devices,
        )

    def open_camera(
        self,
        serial: str,
        pixel_format: str | None = None,
        exposure_time_us: float | None = None,
        gain: float | None = None,
        line_selector: str | None = None,
        line_mode: str | None = None,
        line_source: str | None = None,
        strobe_enabled: bool | None = None,
        *,
        image_region: tuple[int, int, int, int] | None,
    ) -> MvsCamera:
        """按序列号打开相机，写入采集、图像和频闪参数。

        Args:
            serial: 相机真实序列号。
            pixel_format: 可选 SDK 像素格式名称，省略时保持设备设置。
            exposure_time_us: 可选手动曝光时间，单位微秒。
            gain: 可选手动增益，使用设备节点单位。
            line_selector: 可选输出线路名称。
            line_mode: 可选线路模式名称。
            line_source: 可选线路信号源名称。
            strobe_enabled: 可选频闪输出使能值。
            image_region: 相机输出区域 x、y、宽、高。None 用于探测调试全幅。

        Returns:
            返回示例：
                camera  # 已打开且尚未取流的 MvsCamera 资源对象
        """
        # 同一序列号已打开时拒绝重复打开。
        if serial in self.cameras and not self.cameras[serial].closed:
            raise MvsError(f"相机已经打开：{serial}")

        # 枚举设备并按序列号定位目标相机。
        device_list, devices = self.enumerate_devices()
        device = next((device for device in devices if device["serial"] == serial), None)
        if device is None:
            raise MvsError(f"未找到相机：{serial}")

        # 创建相机句柄并保留独立资源对象。
        information = ctypes.cast(
            device_list.pDeviceInfo[device["index"]],
            ctypes.POINTER(self.binding.parameters.MV_CC_DEVICE_INFO),
        ).contents
        handle = self.binding.camera_class()
        return_code = handle.MV_CC_CreateHandle(information) & 0xFFFFFFFF
        if return_code != self.binding.errors.MV_OK:
            raise MvsError(f"创建相机连接句柄失败（CreateHandle），错误码：0x{return_code:08X}")
        camera = None
        try:
            # 使用 Control 权限打开设备。
            return_code = handle.MV_CC_OpenDevice(3, 0) & 0xFFFFFFFF
            if return_code != self.binding.errors.MV_OK:
                raise MvsError(f"打开相机 {serial} 失败（OpenDevice({serial})），错误码：0x{return_code:08X}")
            camera = MvsCamera(self.binding, handle, serial)

            # 准备连续采集和关闭触发的参数。
            enum_parameters = [
                ("AcquisitionMode", "Continuous"),
                ("TriggerMode", "Off"),
            ]

            # 按配置补充必需的像素格式。
            if pixel_format is not None:
                enum_parameters.append(("PixelFormat", pixel_format))

            # 依次写入采集和图像枚举参数。
            for parameter_name, parameter_value in enum_parameters:
                return_code = handle.MV_CC_SetEnumValueByString(parameter_name, parameter_value) & 0xFFFFFFFF
                # 必需设置失败时终止连接。
                if return_code != self.binding.errors.MV_OK:
                    raise MvsError(
                        f"设置相机参数 {parameter_name} 失败，"
                        f"错误码：0x{return_code:08X}"
                    )

            camera.configure_manual_controls(exposure=exposure_time_us is not None, gain=gain is not None)

            # 在首次采集前确认设备实际输出初筛支持的像素格式。
            pixel_format_value = self.binding.parameters.MVCC_ENUMVALUE()
            return_code = handle.MV_CC_GetEnumValue("PixelFormat", pixel_format_value) & 0xFFFFFFFF
            if return_code != self.binding.errors.MV_OK:
                raise MvsError(f"读取相机参数 PixelFormat 失败，错误码：0x{return_code:08X}")
            if pixel_format_value.nCurValue != PIXEL_TYPE_MONO8:
                raise MvsError(f"图片初筛需要 Mono8，设备 PixelFormat 读回 0x{pixel_format_value.nCurValue:08X}")

            # 在取流前设置输出区域并核对设备读回值。
            if image_region is None:
                camera.sensor_geometry = camera.configure_sensor_region()
            else:
                camera.configure_image_region(image_region)

            # 正式连接保留曝光、增益和线路设置的严格失败行为。
            if exposure_time_us is not None:
                camera.set_manual_exposure(exposure_time_us, configure_mode=False)
            if gain is not None:
                camera.set_manual_gain(gain, configure_mode=False)
            camera.set_strobe_line(line_selector, line_mode, line_source)
            if strobe_enabled is not None:
                camera.set_strobe(strobe_enabled, verify=False)

            # 为 GigE 相机设置 SDK 推荐的网络包大小。
            if device["transport_type"] == self.binding.parameters.MV_GIGE_DEVICE:
                packet_size = ctypes.c_int32(handle.MV_CC_GetOptimalPacketSize()).value
                if packet_size > 0:
                    return_code = handle.MV_CC_SetIntValue("GevSCPSPacketSize", packet_size) & 0xFFFFFFFF
                    if return_code != self.binding.errors.MV_OK:
                        raise MvsError(f"设置相机网络包大小失败（GevSCPSPacketSize），错误码：0x{return_code:08X}")
                else:
                    logger.warning("相机 %s 未取得 GigE 推荐包长，保留设备包长，返回值：0x%08X", serial, packet_size & 0xFFFFFFFF)

            # 在最终图像布局下申请本次连接的取流缓存。
            camera.configure_image_buffer()
        except Exception:
            # 已打开的设备执行完整关闭，打开失败仅销毁句柄。
            try:
                if camera is not None:
                    camera.close()
                else:
                    return_code = handle.MV_CC_DestroyHandle() & 0xFFFFFFFF
                    if return_code != self.binding.errors.MV_OK:
                        raise MvsError(f"销毁未打开的相机句柄失败，错误码：0x{return_code:08X}")
            except Exception as cleanup_error:
                if image_region is None:
                    self.open_cleanup_errors.append(str(cleanup_error))
                logger.exception("相机打开失败后的资源清理失败，相机序列号：%s", serial)

            # 保留最先发生的异常及其故障分类。
            raise

        # 登记已打开的相机并返回资源对象。
        self.cameras[serial] = camera
        return camera

    def close(self) -> None:
        """关闭所有相机并反初始化 SDK。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # SDK 资源已释放，失败时抛出 MvsError
        """
        # 已关闭时直接返回。
        if self.closed:
            return

        errors = self.open_cleanup_errors.copy()

        # 逐台关闭相机。
        for camera in self.cameras.values():
            try:
                camera.close()
            except Exception as error:
                errors.append(str(error))

        # 反初始化相机驱动并登记关闭状态。
        return_code = self.binding.camera_class.MV_CC_Finalize() & 0xFFFFFFFF
        self.closed = True
        if return_code != self.binding.errors.MV_OK:
            errors.append(f"释放相机驱动资源失败（Finalize），错误码：0x{return_code:08X}")

        # 存在关闭错误时汇总抛出。
        if errors:
            raise MvsError("; ".join(errors))


# 按目录保留 DLL 搜索句柄。
_dll_directory_handles: dict[Path, object] = {}

# 记录已经补充 PATH 的 DLL 目录。
_dll_path_directories: set[Path] = set()

# 保存本进程首次加载的 Python 绑定目录或 macOS 框架路径。
_binding_directories: tuple[Path, Path | None] | None = None


def load_mvs_sdk(development_directory: Path, dll_directory: Path | None = None) -> MvsSdk:
    """加载本机 MVS Python 绑定或 macOS 原生框架并初始化 SDK。

    Args:
        development_directory: MVS Development 目录。
        dll_directory: 可选动态库目录，省略时查找平台默认安装位置。

    Returns:
        返回示例：
            sdk  # 已初始化的 MvsSdk 资源对象，使用结束后调用 close()
    """
    global _binding_directories

    # 未指定时按位数定位 Windows 公共 MVS Runtime 目录。
    if sys.platform == "win32" and dll_directory is None:
        architecture = (
            "Win64_x64" if ctypes.sizeof(ctypes.c_void_p) == 8 else "Win32_i86"
        )
        common_directory = Path(os.environ.get(
            "CommonProgramFiles(x86)",
            r"C:\Program Files (x86)\Common Files",
        ))
        dll_directory = common_directory / "MVS" / "Runtime" / architecture

    # macOS 安装包提供原生 Framework，未安装 Python 示例时直接使用该框架。
    binding_path = development_directory / MVS_BINDING_RELATIVE_PATH
    has_python_binding = binding_path.is_file()
    mac_library = None
    if sys.platform == "darwin" and not has_python_binding:
        mac_library = (dll_directory or MVS_MAC_FRAMEWORK_DIRECTORY) / "MvCameraControl"

    # 拒绝在同一进程中切换已加载的 SDK 路径。
    requested_directories = (mac_library, None) if mac_library else (development_directory, dll_directory)
    if (
        _binding_directories is not None
        and requested_directories != _binding_directories
    ):
        raise MvsError("SDK 路径修改后请重启应用。")

    if mac_library is not None:
        from src.camera.mvs_macos import load_macos_binding

        binding = load_macos_binding(mac_library)
        _binding_directories = requested_directories
        return MvsSdk(binding)

    # 将官方 Python 绑定目录加入模块搜索路径。
    import_directory = binding_path.parent
    if not has_python_binding:
        raise MvsError(f"未找到官方 Python 绑定：{import_directory}")
    if str(import_directory) not in sys.path:
        sys.path.insert(0, str(import_directory))

    # 仅 Windows 需要注册 MVS Runtime 的 DLL 目录。
    if sys.platform == "win32":
        if dll_directory not in _dll_directory_handles:
            _dll_directory_handles[dll_directory] = os.add_dll_directory(str(dll_directory))

        # 为绑定加载的依赖库补充进程搜索路径。
        if dll_directory not in _dll_path_directories:
            os.environ["PATH"] = str(dll_directory) + os.pathsep + os.environ.get("PATH", "")
            _dll_path_directories.add(dll_directory)

    # 延迟导入官方绑定并统一交给 SDK 封装。
    _binding_directories = requested_directories
    camera_module = importlib.import_module("MvCameraControl_class")
    binding = SimpleNamespace(
        camera_class=camera_module.MvCamera,
        parameters=importlib.import_module("CameraParams_header"),
        errors=importlib.import_module("MvErrorDefine_const"),
    )
    return MvsSdk(binding)
