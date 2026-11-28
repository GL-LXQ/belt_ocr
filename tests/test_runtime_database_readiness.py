"""验证运行数据库初始化完成后才向接口发布运行对象。"""

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace

from src.config_util import AppConfig
from src.runtime import runtime_host as runtime_host_module
from src.runtime.runtime_host import RuntimeHost
from src.runtime.system_runtime import SystemRuntime


class FakeHardwareLock:
    """模拟运行期间持有的设备锁。"""

    def acquire(self) -> None:
        return None

    def release(self) -> None:
        return None


class BlockingRuntime:
    """在数据库就绪通知前暂停启动的运行对象。"""

    def __init__(self, host: RuntimeHost) -> None:
        self.host = host
        self.database = SimpleNamespace(abnormal_event_repo=SimpleNamespace())
        self.machines = {}
        self.failure = None
        self.cleanup_failed = False
        self.start_entered = asyncio.Event()
        self.allow_database_publish = asyncio.Event()
        self.database_visible_before_publish = None
        self.database_visible_after_publish = None
        self.request_stop_calls = 0

    async def start(self, **callbacks) -> None:
        self.database_visible_before_publish = self.host.get_runtime_database()
        self.start_entered.set()
        await self.allow_database_publish.wait()
        callbacks["notify_runtime_ready"](self)
        self.database_visible_after_publish = self.host.get_runtime_database()

    async def stop(self) -> None:
        return None

    def request_stop(self, application_exit: bool = False) -> None:
        self.request_stop_calls += 1


class FakeDatabase:
    """模拟已完成初始化的数据库。"""

    def initialize(self, *, check_current_month: bool) -> None:
        assert check_current_month


class FakeRecognizer:
    """模拟启动阶段使用的文字识别器。"""

    def set_failure_handler(self, handler) -> None:
        return None


class FakeRuntimeHardwareLock:
    """模拟运行时使用的设备锁。"""

    def acquire(self) -> None:
        return None


def test_system_runtime_ready_callback_receives_runtime_object(tmp_path: Path) -> None:
    """验证 SystemRuntime.start 传递运行对象而不是数据库对象。"""

    class StopAfterCallback(RuntimeError):
        pass

    runtime = SystemRuntime.__new__(SystemRuntime)
    runtime.config = SimpleNamespace(evidence_directory=tmp_path / "evidence")
    runtime.database = FakeDatabase()
    runtime.hardware_lock = FakeRuntimeHardwareLock()
    runtime.text_recognizer = FakeRecognizer()
    runtime.has_started = False
    runtime.start_requested = False
    runtime.shutdown_task = None
    runtime.failure = None
    runtime.stop_requested = threading.Event()
    runtime.runtime_loop = None
    runtime.notify_system_failure = None
    runtime.notify_io_status = None
    received_runtime = None

    def record_runtime_ready(value) -> None:
        nonlocal received_runtime
        received_runtime = value
        raise StopAfterCallback()

    runtime.handle_system_failure = lambda error: None

    async def fake_stop() -> None:
        return None

    runtime.stop = fake_stop

    async def scenario() -> None:
        try:
            await runtime.start(notify_runtime_ready=record_runtime_ready)
        except StopAfterCallback:
            return
        raise AssertionError("启动应在就绪回调中停止测试流程")

    asyncio.run(scenario())
    assert received_runtime is runtime


def test_runtime_database_is_hidden_until_database_initialization_finishes(monkeypatch) -> None:
    """验证启动数据库初始化期间接口不会取得未就绪的运行数据库。"""

    async def scenario() -> None:
        configuration = AppConfig(
            database_path=Path("runtime.db"),
            evidence_directory=Path("evidence"),
            mvs_development_directory=Path("."),
        )
        runtime_holder: list[BlockingRuntime] = []

        def create_runtime(*args, **kwargs) -> BlockingRuntime:
            runtime = BlockingRuntime(host)
            runtime_holder.append(runtime)
            return runtime

        host = RuntimeHost(
            configuration_directory=Path("."),
            machine_reader=lambda: {"machines": []},
            runtime_factory=create_runtime,
            configuration_loader=lambda directory: configuration,
        )
        host.loop = asyncio.get_running_loop()
        monkeypatch.setattr(runtime_host_module, "HardwareOwnershipLock", FakeHardwareLock)

        task = asyncio.create_task(host.run_runtime())
        runtime = None
        for _ in range(100):
            if runtime_holder:
                runtime = runtime_holder[0]
                if runtime.start_entered.is_set():
                    break
            await asyncio.sleep(0.001)

        assert runtime is not None
        await runtime.start_entered.wait()
        assert runtime.database_visible_before_publish is None
        assert host.get_runtime_database() is None

        # 模拟数据库初始化期间已经收到停止请求。
        host.stop_requested.set()
        runtime.allow_database_publish.set()
        for _ in range(100):
            if runtime.database_visible_after_publish is not None:
                break
            await asyncio.sleep(0.001)

        assert runtime.database_visible_after_publish is runtime.database
        assert runtime.request_stop_calls == 1
        await task

    asyncio.run(scenario())
