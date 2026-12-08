"""读取系统配置草稿，校验并原子保存允许编辑的字段。"""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import fields
from hashlib import sha256
from io import StringIO
import logging
import math
import os
from pathlib import Path
import tempfile
from threading import RLock

import yaml
from pydantic import ValidationError as PydanticValidationError
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError as RoundTripYamlError
from ruamel.yaml.representer import SafeRepresenter
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from src.ocr_pipeline.config import DiagnosticsConfig, OCRConfig
from src.camera.hikrobot_sdk import MVS_BINDING_RELATIVE_PATH

from src.config_util import (
    AppConfig,
    CONFIGURATION_SECTIONS,
    DEFAULT_SCHEDULED_RESCAN_CONFIG,
    DisplacementFilterConfig,
    FREQUENCY_ROI_FIELDS,
    ScheduledRescanConfig,
    prepare_configuration_settings,
    validate_default_frequency_region,
    validate_modbus_port,
)
from src.exceptions import ConfigurationValidationError, ConflictError, ValidationError
from src.logging_config import SUPPORTED_LOG_LEVELS, apply_runtime_log_level
from src.yaml_document import parse_yaml_document


logger = logging.getLogger(__name__)


# 保存范围与系统配置页面的可编辑字段一致。
EDITABLE_SECTIONS = {
    "evidence_image_format": "application",
    "capture_qualified_frame_count": "camera",
    "capture_timeout_ms": "camera",
    "mvs_development_directory": "camera",
    "diagnostics.enabled": "diagnostics",
    "diagnostics.max_cycles": "diagnostics",
    "scheduled_rescan.enabled": "scheduled_rescan",
    "scheduled_rescan.start_time": "scheduled_rescan",
    "scheduled_rescan.end_time": "scheduled_rescan",
    "camera_exposure_time_us": "camera",
    "camera_gain": "camera",
    "camera_line_selector": "camera",
    "camera_line_mode": "camera",
    "camera_line_source": "camera",
    "camera_strobe_enabled": "camera",
    "displacement_filter.min_shift_px": "camera",
    "displacement_filter.min_response": "camera",
    "modbus_serial_port": "io",
    "modbus_baudrate": "io",
    "modbus_unit_id": "io",
    "di_debounce_ms": "io",
    "template_directory": "frequency",
    "minimum_frequency_hz": "frequency",
    "maximum_frequency_hz": "frequency",
    "start_ignore_ms": "frequency",
    "close_tail_window_ms": "frequency",
    "camera_width": "frequency",
    "camera_height": "frequency",
    "camera_fps": "frequency",
    "default_roi": "frequency",
    "default_exposure": "frequency",
    "ocr_result_timeout_ms": "ocr",
    "ocr.final_text_min_confidence": "ocr",
    "ocr.worker_count": "ocr",
    "max_cycle_open_ms": "machine",
    "logging.log_level": "logging",
}
INTEGER_FIELDS = {
    "capture_qualified_frame_count",
    "capture_timeout_ms",
    "diagnostics.max_cycles",
    "modbus_baudrate",
    "modbus_unit_id",
    "di_debounce_ms",
    "start_ignore_ms",
    "close_tail_window_ms",
    "camera_width",
    "camera_height",
    "camera_fps",
    "ocr_result_timeout_ms",
    "ocr.worker_count",
    "max_cycle_open_ms",
}
BOOLEAN_FIELDS = {
    "diagnostics.enabled",
}
FINITE_NUMBER_FIELDS = {
    "ocr.final_text_min_confidence",
    "displacement_filter.min_shift_px",
    "displacement_filter.min_response",
}
TEXT_FIELDS = {"camera_line_selector", "camera_line_mode", "camera_line_source", "modbus_serial_port"}


def merge_commented_configuration_values(
    original_settings: dict,
    updated_settings: dict,
    commented_settings: dict,
) -> None:
    """将变更值写入带注释的配置树。

    Args:
        original_settings: 保存前的业务配置。
        updated_settings: 校验后的业务配置。
        commented_settings: 保留原注释和格式的配置树。

    Returns:
        None，变更值已写入配置树。
    """
    # 同步删除已清理的旧配置键。
    for name in original_settings.keys() - updated_settings.keys():
        del commented_settings[name]

    # 逐层更新映射中的配置值。
    for name, value in updated_settings.items():
        original_value = original_settings.get(name)
        if isinstance(original_value, dict) and isinstance(value, dict):
            merge_commented_configuration_values(
                original_value, value, commented_settings[name]
            )
            continue

        # 未变化的配置保留原有文本表示。
        if (
            name in original_settings
            and type(value) is type(original_value)
            and value == original_value
        ):
            continue

        # 更新频率默认 ROI 时保留原 YAML 序列的格式。
        if name == "default_roi" and isinstance(original_value, list):
            sequence = commented_settings[name]
            for index, coordinate in enumerate(value[:len(sequence)]):
                sequence[index] = coordinate
            del sequence[len(value):]
            sequence.extend(value[len(sequence):])
            continue
        commented_settings[name] = deepcopy(value)


def prepare_editable_settings(document: dict, settings: dict) -> dict:
    """补充页面字段，保留原始路径和独立段落的实际值。

    Args:
        document: 原始 YAML 文档。
        settings: 公共运行参数。

    Returns:
        页面配置副本，独立段落使用点号键。
    """
    # 频率模式只在 YAML 中设置，不加入页面的只读参数。
    settings = deepcopy(settings)
    settings.pop("frequency_mode", None)

    # 从原始段落取出 SDK 和频率模板目录的文本。
    settings["template_directory"] = str(AppConfig.__dataclass_fields__["template_directory"].default)
    for section_name in CONFIGURATION_SECTIONS:
        section = document.get(section_name) or {}
        for path_name in ("mvs_development_directory", "template_directory"):
            if path_name in section:
                settings[path_name] = section[path_name]

    # 缺省字段使用运行模块的默认值，已配置的值保持原样。
    for name in (
        "evidence_image_format",
        "capture_qualified_frame_count",
        "capture_timeout_ms",
        "di_debounce_ms",
    ):
        settings.setdefault(name, AppConfig.__dataclass_fields__[name].default)

    # 补齐频率页的缺省字段，并统一默认 ROI 的列表表示。
    for name, section_name in EDITABLE_SECTIONS.items():
        if section_name == "frequency":
            settings.setdefault(name, AppConfig.__dataclass_fields__[name].default)
    if isinstance(settings["default_roi"], tuple):
        settings["default_roi"] = list(settings["default_roi"])

    # 系统配置页只展示两个公共位移门槛。
    settings.pop("displacement_filter", None)
    raw_displacement = (document.get("camera") or {}).get("displacement_filter")
    for field_definition in fields(DisplacementFilterConfig):
        key = f"displacement_filter.{field_definition.name}"
        if key not in EDITABLE_SECTIONS:
            continue
        default_value = (
            int(field_definition.default)
            if isinstance(field_definition.default, float) and field_definition.default.is_integer()
            else field_definition.default
        )
        if isinstance(raw_displacement, dict):
            settings[key] = raw_displacement.get(field_definition.name, default_value)
        else:
            settings[key] = default_value

    # 读取诊断和 OCR 段落中允许页面编辑的字段。
    for section_name, model in (("diagnostics", DiagnosticsConfig), ("ocr", OCRConfig)):
        section = document.get(section_name) or {}
        for name, definition in model.model_fields.items():
            key = f"{section_name}.{name}"
            if key in EDITABLE_SECTIONS:
                settings[key] = section.get(name, None if definition.is_required() else definition.default)

    # 损坏的定时配置用停用默认值展示，便于从页面重新保存合法值。
    try:
        schedule = ScheduledRescanConfig.model_validate(document.get("scheduled_rescan", {}))
    except PydanticValidationError:
        schedule = DEFAULT_SCHEDULED_RESCAN_CONFIG
    for name, value in schedule.model_dump().items():
        settings[f"scheduled_rescan.{name}"] = value

    # 读取日志级别，并将合法级别名统一为大写展示。
    logging_section = document.get("logging") or {}
    raw_log_level = logging_section.get("log_level", "INFO")
    if isinstance(raw_log_level, str) and raw_log_level.strip().upper() in SUPPORTED_LOG_LEVELS:
        settings["logging.log_level"] = raw_log_level.strip().upper()
    else:
        settings["logging.log_level"] = raw_log_level
    return settings


class ConfigurationService:
    """保存最近读取的 YAML 内容，并校验和写入页面允许修改的配置。"""

    def __init__(self, configuration_directory: Path) -> None:
        """保存配置路径，准备记录最近一次读取的内容。

        Args:
            configuration_directory: 包含 config.yaml 的配置目录。

        Returns:
            返回示例：
                None  # 尚未读取或修改配置文件
        """
        # 建立实例锁并定位配置文件。
        self._lock = RLock()
        self.configuration_directory = configuration_directory.resolve()
        self.configuration_path = self.configuration_directory / "config.yaml"

        # 保存最近一次成功读取或写入的配置内容。
        self.source_bytes: bytes | None = None
        self.document = {}
        self.settings = {}
        self.restart_required = False

    def read_configuration(self) -> dict:
        """读取原始配置供页面修改，暂不执行启动前的配置校验。

        Args:
            无外部参数。

        Returns:
            返回示例：
                {
                    "settings": {  # 与基线隔离的配置副本
                        "camera_gain": None,  # 原始相机增益
                        "database_path": Path("/config/data.sqlite3"),  # 只读展示路径
                    },
                    "revision": "SHA-256 摘要",  # 原始文件字节的版本
                }
        """
        with self._lock:
            # 读取并解析配置文件，失败时保留上次成功读取的内容。
            try:
                source_bytes = self.configuration_path.read_bytes()
                document = parse_yaml_document(source_bytes, self.configuration_path)
                settings = prepare_configuration_settings(document, self.configuration_directory)
                settings = prepare_editable_settings(document, settings)
            except FileNotFoundError as error:
                raise ValidationError("未找到配置文件，请检查配置目录后重新读取。") from error
            except (OSError, UnicodeError) as error:
                raise ValidationError(f"无法读取配置文件，请检查文件和访问权限。\n{error}") from error
            except (ValueError, TypeError, KeyError, AttributeError) as error:
                raise ValidationError(f"配置文件格式或字段结构异常，请检查后重新读取。\n{error}") from error

            # 保存原始配置，并返回独立的页面数据副本。
            self.source_bytes = source_bytes
            self.document = document
            self.settings = settings
            return {
                "settings": deepcopy(settings),
                "revision": sha256(source_bytes).hexdigest(),
                "restart_required": self.restart_required,
            }

    def prepare_configuration(self, draft: dict, machines: list[dict]) -> tuple[dict, dict]:
        """合并允许编辑的草稿，并复用运行配置和启用机器校验。

        Args:
            draft: 页面提交的配置草稿。
            machines: 机器服务返回的全部有效机器记录。

        Returns:
            返回示例：
                (
                    {  # 保留原段落和值的待写文档
                        "camera": {  # 相机段落
                            "camera_gain": None,  # 沿用相机增益
                        },
                    },
                    {  # 校验后的展示参数
                        "camera_gain": None,  # 沿用相机增益
                    },
                )
        """
        # 只有读取成功后才允许提交草稿。
        if self.source_bytes is None:
            raise ValidationError("请先读取配置后再保存。")
        if not isinstance(draft, dict):
            raise ValidationError("配置草稿必须是字段字典。")
        document = deepcopy(self.document)

        # 清理旧通道映射，兼容原来从不同段落读取绑定的配置文件。
        for section_name in CONFIGURATION_SECTIONS:
            section = document.get(section_name)
            if isinstance(section, dict):
                section.pop("io_machine_channels", None)

        # 保存时清理现场 YAML 中的旧位移开关。
        displacement_section = (document.get("camera") or {}).get("displacement_filter")
        if isinstance(displacement_section, dict):
            displacement_section.pop("enabled", None)

        # 拒绝伪造的只读或未知字段修改，不将展示用绝对路径写回。
        for name, value in draft.items():
            if name in EDITABLE_SECTIONS or name == "io_machine_channels":
                continue
            if (
                name not in self.settings
                or type(value) is not type(self.settings[name])
                or value != self.settings[name]
            ):
                raise ValidationError(f"{name} 为只读配置，不能在本页修改。", field=name)

        # 逐项检查输入类型，整数参数不接受布尔值或小数。
        for name, section_name in EDITABLE_SECTIONS.items():
            if name not in draft or section_name == "scheduled_rescan":
                continue
            value = draft[name]
            if name in INTEGER_FIELDS and type(value) is not int:
                raise ValidationError(f"{name} 必须是整数。", field=name)
            if name in TEXT_FIELDS and value is not None and not isinstance(value, str):
                raise ValidationError(f"{name} 必须是文本或 null。", field=name)
            if name == "camera_strobe_enabled" and value is not None and type(value) is not bool:
                raise ValidationError("频闪输出必须是开启、关闭或沿用设备。", field=name)
            if name in BOOLEAN_FIELDS and type(value) is not bool:
                raise ValidationError(f"{name} 必须是布尔值。", field=name)
            if name in FINITE_NUMBER_FIELDS and (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
            ):
                raise ValidationError(f"{name} 必须是有限数值。", field=name)

            # 校验日志级别并统一转换为大写。
            if name == "logging.log_level":
                if not isinstance(value, str) or value.strip().upper() not in SUPPORTED_LOG_LEVELS:
                    raise ValidationError("日志级别必须是 DEBUG、INFO、WARNING、ERROR 或 CRITICAL。", field=name)
                value = value.strip().upper()

            # 检查 SDK 路径文本。
            if name == "mvs_development_directory":
                if not isinstance(value, str) or not value.strip():
                    raise ValidationError("相机 SDK 路径必须是非空文本。", field=name)
                if any(ord(character) < 32 for character in value):
                    raise ValidationError("相机 SDK 路径不能包含控制字符。", field=name)

            # 校验频率模板目录文本，保留用户填写的相对路径。
            if name == "template_directory":
                if not isinstance(value, str) or not value.strip():
                    raise ValidationError("频率模板目录必须是非空文本。", field=name)
                if any(ord(character) < 32 for character in value):
                    raise ValidationError("频率模板目录不能包含控制字符。", field=name)

            # 先校验默认 ROI 元素的实际类型，再比较或保存四个坐标。
            if name == "default_roi":
                try:
                    value = list(validate_default_frequency_region(value))
                except ConfigurationValidationError as error:
                    raise ValidationError(str(error), field=error.field) from error

            # 未修改的字段不写回，保留缺省配置和原有路径。
            baseline_value = self.settings.get(name)
            if type(value) is type(baseline_value) and value == baseline_value:
                continue

            # SDK 路径变更时检查官方绑定文件。
            if name == "mvs_development_directory":
                development_directory = (self.configuration_directory / value).resolve()
                binding_path = development_directory / MVS_BINDING_RELATIVE_PATH
                if not binding_path.is_file():
                    raise ValidationError(f"未找到官方 Python 绑定文件：{binding_path}", field=name)

            # 将相机位移去重参数写回 camera.displacement_filter 子映射。
            if name.startswith("displacement_filter."):
                camera_section = deepcopy(document.get("camera") or {})
                raw_displacement = camera_section.get("displacement_filter")
                displacement_section = deepcopy(raw_displacement) if isinstance(raw_displacement, dict) else {}
                displacement_section[name.split(".", 1)[1]] = deepcopy(value)
                camera_section["displacement_filter"] = displacement_section
                document["camera"] = camera_section
                continue

            # 将独立段落的字段写回对应 YAML 段落。
            if "." in name:
                document[section_name] = deepcopy(document.get(section_name) or {})
                document[section_name][name.split(".", 1)[1]] = deepcopy(value)
                continue

            # 保留原字段所属段落，未配置的新字段才使用固定业务段落。
            target_section = next(
                (section for section in CONFIGURATION_SECTIONS
                 if name in (document.get(section) or {})),
                section_name,
            )
            document[target_section] = deepcopy(document.get(target_section) or {})
            document[target_section][name] = deepcopy(value)

        # 独立校验定时段，完整草稿可修复现场文件中的错误结构和值。
        schedule_draft = {
            name: draft[key] for name in ScheduledRescanConfig.model_fields
            if (key := f"scheduled_rescan.{name}") in draft
        }
        if schedule_draft:
            original_section = document.get("scheduled_rescan", {})
            try:
                original_schedule = ScheduledRescanConfig.model_validate(original_section)
            except PydanticValidationError:
                original_schedule = None
                original_section = {}

            updated_section = original_section | schedule_draft
            try:
                updated_schedule = ScheduledRescanConfig.model_validate(updated_section)
            except PydanticValidationError as error:
                detail = error.errors()[0]
                field_name = detail["loc"][0]
                if detail["type"] == "equal_rescan_times":
                    message = detail["msg"]
                elif field_name == "enabled":
                    message = "定时离线重扫开关必须是布尔值。"
                else:
                    label = "开始时间" if field_name == "start_time" else "最晚停止时间"
                    message = f"{label}须为 00:00～23:59 的 HH:MM 格式。"
                raise ValidationError(message, field=f"scheduled_rescan.{field_name}") from error
            if updated_schedule != original_schedule:
                document["scheduled_rescan"] = updated_section

        # 校验系统页面允许编辑的诊断和 OCR 段落。
        section_models = (("diagnostics", DiagnosticsConfig), ("ocr", OCRConfig))
        for section_name, model in section_models:
            try:
                model.model_validate(document.get(section_name) or {})
            except PydanticValidationError as error:
                detail = error.errors()[0]
                field_name = str(detail["loc"][0]) if detail["loc"] else "w"
                raise ValidationError(
                    f"{section_name} 配置校验失败：{detail['msg']}",
                    field=f"{section_name}.{field_name}",
                ) from error

            except ValueError as error:
                raise ValidationError(str(error), field=f"{section_name}.enabled") from error

        # 校验日志段落中已配置的日志级别。
        logging_section = document.get("logging") or {}
        if "log_level" in logging_section:
            configured_level = logging_section["log_level"]
            if not isinstance(configured_level, str) or configured_level.strip().upper() not in SUPPORTED_LOG_LEVELS:
                raise ValidationError(
                    "日志级别必须是 DEBUG、INFO、WARNING、ERROR 或 CRITICAL。",
                    field="logging.log_level",
                )

        # 校验合并后的完整运行配置。
        try:
            settings = prepare_configuration_settings(document, self.configuration_directory)
            known_fields = {field.name for field in fields(AppConfig)}
            unknown_fields = [name for name in settings if name not in known_fields]
            if unknown_fields:
                names = "、".join(str(name) for name in unknown_fields)
                raise ValidationError(f"配置文件包含未识别字段：{names}。请检查配置文件。", field=str(unknown_fields[0]))
            configuration = AppConfig(**settings)
            configuration.validate()

            validate_modbus_port(configuration.modbus_serial_port)

            # 校验启用机器的频率 ROI 不超出新的画面尺寸。
            for machine in machines:
                if not machine["enabled"] or not all(field_name in machine for field_name in FREQUENCY_ROI_FIELDS):
                    continue
                machine_label = machine.get("machine_name") or f"机器 {machine['id']}"
                if machine["frequency_roi_x"] + machine["frequency_roi_width"] > configuration.camera_width:
                    raise ConfigurationValidationError(
                        f"机器 {machine_label} 的频率 ROI 超出画面宽度，请先在机器管理调整 ROI。",
                        "camera_width",
                    )
                if machine["frequency_roi_y"] + machine["frequency_roi_height"] > configuration.camera_height:
                    raise ConfigurationValidationError(
                        f"机器 {machine_label} 的频率 ROI 超出画面高度，请先在机器管理调整 ROI。",
                        "camera_height",
                    )
        except ConfigurationValidationError as error:
            raise ValidationError(str(error), field=error.field) from error
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            message = str(error)
            field = next((field.name for field in fields(AppConfig) if field.name in message), None)
            if "频率范围" in message:
                field = "minimum_frequency_hz"
            elif "displacement_filter" in message:
                field = next(
                    (
                        key
                        for key in EDITABLE_SECTIONS
                        if key.startswith("displacement_filter.") and key in message
                    ),
                    None,
                )
                if field is None:
                    message = f"请检查 config.yaml 中的 camera.displacement_filter。{message}"
            raise ValidationError(f"配置校验失败：{message}", field=field) from error
        return (
            document,
            prepare_editable_settings(document, settings),
        )

    def save_configuration(self, draft: dict, machine_reader: Callable[[], dict], *, expected_revision: str) -> dict:
        """校验草稿并原子替换配置文件，成功后更新最近保存的内容。

        Args:
            draft: 当前页面草稿。
            machine_reader: 同步查询当前机器记录的函数。
            expected_revision: 客户端读取或保存时取得的文件版本。

        Returns:
            返回示例：
                {
                    "settings": {  # 与基线隔离的配置副本
                        "camera_gain": 1.5,  # 已保存的新基线值
                        "database_path": Path("/config/data.sqlite3"),  # 只读展示路径
                    },
                    "revision": "SHA-256 摘要",  # 已保存文件字节的版本
                    "restart_required": False,  # 当前服务实例是否仍要求重启软件
                }
        """
        with self._lock:
            # 读取当前机器列表。
            machines = machine_reader()["machines"]

            # 核对客户端版本与当前文件的原始字节摘要。
            try:
                current_bytes = self.configuration_path.read_bytes()
            except OSError as error:
                raise ValidationError("无法读取配置版本，请检查配置文件和访问权限后重新读取。", field="revision") from error
            if sha256(current_bytes).hexdigest() != expected_revision:
                raise ConflictError("配置已被其他窗口修改，请重新读取后再保存。", field="revision")

            # 先完成校验，保留未知段落、未展示字段和原始相对路径。
            document, settings = self.prepare_configuration(draft, machines)

            # 检查本次保存是否修改 SDK 路径或日志级别。
            sdk_path_changed = (
                settings["mvs_development_directory"]
                != self.settings["mvs_development_directory"]
            )
            log_level_changed = (
                settings["logging.log_level"]
                != self.settings.get("logging.log_level")
            )
            temporary_path = None
            try:
                if self.configuration_path.read_bytes() != self.source_bytes:
                    raise ConflictError(
                        "配置文件已被外部修改，草稿已保留；请重新读取并核对后再保存。"
                    )

                # 比较序列化内容，保留整数与小数类型变化；内容相同则跳过写入。
                content = yaml.safe_dump(document, allow_unicode=True, sort_keys=False).encode("utf-8")
                baseline_content = yaml.safe_dump(self.document, allow_unicode=True, sort_keys=False).encode("utf-8")
                if content == baseline_content:
                    return {
                        "settings": deepcopy(self.settings),
                        "revision": sha256(self.source_bytes).hexdigest(),
                        "restart_required": self.restart_required,
                    }

                # 保留配置中的引号和显式 null。
                yaml_formatter = YAML()
                yaml_formatter.preserve_quotes = True
                yaml_formatter.representer.add_representer(
                    type(None), SafeRepresenter.represent_none
                )

                # 按原换行格式更新配置树中的数值，保留注释和空行。
                source_text = self.source_bytes.decode("utf-8")
                line_ending = "\r\n" if "\r\n" in source_text else "\n"
                yaml_formatter.line_break = line_ending
                commented_document = yaml_formatter.load(
                    source_text.replace("\r\n", "\n")
                )
                merge_commented_configuration_values(
                    self.document, document, commented_document
                )

                # 新写入的时刻保留双引号，避免 YAML 1.1 读回为六十进制整数。
                original_schedule = self.document.get("scheduled_rescan", {})
                saved_schedule = document.get("scheduled_rescan")
                if isinstance(saved_schedule, dict) and saved_schedule != original_schedule:
                    commented_schedule = commented_document["scheduled_rescan"]
                    for time_field in ("start_time", "end_time"):
                        value = saved_schedule[time_field]
                        if not isinstance(original_schedule, dict) or value != original_schedule.get(time_field):
                            commented_schedule[time_field] = DoubleQuotedScalarString(value)

                    # 旧版时间键由开始时间接替，保留原时间行的注释。
                    if isinstance(original_schedule, dict) and "time" in original_schedule:
                        comments = commented_schedule.ca.items
                        if "time" in comments and "start_time" not in comments:
                            comments["start_time"] = comments.pop("time")

                # 将带注释的配置树输出为待保存内容。
                content_buffer = StringIO()
                yaml_formatter.dump(commented_document, content_buffer)

                # 统一输出文本和注释中的换行格式。
                output_text = content_buffer.getvalue().replace("\r\n", "\n")
                content = output_text.replace("\n", line_ending).encode("utf-8")

                # 在同目录写完临时文件并关闭句柄，兼容 Windows 替换。
                with tempfile.NamedTemporaryFile(
                    dir=self.configuration_directory,
                    prefix=".config-",
                    suffix=".tmp",
                    mode="wb",
                    delete=False,
                ) as temporary_file:
                    temporary_path = Path(temporary_file.name)
                    temporary_file.write(content)
                    temporary_file.flush()
                    os.fsync(temporary_file.fileno())

                # 替换前再次检查外部修改，失败时原文件保持不变。
                if self.configuration_path.read_bytes() != self.source_bytes:
                    raise ConflictError(
                        "配置文件已被外部修改，草稿已保留；请重新读取并核对后再保存。"
                    )
                os.replace(temporary_path, self.configuration_path)
                temporary_path = None
            except (OSError, UnicodeError, yaml.YAMLError, RoundTripYamlError) as error:
                raise ValidationError(f"配置保存失败，草稿已保留。请检查磁盘空间和文件权限。\n{error}") from error
            finally:
                # 清理保存失败后留下的临时文件。
                if temporary_path is not None:
                    try:
                        temporary_path.unlink(missing_ok=True)
                    except OSError:
                        logger.warning("临时配置文件清理失败：%s", temporary_path, exc_info=True)

            # 文件替换成功后更新最近保存的配置内容。
            self.source_bytes = content
            self.document = document
            self.settings = settings
            self.restart_required = self.restart_required or sdk_path_changed
            if log_level_changed:
                apply_runtime_log_level(settings["logging.log_level"])
            return {
                "settings": deepcopy(settings),
                "revision": sha256(content).hexdigest(),
                "restart_required": self.restart_required,
            }
