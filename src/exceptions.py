"""集中定义项目自定义异常类型。"""


# 相机和 OCR 运行异常。
class MvsError(RuntimeError):
    """记录 SDK 操作失败。"""


class CameraParameterError(MvsError):
    """记录拍摄参数设置失败的阶段、参数、目标和 SDK 错误码。"""

    def __init__(
        self,
        message: str,
        phase: str,
        parameter_name: str,
        target_value: float | int | str | None,
        error_code: int | None = None,
    ):
        """保存本次拍摄参数错误。

        Args:
            message: 具体失败说明。
            phase: 失败的控制阶段。
            parameter_name: SDK 参数名称。
            target_value: 当前参数的目标值。
            error_code: SDK 返回码，配置校验失败时为空。

        Returns:
            无返回值，异常文本包含控制阶段和原始错误。
        """
        self.phase = phase
        self.parameter_name = parameter_name
        self.target_value = target_value
        self.error_code = error_code

        # 整理参数设置错误文本。
        error_message = f"拍摄参数设置失败，阶段：{phase}，参数：{parameter_name}，目标：{target_value}，{message}"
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


class ModelReviewCleanupError(RuntimeError):
    """模型任务退出时无法确认推理资源已释放。"""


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


class MachineServiceError(Exception):
    """表示监测读取机器参数失败。"""


# 接口业务异常。
class AppError(Exception):
    """保存可返回给页面的业务错误。"""

    status_code = 400

    def __init__(self, message: str, *, field: str | None = None, data: object | None = None) -> None:
        """保存错误提示、表单字段和附加数据。"""
        super().__init__(message)
        self.field = field
        self.data = data


class MonthSchemaError(AppError, ValueError):
    """月库版本不兼容，历史查询和写入均须换用新库。"""

    status_code = 409


class HistoryReadError(AppError):
    """月库读取失败，无法给出完整的历史查询结论。"""

    status_code = 503

    def __init__(self, months: list[str]) -> None:
        """将未能读取的月份按查询顺序返回给页面。"""
        super().__init__(f"历史查询不完整，未能读取的月份为 {'、'.join(months)}。")


class ValidationError(AppError):
    """表示业务数据未通过校验。"""

    status_code = 400


class NotFoundError(AppError):
    """表示请求的资源不存在。"""

    status_code = 404


class ConflictError(AppError):
    """表示操作与现有数据或当前状态冲突。"""

    status_code = 409


class ForbiddenError(AppError):
    """表示权限不足或访问被拒绝。"""

    status_code = 403
