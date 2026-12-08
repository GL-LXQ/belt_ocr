"""验证重扫任务的 HTTP 状态、设备互斥、停止与关窗顺序。"""

import asyncio
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from src.api.app import create_app
from src.exceptions import HardwareOwnershipError
from src.runtime import runtime_host
from src.runtime.hardware_lock import HardwareOwnershipLock
from src.service.cycle_rescan_service import RescanCleanupError


class RescanGate:
    """发布已处理结果，并停在可由测试显式完成的资源收尾。"""

    def __init__(self):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.stop_requested = None

    async def run(self, stop_requested, *, on_started, on_result):
        self.stop_requested = stop_requested
        on_started(3)
        on_result("updated")
        on_result("unchanged")
        self.entered.set()
        await self.release.wait()
        return "重扫已停止。"


@pytest.fixture
def isolated_lock(tmp_path, monkeypatch):
    """同一测试的宿主和竞争方共用独立的真实锁文件。"""

    def create_lock():
        lock = HardwareOwnershipLock()
        lock.path = tmp_path / "device.lock"
        return lock

    monkeypatch.setattr(runtime_host, "HardwareOwnershipLock", create_lock)
    return create_lock


@pytest.mark.asyncio
async def test_rescan_http_blocks_monitoring_configuration_and_camera_previews(tmp_path, isolated_lock):
    (tmp_path / "config.yaml").write_text(
        "application:\n  database_path: runtime.db\n  evidence_directory: evidence\n"
        "camera:\n  mvs_development_directory: sdk\n",
        encoding="utf-8",
    )
    token = "r" * 32
    app = create_app(tmp_path, token=token)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50001))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1/api/v1/", headers={"Authorization": f"Bearer {token}"},
    ) as client:
        gate = RescanGate()
        app.state.cycle_rescan_service = gate
        host = app.state.runtime_host
        queue = host.subscribe()
        starting = await client.post("rescan/start")
        assert starting.status_code == 200
        assert starting.json()["data"]["rescan"]["status"] == "starting"
        task = host.rescan_task
        try:
            await asyncio.wait_for(gate.entered.wait(), 2)
            snapshot = (await client.get("state")).json()["data"]
            assert snapshot["status"] == "stopped" and not snapshot["running"]
            assert snapshot["rescan"] == {
                "status": "running", "message": "正在重扫待复核记录。", "total": 3,
                "processed": 2, "updated": 1, "unchanged": 1, "skipped": 0, "failed": 0,
            }
            assert snapshot["rescan_records_revision"] == 1 and snapshot["cycles"] == []

            owner = uuid4()
            config = await client.put("configuration", json={"revision": "a" * 64, "settings": {}})
            assert config.status_code == 400 and "重扫" in config.json()["message"]
            for response in (
                await client.post("monitoring/start"),
                await client.post("rescan/start"),
                await client.get("camera-debug/belt/devices"),
                await client.put(f"camera-debug/belt/sessions/{owner}", json={"serial": "CAM1"}),
                await client.put(f"camera-debug/sessions/{owner}", json={
                    "binding": "UVC1", "size": [640, 480], "exposure": -6,
                }),
            ):
                assert response.status_code == 409 and "重扫" in response.json()["message"]

            stopping = (await client.post("rescan/stop")).json()["data"]["rescan"]
            assert stopping["status"] == "stopping" and gate.stop_requested.is_set()
            assert (await client.post("monitoring/start")).status_code == 409
            with pytest.raises(HardwareOwnershipError):
                isolated_lock().acquire()
        finally:
            gate.release.set()
            await asyncio.wait_for(task, 2)

        final = (await client.get("state")).json()["data"]
        assert final["rescan"]["status"] == "idle" and final["rescan"]["message"] == "重扫已停止。"
        assert final["rescan_records_revision"] == 1
        published = []
        while not queue.empty():
            published.append(queue.get_nowait())
        assert any(snapshot["rescan_records_revision"] == 1 for snapshot in published)
        with isolated_lock():
            pass


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["starting", "running", "stopping"])
async def test_monitoring_blocks_rescan(tmp_path, isolated_lock, status):
    host = runtime_host.RuntimeHost(tmp_path, lambda: {"machines": []})
    host.status = status
    service = SimpleNamespace(run=AsyncMock())
    assert not (await host.start_rescan(service)).success
    assert host.rescan_task is None
    service.run.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("camera", ["camera_debug", "belt_camera_debug"])
async def test_active_debug_preview_blocks_rescan(tmp_path, isolated_lock, camera):
    host = runtime_host.RuntimeHost(tmp_path, lambda: {"machines": []})
    debug = getattr(host, camera)
    debug.preview = SimpleNamespace(stopped=Event(), cleanup_error="")
    service = SimpleNamespace(run=AsyncMock())
    result = await host.start_rescan(service)
    assert not result.success and "关闭预览" in result.message
    service.run.assert_not_called()


@pytest.mark.asyncio
async def test_rescan_stopped_before_task_starts_never_opens_worker(tmp_path, isolated_lock):
    host = runtime_host.RuntimeHost(tmp_path, lambda: {"machines": []})
    service = SimpleNamespace(run=AsyncMock())
    assert (await host.start_rescan(service)).success
    task = host.rescan_task
    await host.stop_rescan()
    await asyncio.wait_for(task, 2)
    service.run.assert_not_called()
    assert host.snapshot()["rescan"]["status"] == "idle"


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_failed", [False, True])
async def test_shutdown_waits_for_rescan_cleanup_before_sse_exit(tmp_path, isolated_lock, cleanup_failed):
    host = runtime_host.RuntimeHost(tmp_path, lambda: {"machines": []})
    queue = host.subscribe()
    gate = RescanGate()
    cleanup = asyncio.Event()

    async def finish_after_cleanup(stop_requested, *, on_started, on_result):
        await gate.run(stop_requested, on_started=on_started, on_result=on_result)
        cleanup.set()
        if cleanup_failed:
            raise RescanCleanupError("OCR 仍在运行")

    assert (await host.start_rescan(SimpleNamespace(run=finish_after_cleanup))).success
    await asyncio.wait_for(gate.entered.wait(), 2)
    shutdown = asyncio.create_task(host.shutdown())
    try:
        async with asyncio.timeout(2):
            while not gate.stop_requested.is_set():
                await asyncio.sleep(0)
        assert not shutdown.done() and not cleanup.is_set()
        while not queue.empty():
            assert queue.get_nowait() is not None
    finally:
        gate.release.set()
        await asyncio.wait_for(shutdown, 2)

    assert cleanup.is_set() and queue.get_nowait() is None
    assert host.has_cleanup_failed is cleanup_failed
    if cleanup_failed:
        assert host.snapshot()["rescan"]["status"] == "cleanup_failed"
        assert not host.snapshot()["running"]
        try:
            with pytest.raises(HardwareOwnershipError):
                isolated_lock().acquire()
        finally:
            host.retained_lock.release()
    else:
        with isolated_lock():
            pass
