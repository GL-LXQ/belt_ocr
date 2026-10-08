"""验证无界面宿主的并发命令、完整快照与独立监测生命周期。"""

import asyncio
from collections import OrderedDict
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.enums import ProgressStage, ProgressStatus, CycleState
from src.runtime.hardware_lock import HardwareOwnershipError, HardwareOwnershipLock
from src.runtime.runtime_host import RuntimeHost
from src.result import Result
from src.api.models import RuntimeSnapshot


MACHINE = {
    "id": 1,
    "machine_name": "一号机",
    "camera_serial": "CAM1",
    "frequency_meter_serial": "FREQ1",
    "enabled": True,
}


class FakeRuntime:
    """通过线程安全事件控制启动和清理的设备替身。"""

    def __init__(self, start_gate: Event | None = None, stop_gate: Event | None = None):
        """创建无硬件运行状态和可观察的生命周期标志。

        Args:
            start_gate: 启动放行事件，省略则立即完成。
            stop_gate: 清理放行事件，省略则立即完成。

        Returns:
            None  # 运行替身尚未启动
        """
        self.start_gate = start_gate
        self.stop_gate = stop_gate
        self.start_entered = Event()
        self.stop_entered = Event()
        self.failure = None
        self.cleanup_failed = False
        self.machines = {}
        self.start_count = 0
        self.stop_count = 0

    def request_stop(self, application_exit=False):
        """记录宿主传递的线程安全停止意图。

        Args:
            application_exit: 是否退出整个应用。

        Returns:
            None  # 测试仍通过门控控制实际清理
        """
        self.application_exit = application_exit

    async def start(self, notify_system_failure=None, **runtime_callbacks):
        """登记启动并等待测试放行。

        Args:
            notify_system_failure: 可选系统故障通知。
            runtime_callbacks: 按启动参数名组织的七个状态通知回调。

        Returns:
            None  # 运行替身已经启动
        """
        self.start_count += 1
        self.runtime_callbacks = runtime_callbacks
        self.notify_system_failure = notify_system_failure
        self.start_entered.set()
        while self.start_gate is not None and not self.start_gate.is_set():
            await asyncio.sleep(0.005)

    async def stop(self):
        """登记清理并等待测试放行。

        Args:
            无外部参数。

        Returns:
            None  # 运行替身已完成清理
        """
        self.stop_count += 1
        self.stop_entered.set()
        while self.stop_gate is not None and not self.stop_gate.is_set():
            await asyncio.sleep(0.005)


class InitializingOcrRuntime(FakeRuntime):
    """保留真实 OCR 初始化与回收，隔离现场硬件。"""

    def __init__(self, manager):
        """保存真实进程管理器。

        Args:
            manager: 只运行假 worker 的管理器。

        Returns:
            None  # 尚未初始化
        """
        super().__init__()
        self.manager = manager

    def request_stop(self, application_exit=False):
        """在线程安全入口中止初始化。

        Args:
            application_exit: 宿主退出意图。

        Returns:
            None  # 已请求中止
        """
        super().request_stop(application_exit)
        self.manager.request_abort()

    async def start(self, notify_system_failure=None, **runtime_callbacks):
        """运行会阻塞的真实子进程初始化。

        Args:
            notify_system_failure: 可选系统故障通知。
            runtime_callbacks: 按启动参数名组织的宿主状态回调。

        Returns:
            None  # 初始化被主动中止
        """
        from src.async_utils import run_blocking_operation
        from src.ocr.process import OcrAbortedError

        self.start_entered.set()
        try:
            await self.manager.run_operation(self.manager.initialize)
        except OcrAbortedError:
            pass

    async def stop(self):
        """等待真实进程和通信线程回收。

        Args:
            无外部参数。

        Returns:
            None  # 清理完成
        """
        from src.async_utils import run_blocking_operation

        await run_blocking_operation(self.manager.close)
        self.stop_entered.set()


@pytest.fixture
def isolated_ownership(tmp_path, monkeypatch):
    """将进程锁放入本测试目录，避免与其他回归进程互相干扰。

    Args:
        tmp_path: pytest 临时目录。
        monkeypatch: pytest 替换工具。

    Returns:
        None  # 同一测试内的所有配置仍共享同一个锁文件
    """
    original = HardwareOwnershipLock.__init__
    def initialize(lock):
        """保留真实操作系统锁，只替换测试锁路径。

        Args:
            lock: 当前设备锁实例。

        Returns:
            None  # 测试锁路径已设置
        """
        original(lock)
        lock.path = tmp_path / "hardware.lock"
    monkeypatch.setattr(HardwareOwnershipLock, "__init__", initialize)


def create_host(tmp_path, runtime, **options):
    """使用配置与运行时替身建立宿主。

    Args:
        tmp_path: pytest 临时目录。
        runtime: 无硬件运行时替身。
        options: 宿主容量等可选参数。

    Returns:
        RuntimeHost(...)  # 已注入隔离依赖的宿主
    """
    return RuntimeHost(
        tmp_path,
        lambda: {"machines": [MACHINE]},
        runtime_factory=lambda config, **kwargs: runtime,
        configuration_loader=lambda directory: object(),
        **options,
    )


async def wait_until(predicate):
    """在有限测试期限内等待跨线程状态生效。

    Args:
        predicate: 返回状态是否已满足的函数。

    Returns:
        None  # 条件已满足，否则测试超时失败
    """
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_concurrent_start_stop_is_idempotent_and_holds_mutation_guard(tmp_path, isolated_ownership):
    """反复启停不会重复构造任务，停止清理完成前持续拒绝写入。

    Args:
        tmp_path: pytest 临时目录。
        isolated_ownership: 使用临时锁路径的测试准备。

    Returns:
        None  # Runtime 仅启动和停止一次，写入在清理后才恢复
    """
    start_gate, stop_gate = Event(), Event()
    runtime = FakeRuntime(start_gate, stop_gate)
    host = create_host(tmp_path, runtime)
    try:
        results = await asyncio.gather(*(host.start() for _ in range(8)))
        assert all(result.success for result in results)
        await wait_until(runtime.start_entered.is_set)
        assert host.status == "starting"
        assert runtime.start_count == 1
        assert not (await host.run_mutation(lambda: Result.ok())).success

        # 核对宿主启动时的回调参数。
        assert set(runtime.runtime_callbacks) == {
            "notify_io_status",
            "notify_camera_state",
            "notify_cycle_progress",
            "notify_ocr_result",
            "notify_onsite_phase_closed",
            "notify_machine_status",
            "notify_machine_warning",
            "notify_cycle_finished",
        }
        assert callable(runtime.notify_system_failure)

        # 启动未完成时的停止请求不会被随后启动成功覆盖。
        await asyncio.gather(*(host.stop() for _ in range(8)))
        assert host.status == "stopping"
        assert not (await host.start()).success
        start_gate.set()
        await wait_until(runtime.stop_entered.is_set)
        assert not (await host.run_mutation(lambda: Result.ok())).success
        stop_gate.set()
        await wait_until(lambda: host.task is None)
        assert runtime.stop_count == 1
        assert host.status == "stopped"
        assert (await host.run_mutation(lambda: Result.ok())).success
    finally:
        start_gate.set()
        stop_gate.set()
        await host.shutdown()


@pytest.mark.asyncio
async def test_disconnected_sse_client_does_not_stop_monitoring(tmp_path, isolated_ownership):
    """客户端断线只释放订阅，监测继续到显式停止。

    Args:
        tmp_path: pytest 临时目录。
        isolated_ownership: 使用临时锁路径的测试准备。

    Returns:
        None  # 运行生命周期不受 SSE 连接数量影响
    """
    runtime = FakeRuntime()
    host = create_host(tmp_path, runtime)
    await host.start()
    await wait_until(lambda: host.status == "running")
    queue = host.subscribe()
    assert (await queue.get())["status"] == "running"
    host.unsubscribe(queue)
    assert host.status == "running"
    assert runtime.stop_count == 0
    await host.shutdown()
    assert runtime.stop_count == 1


@pytest.mark.asyncio
async def test_io_status_callback_publishes_complete_snapshots(tmp_path):
    """验证无活动周期时 IO 状态通知仍发布完整快照，重复断线通知不重复发布。

    Args:
        tmp_path: pytest 临时目录。

    Returns:
        返回示例：
            None  # 已发布断线与恢复状态，机器与周期保持为空
    """
    # 建立没有机器或活动周期的监测状态订阅。
    host = create_host(tmp_path, FakeRuntime())
    host.loop = asyncio.get_running_loop()
    host.status = "running"
    callbacks = host.create_runtime_callbacks({}, OrderedDict(), FakeRuntime())
    queue = host.subscribe()
    assert (await queue.get())["io_status"] is None

    # 从运行回调发布已确认断线的完整 API/SSE 快照。
    callbacks["notify_io_status"]("disconnected")
    snapshot = RuntimeSnapshot.model_validate(await queue.get())
    assert snapshot.status == "running"
    assert snapshot.io_status == "disconnected"
    assert snapshot.machines == []
    assert snapshot.cycles == []

    # 同一断线状态不重复发布，恢复后发布连接状态。
    callbacks["notify_io_status"]("disconnected")
    await asyncio.sleep(0)
    assert queue.empty()
    callbacks["notify_io_status"]("connected")
    restored = RuntimeSnapshot.model_validate_json(
        RuntimeSnapshot.model_validate(await queue.get()).model_dump_json()
    )
    assert restored.io_status == "connected"
    assert restored.sequence == snapshot.sequence + 1
    host.unsubscribe(queue)


@pytest.mark.asyncio
async def test_bounded_clients_receive_complete_latest_snapshot_after_gap(tmp_path):
    """慢客户端只保留最新完整状态，重新连接也无需旧事件历史。

    Args:
        tmp_path: pytest 临时目录。

    Returns:
        None  # 连接上限、队列上限和完整恢复均已验证
    """
    host = create_host(tmp_path, FakeRuntime(), max_clients=1, queue_capacity=2)
    await host.refresh_machines()
    queue = host.subscribe()
    with pytest.raises(RuntimeError):
        host.subscribe()
    for index in range(7):
        host.cycles = [{"machine_id": "1", "cycle_id": f"cycle-{index}"}]
        host.publish_snapshot()
    assert queue.qsize() <= 2
    snapshots = []
    while not queue.empty():
        snapshots.append(queue.get_nowait())
    assert snapshots[-1]["cycles"][0]["cycle_id"] == "cycle-6"
    assert snapshots[-1]["machines"][0]["id"] == "1"
    host.unsubscribe(queue)
    reconnected = host.subscribe()
    assert reconnected.get_nowait() == host.snapshot()
    await host.shutdown()
    assert reconnected.get_nowait() is None


def test_machine_initial_display_fields():
    """初始快照保留整体状态并使用未检测的相机状态。

    Args:
        无外部参数。

    Returns:
        None  # 展示字段和原有容量字段符合初始约定
    """
    machine = RuntimeHost.prepare_machine_states([MACHINE])[0]
    assert machine["camera_state"] == "未检测"
    assert machine["camera_error"] == ""
    assert machine["failure_reason"] == ""
    assert machine["warning_version"] == 0
    assert machine["status"] == "offline"
    assert machine["active_cycle_id"] is None
    assert machine["inflight_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("phase", "timed_out", "expected_summary"),
    [
        ("initialization", True, "OCR 初始化超时"),
        ("execution", True, "OCR 识别超时"),
        ("idle", True, "OCR 进程响应超时"),
        ("initialization", False, "OCR 初始化失败"),
        ("execution", False, "OCR 识别执行失败"),
        ("idle", False, "OCR 进程异常"),
        (None, False, "证据图片写入失败：磁盘空间不足"),
    ],
)
async def test_failure_summary_preserves_complete_diagnostic(tmp_path, phase, timed_out, expected_summary):
    """故障快照发布简短 OCR 原因并保留完整技术首因。

    Args:
        tmp_path: pytest 临时目录。
        phase: OCR 阶段，None 表示普通非 OCR 异常。
        timed_out: 是否超过 OCR 硬期限。
        expected_summary: 操作员应看到的简短原因。

    Returns:
        None  # 正式模型同时保留短原因和未经改写的技术诊断
    """
    from src.ocr.process import OcrProcessError

    # 构造包含内部诊断的 OCR 异常或可读的非 OCR 异常。
    runtime = FakeRuntime()
    diagnostic = f"OCR {phase} 故障：OCR 返回请求或帧身份不匹配：request=7"
    runtime.failure = OcrProcessError(diagnostic, phase=phase, timed_out=timed_out)
    if phase is None:
        diagnostic = "证据图片写入失败：磁盘空间不足"
        runtime.failure = OSError(diagnostic)

    # 经实际投递入口及正式模型验证对外故障字段。
    host = create_host(tmp_path, runtime)
    host.loop = asyncio.get_running_loop()
    host.post_runtime_failure(runtime)
    await asyncio.sleep(0)
    model = RuntimeSnapshot.model_validate_json(RuntimeSnapshot.model_validate(host.snapshot()).model_dump_json())
    assert model.failure_summary == expected_summary
    assert model.failure == diagnostic
    assert model.status == "stopping"


@pytest.mark.asyncio
async def test_warning_versions_count_notifications_and_reset_before_start(tmp_path, isolated_ownership):
    """同文案拒收递增版本，重复快照保留版本，新运行先清空旧事件。

    Args:
        tmp_path: pytest 临时目录。
        isolated_ownership: 隔离硬件锁。

    Returns:
        None  # 版本及正式序列化字段满足告警身份约定
    """
    start_gate = Event()
    runtime = FakeRuntime(start_gate=start_gate)
    host = create_host(tmp_path, runtime)
    host.loop = asyncio.get_running_loop()
    await host.refresh_machines()
    machines = {"1": host.machine_states[0]}
    cycles = OrderedDict()
    runtime_callbacks = host.create_runtime_callbacks(machines, cycles, runtime)

    # 两次真实通知使用相同文案但产生不同版本。
    for version in (1, 2):
        runtime_callbacks["notify_machine_warning"]("1", "后台处理积压，本次启动未采集，请暂停换带")
        await asyncio.sleep(0)
        assert host.snapshot()["machines"][0]["warning_version"] == version
    host.collect_runtime_snapshot(runtime, machines, cycles)
    await asyncio.sleep(0)
    model = RuntimeSnapshot.model_validate_json(RuntimeSnapshot.model_validate(host.snapshot()).model_dump_json())
    assert model.machines[0].warning_version == 2
    assert model.failure_summary == ""
    assert model.cleanup_failed is False

    # 首个 starting 快照不能组合新运行身份与旧警告。
    try:
        result = await host.start()
        assert result.data["status"] == "starting"
        assert result.data["started_at"]
        assert result.data["machines"][0]["warning"] == ""
        assert result.data["machines"][0]["warning_version"] == 0
    finally:
        start_gate.set()
        await host.shutdown()
    assert host.failure == ""
    assert host.failure_summary == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("initializing", [False, True])
@pytest.mark.parametrize("cleanup_failure", [False, True])
async def test_system_failure_published_before_blocked_cleanup(
    tmp_path,
    isolated_ownership,
    initializing,
    cleanup_failure,
):
    """初始化和运行故障在资源释放阻塞期间已经发布首因。

    Args:
        tmp_path: pytest 临时目录。
        isolated_ownership: 隔离硬件锁。
        initializing: 是否在真实 start 初始化阶段触发故障。
        cleanup_failure: 是否在释放期间追加清理失败。

    Returns:
        None  # 提前发布 stopping、完整首因和短原因，清理失败禁止重启
    """
    from src.config_util import AppConfig
    from src.ocr.process import OcrProcessError
    from src.runtime.system_runtime import SystemRuntime

    cleanup_entered = Event()
    cleanup_release = Event()
    runtime = SystemRuntime(
        AppConfig(
            database_path=tmp_path / "data.sqlite3",
            evidence_directory=tmp_path / "evidence",
            mvs_development_directory=tmp_path,
        )
    )
    root = OcrProcessError(
        "原始 OCR 故障诊断",
        phase="initialization" if initializing else "execution",
        timed_out=True,
    )
    runtime.settle_ocr_failure = AsyncMock()

    async def release_resources():
        """在门控放行后完成测试清理。

        Args:
            无外部参数。

        Returns:
            None  # 资源释放已放行
        """
        cleanup_entered.set()
        while not cleanup_release.is_set():
            await asyncio.sleep(0.005)
        if cleanup_failure:
            runtime.releasing_resources = True
            runtime.handle_system_failure(RuntimeError("后续资源释放失败"))

    runtime._shutdown_system_and_release_resources = release_resources
    if initializing:
        runtime.database.initialize = Mock(side_effect=root)
    else:
        async def start_runtime(notify_system_failure=None, **runtime_callbacks):
            """登记宿主回调并开放测试运行入口。

            Args:
                notify_system_failure: 系统故障通知。
                runtime_callbacks: 按启动参数名组织的宿主机器状态回调。

            Returns:
                None  # 运行时已就绪
            """
            runtime.runtime_loop = asyncio.get_running_loop()
            runtime.notify_system_failure = notify_system_failure
            runtime.accepting_signals = True
        runtime.start = start_runtime

    # 使用宿主持有的锁启动真实故障处理流程。
    host = create_host(tmp_path, runtime)
    runtime.hardware_lock = Mock()
    try:
        await host.start()
        if not initializing:
            await wait_until(lambda: host.status == "running")
            runtime.runtime_loop.call_soon_threadsafe(runtime.handle_system_failure, root)
        await wait_until(cleanup_entered.is_set)
        await wait_until(lambda: host.failure == str(root))
        assert host.status == "stopping"
        assert host.snapshot()["running"] is True
        assert host.task is not None
        assert not (await host.run_mutation(lambda: Result.ok())).success
        assert not (await host.start()).success

        # 正式模型保留完整首因、短原因和最终清理状态。
        expected_summary = "OCR 初始化超时" if initializing else "OCR 识别超时"
        assert host.failure_summary == expected_summary
        cleanup_release.set()
        await wait_until(lambda: host.task is None)
        model = RuntimeSnapshot.model_validate_json(RuntimeSnapshot.model_validate(host.snapshot()).model_dump_json())
        assert model.status == "failed"
        assert model.failure == str(root)
        assert model.failure_summary == expected_summary
        assert model.cleanup_failed is cleanup_failure
        if cleanup_failure:
            assert not (await host.start()).success
            with pytest.raises(HardwareOwnershipError):
                HardwareOwnershipLock().acquire()
    finally:
        cleanup_release.set()
        await host.shutdown()
        if host.retained_lock is not None:
            host.retained_lock.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [None, "", "相机设备故障"])
async def test_machine_failure_snapshot_and_status_callback(tmp_path, reason):
    """已有状态回调立即发布机器故障并保留正式序列化字段。

    Args:
        tmp_path: pytest 临时目录。
        reason: 运行时已有的机器故障原因。

    Returns:
        None  # 状态和周期错误不反推机器故障，模型保留发布值
    """
    host = create_host(tmp_path, FakeRuntime())
    host.loop = asyncio.get_running_loop()
    await host.refresh_machines()
    machines = {"1": host.machine_states[0]}
    machine = SimpleNamespace(
        machine_failure_reason=reason,
        active_cycle_id=None,
        waiting_cycle_reset=False,
        cycle_contexts={},
    )
    runtime = SimpleNamespace(machines={"1": machine})

    # 添加相机错误和失败周期，独立验证机器故障来源。
    cycles = OrderedDict()
    cycle = host.ensure_runtime_cycle(cycles, "1", "failed-cycle")
    cycle.update(state="FAILED", errors=["普通周期失败"])
    machines["1"]["camera_error"] = "相机连接失败"
    runtime_callbacks = host.create_runtime_callbacks(machines, cycles, runtime)
    previous_sequence = host.sequence
    runtime_callbacks["notify_machine_status"]("1", "fault")
    await asyncio.sleep(0)
    assert host.sequence > previous_sequence
    assert host.snapshot()["machines"][0]["failure_reason"] == (reason or "")

    # 通过 HTTP 和 SSE 共用的正式模型进行 JSON 序列化。
    snapshot = RuntimeSnapshot.model_validate(host.snapshot())
    restored = RuntimeSnapshot.model_validate_json(snapshot.model_dump_json())
    assert restored.machines[0].failure_reason == (reason or "")
    assert restored.machines[0].status == "fault"
    del host.machine_states[0]["failure_reason"]
    assert RuntimeSnapshot.model_validate(host.snapshot()).machines[0].failure_reason == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["stopped", "failed", "cleanup_failed"])
async def test_stop_clears_only_successful_display_fields(tmp_path, isolated_ownership, outcome):
    """停止中和失败收尾保留展示字段，正常停止只清理展示字段。

    Args:
        tmp_path: pytest 临时目录。
        isolated_ownership: 使用临时锁路径的测试准备。
        outcome: 本次停止的最终结果。

    Returns:
        None  # 故障、资源锁和真实周期占用按停止结果保留
    """
    stop_gate = Event()
    runtime = FakeRuntime(stop_gate=stop_gate)
    cycle = SimpleNamespace(
        state=CycleState.FAILED,
        start_time=None,
        finish_time=None,
        errors=["周期失败"],
        final_frequency=None,
    )
    runtime.machines["1"] = SimpleNamespace(
        machine_failure_reason="相机故障原因",
        active_cycle_id="retained-cycle",
        waiting_cycle_reset=True,
        cycle_contexts={"retained-cycle": SimpleNamespace(cycle=cycle)},
    )
    host = create_host(tmp_path, runtime)
    try:
        # 启动并保存相机展示，等待清理门控进入停止中。
        await host.start()
        await wait_until(lambda: host.status == "running")
        runtime.runtime_callbacks["notify_camera_state"]("1", "相机故障", "相机错误")
        runtime.runtime_callbacks["notify_machine_status"]("1", "fault")
        await asyncio.sleep(0)
        await host.stop()
        await wait_until(runtime.stop_entered.is_set)
        assert host.status == "stopping"
        assert host.machine_states[0]["failure_reason"] == "相机故障原因"
        assert host.machine_states[0]["camera_state"] == "相机故障"
        assert host.machine_states[0]["camera_error"] == "相机错误"
        assert not (await host.start()).success
        assert not (await host.run_mutation(lambda: Result.ok())).success

        # 放行指定结果的清理，检查最终快照。
        if outcome == "failed":
            runtime.failure = RuntimeError("OCR 整轮硬超时")
        runtime.cleanup_failed = outcome == "cleanup_failed"
        stop_gate.set()
        await wait_until(lambda: host.task is None)
        machine = host.snapshot()["machines"][0]
        assert machine["active_cycle_id"] == "retained-cycle"
        assert machine["inflight_count"] == 1
        assert machine["waiting_cycle_reset"] is True
        if outcome == "stopped":
            assert host.status == "stopped"
            assert machine["camera_state"] == "未检测"
            assert machine["camera_error"] == ""
            assert machine["failure_reason"] == ""
            assert machine["status"] == "offline"
        else:
            assert host.status == "failed"
            assert machine["camera_state"] == "相机故障"
            assert machine["camera_error"] == "相机错误"
            assert machine["failure_reason"] == "相机故障原因"
            assert machine["status"] == "fault"
        if outcome == "cleanup_failed":
            assert not (await host.start()).success
            assert not (await host.run_mutation(lambda: Result.ok())).success
            with pytest.raises(HardwareOwnershipError):
                HardwareOwnershipLock().acquire()
    finally:
        stop_gate.set()
        if host.retained_lock:
            host.retained_lock.release()
        await host.shutdown()


@pytest.mark.asyncio
async def test_overlapping_cycles_keep_final_frequency_and_order(tmp_path):
    """旧周期晚到结果不会覆盖新现场周期，结束快照保留频率和识别文字。

    Args:
        tmp_path: pytest 临时目录。

    Returns:
        None  # 两个周期的阶段、结果和顺序保持独立
    """
    host = create_host(tmp_path, FakeRuntime())
    host.loop = asyncio.get_running_loop()
    await host.refresh_machines()
    machines = {"1": host.machine_states[0]}
    cycles = OrderedDict()
    old = SimpleNamespace(
        state=CycleState.RUNNING, start_time="2026-10-03T10:00:00Z", finish_time=None,
        errors=[], final_frequency=SimpleNamespace(value_hz=50.25),
    )
    new = SimpleNamespace(
        state=CycleState.RUNNING, start_time="2026-10-03T10:00:01Z", finish_time=None,
        errors=[], final_frequency=None,
    )
    machine = SimpleNamespace(
        machine_failure_reason=None,
        active_cycle_id="old",
        waiting_cycle_reset=False,
        cycle_contexts={"old": SimpleNamespace(cycle=old)},
    )
    runtime = SimpleNamespace(machines={"1": machine})

    # 保存旧周期的启动进度和关闭状态。
    runtime_callbacks = host.create_runtime_callbacks(machines, cycles, runtime)
    runtime_callbacks["notify_cycle_progress"]("1", "old", ProgressStage.CYCLE_START, ProgressStatus.SUCCESS)
    runtime_callbacks["notify_onsite_phase_closed"]("1", "old")

    # 切换现场周期并保存新周期进度。
    machine.active_cycle_id = "new"
    machine.cycle_contexts["new"] = SimpleNamespace(cycle=new)
    runtime_callbacks["notify_cycle_progress"]("1", "new", ProgressStage.CYCLE_START, ProgressStatus.SUCCESS)

    # 保存晚到的旧周期文字和存储结果。
    old.state = CycleState.COMMITTED
    runtime_callbacks["notify_ocr_result"]("1", "old", ("ABC",))
    runtime_callbacks["notify_cycle_progress"]("1", "old", ProgressStage.EVIDENCE_STORAGE, ProgressStatus.SUCCESS)

    # 回收旧周期并获取完整快照。
    del machine.cycle_contexts["old"]
    host.collect_runtime_snapshot(runtime, machines, cycles)
    await asyncio.sleep(0)
    snapshot = host.snapshot()
    assert snapshot["machines"][0]["active_cycle_id"] == "new"
    assert [cycle["cycle_id"] for cycle in snapshot["cycles"]] == ["old", "new"]
    assert snapshot["cycles"][0]["final_frequency_hz"] == 50.25
    assert snapshot["cycles"][0]["recognized_lines"] == ["ABC"]
    assert snapshot["cycles"][0]["state"] == "COMMITTED"
    assert snapshot["cycles"][1]["recognized_lines"] == []


@pytest.mark.asyncio
async def test_cancelled_write_keeps_start_serialized_until_write_finishes(tmp_path, isolated_ownership):
    """HTTP 请求取消不允许后台写入尚未完成时启动监测。

    Args:
        tmp_path: pytest 临时目录。
        isolated_ownership: 使用临时锁路径的测试准备。

    Returns:
        None  # 取消后仍等待写入线程结束才释放启动锁
    """
    host = create_host(tmp_path, FakeRuntime())
    entered, finished = Event(), Event()
    def mutate():
        """模拟可控的配置落盘过程。

        Args:
            无外部参数。

        Returns:
            Result(...)  # 测试配置写入完成
        """
        entered.set()
        finished.wait(3)
        return Result.ok()
    mutation = asyncio.create_task(host.run_mutation(mutate))
    await wait_until(entered.is_set)
    mutation.cancel()
    start = asyncio.create_task(host.start())
    await asyncio.sleep(0.01)
    mutation.cancel()
    await asyncio.sleep(0.02)
    assert not start.done()
    finished.set()
    with pytest.raises(asyncio.CancelledError):
        await mutation
    assert (await start).success
    await host.shutdown()


@pytest.mark.asyncio
async def test_cleanup_failure_retains_owner_and_blocks_restart(tmp_path, isolated_ownership):
    """设备清理失败后保留所有权，禁止重启或编辑直到进程退出。

    Args:
        tmp_path: pytest 临时目录。
        isolated_ownership: 使用临时锁路径的测试准备。

    Returns:
        None  # 清理失败明确可见，其他实例仍无法取得设备
    """
    runtime = FakeRuntime()
    runtime.cleanup_failed = True
    host = create_host(tmp_path, runtime)
    try:
        await host.start()
        await wait_until(lambda: host.status == "running")
        await host.stop()
        await wait_until(lambda: host.task is None)
        assert host.cleanup_failed
        assert host.is_active
        assert host.status == "failed"
        assert not (await host.start()).success
        assert not (await host.run_mutation(lambda: Result.ok())).success
        with pytest.raises(HardwareOwnershipError):
            HardwareOwnershipLock().acquire()
    finally:
        if host.retained_lock:
            host.retained_lock.release()
        await host.shutdown()


@pytest.mark.asyncio
async def test_host_keeps_ocr_root_when_cleanup_fails(tmp_path, isolated_ownership):
    """宿主展示 OCR 首因并独立保留禁止重启状态。

    Args:
        tmp_path: 临时目录。
        isolated_ownership: 隔离设备锁。

    Returns:
        None  # 清理失败未覆盖 OCR 原始故障
    """
    runtime = FakeRuntime()
    runtime.failure = RuntimeError("OCR 整轮硬超时")
    runtime.cleanup_failed = True
    host = create_host(tmp_path, runtime)
    try:
        await host.start()
        await wait_until(lambda: host.task is None)
        assert host.failure == "OCR 整轮硬超时"
        assert host.cleanup_failed
        assert not (await host.start()).success
    finally:
        if host.retained_lock:
            host.retained_lock.release()
        await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("initializing", [False, True])
async def test_host_finishes_failed_cleanup_while_real_ocr_call_remains(
    tmp_path,
    isolated_ownership,
    initializing,
    capture_executor,
):
    """真实宿主循环结束时保留未结束的 OCR 操作、周期及设备所有权。

    Args:
        capture_executor: 测试用独立采集线程池。
        tmp_path: 临时数据库目录。
        isolated_ownership: 隔离硬件锁。
        initializing: 是否在初始化阶段制造残留调用。

    Returns:
        None  # 不释放阻塞也能结束宿主运行任务，迟到调用不再交付业务
    """
    from src.ocr.process import OcrProcessError
    from test_machine_direct_storage import create_background_runtime

    entered = Event()
    release = Event()
    resources = {}

    def block_operation(*arguments):
        """持有实际 OCR 调用，直到测试明确放行。

        Args:
            arguments: 初始化或识别参数。

        Returns:
            None  # 测试放行后返回的迟到结果
        """
        entered.set()
        assert release.wait(10)

    def create_runtime(configuration, *, hardware_lock, ocr_config_path):
        """在真实宿主线程内创建运行时及测试机器。

        Args:
            configuration: 宿主传来的配置替身。
            hardware_lock: 宿主已经取得的设备锁。
            ocr_config_path: 宿主传来的 OCR 路径。

        Returns:
            SystemRuntime(...)  # 保留真实故障、停止及存储流程
        """
        runtime, machine = create_background_runtime(tmp_path / "runtime", capture_executor)
        runtime.hardware_lock = hardware_lock
        runtime.runtime_loop = asyncio.get_running_loop()
        runtime.text_recognizer = machine.text_recognizer
        runtime.modbus_client = SimpleNamespace(disconnect=AsyncMock())
        recognizer = runtime.text_recognizer
        recognizer.ocr_pool.workers[0].initialize = block_operation
        recognizer.recognize_qualified_frames = block_operation
        recognizer.close_async = AsyncMock(side_effect=RuntimeError("测试 OCR 回收失败"))
        resources.update(runtime=runtime, machine=machine, manager=recognizer.ocr_pool.workers[0])

        async def start(notify_system_failure=None, **runtime_callbacks):
            """进入真实 OCR 异步接口，跳过现场硬件初始化。

            Args:
                notify_system_failure: 可选系统故障通知。
                runtime_callbacks: 按启动参数名组织的宿主状态回调。

            Returns:
                None  # 测试运行已开始或初始化已中止
            """
            runtime.notify_system_failure = notify_system_failure
            if initializing:
                await recognizer.initialize_async()
            else:
                runtime.has_started = True
                await runtime.handle_start("1")

        runtime.start = start
        return runtime

    host = RuntimeHost(
        tmp_path,
        lambda: {"machines": [MACHINE]},
        runtime_factory=create_runtime,
        configuration_loader=lambda directory: object(),
    )
    try:
        await host.start()
        await wait_until(entered.is_set)
        runtime = resources["runtime"]
        machine = resources["machine"]
        manager = resources["manager"]
        source_id = manager.operation.cycle_id
        root = OcrProcessError("测试 OCR 原始故障", machine_id="1", cycle_id=source_id)
        runtime.runtime_loop.call_soon_threadsafe(runtime.handle_system_failure, root)

        # 阻塞保持不动，等待真实 asyncio.run 返回并关闭其事件循环。
        await wait_until(lambda: host.task is None)
        assert not release.is_set()
        assert runtime.runtime_loop.is_closed()
        assert manager.operation.thread.is_alive()
        assert manager.operation.thread.daemon
        assert host.runtime is runtime
        assert host.cleanup_failed
        assert host.failure == str(root)
        assert not (await host.start()).success
        runtime.modbus_client.disconnect.assert_awaited_once()
        runtime.camera_sdk.close.assert_called_once()
        assert runtime.database.anchor_connection is None
        if not initializing:
            assert source_id in machine.cycle_contexts
            assert host.snapshot()["machines"][0]["inflight_count"] == 1
            assert manager.has_pending_operation("1", source_id)
        with pytest.raises(HardwareOwnershipError):
            HardwareOwnershipLock().acquire()

        # 迟到操作结束只更新线程状态，不访问已经关闭的循环或恢复监测。
        release.set()
        await asyncio.to_thread(manager.operation.thread.join, 2)
        assert not manager.operation.thread.is_alive()
        assert manager.operation.result is None
        assert manager.operation.arguments == ()
        assert host.cleanup_failed
        await host.shutdown()
    finally:
        release.set()
        if resources:
            await asyncio.to_thread(resources["manager"].operation.thread.join, 2)
        await host.shutdown()
        if host.retained_lock is not None:
            host.retained_lock.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("before_creation", [False, True])
async def test_host_exit_interrupts_real_ocr_initialization(tmp_path, isolated_ownership, before_creation):
    """初始化中或 Runtime 尚未创建时退出都不会丢失中止意图。

    Args:
        tmp_path: 临时目录。
        isolated_ownership: 隔离设备锁。
        before_creation: 是否在 Runtime 创建前退出。

    Returns:
        None  # 宿主与真实 OCR 子进程均正常收尾
    """
    from test_ocr_process import create_manager, wait_for_file

    # 创建会停在初始化阶段的真实 OCR 进程及宿主。
    manager = create_manager(tmp_path, "init_hang")
    runtime = InitializingOcrRuntime(manager)
    host = create_host(tmp_path, runtime)
    loader_entered, loader_release = Event(), Event()

    def load_after_release(directory):
        """阻塞配置准备以控制 Runtime 创建时刻。

        Args:
            directory: 配置目录。

        Returns:
            object()  # 测试配置占位
        """
        loader_entered.set()
        assert loader_release.wait(3)
        return object()

    # 按场景暂停配置加载，或直接进入 OCR 初始化。
    if before_creation:
        host.configuration_loader = load_after_release
    await host.start()
    try:
        if before_creation:
            await wait_until(loader_entered.is_set)
        else:
            await asyncio.to_thread(wait_for_file, tmp_path / "initialized")

        # 请求退出，再放行配置加载，核对退出请求没有丢失。
        shutdown = asyncio.create_task(host.shutdown())
        await asyncio.sleep(0)
        loader_release.set()
        await asyncio.wait_for(shutdown, 5)
        assert runtime.application_exit
        assert runtime.stop_entered.is_set()
        assert not host.failure
        assert not host.cleanup_failed
        if before_creation:
            assert manager.process_id is None
        else:
            assert not manager._supervisor.is_alive()
    finally:
        loader_release.set()
        await host.shutdown()


@pytest.mark.asyncio
async def test_start_failure_releases_owner_without_starting_devices(tmp_path, isolated_ownership):
    """启动配置读取失败时释放所有权，允许修正配置后再次启动。

    Args:
        tmp_path: pytest 临时目录。
        isolated_ownership: 使用临时锁路径的测试准备。

    Returns:
        None  # 故障已展示且未创建任何硬件运行对象
    """
    runtime = FakeRuntime()
    host = create_host(tmp_path, runtime)
    host.configuration_loader = Mock(side_effect=ValueError("测试配置错误"))
    await host.start()
    await wait_until(lambda: host.task is None)
    assert host.status == "failed"
    assert host.failure == "测试配置错误"
    assert runtime.start_count == 0
    with HardwareOwnershipLock():
        assert not host.is_active
    await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["initialization", "worker"])
async def test_runtime_failure_chain_keeps_traceback_at_host(tmp_path, monkeypatch, caplog, failure_stage):
    """验证初始化和后台任务故障传至宿主后各保留一份原始堆栈。

    Args:
        tmp_path: pytest 临时目录。
        monkeypatch: pytest 依赖替换工具。
        caplog: pytest 日志捕获工具。
        failure_stage: 模拟初始化或后台任务失败。

    Returns:
        None  # 简短错误保留原因，宿主记录唯一完整 traceback
    """
    from src.config_util import AppConfig
    from src.runtime.system_runtime import SystemRuntime

    async def fail_operation():
        """在后台任务边界抛出可定位异常。

        Args:
            无外部参数。

        Returns:
            None  # 本测试直接抛出异常
        """
        raise RuntimeError("测试后台任务故障")

    async def run_failure_chain():
        """运行真实异常传播边界，替换硬件和资源清理。

        Args:
            无外部参数。

        Returns:
            None  # 原始故障继续传给宿主
        """
        # 创建独立运行时，不初始化数据库或设备。
        config = AppConfig(
            database_path=tmp_path / "records.sqlite3",
            evidence_directory=tmp_path / "evidence",
            mvs_development_directory=tmp_path,
        )
        runtime = SystemRuntime(config, hardware_lock=Mock())
        runtime._shutdown_system_and_release_resources = AsyncMock()
        runtime.stop = AsyncMock()
        try:
            if failure_stage == "initialization":
                runtime.database.initialize = Mock(side_effect=RuntimeError("测试初始化故障"))
                await runtime.start()
            else:
                await runtime.run_worker("测试任务", fail_operation)
                await runtime.wait_for_failure()
        finally:
            if runtime.shutdown_task is not None:
                await runtime.shutdown_task

    # 使用真实宿主异常边界收集运行线程传播的故障。
    host = create_host(tmp_path, FakeRuntime())
    monkeypatch.setattr(host, "run_runtime_thread", lambda: asyncio.run(run_failure_chain()))
    await host.run_monitoring()
    traceback_records = [record for record in caplog.records if record.exc_info]
    assert host.status == "failed"
    assert len(traceback_records) == 1
    assert traceback_records[0].name == "src.runtime.runtime_host"
    expected_reason = "测试初始化故障" if failure_stage == "initialization" else "测试后台任务故障"
    assert expected_reason in host.failure
    assert caplog.text.count("Traceback (most recent call last)") == 1


def test_snapshot_schema_rejects_missing_cycle_identity():
    """显式快照模型拒绝不能按周期恢复的事件数据。

    Args:
        无外部参数。

    Returns:
        None  # 缺失 周期编号 的周期不会被当作有效 SSE 数据
    """
    from pydantic import ValidationError
    from src.api.models import RuntimeCycle
    with pytest.raises(ValidationError):
        RuntimeCycle.model_validate({"machine_id": "1", "state": "RUNNING"})


@pytest.mark.asyncio
async def test_repeated_monitor_cancellation_waits_for_real_cleanup(tmp_path, isolated_ownership):
    """多次取消宿主任务仍先停止工作线程并等清理结束。

    Args:
        tmp_path: pytest 临时目录。
        isolated_ownership: 使用临时锁路径的测试准备。

    Returns:
        None  # 取消期间保持停止中，真正清理后才解除写入保护
    """
    stop_gate = Event()
    runtime = FakeRuntime(stop_gate=stop_gate)
    host = create_host(tmp_path, runtime)
    await host.start()
    await wait_until(lambda: host.status == "running")
    task = host.task
    try:
        task.cancel()
        await wait_until(runtime.stop_entered.is_set)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
        assert host.status == "stopping"
        assert host.is_active
        assert not (await host.run_mutation(lambda: Result.ok())).success
        stop_gate.set()
        await task
        assert runtime.stop_count == 1
        assert host.task is None
        assert not host.is_active
    finally:
        stop_gate.set()
        await host.shutdown()


@pytest.mark.asyncio
async def test_machine_baseline_is_read_under_hardware_ownership(tmp_path, isolated_ownership):
    """机器列表与运行配置在相同所有权锁内读取，其他实例不能插入新机器。

    Args:
        tmp_path: pytest 临时目录。
        isolated_ownership: 使用临时锁路径的测试准备。

    Returns:
        None  # 构造回调的机器基线不会落后于真实运行时机器列表
    """
    entered, finish_read = Event(), Event()
    def read_machines():
        """在持锁读取期间等待测试检查竞争状态。

        Args:
            无外部参数。

        Returns:
            dict  # 当前机器配置快照
        """
        entered.set()
        finish_read.wait(3)
        return {"machines": [MACHINE]}
    host = create_host(tmp_path, FakeRuntime())
    host.machine_reader = read_machines
    await host.start()
    try:
        await wait_until(entered.is_set)
        with pytest.raises(HardwareOwnershipError):
            HardwareOwnershipLock().acquire()
        finish_read.set()
        await wait_until(lambda: host.status == "running")
        assert host.snapshot()["machines"][0]["id"] == "1"
    finally:
        finish_read.set()
        await host.shutdown()


@pytest.mark.asyncio
async def test_reclaimed_failed_cycle_keeps_terminal_metadata(tmp_path):
    """确认周期在下次轮询前回收时，快照仍保留其最终状态字段。

    Args:
        tmp_path: pytest 临时目录。

    Returns:
        None  # 最后错误、结束时间和频率不会被快速回收丢失
    """
    from src.runtime.machine_runtime import CycleContext, MachineRuntime

    # 创建一个可以立即回收的失败周期和真实宿主回调。
    host = create_host(tmp_path, FakeRuntime())
    host.loop = asyncio.get_running_loop()
    await host.refresh_machines()
    machines = {"1": host.machine_states[0]}
    cycles = OrderedDict()
    cycle = SimpleNamespace(
        cycle_id="fast-failed", machine_id="1", state=CycleState.RUNNING,
        start_time="start", finish_time=None, errors=[], final_frequency=None, ocr_result=None,
    )
    machine = MachineRuntime.__new__(MachineRuntime)
    machine.config = SimpleNamespace(max_inflight_cycles=2)
    machine.machine_failure_reason = None
    machine.machine_config = SimpleNamespace(machine_id="1", machine_name="一号机")
    machine.text_recognizer = SimpleNamespace(has_pending_operation=lambda *arguments: False)
    machine.active_cycle_id = None
    machine.waiting_cycle_reset = False
    machine.cycle_contexts = {cycle.cycle_id: CycleContext(cycle)}
    machine.state_changed = asyncio.Event()
    runtime = SimpleNamespace(machines={"1": machine})
    runtime_callbacks = host.create_runtime_callbacks(machines, cycles, runtime)
    machine.notify_cycle_finished = runtime_callbacks["notify_cycle_finished"]
    runtime_callbacks["notify_cycle_progress"](
        "1",
        cycle.cycle_id,
        ProgressStage.IMAGE_CAPTURE,
        ProgressStatus.FAILED,
    )

    # 设置周期最终结果，并在宿主下次轮询前释放周期。
    cycle.state = CycleState.FAILED
    cycle.errors = ["本轮未采集到图像"]
    cycle.finish_time = "finish"
    cycle.final_frequency = SimpleNamespace(value_hz=42.5)
    machine.release_finished_cycle(cycle.cycle_id)
    await asyncio.sleep(0)

    # 核对回调已保存最终字段，且机器容量已释放。
    result = host.snapshot()["cycles"][0]
    assert result["state"] == "FAILED"
    assert result["errors"] == ["本轮未采集到图像"]
    assert result["finish_time"] == "finish"
    assert result["final_frequency_hz"] == 42.5
    assert host.snapshot()["machines"][0]["inflight_count"] == 0


@pytest.mark.asyncio
async def test_group_cancellation_cannot_orphan_executor_work(tmp_path, isolated_ownership):
    """模拟事件循环退出时取消所有新任务，真实监测线程仍完成释放。

    Args:
        tmp_path: pytest 临时目录。
        isolated_ownership: 使用临时锁路径的测试准备。

    Returns:
        None  # 所有 asyncio 任务结束前真实 Runtime.stop 已完成
    """
    runtime = FakeRuntime()
    host = create_host(tmp_path, runtime)
    original_tasks = asyncio.all_tasks()
    await host.start()
    await wait_until(lambda: host.status == "running")
    monitoring_tasks = asyncio.all_tasks() - original_tasks
    for task in monitoring_tasks:
        task.cancel()
    await asyncio.gather(*monitoring_tasks, return_exceptions=True)
    assert runtime.stop_count == 1
    assert host.task is None
    assert not host.is_active
    await host.shutdown()


@pytest.mark.asyncio
async def test_cancel_before_first_run_does_not_leave_starting_state(tmp_path, isolated_ownership):
    """任务首次调度前取消时不残留启动锁，也不创建硬件运行实例。

    Args:
        tmp_path: pytest 临时目录。
        isolated_ownership: 使用临时锁路径的测试准备。

    Returns:
        None  # 宿主回到停止状态，退出流程可以完成
    """
    runtime = FakeRuntime()
    host = create_host(tmp_path, runtime)
    await host.start()
    task = host.task
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert runtime.start_count == 0
    assert host.task is None
    assert host.status == "stopped"
    await host.shutdown()
