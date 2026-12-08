"""验证重扫任务的 HTTP 状态、设备互斥、停止与关窗顺序。"""

import asyncio
from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import sqlite3
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest

from src.api.app import create_app, shutdown_runtime
from src.config_util import ScheduledRescanConfig, load_config
from src.database import Database
from src.evidence_storage import FREQUENCY_IMAGE_PATH
from src.exceptions import HardwareOwnershipError, OcrAbortedError, OcrProcessError
from src.ocr_pipeline.types import RescanResult
from src.runtime import runtime_host
from src.runtime.hardware_lock import HardwareOwnershipLock
from src.service import cycle_rescan_service, evidence_service
from src.service.cycle_rescan_service import RescanCleanupError
from src.service.evidence_service import EvidenceService
from test_cycle_record_edit import insert_cycle


@pytest.fixture
def rescan_app(tmp_path):
    (tmp_path / "config.yaml").write_text(
        "application:\n  database_path: runtime.db\n  evidence_directory: evidence\n"
        "camera:\n  mvs_development_directory: sdk\n"
        "roi: {x: 0, y: 0, w: 1280, h: 192}\n"
        "scheduled_rescan: {enabled: false, start_time: '02:00', end_time: '06:00'}\n",
        encoding="utf-8",
    )
    return create_app(tmp_path, token="r" * 32)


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


@pytest.fixture
def cutoff_clock(monkeypatch):
    monkeypatch.setattr(runtime_host, "RESCAN_CUTOFF_POLL_SECONDS", 0.005)
    return SimpleNamespace(now=datetime(2026, 12, 8, 2), stop_at=datetime(2026, 12, 8, 6))


def schedule_rescan(state, clock):
    """通过真实调度入口启动测试使用的定时任务。"""
    state.rescan_scheduler.clock = lambda: clock.now
    state.rescan_scheduler.update_config(ScheduledRescanConfig(enabled=True, start_time="02:00", end_time="06:00"))


@pytest.mark.asyncio
async def test_rescan_http_blocks_monitoring_configuration_and_camera_previews(rescan_app, isolated_lock):
    token = "r" * 32
    app = rescan_app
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


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", ["monitoring", "preview", "rescan", "cleanup", "command", "process"])
async def test_scheduled_conflict_leaves_snapshot_untouched(tmp_path, isolated_lock, conflict):
    host = runtime_host.RuntimeHost(tmp_path, lambda: {"machines": []})
    host.rescan_message = "此前重扫的结果"
    external_lock = isolated_lock()
    if conflict == "monitoring":
        host.status = "stopping"
    if conflict == "preview":
        host.camera_debug.preview = SimpleNamespace(stopped=Event())
    if conflict == "rescan":
        host.rescan_status = "running"
    if conflict == "cleanup":
        host.rescan_status = "cleanup_failed"
    if conflict == "command":
        await host.command_lock.acquire()
    if conflict == "process":
        external_lock.acquire()

    before = host.snapshot()
    service = SimpleNamespace(run=AsyncMock())
    report = Mock()
    try:
        result = await host.start_rescan(service, scheduled_window=lambda: True, report_failure=report)
        assert not result.success and result.message
        assert host.snapshot() == before
        service.run.assert_not_called()
        report.assert_not_called()
    finally:
        external_lock.release()
        if conflict == "command":
            host.command_lock.release()


@pytest.mark.asyncio
async def test_scheduled_window_is_checked_after_device_lock_acquisition(tmp_path, isolated_lock):
    host = runtime_host.RuntimeHost(tmp_path, lambda: {"machines": []})
    service = SimpleNamespace(run=AsyncMock())
    window = Mock(side_effect=[True, False])
    before = host.snapshot()
    assert not (await host.start_rescan(service, scheduled_window=window)).success
    assert host.snapshot() == before
    service.run.assert_not_called()
    with isolated_lock():
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["timeout", "scan", "cleanup", "write_error", "evidence", "manual"])
async def test_only_scheduled_batch_failures_create_system_events(rescan_app, isolated_lock, monkeypatch, caplog, case):
    app = rescan_app
    async with app.router.lifespan_context(app):
        state = app.state
        host = state.runtime_host
        scheduler = state.rescan_scheduler
        scheduler.clock = lambda: datetime(2026, 12, 8, 2)
        entered = asyncio.Event()

        async def run(stop_requested, *, on_started, on_result, scheduled=False):
            assert scheduled is (case != "manual")
            entered.set()
            if case == "cleanup":
                raise RescanCleanupError("OCR 子进程仍在运行")
            if case == "evidence":
                on_started(2)
                on_result("failed")
                on_result("unchanged")
                return "定时重扫已完成。"
            if case == "scan":
                raise sqlite3.DatabaseError("月库损坏")
            raise OcrProcessError("批次超时", timed_out=True)

        state.cycle_rescan_service = SimpleNamespace(run=run)
        errors = state.abnormal_event_service
        if case == "write_error":
            monkeypatch.setattr(errors, "record_system_failure", Mock(side_effect=sqlite3.OperationalError("锁定")))

        if case == "manual":
            assert (await host.start_rescan(state.cycle_rescan_service)).success
        else:
            scheduler.update_config(ScheduledRescanConfig(enabled=True, start_time="02:00", end_time="06:00"))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await shutdown_runtime(app)
            events = errors.list_events(system_only=True)["events"]
            if case in {"timeout", "scan", "cleanup"}:
                event, = events
                assert event["machine_id"] is event["cycle_id"] is event["event_type"] is None
                assert "定时重扫" in event["reason"]
                assert host.snapshot()["abnormal_events_latest_id"] == event["abnormal_event_id"]
                detail = errors.get_event(event["abnormal_event_id"])["event"]
                assert detail["detail"] and "Traceback" in detail["traceback_text"]
            else:
                assert events == [] and host.snapshot()["abnormal_events_revision"] == 0

            if case == "cleanup":
                assert host.rescan_status == "cleanup_failed"
                with pytest.raises(HardwareOwnershipError):
                    isolated_lock().acquire()
            else:
                with isolated_lock():
                    pass
            if case == "write_error":
                assert host.rescan_status == "failed" and "异常事件写入失败" in caplog.text
            if case == "evidence":
                assert host.rescan_status == "idle" and host.rescan_counts["failed"] == 1
        finally:
            if host.retained_lock is not None:
                host.retained_lock.release()


@pytest.mark.asyncio
async def test_app_stops_scheduler_before_stopping_scheduled_worker(rescan_app, isolated_lock, cutoff_clock):
    app = rescan_app
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50001))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1/api/v1/",
        headers={"Authorization": f"Bearer {app.state.session_token}"},
    ) as client:
        state = app.state
        scheduler = state.rescan_scheduler
        started = asyncio.Event()

        async def run(stop_requested, *, on_started, on_result, scheduled):
            assert scheduled
            on_started(1)
            started.set()
            while not stop_requested.is_set():
                await asyncio.sleep(0.001)
            assert scheduler.task is None
            with pytest.raises(HardwareOwnershipError):
                isolated_lock().acquire()
            return "定时重扫已停止。"

        state.cycle_rescan_service = SimpleNamespace(run=run)
        schedule_rescan(state, cutoff_clock)
        await asyncio.wait_for(started.wait(), 2)
        response = await client.post("shutdown")
        assert response.status_code == 200 and state.shutdown_requested.is_set()
        cutoff_clock.now = cutoff_clock.stop_at
        await asyncio.sleep(runtime_host.RESCAN_CUTOFF_POLL_SECONDS * 3)
        assert not state.runtime_host.rescan_stop_requested.is_set()

        await asyncio.wait_for(shutdown_runtime(app), 2)
        assert state.runtime_host.rescan_message == "定时重扫已停止。"
        with isolated_lock():
            pass


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["execution", "initialization", "timeout_during_stop", "cleanup_failed"])
async def test_scheduled_cutoff_stops_inflight_ocr_and_keeps_saved_results(
    rescan_app, isolated_lock, cutoff_clock, monkeypatch, caplog, case,
):
    app = rescan_app
    async with app.router.lifespan_context(app):
        state = app.state
        host = state.runtime_host
        database = Database(load_config(host.configuration_directory))
        finish_time = datetime.now(timezone.utc) - timedelta(minutes=1)
        saved = insert_cycle(
            database, "saved", lines=("1234567A",), pending=True, review_reason="缺少 >8位",
            finish_time=finish_time.isoformat(),
        )
        interrupted = insert_cycle(
            database, "interrupted", lines=("003",), pending=True, review_reason="缺少 >8位；缺少 8位",
            finish_time=(finish_time - timedelta(seconds=1)).isoformat(),
        )

        inflight = asyncio.Event()
        aborted = asyncio.Event()
        closing = asyncio.Event()
        release = asyncio.Event()
        process = SimpleNamespace(initialize=Mock(), rescan_cycle=Mock(), request_abort=aborted.set)

        async def run_operation(operation, *arguments):
            if operation == process.initialize:
                if case != "initialization":
                    return None
            else:
                cycle_id = arguments[1]
                if cycle_id == saved.cycle_id:
                    return RescanResult(("RESCANNED01", "9876543B"), (1,))
                assert cycle_id == interrupted.cycle_id
            inflight.set()
            await aborted.wait()
            if case == "timeout_during_stop":
                raise OcrProcessError("停止期间收到批次超时", timed_out=True)
            raise OcrAbortedError("已请求结束批次")

        async def close_async():
            closing.set()
            await release.wait()
            if case == "cleanup_failed":
                raise RuntimeError("OCR 子进程未退出")

        process.run_operation = run_operation
        process.close_async = close_async
        monkeypatch.setattr(cycle_rescan_service, "OcrProcess", Mock(return_value=process))
        caplog.set_level(logging.INFO, logger=runtime_host.__name__)
        schedule_rescan(state, cutoff_clock)
        try:
            await asyncio.wait_for(inflight.wait(), 2)
            task = host.rescan_task
            cutoff_clock.now = cutoff_clock.stop_at
            await asyncio.wait_for(closing.wait(), 2)
            assert host.rescan_status == "stopping"
            with pytest.raises(HardwareOwnershipError):
                isolated_lock().acquire()
        finally:
            release.set()

        await asyncio.wait_for(task, 2)
        await asyncio.wait_for(shutdown_runtime(app), 2)
        try:
            saved_record = state.cycle_record_service.get_record(saved.cycle_id)["record"]
            interrupted_record = state.cycle_record_service.get_record(interrupted.cycle_id)["record"]
            if case == "initialization":
                assert saved_record["reviewed_items"] is None
            else:
                assert saved_record["reviewed_items"] == [
                    {"category": "long", "text": "RESCANNED01"}, {"category": "8", "text": "9876543B"},
                ]
                assert saved_record["reviewed_at"] is not None
                assert saved_record["retained_evidence_filenames"] == ["keep.jpg"]
            assert interrupted_record["reviewed_lines"] is None
            assert host.rescan_counts == {
                "updated": int(case != "initialization"), "unchanged": 0, "skipped": 0, "failed": 0,
            }
            events = state.abnormal_event_service.list_events(system_only=True)["events"]
            if case == "cleanup_failed":
                assert host.rescan_status == "cleanup_failed"
                assert [event["reason"] for event in events] == ["定时重扫资源清理失败"]
                with pytest.raises(HardwareOwnershipError):
                    isolated_lock().acquire()
            else:
                assert host.rescan_status == "idle"
                assert host.rescan_message == "已到最晚停止时间，定时重扫已自动停止。"
                assert host.rescan_message in caplog.text and events == []
                with isolated_lock():
                    pass
        finally:
            if host.retained_lock is not None:
                host.retained_lock.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["file_in_use", "cleanup_error", "stop_after_commit"])
async def test_scheduled_rescan_isolates_evidence_cleanup_from_committed_result(
    rescan_app, isolated_lock, cutoff_clock, monkeypatch, caplog, case,
):
    app = rescan_app
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50001))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1/api/v1/", headers={"Authorization": f"Bearer {'r' * 32}"},
    ) as client:
        state = app.state
        host = state.runtime_host
        records = state.cycle_record_service
        repo = records.cycle_record_repo
        database = Database(load_config(host.configuration_directory))
        finish_time = datetime.now(timezone.utc) - timedelta(minutes=1)
        first = insert_cycle(
            database, "first", pending=True, review_reason="缺少 >8位", finish_time=finish_time.isoformat(),
        )
        insert_cycle(
            database, "next", pending=True, review_reason="缺少 >8位",
            finish_time=(finish_time - timedelta(seconds=1)).isoformat(),
        )
        (first.evidence_directory / "spare.jpg").write_bytes(b"spare")
        committed_lines = ("RESCANNED01", "9876543B")
        active_task = asyncio.get_running_loop().create_future()

        async def run_operation(operation, *arguments):
            if operation == process.initialize:
                active_task.set_result(asyncio.current_task())
            return operation(*arguments)

        def infer(machine_id, cycle_id, frame_count, read_frame, timeout_seconds):
            frames = [read_frame(index) for index in range(frame_count)]
            return RescanResult(committed_lines, (frames.index(b"keep.jpg"),))

        process = SimpleNamespace(
            initialize=Mock(), rescan_cycle=Mock(side_effect=infer), run_operation=run_operation,
            request_abort=Mock(), close_async=AsyncMock(),
        )
        monkeypatch.setattr(cycle_rescan_service, "OcrProcess", lambda *args, **kwargs: process)

        stopped = case == "stop_after_commit"
        with monkeypatch.context() as fault:
            if case == "file_in_use":
                original_unlink = Path.unlink

                def unlink(path, *args, **kwargs):
                    if path == first.evidence_directory / "extra.jpg":
                        raise PermissionError("图片正被占用")
                    return original_unlink(path, *args, **kwargs)

                fault.setattr(Path, "unlink", unlink)
                fault.setattr(evidence_service, "EVIDENCE_DELETE_RETRY_DELAYS", ())
            elif case == "cleanup_error":
                original_cleanup = EvidenceService.cleanup_unretained_images

                def cleanup(service, cycle_id, **kwargs):
                    if cycle_id == first.cycle_id:
                        raise OSError("即时清理失败")
                    return original_cleanup(service, cycle_id, **kwargs)

                fault.setattr(EvidenceService, "cleanup_unretained_images", cleanup)
            else:
                original_save = repo.save_rescan_result

                def save_then_stop(*args, **kwargs):
                    outcome = original_save(*args, **kwargs)
                    assert outcome == "reviewed"
                    host.rescan_stop_requested.set()
                    return outcome

                fault.setattr(repo, "save_rescan_result", save_then_stop)

            schedule_rescan(state, cutoff_clock)
            async with asyncio.timeout(2):
                task = await active_task
                await task

        retained_path = first.evidence_directory / "keep.jpg"
        extra_path = first.evidence_directory / "extra.jpg"
        assert retained_path.is_file() and extra_path.is_file()
        assert (first.evidence_directory / FREQUENCY_IMAGE_PATH).is_file()
        assert (first.evidence_directory / "spare.jpg").is_file() == (case != "file_in_use")
        assert process.rescan_cycle.call_count == (1 if stopped else 2)
        assert host.rescan_status == "idle"
        assert state.abnormal_event_service.list_events(system_only=True)["events"] == []
        record = records.get_record(first.cycle_id)["record"]
        assert host.rescan_counts["updated"] == (1 if stopped else 2)
        assert host.rescan_counts["failed"] == 0
        assert record["reviewed_lines"] == committed_lines and record["reviewed_at"] is not None
        assert record["retained_evidence_filenames"] == ["keep.jpg"]
        assert record["evidence_cleanup_pending"]
        assert record["evidence_cleanup_failed_count"] == int(case == "file_in_use")
        if not stopped:
            assert "清理失败" in caplog.text
        response = await client.get("records/first/evidence")
        evidence = response.json()["data"]
        assert [image["filename"] for image in evidence["images"]] == ["keep.jpg"]
        assert evidence["frequency_image"]["filename"] == "frequency.jpg"

        if case == "cleanup_error":
            response = await client.post("records/first/review/cleanup")
            assert response.status_code == 200 and not response.json()["data"]["cleanup_pending"]
        else:
            await asyncio.to_thread(records.cleanup_pending_evidence, Event())
        assert not records.get_record(first.cycle_id)["record"]["evidence_cleanup_pending"]
        assert not extra_path.exists() and retained_path.is_file()


@pytest.mark.asyncio
async def test_manual_stop_before_cutoff_keeps_its_reason_and_new_manual_rescan_running(
    rescan_app, isolated_lock, cutoff_clock,
):
    app = rescan_app
    async with app.router.lifespan_context(app):
        state = app.state
        host = state.runtime_host
        scheduled_gate = RescanGate()
        manual = RescanGate()

        async def run(stop_requested, *, on_started, on_result, scheduled=False):
            gate = scheduled_gate if scheduled else manual
            await gate.run(stop_requested, on_started=on_started, on_result=on_result)
            return "定时重扫已停止。" if scheduled else "重扫已停止。"

        state.cycle_rescan_service = SimpleNamespace(run=run)
        schedule_rescan(state, cutoff_clock)
        try:
            await asyncio.wait_for(scheduled_gate.entered.wait(), 2)
            task = host.rescan_task
            await host.stop_rescan()
            cutoff_clock.now = cutoff_clock.stop_at
            await asyncio.sleep(runtime_host.RESCAN_CUTOFF_POLL_SECONDS * 3)
            scheduled_gate.release.set()
            await asyncio.wait_for(task, 2)
            assert host.rescan_message == "定时重扫已停止。"

            cutoff_clock.now = cutoff_clock.stop_at - timedelta(seconds=1)
            assert (await host.start_rescan(state.cycle_rescan_service)).success
            task = host.rescan_task
            await asyncio.wait_for(manual.entered.wait(), 2)
            cutoff_clock.now = cutoff_clock.stop_at
            await asyncio.sleep(runtime_host.RESCAN_CUTOFF_POLL_SECONDS * 3)
            assert not manual.stop_requested.is_set()
            assert host.rescan_status == "running"
        finally:
            scheduled_gate.release.set()
            manual.release.set()
        await asyncio.wait_for(task, 2)
        assert host.rescan_status == "idle" and host.rescan_message == "重扫已停止。"
