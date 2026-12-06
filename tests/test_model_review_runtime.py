"""验证预审调度、互斥、取消和运行接口的终态。"""

import asyncio
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.config_util import ModelReviewSettings
from src.exceptions import ModelReviewCleanupError
from src.runtime import runtime_host
from src.runtime.runtime_host import RuntimeHost, get_model_review_window_end
from test_configuration_runtime import create_configuration_file


class ModelReviewWorker:
    """暂停推理和退出过程，便于断言资源尚未释放时的状态。"""

    def __init__(self, *, cleanup_failed: bool = False):
        self.entered = asyncio.Event()
        self.stopping = asyncio.Event()
        self.release = asyncio.Event()
        self.cleanup_failed = cleanup_failed
        self.scans = 0

    def list_candidates(self, cancel_event):
        self.scans += 1
        return ["cycle-1"] if not cancel_event.is_set() else []

    async def review_cycle(self, cycle_id, cancel_event, *, automatic=False):
        assert cycle_id == "cycle-1"
        self.entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            assert cancel_event.is_set()
            self.stopping.set()
            await self.release.wait()
            if self.cleanup_failed:
                raise ModelReviewCleanupError("模型资源尚未释放。") from None
            raise


@pytest.mark.parametrize(("start", "end", "now", "expected"), [
    ("22:00", "06:00", "2026-12-01T21:59", None),
    ("22:00", "06:00", "2026-12-01T22:00", "2026-12-02T06:00"),
    ("22:00", "06:00", "2026-12-02T05:59", "2026-12-02T06:00"),
    ("22:00", "06:00", "2026-12-02T06:00", None),
    ("06:00", "10:00", "2026-12-02T06:00", "2026-12-02T10:00"),
    ("06:00", "10:00", "2026-12-02T10:00", None),
])
def test_model_review_window_is_local_and_half_open(start, end, now, expected):
    settings = ModelReviewSettings(auto_enabled=True, start_time=start, end_time=end)
    window_end = get_model_review_window_end(settings, datetime.fromisoformat(now))
    expected_end = datetime.fromisoformat(expected) if expected else None
    assert window_end == expected_end


@pytest.mark.asyncio
@pytest.mark.parametrize("model_first", [True, False])
async def test_concurrent_model_and_monitoring_starts_only_accept_one(tmp_path, monkeypatch, model_first):
    host = RuntimeHost(tmp_path, lambda: {"machines": []})
    worker = ModelReviewWorker()
    finish_monitoring = asyncio.Event()

    async def run_monitoring():
        await finish_monitoring.wait()
        host.status = "stopped"
        host.task = None

    monkeypatch.setattr(host, "run_monitoring", run_monitoring)
    host.start_model_review_scheduler(worker, ModelReviewSettings())
    try:
        commands = (host.start_model_review(["cycle-1"]), host.start())
        first, second = await asyncio.gather(*(commands if model_first else tuple(reversed(commands))))
        assert first.success and not second.success
        assert second.data["blocker"] == ("model_review_active" if model_first else "monitoring_active")
    finally:
        worker.release.set()
        finish_monitoring.set()
        await asyncio.wait_for(host.shutdown(), 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_failed", [False, True])
async def test_stop_keeps_monitoring_blocked_until_cleanup_finishes(tmp_path, cleanup_failed):
    host = RuntimeHost(tmp_path, lambda: {"machines": []})
    worker = ModelReviewWorker(cleanup_failed=cleanup_failed)
    host.start_model_review_scheduler(worker, ModelReviewSettings())
    try:
        started = await host.start_model_review(["cycle-1"])
        await asyncio.wait_for(worker.entered.wait(), 2)
        accepted = await host.stop_model_review(started.data["model_review"]["job_id"])
        assert accepted.data["model_review"]["status"] == "stopping"
        await asyncio.wait_for(worker.stopping.wait(), 2)
        assert (await host.start()).data["blocker"] == "model_review_stopping"

        task = host.model_review_task
        worker.release.set()
        await asyncio.gather(task, return_exceptions=True)
        assert host.model_review["status"] == ("cleanup_failed" if cleanup_failed else "idle")
        if cleanup_failed:
            assert (await host.start()).data["blocker"] == "model_review_cleanup_failed"
            assert host.model_review["error"] == "模型资源尚未释放。"
    finally:
        worker.release.set()
        await asyncio.wait_for(host.shutdown(), 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_by", ["deadline", "disable", "outside_window", "operator", "shutdown"])
async def test_automatic_model_review_cancels_inflight_and_finishes_before_sse_closes(tmp_path, monkeypatch, stop_by):
    fixed_now = datetime(2026, 12, 2, 5, 59, 59, 950000)
    if stop_by != "deadline":
        fixed_now = fixed_now.replace(hour=1)

    class LocalClock(datetime):
        @classmethod
        def now(cls):
            return fixed_now

    monkeypatch.setattr(runtime_host, "datetime", LocalClock)
    monkeypatch.setattr(runtime_host, "MODEL_REVIEW_POLL_SECONDS", 0.01)
    host = RuntimeHost(tmp_path, lambda: {"machines": []})
    worker = ModelReviewWorker()
    stream = host.subscribe()
    settings = ModelReviewSettings(auto_enabled=True)
    host.start_model_review_scheduler(worker, settings)
    shutdown = None
    try:
        await asyncio.wait_for(worker.entered.wait(), 2)
        task = host.model_review_task
        assert host.model_review["source"] == "automatic"
        if stop_by == "disable":
            host.apply_model_review_settings(ModelReviewSettings())
        elif stop_by == "outside_window":
            host.apply_model_review_settings(ModelReviewSettings(
                auto_enabled=True, start_time="07:00", end_time="12:00",
            ))
        elif stop_by == "operator":
            await host.stop_model_review(host.model_review["job_id"])
        elif stop_by == "shutdown":
            shutdown = asyncio.create_task(host.shutdown())

        await asyncio.wait_for(worker.stopping.wait(), 2)
        assert host.model_review["status"] == "stopping"
        assert not task.done()
        if shutdown is not None:
            assert not shutdown.done()
            assert all(stream.get_nowait() is not None for _ in range(stream.qsize()))

        worker.release.set()
        await asyncio.gather(task, return_exceptions=True)
        if shutdown is not None:
            await asyncio.wait_for(shutdown, 2)
            assert stream.get_nowait() is None
        if stop_by == "operator":
            scans = worker.scans
            await asyncio.sleep(0.04)
            assert worker.scans == scans
    finally:
        worker.release.set()
        await asyncio.wait_for(host.shutdown(), 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("reenable", [False, True])
async def test_changed_settings_resume_paused_automatic_model_review(tmp_path, monkeypatch, reenable):
    """操作员停止后的暂停只适用于原有时段配置。"""
    class LocalClock(datetime):
        @classmethod
        def now(cls):
            return datetime(2026, 12, 2, 1)

    monkeypatch.setattr(runtime_host, "datetime", LocalClock)
    host = RuntimeHost(tmp_path, lambda: {"machines": []})
    worker = ModelReviewWorker()
    settings = ModelReviewSettings(auto_enabled=True)
    host.start_model_review_scheduler(worker, settings)
    try:
        await asyncio.wait_for(worker.entered.wait(), 2)
        job_id = host.model_review["job_id"]
        task = host.model_review_task
        await host.stop_model_review(job_id)
        worker.release.set()
        await asyncio.gather(task, return_exceptions=True)

        # 保存相同配置时仍暂停，实际更改设置才解除旧窗口的暂停。
        host.apply_model_review_settings(settings)
        assert host.model_review_paused_until == datetime(2026, 12, 2, 6)
        worker.entered.clear()
        if reenable:
            host.apply_model_review_settings(ModelReviewSettings())
            host.apply_model_review_settings(settings)
        else:
            host.apply_model_review_settings(ModelReviewSettings(auto_enabled=True, end_time="04:00"))

        assert host.model_review_paused_until is None
        await asyncio.wait_for(worker.entered.wait(), 2)
        assert host.model_review["job_id"] != job_id
    finally:
        worker.release.set()
        await asyncio.wait_for(host.shutdown(), 2)


@pytest.mark.asyncio
async def test_schedule_silently_skips_monitoring_and_its_cleanup_failure(tmp_path, monkeypatch):
    class LocalClock(datetime):
        @classmethod
        def now(cls):
            return datetime(2026, 12, 2, 1)

    monkeypatch.setattr(runtime_host, "datetime", LocalClock)
    monkeypatch.setattr(runtime_host, "MODEL_REVIEW_POLL_SECONDS", 0.01)
    host = RuntimeHost(tmp_path, lambda: {"machines": []})
    worker = ModelReviewWorker()
    host.status = "running"
    host.start_model_review_scheduler(worker, ModelReviewSettings(auto_enabled=True))
    try:
        await asyncio.sleep(0.03)
        assert worker.scans == 0
        assert (await host.start_model_review(["cycle-1"])).data["blocker"] == "monitoring_active"
        host.status = "failed"
        host.cleanup_failed = True
        await asyncio.sleep(0.03)
        assert worker.scans == 0
        assert (await host.start_model_review(["cycle-1"])).data["blocker"] == "monitoring_cleanup_failed"
    finally:
        await asyncio.wait_for(host.shutdown(), 2)


def test_review_commands_expose_conflict_snapshot_and_validate_current_page(tmp_path):
    create_configuration_file(tmp_path)
    host = RuntimeHost(tmp_path, lambda: {"machines": []})
    application = create_app(tmp_path, "r" * 32, runtime_host=host)
    with TestClient(
        application, base_url="http://127.0.0.1", client=("127.0.0.1", 1),
        headers={"Authorization": "Bearer " + "r" * 32},
    ) as client:
        host.status = "starting"
        refused = client.post("/api/v1/model-review/start", json={"cycle_ids": ["cycle-1"]})
        assert refused.status_code == 409
        data = refused.json()["data"]
        assert data["blocker"] == "monitoring_active"
        assert data["snapshot"]["status"] == "starting"
        assert data["snapshot"]["model_review"]["status"] == "idle"

        invalid = client.post("/api/v1/model-review/start", json={"cycle_ids": [str(index) for index in range(201)]})
        assert invalid.status_code == 422
        assert client.post("/api/v1/model-review/stop", json={"job_id": "unknown"}).status_code == 409
