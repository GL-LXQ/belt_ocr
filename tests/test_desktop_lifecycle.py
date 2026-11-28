"""验证桌面后端的标准流、SSE 订阅与两阶段停机。"""

import asyncio
import json
import os
import subprocess
import sys
from unittest.mock import Mock

import pytest
import uvicorn

from src.api.__main__ import serve_backend
from src.runtime.runtime_host import RuntimeHost


@pytest.fixture
def desktop_config(tmp_path):
    (tmp_path / "config.yaml").write_text(
        "application:\n  database_path: runtime.db\n  evidence_directory: evidence\n"
        "camera:\n  mvs_development_directory: sdk\nlogging:\n  log_level: DEBUG\n",
        encoding="utf-8",
    )
    return tmp_path


def test_backend_without_stderr_keeps_handshake_and_logs(desktop_config):
    log_directory = desktop_config / "log"
    diagnostic = log_directory / "runtime" / "cycle-timing.log"
    script = """
import os, sys
sys.stderr = None
from src.api.__main__ import main
assert sys.stderr.name == os.devnull
sys.stderr.write('ready')
sys.stderr.flush()
assert isinstance(sys.stderr.isatty(), bool)
sys.exit(main())
"""
    process = subprocess.run(
        [sys.executable, "-c", script, "--desktop"], timeout=20, check=True, capture_output=True,
        input=json.dumps({"config_dir": str(desktop_config), "token": "a" * 64}).encode() + b"\n",
        env={
            **os.environ,
            "BELTVISION_LOG_DIRECTORY": str(log_directory),
            "BELTVISION_DIAGNOSTIC_LOG": str(diagnostic),
            "BELTVISION_LOG_LEVEL": "DEBUG",
        },
    )
    handshake = json.loads(process.stdout)
    assert handshake["protocol"] == 2 and handshake["port"] > 0 and "token" not in handshake
    assert "Application shutdown complete" in next(log_directory.glob("*.log")).read_text(encoding="utf-8")
    assert next((log_directory / "debug").glob("*.log")).stat().st_size > 0
    assert "DIAGNOSTIC_LOG_READY" in diagnostic.read_text(encoding="utf-8")


def test_worker_without_stderr_prepares_streams_before_inference():
    # 在独立解释器中模拟 spawn 导入入口并在启动闸门结束，避免加载模型。
    script = """
import os, sys
from unittest.mock import Mock
sys.stderr = None
from src.ocr_pipeline import ocr_worker
assert 'pydantic' not in sys.modules
connection = Mock()
ocr_worker.wait_for_parent_release = lambda connection: False
ocr_worker.run_ocr_worker(connection, None)
connection.close.assert_called_once()
assert sys.stdout is sys.stderr and sys.stderr.name == os.devnull
sys.stdout.write('ready')
sys.stderr.flush()
assert isinstance(sys.stderr.isatty(), bool)
"""
    subprocess.run([sys.executable, "-c", script], timeout=10, check=True)


@pytest.mark.asyncio
async def test_shutdown_keeps_end_marker_for_each_subscriber(tmp_path):
    host = RuntimeHost(tmp_path, lambda: {"machines": []}, queue_capacity=2)
    queues = [host.subscribe(), host.subscribe()]
    await host.shutdown()
    for _ in range(host.queue_capacity + 2):
        host.publish_snapshot()
    for queue in queues:
        assert queue.get_nowait() is None
        assert queue.empty()
        host.unsubscribe(queue)
    with pytest.raises(RuntimeError):
        host.subscribe()


@pytest.mark.asyncio
async def test_http_shutdown_starts_after_monitoring_cleanup(desktop_config, monkeypatch):
    handshake_sent = asyncio.Event()
    output = Mock()
    output.flush.side_effect = handshake_sent.set
    cleanup_pending = asyncio.Event()
    release_cleanup = asyncio.Event()
    http_started = asyncio.Event()
    shutdown_http = uvicorn.Server.shutdown

    async def stop_with_monitoring(server):
        # 用在途任务模拟未完成的现场收尾，让真实服务器进入 shutdown。
        await handshake_sent.wait()
        host = server.config.app.state.runtime_host
        host.task = asyncio.create_task(release_cleanup.wait())
        cleanup_pending.set()

    async def observe_http_shutdown(server, sockets):
        assert server.config.timeout_graceful_shutdown == 10
        assert server.config.app.state.runtime_host.task.done()
        http_started.set()
        await shutdown_http(server, sockets)

    monkeypatch.setattr(uvicorn.Server, "main_loop", stop_with_monitoring)
    monkeypatch.setattr(uvicorn.Server, "shutdown", observe_http_shutdown)
    task = asyncio.create_task(serve_backend({"config_dir": str(desktop_config)}, False, output))
    try:
        await asyncio.wait_for(cleanup_pending.wait(), 5)
        assert not http_started.is_set() and not task.done()
    finally:
        release_cleanup.set()
        exit_code = await asyncio.wait_for(task, 5)
    assert exit_code == 0 and http_started.is_set()
