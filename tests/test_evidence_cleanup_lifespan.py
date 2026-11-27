"""验证 API 启动后台证据清理，并等待在途记录处理完成。"""

import asyncio
from threading import Event, get_ident
from unittest.mock import Mock

import pytest

from src.api import app as app_module
from src.database import initialize_database_schema
from src.repo.cycle_record_repo import CycleRecord, CycleRecordRepo
from src.service.cycle_record_service import CycleRecordService


@pytest.fixture
def configuration_directory(tmp_path):
    """提供只使用临时数据库和证据目录的 API 配置。"""
    (tmp_path / "config.yaml").write_text(
        "application:\n"
        "  database_path: runtime.db\n"
        "  evidence_directory: evidence\n"
        "camera:\n"
        "  mvs_development_directory: sdk\n",
        encoding="utf-8",
    )
    return tmp_path


@pytest.mark.asyncio
async def test_default_app_cleans_pending_evidence_on_startup_and_next_interval(configuration_directory, monkeypatch):
    """默认应用在启动与下一轮处理真实月库记录和证据文件。"""
    database_path = configuration_directory / "runtime.db"
    initialize_database_schema(database_path)
    repository = CycleRecordRepo(database_path)

    def add_pending_cycle(cycle_id):
        directory = configuration_directory.resolve() / "evidence" / cycle_id
        directory.mkdir(parents=True)
        (directory / "retained.jpg").write_bytes(b"retained")
        (directory / "unselected.jpg").write_bytes(b"unselected")
        record = CycleRecord(
            cycle_id=cycle_id,
            machine_id="1",
            machine_name="测试机台",
            start_time="2026-10-11T12:00:00+00:00",
            finish_time="2026-10-11T12:00:01+00:00",
            recognized_lines=("1234567A",),
            final_frequency_hz=None,
            evidence_directory=directory,
            measurement_frequencies=(),
            needs_review=True,
            review_reason="缺少频率",
        )
        month_path = repository.ensure_month_database(record.finish_time)
        with repository.open_month_database(month_path) as connection, connection:
            repository.insert_or_verify_record(connection, cycle_id, repository.serialize_record_values(record))
        assert repository.complete_review(cycle_id, "2026-10-11T12:01:00+00:00", None, '["retained.jpg"]')
        return directory

    first_directory = add_pending_cycle("first-cycle")
    loop = asyncio.get_running_loop()
    completed_passes = asyncio.Queue()
    allow_next_pass = Event()
    cleanup_pending = CycleRecordService.cleanup_pending_evidence

    def observe_cleanup(service, stop_requested):
        cleanup_pending(service, stop_requested)
        loop.call_soon_threadsafe(completed_passes.put_nowait, None)
        # 首轮结束后暂停，让下一条待清理记录在定时器开始前完成写入。
        assert allow_next_pass.wait(5)

    monkeypatch.setattr(CycleRecordService, "cleanup_pending_evidence", observe_cleanup)
    monkeypatch.setattr(app_module, "EVIDENCE_CLEANUP_INTERVAL_SECONDS", 0.01)
    application = app_module.create_app(configuration_directory)
    async with application.router.lifespan_context(application):
        try:
            await asyncio.wait_for(completed_passes.get(), 5)
            assert {path.name for path in first_directory.iterdir()} == {"retained.jpg"}
            assert repository.get_record("first-cycle")["evidence_cleanup_pending"] == 0
            second_directory = await asyncio.to_thread(add_pending_cycle, "second-cycle")
        finally:
            allow_next_pass.set()

        await asyncio.wait_for(completed_passes.get(), 5)
        assert {path.name for path in second_directory.iterdir()} == {"retained.jpg"}
        assert repository.get_record("second-cycle")["evidence_cleanup_pending"] == 0


@pytest.mark.asyncio
async def test_cleanup_runs_after_startup_and_repeats_after_failure(configuration_directory, monkeypatch, caplog):
    """清理在线程中执行，扫描异常不会中止应用或下一轮。"""
    loop = asyncio.get_running_loop()
    pass_threads = asyncio.Queue()
    call_count = 0

    def cleanup_pending_evidence(service, stop_requested):
        nonlocal call_count
        call_count += 1
        loop.call_soon_threadsafe(pass_threads.put_nowait, get_ident())
        if call_count == 1:
            raise OSError("证据目录暂时不可用")

    monkeypatch.setattr(CycleRecordService, "cleanup_pending_evidence", cleanup_pending_evidence)
    monkeypatch.setattr(app_module, "EVIDENCE_CLEANUP_INTERVAL_SECONDS", 0.01)
    application = app_module.create_app(configuration_directory)
    async with application.router.lifespan_context(application):
        assert await asyncio.wait_for(pass_threads.get(), 5) != get_ident()
        assert await asyncio.wait_for(pass_threads.get(), 5) != get_ident()

    assert "证据目录暂时不可用" in caplog.text


@pytest.mark.asyncio
async def test_shutdown_drains_current_cleanup_record(configuration_directory, monkeypatch):
    """停机通知工作线程跳过剩余记录，等待当前记录完成后才结束。"""
    loop = asyncio.get_running_loop()
    stop_signals = asyncio.Queue()
    allow_finish = Event()
    begin_shutdown = asyncio.Event()
    record_steps = []

    def cleanup_pending_evidence(service, stop_requested):
        record_steps.append("当前记录")
        loop.call_soon_threadsafe(stop_signals.put_nowait, stop_requested)
        assert allow_finish.wait(5)
        record_steps.append("当前记录完成")
        if not stop_requested.is_set():
            record_steps.append("下一条记录")

    monkeypatch.setattr(CycleRecordService, "cleanup_pending_evidence", cleanup_pending_evidence)
    application = app_module.create_app(configuration_directory)

    async def run_lifespan():
        async with application.router.lifespan_context(application):
            await begin_shutdown.wait()

    lifespan_task = asyncio.create_task(run_lifespan())
    try:
        stop_signal = await asyncio.wait_for(stop_signals.get(), 5)
        begin_shutdown.set()
        assert await asyncio.to_thread(stop_signal.wait, 5)
        assert not lifespan_task.done()
        assert not application.state.runtime_host.closing
    finally:
        begin_shutdown.set()
        allow_finish.set()
        await asyncio.wait_for(lifespan_task, 5)

    assert record_steps == ["当前记录", "当前记录完成"]
    assert application.state.runtime_host.closing


@pytest.mark.asyncio
async def test_shutdown_interrupts_cleanup_interval(configuration_directory, monkeypatch):
    """空闲时退出直接取消小时等待。"""
    pass_finished = asyncio.Event()

    async def finish_pass(operation, stop_requested):
        pass_finished.set()

    monkeypatch.setattr(app_module, "run_blocking_operation", finish_pass)
    application = app_module.create_app(configuration_directory)

    async def run_lifespan():
        async with application.router.lifespan_context(application):
            await pass_finished.wait()

    await asyncio.wait_for(run_lifespan(), 5)


@pytest.mark.asyncio
async def test_injected_cycle_service_does_not_start_cleanup(configuration_directory):
    """显式注入的周期服务仅处理测试主动发起的调用。"""
    cycle_record_service = Mock()
    application = app_module.create_app(configuration_directory, cycle_record_service=cycle_record_service)
    async with application.router.lifespan_context(application):
        await asyncio.sleep(0)

    cycle_record_service.cleanup_pending_evidence.assert_not_called()
