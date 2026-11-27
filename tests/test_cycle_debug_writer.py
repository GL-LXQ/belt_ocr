"""验证周期报告的后台写入、发布和关闭边界。"""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from threading import Event, Lock, current_thread
from unittest.mock import Mock

import numpy as np
import pytest

from src.camera.hikrobot_sdk import CameraFrame, PIXEL_TYPE_MONO8
from src.debug import cycle_debug_report as reports


def make_report(cycle_number: int) -> dict:
    return {
        "cycle_id": f"cycle-{cycle_number}",
        "machine_id": "1",
        "machine_name": "一号机\u2028测试",
        "start_time": f"2026-11-27T01:00:0{cycle_number}+00:00",
        "local_time_text": f"2026-11-27 09:00:0{cycle_number}",
    }


def read_script_payload(path):
    return json.loads(path.read_text(encoding="utf-8").split(" = ", 1)[1].rstrip(";\n"))


def test_writer_publishes_after_all_artifacts_with_one_scan_and_serialization(tmp_path, monkeypatch):
    writer = reports.CycleDebugReportWriter(tmp_path)
    report = make_report(1)
    camera_frame = CameraFrame("belt", 1, 0, 0, 0.0, 8, 8, PIXEL_TYPE_MONO8, 0, bytes(64))
    write_text = reports._write_text_atomically
    scan = Mock(wraps=reports._scan_cycle_reports)
    serialize = Mock(wraps=reports.json.dumps)

    def check_publication(path, content):
        if path.name == "report.json":
            assert (path.parent / "frames/001.jpg").is_file()
            assert (path.parent / "frames_enhanced/001.jpg").is_file()
            assert read_script_payload(path.parent / "data.js") == report
            assert (path.parent / "index.html").is_file()
        write_text(path, content)

    monkeypatch.setattr(reports, "_write_text_atomically", check_publication)
    monkeypatch.setattr(reports, "_scan_cycle_reports", scan)
    monkeypatch.setattr(reports.json, "dumps", serialize)
    try:
        directory = writer.write_cycle_report(
            report,
            [(1, camera_frame)],
            enhanced_entries=[(1, np.zeros((8, 8), dtype=np.uint8))],
        )
        assert json.loads((directory / "report.json").read_text(encoding="utf-8")) == report
        assert "\\u2028" in (directory / "data.js").read_text(encoding="utf-8")
        assert [call.args[0] for call in serialize.call_args_list if call.args[0] is report] == [report]
        assert reports.ensure_debug_report_index(tmp_path) == tmp_path / "index.html"
        scan.assert_called_once_with(tmp_path)
    finally:
        writer.close()


def test_writer_refreshes_existing_root_html_once(tmp_path, monkeypatch):
    index_path = tmp_path / "index.html"
    index_path.write_text("旧版周期查看页", encoding="utf-8")
    write_text = Mock(wraps=reports._write_text_atomically)
    monkeypatch.setattr(reports, "_write_text_atomically", write_text)

    assert reports.ensure_debug_report_index(tmp_path) == index_path
    write_text.assert_not_called()

    writer = reports.CycleDebugReportWriter(tmp_path)
    try:
        writer.write_cycle_report(make_report(1), [])
        writer.write_cycle_report(make_report(2), [])
        assert index_path.read_text(encoding="utf-8") == reports.render_cycle_debug_html(mode="index")
        assert sum(call.args[0] == index_path for call in write_text.call_args_list) == 1
    finally:
        writer.close()


@pytest.mark.parametrize("failed_file", ["data.js", "index.html", "report.json", "manifest.js"])
def test_failed_report_write_preserves_previous_reports(tmp_path, monkeypatch, failed_file):
    writer = reports.CycleDebugReportWriter(tmp_path, max_cycles=1)
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    write_text = reports._write_text_atomically

    def fail_write(path, content):
        if path.name == failed_file:
            raise OSError(f"不可写 {failed_file}")
        write_text(path, content)

    try:
        prior_directory = writer.write_cycle_report(make_report(1), [])
        monkeypatch.setattr(reports, "_write_text_atomically", fail_write)
        future = writer.submit_cycle_report(make_report(2), ())
        assert future is not None
        assert future.result(timeout=3) is None
        assert {path for path in tmp_path.iterdir() if path.is_dir()} == {prior_directory, unrelated}
        assert [entry["cycle_id"] for entry in read_script_payload(tmp_path / "manifest.js")] == ["cycle-1"]
    finally:
        writer.close()


@pytest.mark.parametrize("failed_directory", ["frames", "frames_enhanced"])
def test_failed_image_write_removes_cycle_directory(tmp_path, monkeypatch, failed_directory):
    writer = reports.CycleDebugReportWriter(tmp_path)
    frame = CameraFrame("belt", 1, 0, 0, 0.0, 8, 8, PIXEL_TYPE_MONO8, 0, bytes(64))
    write_bytes = Path.write_bytes

    def fail_write(path, data):
        if path.parent.name == failed_directory:
            raise OSError("图片写盘失败")
        return write_bytes(path, data)

    monkeypatch.setattr(Path, "write_bytes", fail_write)
    try:
        with pytest.raises(OSError, match="图片写盘失败"):
            writer.write_cycle_report(make_report(1), [(1, frame)], enhanced_entries=[(1, np.zeros((8, 8), np.uint8))])
        assert list(tmp_path.iterdir()) == []
    finally:
        writer.close()


def test_first_open_shares_publication_lock_without_rescanning(tmp_path, monkeypatch):
    writer = reports.CycleDebugReportWriter(tmp_path)
    publication_started = Event()
    opening_attempted = Event()
    continue_publication = Event()
    lock = Lock()
    write_text = reports._write_text_atomically
    scan = Mock(wraps=reports._scan_cycle_reports)

    class PublicationLock:
        def __enter__(self):
            if current_thread().name.startswith("report-opener"):
                opening_attempted.set()
            lock.acquire()

        def __exit__(self, *args):
            lock.release()

    def pause_publication(path, content):
        if path.name == "report.json":
            publication_started.set()
            assert continue_publication.wait(timeout=3)
        write_text(path, content)

    monkeypatch.setattr(reports, "_REPORT_INDEX_LOCK", PublicationLock())
    monkeypatch.setattr(reports, "_write_text_atomically", pause_publication)
    monkeypatch.setattr(reports, "_scan_cycle_reports", scan)
    try:
        writing = writer.submit_cycle_report(make_report(1), ())
        assert writing is not None
        assert publication_started.wait(timeout=3)
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="report-opener") as executor:
            opening = executor.submit(reports.ensure_debug_report_index, tmp_path)
            try:
                assert opening_attempted.wait(timeout=3)
                assert not opening.done()
                scan.assert_not_called()
            finally:
                continue_publication.set()
            assert opening.result(timeout=3) == tmp_path / "index.html"
        assert writing.result(timeout=3) is not None
        scan.assert_called_once_with(tmp_path)
        assert [entry["cycle_id"] for entry in read_script_payload(tmp_path / "manifest.js")] == ["cycle-1"]
    finally:
        continue_publication.set()
        writer.close()


def test_pending_factory_reserves_capacity_and_close_does_not_wait_for_it(tmp_path, monkeypatch):
    monkeypatch.setattr(reports, "MAX_PENDING_DEBUG_REPORTS", 1)
    writer = reports.CycleDebugReportWriter(tmp_path)
    factory_entered = Event()
    finish_factory = Event()
    rejected_factory = Mock()

    def build_report():
        factory_entered.set()
        assert finish_factory.wait(timeout=3)
        return make_report(1), (), None

    with ThreadPoolExecutor(max_workers=1) as executor:
        submitting = executor.submit(writer.submit_report_factory, "cycle-1", build_report)
        try:
            assert factory_entered.wait(timeout=3)
            assert writer.submit_report_factory("cycle-2", rejected_factory) is None
            rejected_factory.assert_not_called()
            writer.close()
        finally:
            finish_factory.set()
        assert submitting.result(timeout=3) is None
    assert writer._pending_count == 0
    assert not list(tmp_path.iterdir())


def test_failed_factory_releases_reserved_capacity(tmp_path, monkeypatch):
    monkeypatch.setattr(reports, "MAX_PENDING_DEBUG_REPORTS", 1)
    writer = reports.CycleDebugReportWriter(tmp_path)
    build_report = Mock(side_effect=ValueError("诊断数据错误"))
    try:
        with pytest.raises(ValueError, match="诊断数据错误"):
            writer.submit_report_factory("cycle-1", build_report)
        future = writer.submit_cycle_report(make_report(2), ())
        assert future is not None
        assert future.result(timeout=3) is not None
    finally:
        writer.close()


def test_close_cancels_queued_report_and_waits_for_inflight_write(tmp_path, monkeypatch):
    writer = reports.CycleDebugReportWriter(tmp_path)
    writing_started = Event()
    finish_write = Event()
    queued_cancelled = Event()

    def hold_write(report, *args, **kwargs):
        writing_started.set()
        assert finish_write.wait(timeout=3)
        return tmp_path / report["cycle_id"]

    write_report = Mock(side_effect=hold_write)
    monkeypatch.setattr(writer, "write_cycle_report", write_report)
    with ThreadPoolExecutor(max_workers=1) as executor:
        try:
            running = writer.submit_cycle_report(make_report(1), ())
            assert running is not None
            assert writing_started.wait(timeout=3)
            queued = writer.submit_cycle_report(make_report(2), ())
            assert queued is not None
            queued.add_done_callback(lambda future: queued_cancelled.set())
            closing = executor.submit(writer.close)
            assert queued_cancelled.wait(timeout=3)
            assert queued.cancelled()
            assert not closing.done()
        finally:
            finish_write.set()
        closing.result(timeout=3)
    assert running.result(timeout=3) == tmp_path / "cycle-1"
    write_report.assert_called_once()
    assert writer._pending_count == 0
