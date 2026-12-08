"""读取 MVS 相机和周期业务配置。"""

from dataclasses import dataclass, field
import logging
import math
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationInfo, field_validator
from pydantic_core import PydanticCustomError

from src.enums import FrequencyMode
from src.exceptions import ConfigurationValidationError
from src.yaml_document import load_yaml_document


logger = logging.getLogger(__name__)


DEFAULT_QUALIFIED_FRAME_COUNT = 24
DEFAULT_COLD_START_DURATION_MS = 1500
DEFAULT_COLD_START_INTERVAL_MS = 50
MAX_DI_CHANNEL = 1999  # FC02 每次最多读取 2000 个连续输入
CONFIGURATION_SECTIONS = ("application", "camera", "ocr", "frequency", "machine", "io")
DEFAULT_CAMERA_REGION = (0, 436, 1280, 192)
MACHINE_ROI_FIELDS = ("roi_x", "roi_y", "roi_width", "roi_height")
DEFAULT_MOTION_BAND = (465, 580)
MOTION_BAND_FIELDS = ("motion_roi_top", "motion_roi_bottom")
MIN_MOTION_HEIGHT = 32
DEFAULT_FREQUENCY_REGION = (0, 0, 640, 480)
DEFAULT_FREQUENCY_EXPOSURE = -6.0
FREQUENCY_ROI_FIELDS = ("frequency_roi_x", "frequency_roi_y", "frequency_roi_width", "frequency_roi_height")
FREQUENCY_MACHINE_FIELDS = (*FREQUENCY_ROI_FIELDS, "frequency_exposure")
LEGACY_DISPLACEMENT_OPTIONS = frozenset({
    "enabled",
    "min_match_score",
    "min_landmark_std",
    "downsample_factor",
    "landmark_left_ratio",
    "landmark_right_margin_ratio",
    "landmark_vertical_margin_ratio",
})


def load_default_camera_region(configuration_directory: Path) -> tuple[int, int, int, int]:
    """读取新建机器和离线调试使用的默认相机区域。

    Args:
        configuration_directory: 当前应用使用的配置目录。

    Returns:
        通过基本范围校验的 X、Y、宽、高。
    """
    from src.ocr_pipeline.config import ROIConfig

    # 只读取当前配置目录中的默认区域。
    document = load_yaml_document(configuration_directory / "config.yaml")
    return ROIConfig.model_validate(document.get("roi") or {}).get_camera_region()


def validate_motion_band(top: int, bottom: int, roi_y: int, roi_height: int) -> tuple[int, int]:
    """校验单机位移条带的绝对行号。

    Args:
        top: 位移条带上沿。
        bottom: 位移条带下沿，不包含此行。
        roi_y: 本机采集区域的起始行。
        roi_height: 本机采集区域的高度。

    Returns:
        可用于相位计算的条带上沿和下沿。
    """
    # 检查采集区域能否容纳相位计算所需的行数。
    if roi_height < MIN_MOTION_HEIGHT:
        raise ConfigurationValidationError(f"皮带相机 ROI 高度至少为 {MIN_MOTION_HEIGHT} px。", "roi_height")
    roi_end = roi_y + roi_height

    # 检查上沿，并给下沿留出最小高度。
    last_top = roi_end - MIN_MOTION_HEIGHT
    if type(top) is not int or not roi_y <= top <= last_top:
        raise ConfigurationValidationError(f"位移条带上沿必须是整数，范围为 {roi_y} 到 {last_top} px。", "motion_roi_top")

    # 检查下沿与上沿的距离及采集区域的结束行。
    first_bottom = top + MIN_MOTION_HEIGHT
    if type(bottom) is not int or not first_bottom <= bottom <= roi_end:
        raise ConfigurationValidationError(
            f"位移条带下沿必须是整数，范围为 {first_bottom} 到 {roi_end} px，条带高度至少 {MIN_MOTION_HEIGHT} px。",
            "motion_roi_bottom",
        )
    return (
        top,
        bottom,
    )


def validate_frequency_region(
    settings: dict,
    camera_size: tuple[int, int] | None = None,
    submitted_fields: set[str] | None = None,
) -> tuple[int, int, int, int]:
    """校验频率相机 ROI 的像素坐标和边界。

    Args:
        settings: ROI 的 X、Y、宽、高字段。
        camera_size: 已配置的画面宽、高，缺省时只检查字段范围。
        submitted_fields: 编辑时实际提交的字段，用于定位越界项。

    Returns:
        合法的 X、Y、宽、高。错误携带对应字段。
    """
    # 检查起点和尺寸是否为有效整数。
    for name, minimum in zip(FREQUENCY_ROI_FIELDS, (0, 0, 1, 1)):
        value = settings[name]
        if type(value) is not int or not minimum <= value <= 2**31 - 1:
            raise ConfigurationValidationError(f"频率相机 ROI 字段必须是至少为 {minimum} 的有效整数。", name)

    # 检查 ROI 是否落在配置的画面内。
    origin_x, origin_y, width, height = (settings[name] for name in FREQUENCY_ROI_FIELDS)
    if camera_size is not None:
        camera_width, camera_height = camera_size
        if origin_x + width > camera_width:
            field_name = "frequency_roi_width"
            if submitted_fields is not None and field_name not in submitted_fields:
                field_name = "frequency_roi_x"
            raise ConfigurationValidationError("频率相机 ROI 超出画面宽度。", field_name)
        if origin_y + height > camera_height:
            field_name = "frequency_roi_height"
            if submitted_fields is not None and field_name not in submitted_fields:
                field_name = "frequency_roi_y"
            raise ConfigurationValidationError("频率相机 ROI 超出画面高度。", field_name)

    return (
        origin_x,
        origin_y,
        width,
        height,
    )


def validate_frequency_exposure(value: object, field_name: str = "frequency_exposure") -> float:
    """校验并返回可直接写入频率相机的手动曝光值。"""
    # 手动曝光以整数步进值保存。
    if (
        type(value) not in (int, float)
        or not -2**31 <= value <= 2**31 - 1
        or (type(value) is float and not value.is_integer())
    ):
        raise ConfigurationValidationError("频率相机手动曝光必须是有效的整数步进值。", field_name)
    return float(value)


def validate_frequency_camera_size(camera_width: int, camera_height: int) -> tuple[int, int]:
    """校验并返回频率相机的画面宽、高。"""
    for field_name, value in (("camera_width", camera_width), ("camera_height", camera_height)):
        if type(value) is not int or not 0 < value <= 2**31 - 1:
            raise ConfigurationValidationError(f"{field_name} 必须是有效的正整数。", field_name)
    return (
        camera_width,
        camera_height,
    )


def validate_default_frequency_region(
    region: object,
    camera_size: tuple[int, int] | None = None,
) -> tuple[int, int, int, int]:
    """校验 YAML 中新建机器使用的频率相机默认 ROI。"""
    if not isinstance(region, (list, tuple)) or len(region) != len(FREQUENCY_ROI_FIELDS):
        raise ConfigurationValidationError("default_roi 必须依次包含 X、Y、宽、高四个整数。", "default_roi")
    try:
        return validate_frequency_region(dict(zip(FREQUENCY_ROI_FIELDS, region)), camera_size)
    except ConfigurationValidationError as error:
        raise ConfigurationValidationError(f"default_roi 无效：{error}", "default_roi") from error


def load_frequency_camera_defaults(
    configuration_directory: Path,
) -> tuple[tuple[int, int], tuple[int, int, int, int], float]:
    """读取机台管理和旧库迁移所需的频率相机默认设置。

    Args:
        configuration_directory: 包含 config.yaml 的当前配置目录。

    Returns:
        频率相机画面尺寸、默认 ROI 和默认手动曝光。
    """
    # 从 frequency 段读取画面尺寸。
    document = load_yaml_document(configuration_directory / "config.yaml")
    settings = document.get("frequency")
    if settings is None:
        settings = {}
    elif not isinstance(settings, dict):
        raise ConfigurationValidationError("frequency 段必须是字典。", "frequency")
    camera_size = validate_frequency_camera_size(
        settings.get("camera_width", DEFAULT_FREQUENCY_REGION[2]),
        settings.get("camera_height", DEFAULT_FREQUENCY_REGION[3]),
    )

    # 检查新建机台的 ROI 与手动曝光。
    region = validate_default_frequency_region(settings.get("default_roi", DEFAULT_FREQUENCY_REGION), camera_size)
    exposure = validate_frequency_exposure(
        settings.get("default_exposure", DEFAULT_FREQUENCY_EXPOSURE),
        "default_exposure",
    )
    return (
        camera_size,
        region,
        exposure,
    )


@dataclass(frozen=True)
class DisplacementFilterConfig:
    """按相对基准帧的相位位移去重参数。"""

    min_shift_px: float = 100.0  # 相对基准帧的最小横向净位移，单位为原始 ROI 像素
    min_response: float = 0.45  # 相位相关最低响应
    motion_roi_top: int = DEFAULT_MOTION_BAND[0]  # 位移条带的传感器起始行
    motion_roi_bottom: int = DEFAULT_MOTION_BAND[1]  # 位移条带的传感器结束行，不包含此行

    @property
    def motion_band(self) -> tuple[int, int]:
        """返回传感器上的位移条带范围。"""
        return (
            self.motion_roi_top,
            self.motion_roi_bottom,
        )

    def validate(self) -> None:
        """校验横向位移过滤参数的类型与取值范围。

        Args:
            无外部参数。

        Returns:
            None  # 参数满足位移过滤要求，非法值抛出 ValueError
        """
        # 检查两个数值门槛为有限数值。
        for field_name in ("min_shift_px", "min_response"):
            field_value = getattr(self, field_name)
            if (
                isinstance(field_value, bool)
                or not isinstance(field_value, (int, float))
                or not math.isfinite(float(field_value))
            ):
                raise ValueError(f"displacement_filter.{field_name} 必须是有限数值。")

        # 检查累计位移和相位响应门槛的范围。
        if self.min_shift_px <= 0:
            raise ValueError("displacement_filter.min_shift_px 必须大于零。")
        if not 0 < self.min_response <= 1.0:
            raise ValueError("displacement_filter.min_response 必须在 (0, 1] 范围内。")

        # 检查传感器条带的行号。
        if type(self.motion_roi_top) is not int or type(self.motion_roi_bottom) is not int:
            raise ValueError("displacement_filter 的条带上下沿（px）必须是整数。")
        if not 0 <= self.motion_roi_top < self.motion_roi_bottom:
            raise ValueError("displacement_filter 的条带上下沿（px）必须满足 0 <= motion_roi_top < motion_roi_bottom。")


def parse_displacement_filter_config(raw_value: object) -> DisplacementFilterConfig:
    """将配置字典或配置对象转换为校验后的位移过滤配置。

    Args:
        raw_value: YAML 解析得到的字典、缺省值或已构造的配置实例。

    Returns:
        DisplacementFilterConfig(...)  # 完成结构与范围校验的位移过滤配置
    """
    # 未配置时使用默认位移过滤参数。
    if raw_value is None:
        config = DisplacementFilterConfig()
        config.validate()
        return config

    # 已是配置实例时直接执行参数校验并返回。
    if isinstance(raw_value, DisplacementFilterConfig):
        raw_value.validate()
        return raw_value

    # 校验配置结构，忽略旧开关和模板匹配参数。
    if not isinstance(raw_value, dict):
        raise ValueError("displacement_filter 必须是配置字典。")
    known_fields = set(DisplacementFilterConfig.__dataclass_fields__)
    unknown_fields = [str(key) for key in raw_value if key not in known_fields | LEGACY_DISPLACEMENT_OPTIONS]
    if unknown_fields:
        names = "、".join(unknown_fields)
        raise ValueError(f"displacement_filter 包含未识别字段：{names}。")

    # 仅加载相位相关使用的字段。
    config = DisplacementFilterConfig(**{key: value for key, value in raw_value.items() if key in known_fields})
    config.validate()
    return config


def load_displacement_filter_config(configuration_path: Path) -> DisplacementFilterConfig:
    """从配置文件的 camera 段落读取并校验位移过滤配置。

    Args:
        configuration_path: config.yaml 配置文件路径。

    Returns:
        DisplacementFilterConfig(...)  # 当前配置文件生效的位移过滤参数
    """
    # 配置文件不存在时返回默认位移过滤参数。
    if not configuration_path.is_file():
        return DisplacementFilterConfig()

    # 读取 camera.displacement_filter 并执行校验。
    section_settings = load_yaml_document(configuration_path)
    camera_section = section_settings.get("camera") or {}
    return parse_displacement_filter_config(camera_section.get("displacement_filter"))


def load_default_motion_band(configuration_directory: Path) -> tuple[int, int]:
    """读取新建机器和旧库补列使用的默认条带。

    Args:
        configuration_directory: 包含 config.yaml 的当前配置目录。

    Returns:
        已校验顺序的传感器起始行和结束行。
    """
    # 只读取条带行号，公共位移门槛在监测启动时校验。
    document = load_yaml_document(configuration_directory / "config.yaml")
    settings = (document.get("camera") or {}).get("displacement_filter")
    if isinstance(settings, dict):
        settings = {name: settings[name] for name in MOTION_BAND_FIELDS if name in settings}
    return parse_displacement_filter_config(settings).motion_band


@dataclass(frozen=True)
class MachineConfig:
    """一台机器的身份与采集参数。"""

    machine_id: str  # 业务库机器表自增编号的字符串形式
    machine_name: str  # 业务库机器表中的机器名称
    camera_serial: str  # 绑定的相机序列号
    frequency_meter_serial: str  # 绑定的频率相机标识
    camera_pixel_format: str | None = None  # 相机像素格式，未配置时由相机决定
    camera_exposure_time_us: float | None = None  # 相机曝光时间，单位微秒
    camera_gain: float | None = None  # 相机增益
    camera_line_selector: str | None = None  # 相机输出线路
    camera_line_mode: str | None = None  # 相机线路模式
    camera_line_source: str | None = None  # 相机线路信号源
    camera_strobe_enabled: bool | None = None  # 是否启用相机频闪输出
    camera_region: tuple[int, int, int, int] = DEFAULT_CAMERA_REGION  # 本机数据库区域的运行快照
    capture_fps: float | None = None  # 本机本次监测使用的固定帧率
    frequency_region: tuple[int, int, int, int] = DEFAULT_FREQUENCY_REGION  # 本机的频率相机 ROI
    frequency_exposure: float = DEFAULT_FREQUENCY_EXPOSURE  # 本机的频率相机手动曝光
    displacement_filter: DisplacementFilterConfig = field(default_factory=DisplacementFilterConfig)  # 本机位移过滤快照
    cold_start_duration_ms: int = 0  # 冷启动抽帧时间窗，0 表示关闭
    cold_start_interval_ms: int = DEFAULT_COLD_START_INTERVAL_MS  # 冷启动抽帧间隔
    di_channel: int | None = None  # 相对 Modbus 起始地址的本机通道索引


@dataclass(frozen=True)
class AppConfig:
    """一次运行的公共参数与路径配置。"""

    database_path: Path  # 业务库文件路径
    evidence_directory: Path  # 证据图片根目录
    mvs_development_directory: Path  # MVS SDK 开发目录
    evidence_image_format: str = "jpg"  # 证据图片保存格式：jpg 或 bmp
    frame_screening_memory_limit_mib: int = 4096  # 全部机器图片初筛内存预算，单位 MiB
    capture_qualified_frame_count: int = DEFAULT_QUALIFIED_FRAME_COUNT  # 主力图停拍目标与 OCR 输入上限
    capture_timeout_ms: int = 5000  # 等待主力图满额的采集安全超时时间，毫秒
    camera_timeout_ms: int = 50  # 单次取帧超时，毫秒
    camera_pixel_format: str | None = None  # 公共相机像素格式
    camera_exposure_time_us: float | None = None  # 公共相机曝光时间，微秒
    camera_gain: float | None = None  # 公共相机增益
    camera_line_selector: str | None = None  # 公共相机输出线路
    camera_line_mode: str | None = None  # 公共相机线路模式
    camera_line_source: str | None = None  # 公共相机线路信号源
    camera_strobe_enabled: bool | None = None  # 是否启用公共相机频闪输出
    frequency_mode: str = FrequencyMode.ENABLED  # 正式监测的频率采集模式
    template_directory: Path = Path("frequency_templates")  # 频率数字模板目录
    minimum_frequency_hz: float = 0.01  # 有效频率下限
    maximum_frequency_hz: float = 10000.0  # 有效频率上限
    start_ignore_ms: int = 0  # 周期开始后的忽略时长，毫秒
    close_tail_window_ms: int = 1200  # 频率短尾窗时长，毫秒
    camera_width: int = DEFAULT_FREQUENCY_REGION[2]  # 频率相机画面宽度
    camera_height: int = DEFAULT_FREQUENCY_REGION[3]  # 频率相机画面高度
    camera_fps: int = 10  # 频率相机采集帧率
    default_roi: tuple[int, int, int, int] = DEFAULT_FREQUENCY_REGION  # 新建机器默认 ROI
    default_exposure: float = DEFAULT_FREQUENCY_EXPOSURE  # 新建机器默认手动曝光
    ocr_result_timeout_ms: int = 30000  # OCR 处理期限，毫秒
    max_cycle_open_ms: int = 60000  # 周期关闭期限，毫秒
    max_inflight_cycles: int = 8  # 单机未完整回收周期容量
    event_queue_capacity: int = 128  # 单机事件队列容量
    frame_screening_worker_count: int = 1  # 单机图片初筛工作线程数
    frame_screening_queue_capacity: int = 1024  # 单机图片交接队列容量
    shutdown_timeout_ms: int = 30000  # 正常停止等待后台周期的总期限，毫秒
    log_level: str = "INFO"  # 正式运行日志级别
    mvs_dll_directory: Path | None = None  # SDK 动态库搜索目录
    modbus_serial_port: str | None = None  # Modbus RTU 串口名称
    modbus_baudrate: int = 115200  # Modbus RTU 波特率
    modbus_parity: str = "N"  # Modbus RTU 校验方式
    modbus_stopbits: int = 1  # Modbus RTU 停止位数量
    modbus_bytesize: int = 8  # Modbus RTU 数据位数量
    modbus_unit_id: int = 1  # Modbus 设备地址
    modbus_timeout_seconds: float = 0.5  # Modbus 请求超时时间
    modbus_input_address: int = 0  # DI 起始地址
    modbus_poll_interval_ms: int = 50  # DI 轮询间隔
    di_debounce_ms: int = 150  # DI 新状态的稳定确认时间，毫秒
    modbus_reconnect_interval_ms: int = 1000  # 确认 IO 中断后的重连等待间隔
    io_failure_confirm_ms: int = 1000  # IO 中断确认期限，也是启动首读的重试窗口
    displacement_filter: DisplacementFilterConfig = field(
        default_factory=DisplacementFilterConfig
    )  # 图片初筛横向位移过滤配置

    def get_frequency_range(self) -> tuple[float, float]:
        """读取并校验有效频率的闭区间。

        Args:
            无外部参数。

        Returns:
            当前配置的频率下限和上限，单位为 Hz。
        """
        # 两个边界只接受有限数值。
        for field_name in ("minimum_frequency_hz", "maximum_frequency_hz"):
            value = getattr(self, field_name)
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError(f"{field_name} 必须是有限数值。")

        # 下限必须为正数，且小于上限。
        if not 0 < self.minimum_frequency_hz < self.maximum_frequency_hz:
            raise ValueError("频率范围必须是递增的正数范围。")
        return (
            self.minimum_frequency_hz,
            self.maximum_frequency_hz,
        )

    def __post_init__(self) -> None:
        """将缺省或合法字典形式的位移过滤配置转换为数据类实例。"""
        # 缺省值转换为默认位移过滤配置。
        if self.displacement_filter is None:
            object.__setattr__(self, "displacement_filter", DisplacementFilterConfig())
            return

        # 直接构建运行配置时也忽略旧开关和模板匹配参数。
        known_fields = set(DisplacementFilterConfig.__dataclass_fields__)
        if isinstance(self.displacement_filter, dict) and set(self.displacement_filter) <= (
            known_fields | LEGACY_DISPLACEMENT_OPTIONS
        ):
            object.__setattr__(
                self,
                "displacement_filter",
                DisplacementFilterConfig(**{
                    key: value for key, value in self.displacement_filter.items() if key in known_fields
                }),
            )

    def validate(self) -> None:
        """检查运行参数。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 配置符合运行要求，非法配置抛出 ValueError
        """

        # 证据图片保存格式只接受 JPG 或 BMP。
        if self.evidence_image_format not in ("jpg", "bmp"):
            raise ValueError("evidence_image_format 必须是 jpg 或 bmp。")

        # 单机周期容量只接受正整数。
        if type(self.max_inflight_cycles) is not int or self.max_inflight_cycles <= 0:
            raise ValueError("max_inflight_cycles 必须是正整数。")

        # 图片初筛线程数、队列容量和内存预算只接受正整数。
        for parameter_name in (
            "frame_screening_worker_count",
            "frame_screening_queue_capacity",
            "frame_screening_memory_limit_mib",
        ):
            parameter_value = getattr(self, parameter_name)
            if type(parameter_value) is not int or parameter_value <= 0:
                raise ValueError(f"{parameter_name} 必须是正整数。")

        # 采集超时时间只接受正整数。
        if type(self.capture_timeout_ms) is not int or self.capture_timeout_ms <= 0:
            raise ValueError("capture_timeout_ms 必须是正整数。")

        # 目标合格帧数只接受正整数。
        if type(self.capture_qualified_frame_count) is not int or self.capture_qualified_frame_count <= 0:
            raise ValueError("capture_qualified_frame_count 必须是正整数。")

        # 列出必须为正数的取帧超时、期限、间隔和容量参数名。
        positive_parameters = (
            "camera_timeout_ms",
            "ocr_result_timeout_ms",
            "max_cycle_open_ms", "event_queue_capacity",
            "shutdown_timeout_ms",
            "io_failure_confirm_ms",
            "di_debounce_ms",
        )

        # 数值配置只接受整数或有限小数，可选相机参数允许留空。
        numeric_parameters = positive_parameters + (
            "camera_exposure_time_us", "camera_gain",
            "modbus_poll_interval_ms", "modbus_reconnect_interval_ms",
            "modbus_timeout_seconds", "modbus_baudrate", "modbus_input_address",
            "modbus_stopbits", "modbus_bytesize", "modbus_unit_id",
        )
        for parameter in numeric_parameters:
            value = getattr(self, parameter)
            if parameter in ("camera_exposure_time_us", "camera_gain") and value is None:
                continue
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or (isinstance(value, float) and not math.isfinite(value))
            ):
                raise ValueError(f"{parameter} 必须是有限数值。")

        # 队列容量必须使用整数，不能由小数隐式决定容量。
        if not isinstance(self.event_queue_capacity, int):
            raise ValueError("event_queue_capacity 必须是正整数。")

        # 逐项检查上述参数大于零。
        for parameter in positive_parameters:
            if getattr(self, parameter) <= 0:
                raise ValueError(f"{parameter} 必须大于零。")

        # 校验频率模式和有效读数范围。
        if self.frequency_mode not in tuple(FrequencyMode):
            raise ConfigurationValidationError(
                "frequency.mode 必须是 enabled、capture_only 或 disabled。",
                "frequency_mode",
            )
        self.get_frequency_range()

        # 校验频率相机的采集参数和机台默认值。
        camera_size = validate_frequency_camera_size(self.camera_width, self.camera_height)
        validate_default_frequency_region(self.default_roi, camera_size)
        validate_frequency_exposure(self.default_exposure, "default_exposure")
        if not isinstance(self.template_directory, Path):
            raise ConfigurationValidationError("template_directory 必须是非空目录路径。", "template_directory")

        # 检查周期忽略窗、尾窗与相机帧率的范围。
        for field_name, minimum in (("start_ignore_ms", 0), ("close_tail_window_ms", 1), ("camera_fps", 1)):
            value = getattr(self, field_name)
            if type(value) is not int or value < minimum:
                raise ConfigurationValidationError(f"{field_name} 必须是大于等于 {minimum} 的整数。", field_name)

        # 校验手动曝光时间和增益的数值范围。
        if (
            self.camera_exposure_time_us is not None
            and self.camera_exposure_time_us <= 0
        ):
            raise ValueError("camera_exposure_time_us 必须大于零。")
        if self.camera_gain is not None and self.camera_gain < 0:
            raise ValueError("camera_gain 不能小于零。")

        # 已配置的线路模式必须是非空字符串。
        line_mode = self.camera_line_mode
        if line_mode is not None:
            if not isinstance(line_mode, str) or not line_mode.strip():
                raise ValueError("camera_line_mode 必须是非空字符串或 None。")

        # 启用频闪时检查线路选择和信号源是否已填写。
        if self.camera_strobe_enabled is True:
            for parameter_name in ("camera_line_selector", "camera_line_source"):
                parameter_value = getattr(self, parameter_name)
                if not isinstance(parameter_value, str) or not parameter_value.strip():
                    raise ValueError(f"启用相机频闪时必须配置 {parameter_name}。")

        # 检查 Modbus 通信间隔、波特率和起始地址的范围。
        if self.modbus_poll_interval_ms <= 0:
            raise ValueError("modbus_poll_interval_ms 必须大于零。")
        if self.modbus_reconnect_interval_ms <= 0:
            raise ValueError("modbus_reconnect_interval_ms 必须大于零。")
        if self.modbus_timeout_seconds <= 0:
            raise ValueError("modbus_timeout_seconds 必须大于零。")
        if self.modbus_baudrate <= 0:
            raise ValueError("modbus_baudrate 必须大于零。")
        if self.modbus_input_address < 0:
            raise ValueError("modbus_input_address 不能小于零。")

        # 转换并校验图片初筛横向位移过滤配置。
        object.__setattr__(
            self,
            "displacement_filter",
            parse_displacement_filter_config(self.displacement_filter),
        )


def read_configuration_settings(configuration_directory: Path) -> dict:
    """读取公共业务配置并解析路径。

    Args:
        configuration_directory: 包含 config.yaml 的配置目录。

    Returns:
        返回示例（可选参数按 YAML 实际内容返回）：
            {
                "database_path": Path("D:/belt_ocr/runtime/measurements.sqlite3"),  # 业务库绝对路径
                "evidence_directory": Path("D:/belt_ocr/evidence"),  # 图片绝对目录
                "shutdown_timeout_ms": 30000,  # 正常停止等待期限，毫秒
                "mvs_development_directory": Path("D:/app/HIK/MVS/Development"),  # SDK 目录
                "mvs_dll_directory": None,  # 使用默认动态库目录
                "capture_qualified_frame_count": 24,  # 主力图停拍目标与 OCR 输入上限
                "capture_timeout_ms": 5000,  # 采集安全超时，毫秒
                "camera_timeout_ms": 50,  # 取帧超时，毫秒
                "camera_pixel_format": "Mono8",  # 相机像素格式
                "camera_exposure_time_us": 80.0,  # 相机曝光时间，微秒
                "camera_gain": 0.0,  # 相机增益
                "camera_line_selector": None,  # 相机输出线路待现场填写
                "camera_line_mode": "Strobe",  # 相机线路模式
                "camera_line_source": None,  # 相机线路信号源待现场填写
                "camera_strobe_enabled": True,  # 相机频闪输出使能
                "ocr_result_timeout_ms": 30000,  # OCR 处理期限，毫秒
                "minimum_frequency_hz": 0.01,  # 最低有效频率
                "maximum_frequency_hz": 10000.0,  # 最高有效频率
                "max_cycle_open_ms": 60000,  # 周期关闭期限，毫秒
                "event_queue_capacity": 128,  # 单机事件队列容量
                "modbus_serial_port": None,  # Modbus RTU 串口名称
                "modbus_baudrate": 115200,  # Modbus RTU 波特率
                "modbus_parity": "N",  # Modbus RTU 校验方式
                "modbus_stopbits": 1,  # Modbus RTU 停止位数量
                "modbus_bytesize": 8,  # Modbus RTU 数据位数量
                "modbus_unit_id": 1,  # Modbus 设备地址
                "modbus_timeout_seconds": 0.5,  # Modbus 请求超时时间
                "modbus_input_address": 0,  # DI 起始地址
                "modbus_poll_interval_ms": 50,  # DI 轮询间隔
                "di_debounce_ms": 150,  # DI 新状态的稳定确认时间
                "modbus_reconnect_interval_ms": 1000,  # DI 重连等待间隔
                "io_failure_confirm_ms": 1000,  # IO 中断确认期限，毫秒
            }
    """
    # 解析配置目录并读取单一 YAML 文件。
    configuration_directory = configuration_directory.resolve()
    section_settings = load_yaml_document(configuration_directory / "config.yaml")

    return prepare_configuration_settings(section_settings, configuration_directory)


def prepare_configuration_settings(section_settings: dict, configuration_directory: Path) -> dict:
    """从业务配置构造运行参数，路径只在返回值中解析。

    Args:
        section_settings: 原始 YAML 业务段落。
        configuration_directory: 相对路径的基准目录。

    Returns:
        返回示例：
            {
                "database_path": Path("/config/data.sqlite3"),  # 解析后的业务库路径
            }
    """
    # 按固定段落顺序合并公共参数，并记录每个键的来源段落。
    settings = {}
    source_sections: dict[str, str] = {}
    for section_name in CONFIGURATION_SECTIONS:
        for name, value in (section_settings.get(section_name) or {}).items():
            # 忽略已迁入机台表的旧通道映射和公共帧率参数。
            if name in ("io_machine_channels", "camera_frame_rate_enabled", "camera_frame_rate_fps"):
                continue

            # 忽略旧相机配置中已经移除的正常停止参数。
            if section_name == "camera" and name in (
                "capture_stop_mode",
                "capture_window_ms",
                "capture_target_frame_count",
            ):
                continue

            # 忽略旧频率配置中的模拟发数间隔。
            if section_name == "frequency" and name == "frequency_interval_ms":
                continue

            # 频率模式使用独立字段名，避免与其他段落的 mode 冲突。
            if section_name == "frequency" and name == "mode":
                name = "frequency_mode"

            # 公共配置只读取 OCR 超时，不展开模型和图像处理参数。
            if section_name == "ocr" and name != "ocr_result_timeout_ms":
                continue

            # 同名键跨段落重复时抛出异常并报出两个来源段。
            if name in source_sections:
                raise ValueError(f"配置项 {name} 同时出现在配置段 {source_sections[name]} 和 {section_name}。")
            source_sections[name] = section_name
            settings[name] = value

    # 将必填路径转换为相对配置目录的绝对路径。
    for path_name in ("database_path", "evidence_directory", "mvs_development_directory"):
        settings[path_name] = (configuration_directory / settings[path_name]).resolve()

    # 模板目录以配置文件所在目录为基准。
    template_directory = settings.setdefault(
        "template_directory",
        AppConfig.__dataclass_fields__["template_directory"].default,
    )
    if isinstance(template_directory, Path) or (
        isinstance(template_directory, str)
        and template_directory.strip()
        and all(ord(character) >= 32 for character in template_directory)
    ):
        settings["template_directory"] = (configuration_directory / template_directory).resolve()

    # 将 YAML 的默认 ROI 坐标转换为运行配置的四元组。
    if isinstance(settings.get("default_roi"), list):
        settings["default_roi"] = tuple(settings["default_roi"])

    # 转换已配置的可选路径。
    for path_name in ("mvs_dll_directory",):
        if settings.get(path_name):
            settings[path_name] = (configuration_directory / settings[path_name]).resolve()

    return settings


def read_log_level(configuration_directory: Path) -> str | None:
    """读取配置文件中 logging 段声明的日志级别，不做级别合法性校验。

    Args:
        configuration_directory: 包含 config.yaml 的配置目录。

    Returns:
        "DEBUG"  # 配置文件声明的日志级别
        None  # 配置文件或 logging.log_level 缺失
    """
    # 配置文件缺失时返回 None，交由后端启动校验统一报错。
    configuration_path = configuration_directory / "config.yaml"
    if not configuration_path.is_file():
        return None

    # 解析 YAML 文件并提取日志级别，格式错误直接终止启动。
    section_settings = load_yaml_document(configuration_path)
    return (section_settings.get("logging") or {}).get("log_level")


RescanTime = Annotated[str, Field(strict=True, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]


class ScheduledRescanConfig(BaseModel):
    """独立于在线监测配置的本地定时重扫计划。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: StrictBool
    start_time: RescanTime
    end_time: RescanTime

    @field_validator("end_time")
    @classmethod
    def validate_end_time(cls, end_time: str, info: ValidationInfo) -> str:
        """禁止选择与开始时间相同的截止时刻。"""
        if end_time == info.data.get("start_time"):
            raise PydanticCustomError("equal_rescan_times", "最晚停止时间不能与开始时间相同。")
        return end_time


DEFAULT_SCHEDULED_RESCAN_CONFIG = ScheduledRescanConfig(enabled=False, start_time="02:00", end_time="06:00")


def load_scheduled_rescan_config(configuration_directory: Path) -> ScheduledRescanConfig:
    """读取定时重扫计划，字段非法时记录告警并停用调度。

    Args:
        configuration_directory: 包含 config.yaml 的配置目录。

    Returns:
        生效的独立调度配置，未配置或加载失败时使用停用默认值。
    """
    try:
        document = load_yaml_document(configuration_directory / "config.yaml")
        return ScheduledRescanConfig.model_validate(document.get("scheduled_rescan", {}))
    except FileNotFoundError:
        return DEFAULT_SCHEDULED_RESCAN_CONFIG
    except (OSError, ValueError) as error:
        logger.warning("定时离线重扫配置无效，已停用定时调度。%s", error)
        return DEFAULT_SCHEDULED_RESCAN_CONFIG


def load_config(configuration_directory: Path) -> AppConfig:
    """读取配置文件的公共参数，构建并校验运行配置。

    Args:
        configuration_directory: 包含 config.yaml 的配置目录。

    Returns:
        返回示例（可选参数按 YAML 实际内容返回）：
            AppConfig(
                database_path=Path("runtime/measurements.sqlite3"),  # 业务库绝对路径
                evidence_directory=Path("evidence"),  # 图片目录绝对路径
                mvs_development_directory=Path("D:/app/HIK/MVS/Development"),  # SDK 路径
                capture_qualified_frame_count=24,  # 主力图停拍目标与 OCR 输入上限
                capture_timeout_ms=5000,  # 采集安全超时，毫秒
                camera_timeout_ms=50,  # 单次取帧超时
                camera_pixel_format="Mono8",  # 相机像素格式
                camera_exposure_time_us=80.0,  # 相机曝光时间，微秒
                camera_gain=0.0,  # 相机增益
                camera_line_selector="现场线路值",  # 相机输出线路
                camera_line_mode="Strobe",  # 相机线路模式
                camera_line_source="现场信号源值",  # 相机线路信号源
                camera_strobe_enabled=True,  # 相机频闪输出使能
                minimum_frequency_hz=0.01,  # 最低有效频率
                maximum_frequency_hz=10000.0,  # 最高有效频率
                ocr_result_timeout_ms=30000,  # OCR 处理期限
                max_cycle_open_ms=60000,  # 周期关闭期限
                event_queue_capacity=128,  # 单机事件队列容量
                shutdown_timeout_ms=30000,  # 正常停止等待期限，毫秒
                mvs_dll_directory=None,  # SDK 动态库搜索目录
                modbus_serial_port=None,  # Modbus RTU 串口名称
                modbus_baudrate=115200,  # Modbus RTU 波特率
                modbus_parity="N",  # Modbus RTU 校验方式
                modbus_stopbits=1,  # Modbus RTU 停止位数量
                modbus_bytesize=8,  # Modbus RTU 数据位数量
                modbus_unit_id=1,  # Modbus 设备地址
                modbus_timeout_seconds=0.5,  # Modbus 请求超时时间
                modbus_input_address=0,  # DI 起始地址
                modbus_poll_interval_ms=50,  # DI 轮询间隔
                di_debounce_ms=150,  # DI 新状态的稳定确认时间
                modbus_reconnect_interval_ms=1000,  # DI 重连等待间隔
                io_failure_confirm_ms=1000,  # IO 中断确认期限，毫秒
            )  # 路径转换为绝对路径，公共参数按实际配置返回
    """
    # 读取 YAML 公共参数并组装运行配置。
    config = AppConfig(**read_configuration_settings(configuration_directory))

    # 校验运行参数后返回配置对象。
    config.validate()
    return config


def validate_modbus_port(serial_port: str | None) -> str:
    """校验系统配置保存和监测启动所需的 Modbus 串口。

    Args:
        serial_port: 配置中的串口名称。

    Returns:
        已填写的串口名称。
    """
    if not isinstance(serial_port, str) or not serial_port.strip():
        raise ConfigurationValidationError("未配置 Modbus RTU 串口。", "modbus_serial_port")
    return serial_port



