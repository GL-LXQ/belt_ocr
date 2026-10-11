"""验证运行数据库初始化完成后才向接口发布运行对象。"""

import asyncio
from pathlib import Path

from src.config_util import AppConfig
from src.runtime import runtime_host as runtime_host_module
from src.runtime.runtime_host import RuntimeHost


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
        self.database = object()
        self.machines = {}
        self.failure = None
        self.cleanup_failed = False
        self.start_entered = asyncio.Event()
        self.allow_database_publish = asyncio.Event()
        self.database_visible_before_publish = None
        self.database_visible_after_publish = None

    async def start(self, **callbacks) -> None:
        self.database_visible_before_publish = self.host.get_runtime_database()
        self.start_entered.set()
        await self.allow_database_publish.wait()
        callbacks["notify_database_ready"](self)
        self.database_visible_after_publish = self.host.get_runtime_database()

    async def stop(self) -> None:
        return None

    def request_stop(self, application_exit: bool = False) -> None:
        return None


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

        runtime.allow_database_publish.set()
        for _ in range(100):
            if runtime.database_visible_after_publish is not None:
                break
            await asyncio.sleep(0.001)

        assert runtime.database_visible_after_publish is runtime.database
        host.stop_requested.set()
        await task

    asyncio.run(scenario())
