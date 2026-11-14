"""组织机器新增、修改、删除、查询和业务错误转换。"""

import logging
import sqlite3
from dataclasses import asdict

from src.capture_schedule import CaptureScheduleStep, parse_capture_schedule
from src.logging_config import summarize_log_reason
from src.repo.machine_repo import MachineRepo
from src.exceptions import MachineDuplicateFieldError, MachineRequiredFieldError, MachineServiceError


logger = logging.getLogger(__name__)


class MachineService:
    """处理机器新增、修改、删除与列表读取。"""

    def __init__(self, machine_repo: MachineRepo):
        """保存机器数据访问对象。

        Args:
            machine_repo: 负责机器表读写的 Repo。

        Returns:
            返回示例：
                None  # 完成机器业务服务初始化
        """
        self.machine_repo = machine_repo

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
    ) -> dict[str, int]:
        """新增机器并返回业务数据，重复字段或数据库故障抛出异常。

        Args:
            machine_name: 提交的必填机器名称。
            camera_serial: 提交的必填相机序列号。
            frequency_meter_serial: 提交的必填频率仪序列号。
            enabled: 是否启用，默认启用。
            remark: 机器备注，无备注时为 None。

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
            machine_id = self.machine_repo.insert(machine_name, camera_serial, frequency_meter_serial, enabled, remark)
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
    ) -> dict[str, int]:
        """修改机器并返回业务数据，重复字段或数据库故障抛出异常。

        Args:
            machine_id: 要修改的机器编号。
            machine_name: 提交的必填机器名称。
            camera_serial: 提交的必填相机序列号。
            frequency_meter_serial: 提交的必填频率仪序列号。
            enabled: 是否启用。
            remark: 机器备注，无备注时为 None。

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
            self.machine_repo.update(machine_id, machine_name, camera_serial, frequency_meter_serial, enabled, remark)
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

    def get_capture_schedule(self, machine_id: int) -> dict:
        """读取指定机器的拍摄时间表。

        Args:
            machine_id: 未删除的机器编号。

        Returns:
            机器身份和时间表；不存在或数据库失败时抛出业务异常。
        """
        try:
            schedule_record = self.machine_repo.get_capture_schedule(machine_id)
        except sqlite3.Error as error:
            raise MachineServiceError("拍摄时间表读取失败。") from error
        if schedule_record is None:
            raise MachineServiceError("机器不存在或已删除。")

        # 从旧时间表中移除已经停用的曝光字段。
        for step in schedule_record["schedule"]:
            step.pop("exposure_time_us", None)
        return schedule_record

    def save_capture_schedule(self, machine_id: int, schedule: list[dict]) -> dict:
        """校验并保存整张时间表，监测中的当前周期不受影响。

        Args:
            machine_id: 未删除的机器编号。
            schedule: 页面提交的生效时间和帧率列表。

        Returns:
            已保存的 machine_id 和规范化 schedule；非法输入不写入数据库。
        """
        # 检查页面提交的完整时间表。
        try:
            steps = parse_capture_schedule(schedule)
        except ValueError as error:
            raise MachineServiceError(str(error)) from error

        # 将档位整理为可保存的字段。
        normalized_schedule = [asdict(step) for step in steps]

        # 保存完整时间表。
        try:
            changed_rows = self.machine_repo.save_capture_schedule(machine_id, normalized_schedule)
        except sqlite3.Error as error:
            raise MachineServiceError("拍摄时间表保存失败。") from error
        if not changed_rows:
            raise MachineServiceError("机器不存在或已删除。")
        return {
            "machine_id": machine_id,
            "schedule": normalized_schedule,
        }

    def load_capture_schedule(self, machine_id: int) -> tuple[CaptureScheduleStep, ...]:
        """读取并校验监测使用的独立时间表快照。

        Args:
            machine_id: 已启用或准备采集的机器编号。

        Returns:
            不可修改的档位元组；缺少或非法配置时提示具体机器。
        """
        schedule_record = self.get_capture_schedule(machine_id)
        try:
            return parse_capture_schedule(schedule_record["schedule"])
        except ValueError as error:
            machine_name = schedule_record["machine_name"]
            raise MachineServiceError(f"机器 {machine_name}（{machine_id}）的拍摄时间表无效：{error}") from error

    def validate_enabled_capture_schedules(self) -> None:
        """检查所有启用机器是否有合法的拍摄时间表。

        Args:
            无外部参数。

        Returns:
            无返回值；时间表缺失、非法或数据库读取失败时抛出业务异常。
        """
        # 读取需要启动监测的机器。
        try:
            enabled_machines = self.machine_repo.list_enabled()
        except sqlite3.Error as error:
            raise MachineServiceError("启用机器配置读取失败。") from error

        # 逐台检查启用机器的时间表。
        for machine in enabled_machines:
            self.load_capture_schedule(machine["id"])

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
