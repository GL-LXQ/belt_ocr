"""集中定义项目自定义异常类型。"""


# 相机和 OCR 运行异常。
class MvsError(RuntimeError):
    """记录 SDK 操作失败。"""


class FrameRateControlError(MvsError):
    """记录帧率控制失败的阶段、目标值和 SDK 错误码。"""

    def __init__(self, message: str, phase: str, target_fps: float | None = None, error_code: int | None = None):
        """保存本次帧率控制错误。

        Args:
            message: 具体失败说明。
            phase: 失败的控制阶段。
            target_fps: 当前操作的目标帧率。
            error_code: SDK 返回码，配置校验失败时为空。

        Returns:
            无返回值，异常文本包含控制阶段和原始错误。
        """
        self.phase = phase
        self.target_fps = target_fps
        self.error_code = error_code
        error_message = f"帧率控制失败，阶段：{phase}，目标：{target_fps} FPS，{message}"
        if error_code is not None:
            error_message += f"，SDK 错误码：0x{error_code:08X}"
        super().__init__(error_message)


class OcrProcessError(RuntimeError):
    """携带共享 OCR 故障及所属请求。"""

    def __init__(
        self,
        message,
        *,
        phase=None,
        machine_id=None,
        cycle_id=None,
        timed_out=False,
        traceback_text: str | None = None,
    ):
        """保存 OCR 故障的执行阶段、周期编号和异常堆栈。"""
        super().__init__(message)
        self.phase = phase
        self.machine_id = machine_id
        self.cycle_id = cycle_id
        self.timed_out = timed_out
        self.traceback_text = traceback_text


class OcrAbortedError(RuntimeError):
    """表示程序已主动请求停止 OCR。"""


class OCRProcessingError(Exception):
    """表示本轮 OCR 处理过程中发生了可识别的处理错误。"""


# 证据和硬件资源异常。
class ImageEncodingError(RuntimeError):
    """证据图片编码过程中发生的未知异常。"""


class EvidenceWriteError(RuntimeError):
    """证据图片写入失败。"""


class HardwareOwnershipError(RuntimeError):
    """表示另一个监测实例仍然占用现场设备。"""


# 周期记录和配置异常。
class CommitIntegrityConflictError(ValueError):
    """标记同一周期已有记录与本次提交内容冲突。"""


class ConfigurationValidationError(ValueError):
    """保存配置校验错误对应的表单字段。"""

    def __init__(self, message: str, field: str) -> None:
        """记录可读提示和需要修正的字段。"""
        super().__init__(message)
        self.field = field


class ConfigurationServiceError(Exception):
    """表示可以在配置页面展示的读取、校验或保存错误。"""

    def __init__(self, message: str, field: str | None = None) -> None:
        """记录错误说明和可选的表单字段。"""
        super().__init__(message)
        self.field = field


class ConfigurationConflictError(ConfigurationServiceError):
    """表示保存前读取的配置版本已失效。"""


# 机器、历史记录和异常事件服务异常。
class MachineServiceError(Exception):
    """表示机器业务操作失败。"""


class MachineRequiredFieldError(MachineServiceError):
    """表示机器必填字段为空。"""

    def __init__(self, field: str, message: str) -> None:
        """保存缺失字段和对应提示。"""
        self.field = field
        super().__init__(message)


class MachineDuplicateFieldError(MachineServiceError):
    """表示机器字段与现有记录重复。"""

    def __init__(self, field: str) -> None:
        """保存重复字段和对应提示。"""
        self.field = field
        super().__init__(_DUPLICATE_FIELD_MESSAGES[field])


_DUPLICATE_FIELD_MESSAGES = {
    "machine_name": "机器名称已存在，请修改。",
    "camera_serial": "相机序列号已被其他机器使用。",
    "frequency_meter_serial": "频率仪序列号已被其他机器使用。",
}


class CycleRecordServiceError(Exception):
    """表示周期记录读取、复核写入或文字解析失败。"""


class CycleReviewAlreadyCompletedError(CycleRecordServiceError):
    """表示这条记录已经完成复核或不属于待复核记录。"""


class AbnormalEventServiceError(Exception):
    """表示异常事件查询或处理标记失败。"""


# 证据访问异常。
class EvidenceAccessError(Exception):
    """保存可展示的证据访问故障及 HTTP 状态。"""

    def __init__(self, message: str, status_code: int = 404) -> None:
        """保存本次证据访问失败。"""
        super().__init__(message)
        self.status_code = status_code
