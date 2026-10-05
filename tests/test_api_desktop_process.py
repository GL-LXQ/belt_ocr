"""验证真实子进程的桌面握手、SSE 和有序退出，不启动现场监测。"""

import asyncio
import json
import multiprocessing
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import time

import httpx
import pytest


def test_source_entry_diverts_before_loading_api(monkeypatch):
    """源码入口在桌面参数解析和 API 导入前分流子进程。

    Args:
        monkeypatch: 标准库入口替换工具。

    Returns:
        None  # 子进程路径未读取桌面输入或启动第二份 API
    """
    def divert_worker():
        """以可断言的退出码模拟子进程分流。

        Args:
            无外部参数。

        Returns:
            None  # 通过 SystemExit 结束入口
        """
        raise SystemExit(73)

    monkeypatch.setattr(multiprocessing, "freeze_support", divert_worker)
    monkeypatch.setitem(sys.modules, "uvicorn", None)
    entry = Path(__file__).resolve().parents[1] / "src" / "api" / "__main__.py"
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(str(entry), run_name="__main__")
    assert stopped.value.code == 73


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="验证 Windows 桌面 stdin 与 spawn 的并发")
async def test_desktop_parent_watch_allows_ocr_spawn(tmp_path):
    """桌面 stdin 保持打开时，真实入口的 OCR 子进程仍能启动并回收。

    Args:
        tmp_path: 后端配置、假 worker 和就绪文件的临时目录。

    Returns:
        None  # OCR 初始化及识别完成，stdin EOF 触发正常退出
    """
    (tmp_path / "config.yaml").write_text(
        "application:\n  database_path: data.sqlite3\n  evidence_directory: evidence\n"
        "camera:\n  mvs_development_directory: sdk\nocr: {}\nfrequency: {}\nmachine: {}\n"
        "io:\n  modbus_serial_port: COM8\n  io_machine_channels: {}\n",
        encoding="utf-8",
    )
    (tmp_path / "worker.json").write_text('{"mode": "echo"}', encoding="utf-8")
    ready_path = tmp_path / "ocr-ready.json"

    # 在真实桌面入口建立 stdin 监督后启动无模型 OCR。
    entry_path = tmp_path / "desktop_ocr.py"
    entry_path.write_text(
        '''import asyncio
import json
from pathlib import Path
import threading

from src.api import __main__ as entry
from src.ocr.process import OcrProcess
from ocr_workers import fake_ocr_worker

serve_backend = entry.serve_backend

async def serve_with_ocr(options, desktop, output):
    # 先启动真实 HTTP 服务和桌面 stdin 生命周期监督。
    server_task = asyncio.create_task(serve_backend(options, desktop, output))
    directory = Path(options["config_dir"])
    manager = OcrProcess(directory / "worker.json", worker=fake_ocr_worker)
    try:
        while not any(
            thread.name == "desktop-parent-watch" for thread in threading.enumerate()
        ):
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)

        # 使用真实 spawn 完成初始化、识别及 OCR 资源回收。
        await manager.run_operation(manager.initialize)
        with manager.request("machine-1", "session-1", 5):
            results = await manager.run_operation(
                manager.recognize_images, [("frame-1", 4, 1, b"abcd")]
            )
        await manager.close_async()
        (directory / "ocr-ready.json").write_text(json.dumps({
            "pixel_count": results[0]["pixel_count"],
            "closed": manager._closed.is_set(),
            "cleanup_error": str(manager.cleanup_error),
        }), encoding="utf-8")
        return await server_task
    finally:
        await manager.close_async()

if __name__ == "__main__":
    entry.serve_backend = serve_with_ocr
    raise SystemExit(entry.main())
''',
        encoding="utf-8",
    )

    # 沿用桌面解释器与匿名 stdin 管道，不连接现场设备。
    project_directory = Path(__file__).resolve().parents[1]
    process_environment = os.environ.copy()
    process_environment["__PYVENV_LAUNCHER__"] = sys.executable
    process_environment["PYTHONPATH"] = os.pathsep.join([
        str(project_directory),
        str(project_directory / "tests"),
    ])
    process_environment["PYTHONIOENCODING"] = "utf-8"
    process_environment.pop("BELTVISION_DIAGNOSTIC_LOG", None)
    process_environment["BELTVISION_LOG_DIRECTORY"] = str(tmp_path / "log")
    process = await asyncio.create_subprocess_exec(
        sys._base_executable, str(entry_path), "--desktop",
        cwd=project_directory,
        env=process_environment,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    try:
        process.stdin.write(json.dumps({
            "token": "isolated-desktop-spawn-token-00000000000000",
            "port": 0,
            "config_dir": str(tmp_path),
        }).encode() + b"\n")
        await process.stdin.drain()
        handshake = await asyncio.wait_for(process.stdout.readline(), timeout=10)
        assert json.loads(handshake)["pid"] == process.pid

        # 保持管道无新输入，验证子进程不会等待 stdin 解锁。
        deadline = time.monotonic() + 8
        while not ready_path.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert ready_path.exists(), "桌面 stdin 监督阻塞了 OCR spawn 初始化"
        assert json.loads(ready_path.read_text(encoding="utf-8")) == {
            "pixel_count": 4,
            "closed": True,
            "cleanup_error": "None",
        }

        # 有缓冲输入的 EOF 仍触发原有桌面退出流程。
        process.stdin.write(b"parent-exit")
        await process.stdin.drain()
        process.stdin.close()
        await asyncio.wait_for(process.wait(), timeout=10)
        assert process.returncode == 0, (await process.stderr.read()).decode()
        assert await process.stdout.read() == b""
    finally:
        if process.returncode is None:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), timeout=10)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown_method", ["command", "eof", "signal"])
async def test_desktop_handshake_sse_and_shutdown(tmp_path, shutdown_method):
    """用临时配置启动真实后端并验证认证、完整事件和三种退出路径。

    Args:
        tmp_path: pytest 临时目录。
        shutdown_method: 通过 HTTP、stdin EOF 或系统信号结束进程。

    Returns:
        None  # 握手不包含令牌，后端按选定路径退出且不残留子进程
    """
    (tmp_path / "config.yaml").write_text(
        "application:\n  database_path: data.sqlite3\n  evidence_directory: evidence\n"
        "camera:\n  mvs_development_directory: sdk\nocr: {}\nfrequency: {}\nmachine: {}\n"
        "io:\n  modbus_serial_port: COM8\n  io_machine_channels: {}\n",
        encoding="utf-8",
    )
    token = "isolated-desktop-token-00000000000000000000"

    # Windows 直接启动实际解释器，并指定当前虚拟环境入口。
    executable_path = sys.executable
    process_environment = os.environ.copy()
    if os.name == "nt":
        executable_path = sys._base_executable
        process_environment["__PYVENV_LAUNCHER__"] = sys.executable

    # 将本次测试日志写入独立临时文件。
    diagnostic_log_path = tmp_path / "logs" / "cycle-timing.log"
    process_environment["BELTVISION_DIAGNOSTIC_LOG"] = str(diagnostic_log_path)
    process_environment["BELTVISION_LOG_DIRECTORY"] = str(tmp_path / "log")
    process_environment["PYTHONIOENCODING"] = "utf-8"

    # 使用管道启动后端并传入独立测试配置。
    process = await asyncio.create_subprocess_exec(
        executable_path, "-m", "src.api", "--desktop",
        cwd=Path(__file__).resolve().parents[1],
        env=process_environment,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        process.stdin.write(json.dumps({
            "token": token, "host": "127.0.0.1", "port": 0, "config_dir": str(tmp_path),
        }).encode() + b"\n")
        await process.stdin.drain()
        line = await asyncio.wait_for(process.stdout.readline(), timeout=10)
        assert line, (await process.stderr.read()).decode()
        handshake = json.loads(line)
        assert set(handshake) == {"protocol", "host", "port", "pid"}
        assert handshake["protocol"] == 2
        assert handshake["pid"] == process.pid
        base_url = f"http://127.0.0.1:{handshake['port']}"

        # HTTP 和 SSE 共用认证，断线重连始终获得完整快照。
        async with httpx.AsyncClient(base_url=base_url, timeout=5, trust_env=False) as client:
            assert (await client.get("/api/v1/health")).status_code == 401
            client.headers["Authorization"] = "Bearer " + token
            assert (await client.get("/api/v1/health")).json()["data"]["ready"]
            assert (await client.get("/api/v1/health")).json()["data"]["protocol"] == 2
            async with client.stream("GET", "/api/v1/events", headers={"Last-Event-ID": "999999"}) as response:
                assert response.status_code == 200
                assert response.headers["content-type"].startswith("text/event-stream")
                lines = response.aiter_lines()
                assert (await anext(lines)).startswith("id: ")
                assert await anext(lines) == "event: snapshot"
                payload = json.loads((await anext(lines)).removeprefix("data: "))
                assert payload["data"]["status"] == "stopped"
                assert payload["data"]["machines"] == []
                assert payload["data"]["cycles"] == []

                # 保持 SSE 连接打开，退出命令仍能主动结束长连接。
                if shutdown_method == "command":
                    shutdown = await client.post("/api/v1/shutdown")
                    assert shutdown.json()["data"]["accepted"]
                elif shutdown_method == "eof":
                    process.stdin.close()
                else:
                    process.send_signal(signal.SIGTERM)
                await asyncio.wait_for(process.wait(), timeout=10)
        # 按平台核对系统终止或正常退出的返回码。
        expected_exit = 0
        if shutdown_method == "signal":
            expected_exit = 1 if os.name == "nt" else -signal.SIGTERM
        assert process.returncode == expected_exit, (await process.stderr.read()).decode()
        output = await process.stdout.read()
        assert output == b""
        assert token.encode() not in await process.stderr.read()

        # 核对 UTF-8 日志已经落盘，且不包含桌面连接令牌。
        diagnostic_log_text = diagnostic_log_path.read_text(encoding="utf-8")
        assert "已启用运行诊断日志 trace=DIAGNOSTIC_LOG_READY" in diagnostic_log_text
        assert "Application startup complete." in diagnostic_log_text

        # 核对正式日志自动生成，且保留服务启动记录。
        runtime_log_paths = list((tmp_path / "log").glob("????-??-??.log"))
        assert runtime_log_paths
        runtime_log_text = "\n".join(path.read_text(encoding="utf-8") for path in runtime_log_paths)
        assert "已启用正式运行日志" in runtime_log_text
        assert "Application startup complete." in runtime_log_text
        assert token not in runtime_log_text
        assert token not in diagnostic_log_text
    finally:
        if process.returncode is None:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), timeout=10)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
