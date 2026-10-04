"""验证真实子进程的桌面握手、SSE 和有序退出，不启动现场监测。"""

import asyncio
import json
import multiprocessing
import os
from pathlib import Path
import runpy
import signal
import sys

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
    diagnostic_log_path = tmp_path / "logs" / "measurement-timing.log"
    process_environment["BELTVISION_DIAGNOSTIC_LOG"] = str(diagnostic_log_path)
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
        assert handshake["pid"] == process.pid
        base_url = f"http://127.0.0.1:{handshake['port']}"

        # HTTP 和 SSE 共用认证，断线重连始终获得完整快照。
        async with httpx.AsyncClient(base_url=base_url, timeout=5, trust_env=False) as client:
            assert (await client.get("/api/v1/health")).status_code == 401
            client.headers["Authorization"] = "Bearer " + token
            assert (await client.get("/api/v1/health")).json()["data"]["ready"]
            async with client.stream("GET", "/api/v1/events", headers={"Last-Event-ID": "999999"}) as response:
                assert response.status_code == 200
                assert response.headers["content-type"].startswith("text/event-stream")
                lines = response.aiter_lines()
                assert (await anext(lines)).startswith("id: ")
                assert await anext(lines) == "event: snapshot"
                payload = json.loads((await anext(lines)).removeprefix("data: "))
                assert payload["data"]["status"] == "stopped"
                assert payload["data"]["machines"] == []
                assert payload["data"]["sessions"] == []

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
        assert token not in diagnostic_log_text
    finally:
        if process.returncode is None:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), timeout=10)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
