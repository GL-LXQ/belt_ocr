"""组织机器新增、修改、删除、查询和业务错误转换。"""

import logging
import sqlite3
from dataclasses import asdict
from pathlib import Path

import yaml
from pydantic import ValidationError

from src.capture_schedule import CaptureScheduleStep, parse_capture_schedule
from src.config_util import load_default_camera_region
from src.ocr_pipeline.config import ROIConfig
from src.logging_config import summarize_log_reason
from src.repo.machine_repo import MachineRepo
from src.exceptions import (
    MachineDuplicateFieldError,
    MachineRequiredFieldError,
    MachineServiceError,
    MachineValidationError,
)


logger = logging.getLogger(__name__)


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

    def get_machine_defaults(self) -> dict[str, int]:
        """读取当前 YAML 中的新建机器默认区域。

        Args:
            无外部参数。

        Returns:
            包含 roi_x、roi_y、roi_width、roi_height 的默认值。
        """
        # 每次读取当前文件，不覆盖任何已有机器。
        try:
            camera_region = load_default_camera_region(self.configuration_directory)
        except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError) as error:
            raise MachineServiceError(f"无法读取新建机器默认 ROI：{error}") from error
        return {
            "roi_x": camera_region[0],
            "roi_y": camera_region[1],
            "roi_width": camera_region[2],
            "roi_height": camera_region[3],
        }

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
        except ValidationError as error:
            detail = error.errors()[0]
            field = field_names[str(detail["loc"][0])]
            raise MachineValidationError(field, f"相机识别区域无效：{detail['msg']}") from error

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
            frequency_meter_serial: 提交的频率仪序列号。

        Returns:
            (
                "皮带机",  # 清理后的机器名称
                "CAM001",  # 清理后的相机序列号
                "FREQ001",  # 清理后的频率仪序列号
            )
        """
        # 清理三个必填字段的首尾空白。
        machine_name = machine_name.strip()
        camera_serial = camera_serial.strip()
        frequency_meter_serial = frequency_meter_serial.strip()

        # 按名称、相机、频率仪顺序定位第一个空字段。
        for field_name, field_value, field_title in (
            ("machine_name", machine_name, "机器名称"),
            ("camera_serial", camera_serial, "相机序列号"),
            ("frequency_meter_serial", frequency_meter_serial, "频率仪序列号"),
        ):
            if not field_value:
                raise MachineRequiredFieldError(field_name, f"请填写{field_title}。")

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
        roi_settings: dict | None = None,
        schedule: list[dict] | None = None,
    ) -> dict[str, int]:
        """新增机器并返回业务数据，重复字段或数据库故障抛出异常。

        Args:
            machine_name: 提交的必填机器名称。
            camera_serial: 提交的必填相机序列号。
            frequency_meter_serial: 提交的必填频率仪序列号。
            enabled: 是否启用，默认启用。
            remark: 机器备注，无备注时为 None。
            roi_settings: 完整区域；省略时读取当前 YAML 默认值。
            schedule: 完整时间表；省略时保持未配置状态。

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
        camera_region = self.prepare_machine_roi(self.get_machine_defaults() if roi_settings is None else roi_settings)

        # 在写入机器前校验并整理时间表。
        normalized_schedule = None if schedule is None else self.prepare_capture_schedule(schedule)

        try:
            # 查询表单中的重复字段，新增时不需要排除任何记录。
            duplicate_field = self.machine_repo.find_duplicate_field(
                machine_name,
                camera_serial,
                frequency_meter_serial,
            )

            # 重复字段时抛出包含字段名的业务异常。
            if duplicate_field:
                raise MachineDuplicateFieldError(duplicate_field)

            # 无重复字段时保存机器并取得编号。
            machine_id = self.machine_repo.insert(
                machine_name,
                camera_serial,
                frequency_meter_serial,
                enabled,
                remark,
                camera_region=camera_region,
                schedule=normalized_schedule,
            )
        except sqlite3.Error as error:
            # 记录数据库故障详情。
            logger.exception("机器保存失败，原因：%s", summarize_log_reason(error))

            # 抛出可直接展示的业务提示。
            raise MachineServiceError("机器保存失败。") from error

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
        roi_settings: dict | None = None,
        schedule: list[dict] | None = None,
    ) -> dict[str, int]:
        """修改机器并返回业务数据，重复字段或数据库故障抛出异常。

        Args:
            machine_id: 要修改的机器编号。
            machine_name: 提交的必填机器名称。
            camera_serial: 提交的必填相机序列号。
            frequency_meter_serial: 提交的必填频率仪序列号。
            enabled: 是否启用。
            remark: 机器备注，无备注时为 None。
            roi_settings: 完整区域；省略时保留该机器已有值。
            schedule: 完整时间表；省略时保留该机器已有时间表。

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

        # 在更新任何机器字段前校验完整时间表。
        normalized_schedule = None if schedule is None else self.prepare_capture_schedule(schedule)

        try:
            # 查重时排除正在编辑的机器，原样保留自身字段不算重复。
            duplicate_field = self.machine_repo.find_duplicate_field(
                machine_name,
                camera_serial,
                frequency_meter_serial,
                exclude_id=machine_id,
            )

            # 与其他未删除机器重复时抛出业务异常。
            if duplicate_field:
                raise MachineDuplicateFieldError(duplicate_field)

            # 无重复字段时更新机器记录。
            changed_rows = self.machine_repo.update(
                machine_id,
                machine_name,
                camera_serial,
                frequency_meter_serial,
                enabled,
                remark,
                camera_region=camera_region,
                schedule=normalized_schedule,
            )
            if not changed_rows:
                raise MachineServiceError("机器不存在或已删除。")
        except sqlite3.Error as error:
            # 记录数据库故障详情。
            logger.exception("机器保存失败 machine_id=%s，原因：%s", machine_id, summarize_log_reason(error))

            # 抛出可直接展示的业务提示。
            raise MachineServiceError("机器保存失败。") from error

        # 返回已更新机器的业务数据。
        return {
            "machine_id": machine_id,
        }

    def delete_machine(self, machine_id: int) -> None:
        """软删除机器并转换数据库故障。

        Args:
            machine_id: 要删除的机器编号。

        Returns:
            返回示例：
                None  # 机器已标记删除，列表不再读取该记录
        """
        # 标记删除机器。
        try:
            self.machine_repo.soft_delete(machine_id)
        except sqlite3.Error as error:
            # 记录数据库故障详情。
            logger.exception("机器删除失败 machine_id=%s，原因：%s", machine_id, summarize_log_reason(error))

            # 抛出可直接展示的业务提示。
            raise MachineServiceError("机器删除失败。") from error

    @staticmethod
    def parse_machine_capture_schedule(machine: dict) -> tuple[CaptureScheduleStep, ...]:
        """校验机器记录中的时间表并生成本次监测快照。

        Args:
            machine: 包含 id、machine_name、schedule 的机器记录。

        Returns:
            不可变的档位元组；配置非法时提示具体机器。
        """
        try:
            return parse_capture_schedule(machine["schedule"])
        except ValueError as error:
            raise MachineServiceError(
                f"机器 {machine['machine_name']}（{machine['id']}）的拍摄时间表无效：{error}"
            ) from error

    @staticmethod
    def prepare_capture_schedule(schedule: list[dict]) -> list[dict]:
        """校验时间表并移除已停用的曝光字段。

        Args:
            schedule: 页面提交的完整时间表。

        Returns:
            只含生效时间和帧率的档位列表；非法输入携带 schedule 字段名。
        """
        try:
            steps = parse_capture_schedule(schedule)
        except ValueError as error:
            raise MachineValidationError("schedule", str(error)) from error
        return [asdict(step) for step in steps]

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
                            "frequency_meter_serial": "FREQ001",  # 频率仪序列号
                            "enabled": True,  # 是否启用
                            "created_at": "2026-09-20 08:00:00",  # UTC 创建时间
                            "updated_at": "2026-09-20 08:00:00",  # UTC 修改时间
                            "remark": "",  # 备注，无备注时为空字符串
                        },
                    ],
                }
        """
        # 读取全部机器列表。
        try:
            return {
                "machines": self.machine_repo.list_all(),
            }
        except sqlite3.Error as error:
            # 记录数据库故障详情。
            logger.exception("机器列表读取失败，原因：%s", summarize_log_reason(error))

            # 抛出可直接展示的业务提示。
            raise MachineServiceError("机器列表读取失败。") from error
