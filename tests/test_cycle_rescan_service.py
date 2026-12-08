"""验证离线重扫批次复用、错误隔离与停止回收。"""

import asyncio
from datetime import timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.exceptions import OcrAbortedError, OcrProcessError
from src.ocr_pipeline.ocr_subprocess import RescanImageError
from src.ocr_pipeline.types import RescanResult
from src.service import cycle_rescan_service
from src.service.cycle_record_service import CycleRecordService
from src.service.cycle_rescan_service import CycleRescanService, RescanCleanupError


@pytest.fixture
def rescan(tmp_path, monkeypatch):
    configuration = tmp_path.resolve()
    records = Mock(spec=CycleRecordService)
    process = Mock()

    async def run_operation(callback, *arguments):
        return callback(*arguments)

    process.run_operation = AsyncMock(side_effect=run_operation)
    process.close_async = AsyncMock()
    create_process = Mock(return_value=process)
    monkeypatch.setattr(cycle_rescan_service, "OcrProcess", create_process)
    monkeypatch.setattr(
        cycle_rescan_service, "load_config", lambda _: SimpleNamespace(ocr_result_timeout_ms=2500),
    )
    monkeypatch.setattr(
        cycle_rescan_service,
        "load_ocr_pipeline_config",
        lambda _: SimpleNamespace(ocr=SimpleNamespace(image_batch_size=2)),
    )
    return CycleRescanService(configuration, records), records, process, create_process, configuration


def create_candidate(configuration: Path, cycle_id: str) -> dict:
    """准备具有一个皮带图和独立表屏图的待复核周期。"""
    directory = configuration / "evidence" / cycle_id
    directory.mkdir(parents=True)
    (directory / "3.jpg").write_bytes(b"belt")
    (directory / "frequency").mkdir()
    (directory / "frequency" / "frequency.jpg").write_bytes(b"meter")
    return {
        "evidence_directory": str(directory),
        "machine_id": "1",
        "needs_review": True,
        "reviewed_at": None,
        "reviewed_lines": None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduled", [False, True])
async def test_no_candidates_does_not_load_ocr(rescan, scheduled):
    service, records, _, create_process, _ = rescan
    records.list_rescan_candidates.return_value = []
    stopped = Event()
    started = Mock()
    settled = Mock()

    message = await service.run(stopped, on_started=started, on_result=settled, scheduled=scheduled)
    if scheduled:
        assert message == "定时重扫已完成，近 48 小时没有待重扫记录。"
        records.list_rescan_candidates.assert_called_once_with(stopped, lookback=timedelta(hours=48))
    else:
        assert message == "近 30 天没有需要重扫的记录。"
        records.list_rescan_candidates.assert_called_once_with(stopped)
    started.assert_called_once_with(0)
    create_process.assert_not_called()
    settled.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduled, message", [(False, "重扫已完成。"), (True, "定时重扫已完成。")])
async def test_one_child_reused_across_writes_and_unavailable_evidence(rescan, scheduled, message):
    service, records, process, create_process, configuration = rescan
    month = configuration / "2026-12.sqlite3"
    candidate_ids = ("saved", "broken", "tie", "manual")
    rows = {cycle_id: create_candidate(configuration, cycle_id) for cycle_id in candidate_ids}
    saved_directory = Path(rows["saved"]["evidence_directory"])
    capture_id = "0123456789ab4def8123456789abcdef"
    (saved_directory / "3.jpg").rename(saved_directory / f"{capture_id}-3.jpg")
    (saved_directory / f"{capture_id}-12.bmp").write_bytes(b"last")
    (saved_directory / f"{capture_id}-5.jpg").write_bytes(b"middle")
    rows["manual"]["reviewed_at"] = "2026-12-07T10:00:00+00:00"
    records.list_rescan_candidates.return_value = [(month, cycle_id) for cycle_id in candidate_ids]
    records.get_record.side_effect = lambda cycle_id, *, month_path: {"record": rows[cycle_id]}
    records.save_rescan_result.return_value = "reviewed"

    def infer(machine_id, cycle_id, frame_count, read_frame, timeout_seconds):
        assert machine_id == "1" and timeout_seconds == 2.5
        if cycle_id == "saved":
            assert [read_frame(index) for index in range(frame_count)] == [b"belt", b"middle", b"last"]
            return RescanResult(("RESCANNED01", "1234567A", "001"), (2, 0))
        assert frame_count == 1 and read_frame(0) == b"belt"
        if cycle_id == "broken":
            raise RescanImageError("原图无法解码")
        return None

    process.rescan_cycle.side_effect = infer
    stopped = Event()
    started = Mock()
    outcomes = []
    assert await service.run(stopped, on_started=started, on_result=outcomes.append, scheduled=scheduled) == message

    started.assert_called_once_with(4)
    create_process.assert_called_once_with(configuration / "config.yaml", image_batch_size=2)
    process.initialize.assert_called_once_with()
    process.close_async.assert_awaited_once()
    assert outcomes == ["updated", "failed", "unchanged", "skipped"]
    records.save_rescan_result.assert_called_once_with(
        "saved", month, [
            {"category": "long", "text": "RESCANNED01"},
            {"category": "8", "text": "1234567A"},
            {"category": "3", "text": "001"},
        ], [f"{capture_id}-12.bmp", f"{capture_id}-3.jpg"], stopped,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduled, message", [(False, "重扫已停止。"), (True, "定时重扫已停止。")])
async def test_stop_aborts_inflight_ocr_and_waits_for_cleanup_before_returning(rescan, scheduled, message):
    service, records, process, _, configuration = rescan
    records.list_rescan_candidates.return_value = [(configuration / "2026-12.sqlite3", "inflight")]
    records.get_record.return_value = {"record": create_candidate(configuration, "inflight")}
    request_started = asyncio.Event()
    aborted = asyncio.Event()
    cleanup_started = asyncio.Event()
    allow_cleanup = asyncio.Event()
    process.request_abort.side_effect = aborted.set

    async def run_operation(callback, *arguments):
        if callback == process.rescan_cycle:
            request_started.set()
            await aborted.wait()
            raise OcrAbortedError("主动停止")
        return callback(*arguments)

    async def close_process():
        cleanup_started.set()
        await allow_cleanup.wait()

    process.run_operation.side_effect = run_operation
    process.close_async.side_effect = close_process
    stopped = Event()
    settled = Mock()
    task = asyncio.create_task(service.run(stopped, on_started=Mock(), on_result=settled, scheduled=scheduled))
    try:
        await asyncio.wait_for(request_started.wait(), 2)
        stopped.set()
        await asyncio.wait_for(cleanup_started.wait(), 2)
        assert not task.done()
    finally:
        allow_cleanup.set()
        stopped.set()
        result = await asyncio.wait_for(task, 2)

    assert result == message
    settled.assert_not_called()
    records.save_rescan_result.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_ocr_timeout_ends_entire_batch(rescan, cleanup_fails):
    service, records, process, _, configuration = rescan
    month = configuration / "2026-12.sqlite3"
    records.list_rescan_candidates.return_value = [(month, "timeout"), (month, "next")]
    records.get_record.return_value = {"record": create_candidate(configuration, "timeout")}
    process.rescan_cycle.side_effect = OcrProcessError("整周期推理超时", timed_out=True)
    if cleanup_fails:
        process.close_async.side_effect = RuntimeError("子进程未退出")
    settled = Mock()

    with pytest.raises(RescanCleanupError if cleanup_fails else OcrProcessError):
        await service.run(Event(), on_started=Mock(), on_result=settled)
    process.rescan_cycle.assert_called_once()
    process.close_async.assert_awaited_once()
    settled.assert_not_called()
    records.save_rescan_result.assert_not_called()
