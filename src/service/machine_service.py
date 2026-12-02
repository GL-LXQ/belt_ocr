"""处理机器查询、配置校验及保存。"""

from dataclasses import replace
from pathlib import Path

from pydantic import ValidationError as PydanticValidationError

from src.capture_fps import validate_capture_fps
from src.config_util import (
    AppConfig,
    DEFAULT_COLD_START_DURATION_MS,
    DEFAULT_COLD_START_INTERVAL_MS,
    FREQUENCY_ROI_FIELDS,
    MOTION_BAND_FIELDS,
    MachineConfig,
    load_default_camera_region,
    load_default_motion_band,
    load_frequency_camera_defaults,
    validate_frequency_exposure,
    validate_frequency_region,
    validate_motion_band,
)
from src.exceptions import (
    ConfigurationValidationError,
    ConflictError,
    MachineServiceError,
    NotFoundError,
    ValidationError,
)
from src.ocr_pipeline.config import ROIConfig
from src.repo.machine_repo import MachineRepo


_DUPLICATE_FIELD_MESSAGES = {
    "machine_name": "机器名称已存在，请修改。",
    "camera_serial": "皮带相机序列号已被其他机器使用。",
    "frequency_meter_serial": "频率相机已被其他机器使用。",
    "di_channel": "DI 通道已被其他机器使用。",
}


class MachineService:
    """处理机器新增、修改、删除与列表读取。"""

    def __init__(self, machine_repo: MachineRepo, configuration_directory: Path | None = None):
        """保存机器数据访问对象。

        Args:
            machine_repo: 负责机器表读写的 Repo。
            configuration_directory: 新建机器默认区域所在的当前配置目录。

        Returns:
            返回示例：
                None  # 完成机器业务服务初始化
        """
        self.machine_repo = machine_repo
        self.configuration_directory = (
            configuration_directory or Path(__file__).resolve().parents[2] / "config"
        ).resolve()

    def get_machine_defaults(self) -> dict[str, int | float]:
        """读取新建机器的采集默认值。

        Args:
            无外部参数。

        Returns:
            皮带相机区域、位移条带、冷启动参数、频率相机 ROI 和手动曝光的默认值。
        """
        # 读取两台相机的新建默认值。
        camera_region = self.read_default_camera_region()
        _, frequency_region, frequency_exposure = self.read_frequency_camera_defaults()

        # 返回新建机器表单使用的相机字段。
        return {
            "roi_x": camera_region[0],
            "roi_y": camera_region[1],
            "roi_width": camera_region[2],
            "roi_height": camera_region[3],
            **dict(zip(MOTION_BAND_FIELDS, self.read_default_motion_band())),
            "cold_start_duration_ms": DEFAULT_COLD_START_DURATION_MS,
            "cold_start_interval_ms": DEFAULT_COLD_START_INTERVAL_MS,
            **dict(zip(FREQUENCY_ROI_FIELDS, frequency_region)),
            "frequency_exposure": frequency_exposure,
        }

    def read_default_camera_region(self) -> tuple[int, int, int, int]:
        """从当前配置读取海康相机的默认区域。"""
        try:
            return load_default_camera_region(self.configuration_directory)
        except OSError as error:
            raise ValidationError("无法读取新建机器默认 ROI，请检查配置文件及访问权限。") from error
        except (ValueError, TypeError, AttributeError) as error:
            raise ValidationError(f"新建机器默认 ROI 配置无效：{error}") from error

    def read_default_motion_band(self) -> tuple[int, int]:
        """从当前配置读取新建机器的默认位移条带。"""
        try:
            return load_default_motion_band(self.configuration_directory)
        except (OSError, ValueError) as error:
            raise ValidationError(f"新建机器默认位移条带配置无效：{error}") from error

    def read_frequency_camera_defaults(self) -> tuple[tuple[int, int], tuple[int, int, int, int], float]:
        """从当前配置读取频率相机的画面尺寸和默认设置。"""
        try:
            return load_frequency_camera_defaults(self.configuration_directory)
        except ConfigurationValidationError as error:
            raise ValidationError(str(error), field=error.field) from error
        except (OSError, ValueError, TypeError, AttributeError) as error:
            raise ValidationError(f"无法读取频率相机默认配置：{error}") from error

    @staticmethod
    def prepare_machine_roi(roi_settings: dict) -> tuple[int, int, int, int]:
        """校验完整的单机区域，不连接现场相机。

        Args:
            roi_settings: 本次提交的四个机器区域字段。

        Returns:
            可写入数据库的 X、Y、宽、高；非法输入携带错误字段。
        """
        # 缺少任一项或提交空值时拒绝保存。
        field_names = {
            "x": "roi_x",
            "y": "roi_y",
            "w": "roi_width",
            "h": "roi_height",
        }
        settings = {name: roi_settings.get(field) for name, field in field_names.items()}
        try:
            region = ROIConfig.model_validate(settings)
        except PydanticValidationError as error:
            detail = error.errors()[0]
            field = field_names[str(detail["loc"][0])]
            raise ValidationError(f"皮带相机 ROI 无效：{detail['msg']}", field=field) from error

        # 返回原始整数坐标，硬件限制在相机连接时校验。
        return region.get_camera_region()

    @staticmethod
    def prepare_machine_fields(
        machine_name: str,
        camera_serial: str,
        frequency_meter_serial: str,
    ) -> tuple[str, str, str]:
        """清理机器必填字段并按固定顺序检查空值。

        Args:
            machine_name: 提交的机器名称。
            camera_serial: 提交的相机序列号。
            frequency_meter_serial: 提交的频率相机标识。

        Returns:
            (
                "皮带机",  # 清理后的机器名称
                "CAM001",  # 清理后的相机序列号
                "FREQ001",  # 清理后的频率相机标识
            )
        """
        # 清理三个必填字段的首尾空白。
        machine_name = machine_name.strip()
        camera_serial = camera_serial.strip()
        frequency_meter_serial = frequency_meter_serial.strip()

        # 按名称、皮带相机、频率相机顺序定位第一个空字段。
        for field_name, field_value, field_title in (
            ("machine_name", machine_name, "机器名称"),
            ("camera_serial", camera_serial, "皮带相机序列号"),
            ("frequency_meter_serial", frequency_meter_serial, "频率相机"),
        ):
            if not field_value:
                raise ValidationError(f"请填写{field_title}。", field=field_name)

        return (
            machine_name,
            camera_serial,
            frequency_meter_serial,
        )

    def create_machine(
        self,
        machine_name: str,
        camera_serial: str,
        frequency_meter_serial: str,
        enabled: bool = True,
        remark: str | None = None,
        *,
        di_channel: int,
        roi_settings: dict | None = None,
        motion_settings: dict | None = None,
        capture_fps: float | None = None,
        cold_start_duration_ms: int = DEFAULT_COLD_START_DURATION_MS,
        cold_start_interval_ms: int = DEFAULT_COLD_START_INTERVAL_MS,
        frequency_settings: dict[str, int | float | None] | None = None,
    ) -> dict[str, int]:
        """新增机器并返回业务数据，重复字段或数据库故障抛出异常。

        Args:
            machine_name: 提交的必填机器名称。
            camera_serial: 提交的必填相机序列号。
            frequency_meter_serial: 提交的必填频率相机标识。
            enabled: 是否启用，默认启用。
            remark: 机器备注，无备注时为 None。
            di_channel: 已校验的本机 DI 通道。
            roi_settings: 完整区域；省略时读取当前 YAML 默认值。
            motion_settings: 提交的条带行号，缺省行号取自当前 YAML。
            capture_fps: 单机固定帧率；省略时保持未配置状态。
            cold_start_duration_ms: 已校验的冷启动时间窗，毫秒。
            cold_start_interval_ms: 已校验的冷启动抽帧间隔，毫秒。
            frequency_settings: 频率相机 ROI 和曝光的提交值；缺省字段使用当前默认值。

        Returns:
            返回示例：
                {
                    "machine_id": 1,  # 已创建的机器编号
                }
        """
        # 整理并检查新增机器的必填字段。
        machine_name, camera_serial, frequency_meter_serial = self.prepare_machine_fields(
            machine_name,
            camera_serial,
            frequency_meter_serial,
        )

        # 新建机器显式保存当前默认值或完整提交的区域。
        camera_region = (
            self.read_default_camera_region() if roi_settings is None else self.prepare_machine_roi(roi_settings)
        )

        # 用当前 YAML 默认值补齐未提交的条带行号。
        motion_options = motion_settings or {}
        if any(name not in motion_options for name in MOTION_BAND_FIELDS):
            motion_options = dict(zip(MOTION_BAND_FIELDS, self.read_default_motion_band())) | motion_options

        # 按本机采集区域校验新条带。
        try:
            motion_band = validate_motion_band(
                motion_options["motion_roi_top"],
                motion_options["motion_roi_bottom"],
                camera_region[1],
                camera_region[3],
            )
        except ConfigurationValidationError as error:
            raise ValidationError(str(error), field=error.field) from error

        # 在写入机器前校验固定帧率。
        normalized_fps = None if capture_fps is None else self.prepare_capture_fps(capture_fps)

        # 用当前 YAML 默认值补齐新机台未提交的频率相机字段。
        camera_size, default_region, default_exposure = self.read_frequency_camera_defaults()
        frequency_options = dict(zip(FREQUENCY_ROI_FIELDS, default_region))
        frequency_options["frequency_exposure"] = default_exposure
        frequency_options.update(frequency_settings or {})

        # 校验将要保存的频率相机 ROI 与曝光。
        try:
            frequency_region = validate_frequency_region(frequency_options, camera_size, set(frequency_settings or {}))
            frequency_exposure = validate_frequency_exposure(frequency_options["frequency_exposure"])
        except ConfigurationValidationError as error:
            raise ValidationError(str(error), field=error.field) from error

        # 检查表单中的重复字段。
        duplicate_field = self.machine_repo.find_duplicate_field(
            machine_name, camera_serial, frequency_meter_serial, di_channel=di_channel,
        )
        if duplicate_field:
            raise ConflictError(_DUPLICATE_FIELD_MESSAGES[duplicate_field], field=duplicate_field)

        # 写入机器配置并取得编号。
        machine_id = self.machine_repo.insert(
            machine_name,
            camera_serial,
            frequency_meter_serial,
            enabled,
            remark,
            di_channel=di_channel,
            camera_region=camera_region,
            motion_band=motion_band,
            capture_fps=normalized_fps,
            cold_start_duration_ms=cold_start_duration_ms,
            cold_start_interval_ms=cold_start_interval_ms,
            frequency_region=frequency_region,
            frequency_exposure=frequency_exposure,
        )

        # 返回已创建机器的业务数据。
        return {
            "machine_id": machine_id,
        }

    def update_machine(
        self,
        machine_id: int,
        machine_name: str,
        camera_serial: str,
        frequency_meter_serial: str,
        enabled: bool = True,
        remark: str | None = None,
        *,
        di_channel: int | None = None,
        roi_settings: dict | None = None,
        motion_settings: dict | None = None,
        capture_fps: float | None = None,
        cold_start_duration_ms: int | None = None,
        cold_start_interval_ms: int | None = None,
        frequency_settings: dict[str, int | float | None] | None = None,
    ) -> dict[str, int]:
        """修改机器并返回业务数据，重复字段或数据库故障抛出异常。

        Args:
            machine_id: 要修改的机器编号。
            machine_name: 提交的必填机器名称。
            camera_serial: 提交的必填相机序列号。
            frequency_meter_serial: 提交的必填频率相机标识。
            enabled: 是否启用。
            remark: 机器备注，无备注时为 None。
            di_channel: 已提交的 DI 通道，省略时保留原值。
            roi_settings: 完整区域；省略时保留该机器已有值。
            motion_settings: 本次提交的条带行号；省略时保留数据库中的条带。
            capture_fps: 单机固定帧率；省略时保留该机器已有值。
            cold_start_duration_ms: 已校验的冷启动时间窗；未提交时保留原值。
            cold_start_interval_ms: 已校验的冷启动抽帧间隔；未提交时保留原值。
            frequency_settings: 要更新的频率相机字段；未提交的字段保持原值。

        Returns:
            返回示例：
                {
                    "machine_id": 1,  # 已更新的机器编号
                }
        """
        # 整理并检查修改机器的必填字段。
        machine_name, camera_serial, frequency_meter_serial = self.prepare_machine_fields(
            machine_name,
            camera_serial,
            frequency_meter_serial,
        )

        # 修改其他字段时不从 YAML 回填已有机器区域。
        camera_region = None if roi_settings is None else self.prepare_machine_roi(roi_settings)

        # 在更新任何机器字段前校验固定帧率。
        normalized_fps = None if capture_fps is None else self.prepare_capture_fps(capture_fps)

        # 用同一份数据库原值校验两台相机的区域更新。
        motion_band, frequency_updates = self.prepare_camera_updates(
            machine_id,
            camera_region,
            motion_settings or {},
            frequency_settings or {},
            enabled=enabled,
        )

        # 检查其他机器是否使用相同字段值。
        duplicate_field = self.machine_repo.find_duplicate_field(
            machine_name,
            camera_serial,
            frequency_meter_serial,
            exclude_id=machine_id,
            di_channel=di_channel,
        )
        if duplicate_field:
            raise ConflictError(_DUPLICATE_FIELD_MESSAGES[duplicate_field], field=duplicate_field)

        # 更新现有机器配置。
        changed_rows = self.machine_repo.update(
            machine_id,
            machine_name,
            camera_serial,
            frequency_meter_serial,
            enabled,
            remark,
            di_channel=di_channel,
            camera_region=camera_region,
            motion_band=motion_band,
            capture_fps=normalized_fps,
            cold_start_duration_ms=cold_start_duration_ms,
            cold_start_interval_ms=cold_start_interval_ms,
            frequency_settings=frequency_updates,
        )

        # 确认已写入对应的机器。
        if not changed_rows:
            raise NotFoundError("机器不存在或已删除。")

        # 返回已更新机器的业务数据。
        return {
            "machine_id": machine_id,
        }

    def update_frequency_roi_by_binding(
        self,
        binding: str,
        region: tuple[int, int, int, int],
    ) -> dict:
        """校验频率 ROI 并仅写入当前绑定机台。

        Args:
            binding: 频率相机固定绑定标识。
            region: 页面框选的 (X, Y, 宽, 高) 像素区域。

        Returns:
            已更新的 machine_id、machine_name 与 roi 列表。
        """
        # 按系统配置的频率画面尺寸校验边界，避免越界或无效坐标入库。
        camera_size, *_ = self.read_frequency_camera_defaults()
        region_map = dict(zip(FREQUENCY_ROI_FIELDS, region))
        try:
            validate_frequency_region(region_map, camera_size, set(FREQUENCY_ROI_FIELDS))
        except ConfigurationValidationError as error:
            raise ValidationError(str(error), field=error.field) from error

        updated = self.machine_repo.update_frequency_roi_by_binding(binding, region)
        if updated is None:
            raise NotFoundError("当前摄像头未绑定有效机台，请刷新设备列表。")
        return {
            **updated,
            "roi": list(region),
        }

    def update_frequency_exposure_by_binding(
        self,
        binding: str,
        exposure: float,
    ) -> dict:
        """校验频率手动曝光并仅写入当前绑定机台。

        Args:
            binding: 频率相机固定绑定标识。
            exposure: 页面提交的整数曝光档位。

        Returns:
            已更新的 machine_id、machine_name 与 exposure。
        """
        try:
            validated = validate_frequency_exposure(exposure)
        except ConfigurationValidationError as error:
            raise ValidationError(str(error), field=error.field) from error

        updated = self.machine_repo.update_frequency_exposure_by_binding(binding, validated)
        if updated is None:
            raise NotFoundError("当前摄像头未绑定有效机台，请刷新设备列表。")
        return {
            **updated,
            "exposure": int(validated),
        }

    def update_belt_capture_by_serial(
        self,
        serial: str,
        roi: tuple[int, int, int, int],
        motion_band: tuple[int, int],
        capture_fps: float | None,
        *,
        replace_roi: bool,
    ) -> dict:
        """保存调试会话已按硬件校验的单机采集设置。

        Args:
            serial: 当前预览相机的序列号。
            roi: 画布或硬件预览的有效 ROI。
            motion_band: 位移条带的两个绝对行号。
            capture_fps: 已由硬件确认的目标帧率，或 None。
            replace_roi: 是否写入 ROI 和位移条带。

        Returns:
            当前机台绑定、ROI、条带和固定帧率。
        """
        try:
            motion_band = validate_motion_band(*motion_band, roi[1], roi[3])
        except ConfigurationValidationError as error:
            raise ValidationError(str(error), field=error.field) from error
        if capture_fps is not None:
            capture_fps = self.prepare_capture_fps(capture_fps)

        updated = self.machine_repo.update_belt_capture_by_serial(
            serial, roi, motion_band, capture_fps, replace_roi=replace_roi,
        )
        if updated is None:
            raise NotFoundError("当前皮带相机未绑定有效机台，请刷新设备列表。")
        if tuple(updated["roi"]) != roi:
            raise ConflictError("当前实测 ROI 与机台已存 ROI 不同，请确认同步写入 ROI 与位移条带。")
        return updated


    def prepare_camera_updates(
        self,
        machine_id: int,
        camera_region: tuple[int, int, int, int] | None,
        motion_settings: dict,
        frequency_settings: dict,
        *,
        enabled: bool,
    ) -> tuple[tuple[int, int] | None, dict]:
        """结合本机已有区域，校验要更新的位移条带和频率相机设置。

        Args:
            machine_id: 要修改的机器编号。
            camera_region: 已校验的皮带相机 ROI，省略时保留原区域。
            motion_settings: 本次提交的条带行号。
            frequency_settings: 本次提交的频率相机字段。
            enabled: 保存后是否启用机台。

        Returns:
            要写入的条带及频率相机字段。仅修改 ROI 时也校验现有条带。
        """
        # 启用机台时也要读取并校验未随请求提交的频率 ROI。
        frequency_updates = {
            name: frequency_settings[name] for name in FREQUENCY_ROI_FIELDS if name in frequency_settings
        }
        frequency_roi_check_required = enabled or bool(frequency_updates)
        if camera_region is not None or motion_settings or frequency_roi_check_required:
            saved = self.machine_repo.get_camera_regions(machine_id)
            if saved is None:
                raise NotFoundError("机器不存在或已删除。")

        # 按新的采集范围校验条带，省略的行号沿用本机原值。
        motion_band = None
        try:
            if camera_region is not None or motion_settings:
                region = saved | motion_settings
                roi_y = camera_region[1] if camera_region is not None else saved["roi_y"]
                roi_height = camera_region[3] if camera_region is not None else saved["roi_height"]
                motion_band = validate_motion_band(
                    region["motion_roi_top"],
                    region["motion_roi_bottom"],
                    roi_y,
                    roi_height,
                )

            # 按当前频率画面尺寸校验将要生效的 ROI。
            if frequency_roi_check_required:
                camera_size, *_ = self.read_frequency_camera_defaults()
                submitted_fields = set(frequency_updates) if frequency_updates else None
                validate_frequency_region(saved | frequency_updates, camera_size, submitted_fields)

            # 校验本次提交的手动曝光。
            if "frequency_exposure" in frequency_settings:
                exposure = frequency_settings["frequency_exposure"]
                frequency_updates["frequency_exposure"] = validate_frequency_exposure(exposure)
        except ConfigurationValidationError as error:
            raise ValidationError(str(error), field=error.field) from error
        return (
            motion_band if motion_settings else None,
            frequency_updates,
        )

    def delete_machine(self, machine_id: int) -> None:
        """软删除指定机器。

        Args:
            machine_id: 要删除的机器编号。

        Returns:
            返回示例：
                None  # 机器已标记删除，列表不再读取该记录
        """
        self.machine_repo.soft_delete(machine_id)

    @staticmethod
    def build_machine_config(machine: dict, config: AppConfig) -> MachineConfig:
        """将已启用机器的数据库设置与公共相机参数合并为运行快照。

        Args:
            machine: 当前机器的完整数据库记录。
            config: 本次监测或模拟使用的公共参数。

        Returns:
            含本机 DI 绑定、相机和采集参数的快照。离线模拟可使用空通道。
        """
        # 在创建采集资源前检查本机条带，错误中保留机器身份。
        try:
            top, bottom = validate_motion_band(
                machine["motion_roi_top"],
                machine["motion_roi_bottom"],
                machine["roi_y"],
                machine["roi_height"],
            )
        except ConfigurationValidationError as error:
            raise MachineServiceError(f"机器 {machine['machine_name']}（{machine['id']}）的位移条带无效：{error}") from error

        # 校验启用机台的固定帧率和频率 ROI，并保留失败机台的身份。
        capture_fps = MachineService.get_machine_capture_fps(machine)
        try:
            frequency_region = validate_frequency_region(machine, (config.camera_width, config.camera_height))
        except ConfigurationValidationError as error:
            raise MachineServiceError(f"机器 {machine['machine_name']}（{machine['id']}）：{error}") from error

        # 位移门槛取自公共配置，条带取自当前机器。
        displacement_filter = replace(config.displacement_filter, motion_roi_top=top, motion_roi_bottom=bottom)
        return MachineConfig(
            machine_id=str(machine["id"]),
            machine_name=machine["machine_name"],
            camera_serial=machine["camera_serial"],
            frequency_meter_serial=machine["frequency_meter_serial"],
            di_channel=machine["di_channel"],
            camera_region=(machine["roi_x"], machine["roi_y"], machine["roi_width"], machine["roi_height"]),
            displacement_filter=displacement_filter,
            capture_fps=capture_fps,
            cold_start_duration_ms=machine["cold_start_duration_ms"],
            cold_start_interval_ms=machine["cold_start_interval_ms"],
            camera_pixel_format=config.camera_pixel_format,
            camera_exposure_time_us=config.camera_exposure_time_us,
            camera_gain=config.camera_gain,
            camera_line_selector=config.camera_line_selector,
            camera_line_mode=config.camera_line_mode,
            camera_line_source=config.camera_line_source,
            camera_strobe_enabled=config.camera_strobe_enabled,
            frequency_region=frequency_region,
            frequency_exposure=machine["frequency_exposure"],
        )

    @staticmethod
    def get_machine_capture_fps(machine: dict) -> float:
        """读取本次监测使用的单机固定帧率。

        Args:
            machine: 包含 id、machine_name、capture_fps 的机器记录。

        Returns:
            已配置的固定帧率；缺少帧率或配置非法时提示具体机器。
        """
        # 校验启用机器已有的帧率配置。
        try:
            capture_fps = machine["capture_fps"]
            if capture_fps is None:
                raise ValueError("请填写固定帧率。")
            return validate_capture_fps(capture_fps)
        except ValueError as error:
            raise MachineServiceError(
                f"机器 {machine['machine_name']}（{machine['id']}）的固定帧率无效：{error}"
            ) from error

    @staticmethod
    def prepare_capture_fps(capture_fps: float) -> float:
        """校验保存时提交的固定帧率，并标记错误字段。"""
        try:
            return validate_capture_fps(capture_fps)
        except ValueError as error:
            raise ValidationError(str(error), field="capture_fps") from error

    def list_machines(self) -> dict[str, list[dict]]:
        """按编号读取全部机器信息。

        Args:
            无外部参数。

        Returns:
            返回示例：
                {
                    "machines": [  # 机器记录列表
                        {
                            "id": 1,  # 机器编号
                            "machine_name": "皮带机",  # 机器名称
                            "camera_serial": "CAM001",  # 相机序列号
                            "frequency_meter_serial": "FREQ001",  # 频率相机标识
                            "di_channel": 0,  # 单机 DI 通道
                            "enabled": True,  # 是否启用
                            "created_at": "2026-09-20 08:00:00",  # UTC 创建时间
                            "updated_at": "2026-09-20 08:00:00",  # UTC 修改时间
                            "remark": "",  # 备注，无备注时为空字符串
                        },
                    ],
                }
        """
        # 读取全部机器列表。
        return {
            "machines": self.machine_repo.list_all(),
        }
