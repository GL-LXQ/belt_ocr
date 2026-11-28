"""集中定义业务枚举。"""

from enum import Enum


class AbnormalHandlingStatus(str, Enum):
    """定义异常事件的人工处理状态。"""

    PENDING = "pending"  # 待处理
    HANDLED = "handled"  # 已处理


class MachineOverallStatus(str, Enum):
    """定义实时监测展示的机器整体可用状态。"""

    OFFLINE = "offline"
    ONLINE = "online"
    FAULT = "fault"


class CycleState(str, Enum):
    """定义本次周期任务的处理状态，与机器启停状态分开。"""

    RUNNING = "RUNNING"  # 正在采集或等待 OCR 和频率处理完成
    SAVING_RESULT = "SAVING_RESULT"  # 正在保存证据图片和周期记录
    COMMITTED = "COMMITTED"  # 本轮结果已确认提交数据库
    FAILED = "FAILED"  # 本轮处理、中断或数据库提交失败


class OCRState(str, Enum):
    """定义整个周期的 OCR 处理状态，不表示单张图片的识别结果。"""

    WAITING = "WAITING"  # 本周期等待最终 OCR 结果
    RUNNING = "RUNNING"  # 本周期正在处理 OCR，尚未确定最终结果
    COMPLETED = "COMPLETED"  # 本周期的 OCR 处理已返回正常或待复核结果
    FAILED = "FAILED"  # 本周期的 OCR 已确定失败
    TIMED_OUT = "TIMED_OUT"  # 本周期未在规定时间内完成 OCR


class FrequencyMode(str, Enum):
    """定义正式监测中频率相机的运行模式。"""

    ENABLED = "enabled"  # 采集并识别频率
    CAPTURE_ONLY = "capture_only"  # 采集并保留 CLOSE 表屏截图
    DISABLED = "disabled"  # 停用频率相机


class FrequencyState(str, Enum):
    """定义整个周期的频率采集状态，不表示单次频率测量的结果。"""

    RUNNING = "RUNNING"  # 本周期正在采集频率，尚未确定最终结果
    SUCCESS = "SUCCESS"  # 本周期已封闭频率列表并确定有效的最终频率
    FAILED = "FAILED"  # 本周期缺少有效频率、频率采集故障或周期中断
    SKIPPED = "SKIPPED"  # 本周期跳过频率采集


class ProgressStage(str, Enum):
    """定义实时监测页面展示的本轮处理阶段。"""

    CYCLE_START = "cycle_start"  # 本轮启动
    IMAGE_CAPTURE = "image_capture"  # 图像采集
    FREQUENCY_COLLECTION = "frequency_collection"  # 频率采集
    CHARACTER_RECOGNITION = "character_recognition"  # 字符识别
    EVIDENCE_STORAGE = "evidence_storage"  # 证据入库


class ProgressStatus(str, Enum):
    """定义本轮处理阶段已经产生的状态。"""

    RUNNING = "running"  # 正在处理
    SUCCESS = "success"  # 处理成功
    FAILED = "failed"  # 处理失败


class EventType(str, Enum):
    """定义机器与周期的业务事件类型。"""

    MACHINE_STARTED = "MachineStarted"  # 机器启动
    MACHINE_CLOSED = "MachineClosed"  # 机器正常关闭
    SHUTDOWN = "Shutdown"  # 应用退出
    IO_INTERRUPTED = "IOInterrupted"  # IO 读取中断
    IO_BASELINE_RECEIVED = "IOBaselineReceived"  # IO 恢复后按通道确认的稳定基线
    CAPTURE_COMPLETED = "CaptureCompleted"  # 整轮采集结果
    CAPTURE_FAILED = "CaptureFailed"  # 相机采集设备故障
    CAPTURE_SETTINGS_FAILED = "CaptureSettingsFailed"  # 本轮拍摄参数被拒绝
    OCR_COMPLETED = "OCRCompleted"  # 整轮识别结果
    OCR_FAILED = "OCRFailed"  # 整轮文字识别失败
    OCR_TIMEOUT = "OCRTimeout"  # 文字识别超时
    FREQUENCY_CAMERA_FAILED = "FrequencyCameraFailed"  # 频率摄像头断线
    FREQUENCY_BASELINE = "FrequencyBaseline"  # 忽略窗结束，记录期初基准
    FREQUENCY_TAIL_TIMEOUT = "FrequencyTailTimeout"  # 频率短尾窗到期
    FREQUENCY_MEASURED = "FrequencyMeasured"  # 收到有效频率测量
    CYCLE_TIMEOUT = "CycleTimeout"  # 周期超时
