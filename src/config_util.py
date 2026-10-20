"""读取 MVS 相机和周期业务配置。"""

from dataclasses import dataclass, field
import math
from pathlib import Path

import yaml
from src.exceptions import ConfigurationValidationError


@dataclass(frozen=True)
class MachineConfig:
    """一台机器的身份与采集参数。"""

    machine_id: str  # 业务库机器表自增编号的字符串形式
    machine_name: str  # 业务库机器表中的机器名称
    camera_serial: str  # 绑定的相机序列号
    frequency_meter_serial: str  # 绑定的频率仪序列号
    camera_pixel_format: str | None = None  # 相机像素格式，未配置时由相机决定
    camera_exposure_time_us: float | None = None  # 相机曝光时间，单位微秒
    camera_gain: float | None = None  # 相机增益
    camera_line_selector: str | None = None  # 相机输出线路
    camera_line_mode: str | None = None  # 相机线路模式
    camera_line_source: str | None = None  # 相机线路信号源
    camera_strobe_enabled: bool | None = None  # 是否启用相机频闪输出
    camera_frame_rate_enabled: bool = False  # 是否启用相机帧率控制
    camera_frame_rate_fps: float = 100.0  # 相机目标帧率，单位 FPS


@dataclass(frozen=True)
class AppConfig:
    """一次运行的公共参数与路径配置。"""

    database_path: Path  # 业务库文件路径
    evidence_directory: Path  # 证据图片根目录
    mvs_development_directory: Path  # MVS SDK 开发目录
    evidence_image_format: str = "jpg"  # 证据图片保存格式：jpg 或 bmp
    frame_screening_memory_limit_mib: int = 2048  # 全部机器图片初筛内存预算，单位 MiB
    capture_start_delay_ms: int = 0  # START 到启动拍照的等待时间，毫秒
    capture_stop_mode: str = "duration"  # 自动停止方式：duration 按时长，frames 按帧数
    capture_window_ms: int = 2000  # 时间模式的正常采集时长，毫秒
    capture_target_frame_count: int = 120  # 按帧数停止时的目标有效帧数
    capture_timeout_ms: int = 3000  # 两种采集模式共用的安全超时时间，毫秒
    camera_timeout_ms: int = 50  # 单次取帧超时，毫秒
    camera_pixel_format: str | None = None  # 公共相机像素格式
    camera_exposure_time_us: float | None = None  # 公共相机曝光时间，微秒
    camera_gain: float | None = None  # 公共相机增益
    camera_line_selector: str | None = None  # 公共相机输出线路
    camera_line_mode: str | None = None  # 公共相机线路模式
    camera_line_source: str | None = None  # 公共相机线路信号源
    camera_strobe_enabled: bool | None = None  # 是否启用公共相机频闪输出
    camera_frame_rate_enabled: bool = False  # 是否启用公共相机帧率控制
    camera_frame_rate_fps: float = 100.0  # 公共相机目标帧率，单位 FPS
    frequency_interval_ms: int = 100  # 频率读取间隔配置
    minimum_frequency_hz: float = 0.01  # 有效频率下限
    maximum_frequency_hz: float = 10000.0  # 有效频率上限
    ocr_result_timeout_ms: int = 30000  # OCR 处理期限，毫秒
    max_cycle_open_ms: int = 60000  # 周期关闭期限，毫秒
    max_inflight_cycles: int = 2  # 单机未完整回收周期容量
    event_queue_capacity: int = 128  # 单机事件队列容量
    frame_screening_worker_count: int = 1  # 单机图片初筛工作线程数
    frame_screening_queue_capacity: int = 256  # 单机图片交接队列容量
    shutdown_timeout_ms: int = 30000  # 正常停止等待后台周期的总期限，毫秒
    log_level: str = "INFO"  # 正式运行日志级别
    mvs_dll_directory: Path | None = None  # SDK 动态库搜索目录
    modbus_serial_port: str | None = None  # Modbus RTU 串口名称
    modbus_baudrate: int = 9600  # Modbus RTU 波特率
    modbus_parity: str = "N"  # Modbus RTU 校验方式
    modbus_stopbits: int = 1  # Modbus RTU 停止位数量
    modbus_bytesize: int = 8  # Modbus RTU 数据位数量
    modbus_unit_id: int = 1  # Modbus 设备地址
    modbus_timeout_seconds: float = 0.5  # Modbus 请求超时时间
    modbus_input_address: int = 0  # DI 起始地址
    modbus_poll_interval_ms: int = 50  # DI 轮询间隔
    di_debounce_ms: int = 150  # DI 新状态的稳定确认时间，毫秒
    modbus_reconnect_interval_ms: int = 1000  # 确认 IO 中断后的重连等待间隔
    io_failure_confirm_ms: int = 1000  # 连续未读到有效 DI 的中断确认期限
    io_machine_channels: dict[str, int] = field(default_factory=dict)  # 机器编号到 DI 索引的映射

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

        # 自动停止方式只接受按时长或按帧数。
        if self.capture_stop_mode not in ("duration", "frames"):
            raise ValueError("capture_stop_mode 必须是 duration 或 frames。")

        # 目标有效帧数只接受正整数。
        if (
            type(self.capture_target_frame_count) is not int
            or self.capture_target_frame_count <= 0
        ):
            raise ValueError("capture_target_frame_count 必须是正整数。")

        # 拍照延迟和采集时长只接受规定范围内的整数。
        for parameter, minimum, maximum in (
            ("capture_start_delay_ms", 0, 10000),
            ("capture_window_ms", 1, 5000),
        ):
            value = getattr(self, parameter)
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(f"{parameter} 必须是 {minimum}～{maximum} 范围内的整数。")

        # 采集超时时间只接受正整数。
        if type(self.capture_timeout_ms) is not int or self.capture_timeout_ms <= 0:
            raise ValueError("capture_timeout_ms 必须是正整数。")

        # 时间模式的安全超时必须晚于正常采集结束。
        if (
            self.capture_stop_mode == "duration"
            and self.capture_timeout_ms <= self.capture_window_ms
        ):
            raise ConfigurationValidationError(
                "capture_timeout_ms 必须大于 capture_window_ms。",
                "capture_timeout_ms",
            )

        # 列出必须为正数的帧率、期限、间隔和容量参数名。
        positive_parameters = (
            "camera_timeout_ms",
            "camera_frame_rate_fps",
            "frequency_interval_ms",
            "ocr_result_timeout_ms",
            "max_cycle_open_ms", "event_queue_capacity",
            "shutdown_timeout_ms",
            "io_failure_confirm_ms",
            "di_debounce_ms",
        )

        # 数值配置只接受整数或有限小数，可选相机参数允许留空。
        numeric_parameters = positive_parameters + (
            "minimum_frequency_hz", "maximum_frequency_hz",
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

        # 检查频率范围是递增的正数区间。
        if not 0 < self.minimum_frequency_hz < self.maximum_frequency_hz:
            raise ValueError("频率范围必须是递增的正数范围。")

        # 校验手动曝光时间和增益的数值范围。
        if (
            self.camera_exposure_time_us is not None
            and self.camera_exposure_time_us <= 0
        ):
            raise ValueError("camera_exposure_time_us 必须大于零。")
        if self.camera_gain is not None and self.camera_gain < 0:
            raise ValueError("camera_gain 不能小于零。")

        # 帧率控制开关只接受布尔值。
        if type(self.camera_frame_rate_enabled) is not bool:
            raise ValueError("camera_frame_rate_enabled 必须是布尔值。")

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


def read_configuration_settings(configuration_directory: Path) -> dict:
    """读取单一配置文件的六个业务段落，并转换路径和 DI 通道映射键。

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
                "capture_start_delay_ms": 1800,  # START 到拍照的延迟，毫秒
                "capture_stop_mode": "duration",  # 按时长自动停止
                "capture_window_ms": 2000,  # 取流准备完成后的采集时间，毫秒
                "capture_target_frame_count": 120,  # 按帧数停止时的目标有效帧数
                "capture_timeout_ms": 3000,  # 两种模式共用的采集超时，毫秒
                "camera_timeout_ms": 50,  # 取帧超时，毫秒
                "camera_pixel_format": "Mono8",  # 相机像素格式
                "camera_exposure_time_us": 80.0,  # 相机曝光时间，微秒
                "camera_gain": 0.0,  # 相机增益
                "camera_frame_rate_enabled": False,  # 相机帧率控制开关
                "camera_frame_rate_fps": 100.0,  # 相机目标帧率，单位 FPS
                "camera_line_selector": None,  # 相机输出线路待现场填写
                "camera_line_mode": "Strobe",  # 相机线路模式
                "camera_line_source": None,  # 相机线路信号源待现场填写
                "camera_strobe_enabled": True,  # 相机频闪输出使能
                "ocr_result_timeout_ms": 30000,  # OCR 处理期限，毫秒
                "frequency_interval_ms": 100,  # 频率读取间隔配置
                "minimum_frequency_hz": 0.01,  # 最低有效频率
                "maximum_frequency_hz": 10000.0,  # 最高有效频率
                "max_cycle_open_ms": 60000,  # 周期关闭期限，毫秒
                "event_queue_capacity": 128,  # 单机事件队列容量
                "modbus_serial_port": None,  # Modbus RTU 串口名称
                "modbus_baudrate": 9600,  # Modbus RTU 波特率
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
                "io_machine_channels": {},  # 机器编号到 DI 索引的映射
            }
    """
    # 解析配置目录并读取单一 YAML 文件。
    configuration_directory = configuration_directory.resolve()
    with (configuration_directory / "config.yaml").open(encoding="utf-8") as config_file:
        section_settings = yaml.safe_load(config_file)

    return prepare_configuration_settings(section_settings, configuration_directory)


def prepare_configuration_settings(section_settings: dict, configuration_directory: Path) -> dict:
    """从六段配置构造运行参数，路径只在返回值中解析。

    Args:
        section_settings: 原始 YAML 业务段落。
        configuration_directory: 相对路径的基准目录。

    Returns:
        返回示例：
            {
                "database_path": Path("/config/data.sqlite3"),  # 解析后的业务库路径
                "io_machine_channels": {  # 机器到通道的映射
                    "1": 0,  # 一号机器的通道
                },
            }
    """
    # 按固定段落顺序合并公共参数，并记录每个键的来源段落。
    settings = {}
    source_sections: dict[str, str] = {}
    for section_name in ("application", "camera", "ocr", "frequency", "machine", "io"):
        for name, value in (section_settings.get(section_name) or {}).items():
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

    # 转换已配置的可选路径。
    for path_name in ("mvs_dll_directory",):
        if settings.get(path_name):
            settings[path_name] = (configuration_directory / settings[path_name]).resolve()

    # 统一 DI 通道映射的机器编号为字符串，兼容 YAML 中的数字键。
    channel_items = (settings.get("io_machine_channels") or {}).items()
    settings["io_machine_channels"] = {str(machine_id): channel for machine_id, channel in channel_items}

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
    try:
        with configuration_path.open(encoding="utf-8") as config_file:
            section_settings = yaml.safe_load(config_file) or {}
    except yaml.YAMLError as error:
        raise ValueError(f"配置文件解析失败：{configuration_path}") from error
    return (section_settings.get("logging") or {}).get("log_level")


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
                capture_start_delay_ms=1800,  # START 到拍照的延迟
                capture_stop_mode="duration",  # 按时长自动停止
                capture_window_ms=2000,  # 取流准备完成后的采集时间
                capture_target_frame_count=120,  # 按帧数停止时的目标有效帧数
                capture_timeout_ms=3000,  # 两种模式共用的采集超时，毫秒
                camera_timeout_ms=50,  # 单次取帧超时
                camera_pixel_format="Mono8",  # 相机像素格式
                camera_exposure_time_us=80.0,  # 相机曝光时间，微秒
                camera_gain=0.0,  # 相机增益
                camera_frame_rate_enabled=False,  # 相机帧率控制开关
                camera_frame_rate_fps=100.0,  # 相机目标帧率，单位 FPS
                camera_line_selector="现场线路值",  # 相机输出线路
                camera_line_mode="Strobe",  # 相机线路模式
                camera_line_source="现场信号源值",  # 相机线路信号源
                camera_strobe_enabled=True,  # 相机频闪输出使能
                frequency_interval_ms=100,  # 频率读取间隔配置
                minimum_frequency_hz=0.01,  # 最低有效频率
                maximum_frequency_hz=10000.0,  # 最高有效频率
                ocr_result_timeout_ms=30000,  # OCR 处理期限
                max_cycle_open_ms=60000,  # 周期关闭期限
                event_queue_capacity=128,  # 单机事件队列容量
                shutdown_timeout_ms=30000,  # 正常停止等待期限，毫秒
                mvs_dll_directory=None,  # SDK 动态库搜索目录
                modbus_serial_port=None,  # Modbus RTU 串口名称
                modbus_baudrate=9600,  # Modbus RTU 波特率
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
                io_machine_channels={},  # 机器编号到 DI 索引的映射
            )  # 路径转换为绝对路径，公共参数按实际配置返回
    """
    # 读取 YAML 公共参数并组装运行配置。
    config = AppConfig(**read_configuration_settings(configuration_directory))

    # 校验运行参数后返回配置对象。
    config.validate()
    return config


def validate_io_configuration(config: AppConfig, enabled_machine_ids: set[str]) -> None:
    """校验启用机器的串口与 DI 绑定，供保存和启动共同使用。

    Args:
        config: 待校验的公共运行配置。
        enabled_machine_ids: 实际启用机器编号集合。

    Returns:
        返回示例：
            None  # 串口已填写，启用机器均绑定唯一的非负整数通道
    """
    # 拒绝未填写或空白的 IO 串口。
    if not isinstance(config.modbus_serial_port, str) or not config.modbus_serial_port.strip():
        raise ConfigurationValidationError("未配置 Modbus RTU 串口。", "modbus_serial_port")

    # 为第一台缺少绑定的启用机器返回可定位字段。
    channel_mapping = config.io_machine_channels
    missing_machine_ids = enabled_machine_ids - channel_mapping.keys()
    if missing_machine_ids:
        missing_ids = sorted(missing_machine_ids)
        raise ConfigurationValidationError(
            f"启用机器未配置 DI 通道：{', '.join(missing_ids)}。",
            f"io_machine_channels.{missing_ids[0]}",
        )

    # 逐台检查启用机器的通道为非负整数且不重复。
    used_channels = set()
    for machine_id in sorted(enabled_machine_ids):
        channel = channel_mapping[machine_id]
        field = f"io_machine_channels.{machine_id}"
        if type(channel) is not int or channel < 0:
            raise ConfigurationValidationError("DI 通道必须是大于等于零的整数。", field)
        if channel in used_channels:
            raise ConfigurationValidationError("启用机器不能绑定相同的 DI 通道。", field)
        used_channels.add(channel)



