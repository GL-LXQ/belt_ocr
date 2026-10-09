"""验证普通系统首因审计、去重和数据库关闭顺序。"""

import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.config_util import AppConfig
from src.runtime.hardware_lock import HardwareOwnershipLock
from src.runtime.system_runtime import SystemRuntime


@pytest.fixture
def audit_runtime(tmp_path):
    """创建使用真实临时数据库的系统故障运行时。

    Args:
        tmp_path: pytest 临时目录。

    Returns:
        返回示例：
            SystemRuntime(...)  # 无机器和周期、已初始化异常事件表
    """
    # 初始化独立测试数据库。
    runtime = SystemRuntime(AppConfig(
        database_path=tmp_path / "records.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
    ))
    runtime.database.initialize()

    # 替代 OCR 关闭和界面通知边界。
    runtime.text_recognizer.close_async = AsyncMock()
    runtime.notify_system_failure = Mock()
    return runtime


@pytest.mark.asyncio
@pytest.mark.parametrize("with_traceback", [False, True])
async def test_system_failure_audit_keeps_first_cause(audit_runtime, with_traceback):
    """验证普通系统首因只保存一次，并保留真实异常堆栈。

    Args:
        audit_runtime: 使用真实异常事件表的运行时。
        with_traceback: 是否从真实异常捕获路径报告首因。

    Returns:
        返回示例：
            None  # 表中仅有系统首因，未虚构机器或周期，堆栈按实际存在保存
    """
    # 按实际捕获路径或直接创建的异常报告首因。
    runtime = audit_runtime
    failure = RuntimeError("普通系统故障")
    if with_traceback:
        try:
            raise failure
        except RuntimeError as caught_error:
            runtime.handle_system_failure(caught_error)
    else:
        runtime.handle_system_failure(failure)

    # 重复首因和后续清理故障不新建首因审计。
    audit_task = runtime.system_failure_audit_task
    runtime.handle_system_failure(failure)
    runtime.handle_system_failure(OSError("后续清理失败"))
    await runtime.stop()
    assert runtime.failure is failure
    assert runtime.system_failure_audit_task is audit_task
    assert audit_task.done()

    # 核对系统异常归属、首因和详细信息。
    events = runtime.database.abnormal_event_repo.list_events()
    assert len(events) == 1
    assert events[0]["reason"] == "普通系统故障"
    assert events[0]["machine_id"] == ""
    assert events[0]["cycle_id"] is None
    assert events[0]["detail"] == "系统故障；error_type=RuntimeError"
    saved_event = runtime.database.abnormal_event_repo.get_event(
        events[0]["abnormal_event_id"]
    )
    if with_traceback:
        assert "Traceback (most recent call last):" in saved_event["traceback_text"]
        assert "RuntimeError: 普通系统故障" in saved_event["traceback_text"]
    else:
        assert saved_event["traceback_text"] is None


@pytest.mark.asyncio
async def test_system_audit_waits_before_database_close(audit_runtime, monkeypatch):
    """验证故障时间立即固定，后台保存阻塞时先通知和停设备再等待数据库。

    Args:
        audit_runtime: 使用真实异常事件表的运行时。
        monkeypatch: pytest 属性替换工具。

    Returns:
        返回示例：
            None  # 设备及时停止，审计完成后才关闭数据库，记录保留确认时间
    """
    # 固定系统时钟并记录真实数据库关闭调用。
    runtime = audit_runtime
    system_clock = Mock(wraps=time)
    system_clock.time.return_value = 123.5
    monkeypatch.setattr("src.runtime.system_runtime.time", system_clock)
    runtime.database.close = Mock(wraps=runtime.database.close)

    # 设置设备停止通知和后台写入放行边界。
    device_stopped = asyncio.Event()
    runtime.modbus_client = SimpleNamespace(
        disconnect=AsyncMock(side_effect=device_stopped.set),
    )
    runtime.camera_sdk = SimpleNamespace(close=Mock())
    audit_started = asyncio.Event()
    audit_release = threading.Event()
    runtime_loop = asyncio.get_running_loop()
    original_save = runtime.database.save_abnormal_event

    def save_after_release(*arguments, **keyword_arguments):
        """等待测试放行后执行真实异常写入。

        Args:
            arguments: 原始异常原因。
            keyword_arguments: 已固定的异常时间和系统归属字段。

        Returns:
            返回示例：
                1  # 新增系统异常记录编号
        """
        # 报告后台保存已开始并等待放行。
        runtime_loop.call_soon_threadsafe(audit_started.set)
        assert audit_release.wait(5)

        # 执行真实异常表写入。
        return original_save(*arguments, **keyword_arguments)

    monkeypatch.setattr(runtime.database, "save_abnormal_event", save_after_release)
    try:
        # 在故障确认时安排保存并立即通知界面。
        failure = RuntimeError("停止运行的系统首因")
        runtime.handle_system_failure(failure)
        runtime.notify_system_failure.assert_called_once_with()
        assert runtime.failure is failure
        system_clock.time.return_value = 999.0

        # 审计尚未结束时，设备已停止且数据库仍保持打开。
        await asyncio.wait_for(audit_started.wait(), 1)
        await asyncio.wait_for(device_stopped.wait(), 1)
        assert not runtime.system_failure_audit_task.done()
        assert not runtime.shutdown_task.done()
        runtime.database.close.assert_not_called()
        runtime.camera_sdk.close.assert_not_called()
        runtime.text_recognizer.close_async.assert_awaited_once()

        # 保存放行后完成退出并核对确认时间。
        audit_release.set()
        await asyncio.wait_for(runtime.stop(), 2)
        runtime.database.close.assert_called_once()
        runtime.camera_sdk.close.assert_called_once()
        saved_event = runtime.database.abnormal_event_repo.get_event(1)
        assert saved_event["create_time"] == saved_event["update_time"] == 123.5
    finally:
        audit_release.set()
        await runtime.stop()


@pytest.mark.asyncio
async def test_system_audit_failure_preserves_root(audit_runtime):
    """验证系统异常保存失败只追加诊断，不覆盖首因或递归创建审计。

    Args:
        audit_runtime: 使用真实异常事件表的运行时。

    Returns:
        返回示例：
            None  # 保存失败被观察，首因未改变，数据库仍完成关闭
    """
    # 让普通系统首因的保存返回真实失败。
    runtime = audit_runtime
    failure = RuntimeError("系统运行首因")
    audit_error = OSError("异常事件写入失败")
    runtime.database.save_abnormal_event = Mock(side_effect=audit_error)

    # 执行故障停止并核对仅尝试一次保存。
    runtime.handle_system_failure(failure)
    await runtime.stop()
    assert runtime.failure is failure
    assert runtime.cleanup_diagnostics == [str(audit_error)]
    runtime.database.save_abnormal_event.assert_called_once()
    assert runtime.system_failure_audit_task.done()
    assert runtime.system_failure_audit_task.exception() is None
    assert runtime.database.anchor_connection is None


@pytest.mark.asyncio
async def test_system_audit_failure_releases_hardware_lock(audit_runtime, tmp_path):
    """验证异常记录保存失败仍然释放设备锁，新的监测实例可以重新占用设备。

    Args:
        audit_runtime: 使用真实异常事件表的运行时。
        tmp_path: pytest 临时目录。

    Returns:
        返回示例：
            None  # 审计失败没有造成清理失败，设备锁已释放且可以重新取得
    """
    # 让设备锁使用本次测试的隔离文件，模拟启动阶段已经持有现场设备。
    runtime = audit_runtime
    runtime.hardware_lock = HardwareOwnershipLock()
    runtime.hardware_lock.path = tmp_path / "audit-failure.lock"
    runtime.hardware_lock.acquire()

    # 仅让首因的异常记录写入失败，其余资源清理保持真实行为。
    audit_error = OSError("异常事件写入失败")
    runtime.database.save_abnormal_event = Mock(side_effect=audit_error)

    # 执行故障停止，核对首因、诊断和清理状态。
    failure = RuntimeError("系统运行首因")
    runtime.handle_system_failure(failure)
    await runtime.stop()
    assert runtime.failure is failure
    assert runtime.cleanup_diagnostics == [str(audit_error)]
    assert not runtime.cleanup_failed
    assert runtime.hardware_lock.file is None

    # 设备锁已随本次失败停止释放，新的实例可以立即连接现场设备。
    contender = HardwareOwnershipLock()
    contender.path = runtime.hardware_lock.path
    contender.acquire()
    contender.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("closing_resource", ["camera_sdk", "database"])
async def test_first_cleanup_failure_finishes_audit(audit_runtime, closing_resource):
    """验证资源关闭时首次出现的系统故障也会完成审计。

    Args:
        audit_runtime: 使用真实异常事件表的运行时。
        closing_resource: 首次抛出系统故障的资源关闭入口。

    Returns:
        返回示例：
            None  # 停止返回前首因已入库，后台审计没有遗留
    """
    # 在相机驱动或数据库关闭入口注入首次故障。
    runtime = audit_runtime
    original_close = runtime.database.close
    failure = OSError("关闭资源的系统首因")
    if closing_resource == "camera_sdk":
        runtime.camera_sdk = SimpleNamespace(close=Mock(side_effect=failure))
    else:
        runtime.database.close = Mock(side_effect=failure)

    try:
        # 正常停止途中出现故障后仍等待系统审计结束。
        await runtime.stop()
        assert runtime.failure is failure
        assert runtime.system_failure_audit_task.done()
        events = runtime.database.abnormal_event_repo.list_events()
        assert len(events) == 1
        assert events[0]["reason"] == str(failure)
        assert events[0]["detail"] == "系统故障；error_type=OSError"
    finally:
        # 回收测试替身阻止关闭的真实数据库资源。
        original_close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cycle_audit_succeeds", [False, True])
async def test_cycle_system_error_uses_existing_audit(tmp_path, cycle_audit_succeeds):
    """验证已保存的周期系统错误不重复记录，周期审计失败时补存系统首因。

    Args:
        tmp_path: pytest 临时目录。
        cycle_audit_succeeds: 周期专门审计是否写入成功。

    Returns:
        返回示例：
            None  # 成功时只有周期异常，失败时只有补存的普通系统首因
    """
    from test_machine_direct_storage import create_storage_runtime

    # 建立真实周期和系统故障升级入口。
    runtime, machine, cycle = create_storage_runtime(tmp_path)
    failure = RuntimeError("结果保存失败的系统错误")
    original_save = runtime.database.save_abnormal_event

    def save_cycle_or_system(reason, **fields):
        """按测试场景失败周期审计，其余记录使用真实数据库保存。

        Args:
            reason: 周期或系统异常原因。
            fields: 异常归属、时间和详细字段。

        Returns:
            返回示例：
                1  # 系统或周期审计成功后的异常编号
        """
        # 仅在指定场景使周期专门审计失败。
        if reason == "周期结果保存失败" and not cycle_audit_succeeds:
            raise OSError("周期异常写入失败")

        # 透传周期或系统异常的真实写入。
        return original_save(reason, **fields)

    runtime.database.save_abnormal_event = save_cycle_or_system
    try:
        # 先完成周期专门审计，再由原回调升级系统故障。
        await machine.handle_cycle_failure(
            cycle, "周期结果保存失败", system_error=failure,
        )
        await asyncio.wait_for(runtime.failure_event.wait(), 1)
        await runtime.stop()
        assert runtime.failure is failure

        # 核对已保存的周期异常和补存的系统异常互不重复。
        events = runtime.database.abnormal_event_repo.list_events()
        assert len(events) == 1
        if cycle_audit_succeeds:
            assert runtime.system_failure_audit_task is None
            assert machine.audited_system_error is failure
            assert events[0]["reason"] == "周期结果保存失败"
            assert events[0]["cycle_id"] == cycle.cycle_id
        else:
            assert machine.audited_system_error is None
            assert events[0]["reason"] == str(failure)
            assert events[0]["cycle_id"] is None
    finally:
        await runtime.stop()
