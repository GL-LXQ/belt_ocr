"""通过机器增改流程准备和读取时间表测试数据。"""

from src.exceptions import MachineServiceError
from src.repo.machine_repo import MachineRepo
from src.service.machine_service import MachineService


def read_machine(store: MachineService | MachineRepo, machine_id: int) -> dict:
    """读取指定测试机器的完整记录。"""
    repository = store.machine_repo if isinstance(store, MachineService) else store
    for machine in repository.list_all():
        if machine["id"] == machine_id:
            return machine
    raise MachineServiceError("机器不存在或已删除。")


def save_machine_schedule(store: MachineService | MachineRepo, machine_id: int, schedule: list[dict]) -> dict:
    """使用完整机器更新准备时间表，仓储输入保留原始测试数据。"""
    machine = read_machine(store, machine_id)
    update_machine = store.update_machine if isinstance(store, MachineService) else store.update
    update_machine(
        machine_id,
        machine["machine_name"],
        machine["camera_serial"],
        machine["frequency_meter_serial"],
        machine["enabled"],
        machine["remark"],
        schedule=schedule,
    )
    return read_machine(store, machine_id)
