"""验证机器业务服务的编号返回和重复字段异常。"""

from unittest.mock import Mock

import pytest

from src.service.machine_service import MachineDuplicateFieldError, MachineRequiredFieldError, MachineService


def test_machine_service_returns_machine_ids() -> None:
    """验证新增和修改成功时返回机器编号。

    Args:
        无外部参数。

    Returns:
        None  # 两种保存操作均返回机器编号
    """
    # 设置无重复字段的机器 Repo。
    machine_repo = Mock()
    machine_repo.find_duplicate_field.return_value = None
    machine_repo.insert.return_value = 7
    machine_service = MachineService(machine_repo)

    # 核对新增操作返回已插入的编号。
    assert machine_service.create_machine(" 皮带机 ", " CAM001 ", " FREQ001 ", False, " 备注 ") == {
        "machine_id": 7,
    }
    machine_repo.find_duplicate_field.assert_called_once_with("皮带机", "CAM001", "FREQ001")
    machine_repo.insert.assert_called_once_with("皮带机", "CAM001", "FREQ001", False, " 备注 ")

    # 核对修改操作返回正在编辑的编号。
    assert machine_service.update_machine(7, " 皮带机 ", " CAM001 ", " FREQ001 ") == {
        "machine_id": 7,
    }
    machine_repo.update.assert_called_once_with(
        7, "皮带机", "CAM001", "FREQ001", True, None
    )
    machine_repo.find_duplicate_field.assert_called_with("皮带机", "CAM001", "FREQ001", exclude_id=7)


@pytest.mark.parametrize(
    ("machine_name", "camera_serial", "frequency_meter_serial", "field_name", "message"),
    (
        (" \t", " ", " ", "machine_name", "请填写机器名称。"),
        ("皮带机", " ", " ", "camera_serial", "请填写相机序列号。"),
        ("皮带机", "CAM001", " ", "frequency_meter_serial", "请填写频率仪序列号。"),
    ),
)
def test_required_fields_precede_duplicate_queries(
    machine_name,
    camera_serial,
    frequency_meter_serial,
    field_name,
    message,
):
    """验证机器增改先按顺序拒绝空字段，再执行查重和写入。

    Args:
        machine_name: 提交的机器名称。
        camera_serial: 提交的相机序列号。
        frequency_meter_serial: 提交的频率仪序列号。
        field_name: 首个空字段。
        message: 对应必填提示。

    Returns:
        None  # 两个保存入口均返回字段错误，仓储没有被调用
    """
    # 准备有重复字段的仓储替身。
    machine_repo = Mock()
    machine_repo.find_duplicate_field.return_value = "machine_name"
    service = MachineService(machine_repo)

    # 新增入口先返回必填字段错误。
    with pytest.raises(MachineRequiredFieldError) as create_error:
        service.create_machine(machine_name, camera_serial, frequency_meter_serial)
    assert create_error.value.field == field_name
    assert str(create_error.value) == message

    # 修改入口保持相同错误顺序。
    with pytest.raises(MachineRequiredFieldError) as update_error:
        service.update_machine(7, machine_name, camera_serial, frequency_meter_serial)
    assert update_error.value.field == field_name
    assert str(update_error.value) == message
    assert machine_repo.mock_calls == []


@pytest.mark.parametrize(
    ("field", "message"),
    (
        ("machine_name", "机器名称已存在，请修改。"),
        ("camera_serial", "相机序列号已被其他机器使用。"),
        ("frequency_meter_serial", "频率仪序列号已被其他机器使用。"),
    ),
)
def test_machine_service_reports_duplicate_field(field: str, message: str) -> None:
    """验证新增和修改时保留重复字段与原有提示。

    Args:
        field: Repo 报告的重复字段名。
        message: 对应字段的页面提示。

    Returns:
        None  # 两种保存操作均拒绝重复字段
    """
    # 设置机器 Repo 的重复字段结果。
    machine_repo = Mock()
    machine_repo.find_duplicate_field.return_value = field
    machine_service = MachineService(machine_repo)

    # 核对新增操作的重复字段异常。
    with pytest.raises(MachineDuplicateFieldError) as create_error:
        machine_service.create_machine("皮带机", "CAM001", "FREQ001")
    assert create_error.value.field == field
    assert str(create_error.value) == message
    machine_repo.insert.assert_not_called()

    # 核对修改操作的重复字段异常。
    with pytest.raises(MachineDuplicateFieldError) as update_error:
        machine_service.update_machine(7, "皮带机", "CAM001", "FREQ001")
    assert update_error.value.field == field
    assert str(update_error.value) == message
    machine_repo.update.assert_not_called()
