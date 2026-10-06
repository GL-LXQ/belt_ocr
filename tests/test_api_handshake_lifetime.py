"""验证桌面握手输出失败时的 HTTP 任务所有权和退出等待。"""

import asyncio
from contextlib import asynccontextmanager
import io
from types import SimpleNamespace

from fastapi import FastAPI
import pytest
import pytest_asyncio

from src.api import __main__ as entry


@pytest_asyncio.fixture
async def isolated_server(tmp_path, monkeypatch):
    """创建不访问数据库、模型或设备的真实 HTTP 服务。

    Args:
        tmp_path: 保存空配置的独立临时目录。
        monkeypatch: 应用工厂和服务器观察器替换工具。

    Returns:
        SimpleNamespace(...)  # 测试应用、服务任务、清理 gate 与调用记录
    """
    state = SimpleNamespace(
        directory=tmp_path,
        started=asyncio.Event(),
        released=asyncio.Event(),
        finished=asyncio.Event(),
        cancelled=0,
        cleanup_error=None,
        server=None,
        task=None,
        lifespan_task=None,
        listener=None,
        outer_task=None,
    )
    state.released.set()
    (tmp_path / "config.yaml").write_text("{}", encoding="utf-8")

    async def shutdown():
        """按 gate 控制隔离宿主的清理完成时间。

        Args:
            无外部参数。

        Returns:
            None  # 已等待 gate，或者抛出测试指定的清理错误
        """
        state.started.set()
        try:
            await state.released.wait()
        except asyncio.CancelledError:
            state.cancelled += 1
            raise
        if state.cleanup_error is not None:
            error, state.cleanup_error = state.cleanup_error, None
            raise error
        state.finished.set()

    @asynccontextmanager
    async def lifespan(application):
        """登记隔离运行宿主，并在应用退出时调用清理。

        Args:
            application: 当前无业务接口的测试应用。

        Returns:
            None  # 应用状态已设置，退出清理已尝试
        """
        # 记录本次应用生命周期所在的任务。
        state.lifespan_task = asyncio.current_task()

        # 设置隔离宿主与退出通知。
        application.state.runtime_host = SimpleNamespace(shutdown=shutdown, cleanup_failed=False)
        application.state.shutdown_requested = asyncio.Event()
        try:
            yield
        finally:
            await shutdown()

    class ObservedServer(entry.DesktopServer):
        """记录真实服务器持有的任务和监听套接字。"""

        async def serve(self, sockets=None):
            """登记服务对象后执行原有 Uvicorn 服务流程。

            Args:
                sockets: 入口创建并传入的监听套接字列表。

            Returns:
                None  # 真实 HTTP 服务流程已经结束
            """
            state.server = self
            state.task = asyncio.current_task()
            state.listener = sockets[0]
            await super().serve(sockets=sockets)

    # 将应用和服务器替换为可观察的隔离实现。
    monkeypatch.setattr(entry, "create_app", lambda *args: FastAPI(lifespan=lifespan))
    monkeypatch.setattr(entry, "DesktopServer", ObservedServer)
    try:
        yield state
    finally:
        # 失败断言也释放 gate，并等待所有已创建的服务任务。
        state.released.set()
        if state.server is not None:
            state.server.should_exit = True
        for task in (state.outer_task, state.task):
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)

        # 断言失败后也结束测试记录的生命周期任务。
        if state.lifespan_task is not None and not state.lifespan_task.done():
            state.lifespan_task.cancel()
            await asyncio.gather(state.lifespan_task, return_exceptions=True)


def create_failed_output(failure_stage):
    """构造在写入、刷新或已关闭状态下失败的握手输出。

    Args:
        failure_stage: write、flush 或 closed。

    Returns:
        (output, error_type, expected_message)  # 输出对象、预期异常类型和原始消息
    """
    if failure_stage == "closed":
        output = io.StringIO()
        output.close()
        return output, ValueError, "I/O operation on closed file"

    original_error = BrokenPipeError(f"测试握手 {failure_stage} 管道故障")

    class FailedOutput(io.StringIO):
        """在指定操作中抛出原始管道错误。"""

        error = original_error

        def write(self, value):
            """写入握手文本，或抛出指定的写入故障。

            Args:
                value: 待写入的握手 JSON 文本。

            Returns:
                int  # 实际写入的字符数
            """
            if failure_stage == "write":
                raise original_error
            return super().write(value)

        def flush(self):
            """抛出指定的刷新故障。

            Args:
                无外部参数。

            Returns:
                None  # 本测试通过原始异常结束刷新
            """
            raise original_error

    return FailedOutput(), BrokenPipeError, str(original_error)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["write", "flush", "closed"])
async def test_handshake_failure_waits_for_http_exit(isolated_server, failure_stage):
    """输出失败返回前必须等待服务退出并关闭监听套接字。

    Args:
        isolated_server: 隔离应用与服务器观察状态。
        failure_stage: 待验证的输出失败操作。

    Returns:
        None  # 原始错误保留，服务已退出且清理完成
    """
    state = isolated_server
    output, error_type, message = create_failed_output(failure_stage)
    with pytest.raises(error_type) as raised:
        await entry.serve_backend({"config_dir": str(state.directory), "port": 0}, True, output)
    assert str(raised.value) == message
    if failure_stage != "closed":
        assert raised.value is output.error
    assert state.task.done()
    assert not state.task.cancelled()
    assert state.finished.is_set()
    assert state.listener.fileno() == -1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["write", "flush", "closed"])
@pytest.mark.parametrize("cancel_count", [1, 3])
@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_handshake_cleanup_wait_survives_outer_cancellation(
    isolated_server,
    failure_stage,
    cancel_count,
    cleanup_fails,
    caplog,
):
    """外层取消和重复取消不放弃清理，也不覆盖输出首因。

    Args:
        isolated_server: 可暂停宿主清理的隔离服务。
        failure_stage: 待验证的输出失败操作。
        cancel_count: 清理等待期间连续提交的取消次数。
        cleanup_fails: gate 放行后是否还要模拟清理失败。
        caplog: 附加取消诊断的日志捕获工具。

    Returns:
        None  # gate 放行前服务和监听仍保留，放行后报告原始输出故障
    """
    state = isolated_server
    state.released.clear()
    if cleanup_fails:
        state.cleanup_error = RuntimeError("测试取消后的清理另外失败")
    output, error_type, message = create_failed_output(failure_stage)
    task = asyncio.create_task(entry.serve_backend({"config_dir": str(state.directory), "port": 0}, True, output))
    state.outer_task = task
    await asyncio.wait_for(state.started.wait(), timeout=2)

    # 每次取消都让事件循环处理完成，再核对清理仍在等待。
    for _ in range(cancel_count):
        task.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not task.done()
        assert not state.task.done()
        assert state.cancelled == 0
        assert not state.finished.is_set()
        assert state.listener.fileno() >= 0

    # 只有真实清理 gate 放行后，调用才返回最初的输出错误。
    state.released.set()
    with pytest.raises(error_type) as raised:
        await task
    assert str(raised.value) == message
    if failure_stage != "closed":
        assert raised.value is output.error
    assert state.task.done() and not state.task.cancelled()
    assert state.finished.is_set() is not cleanup_fails
    assert state.listener.fileno() == -1
    assert "退出等待收到取消" in caplog.text
    if cleanup_fails:
        assert "测试取消后的清理另外失败" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["write", "flush", "closed"])
async def test_handshake_failure_preserves_first_cause_after_cleanup_error(isolated_server, failure_stage, caplog):
    """清理另外失败时记录附加错误，并向调用者保留输出首因。

    Args:
        isolated_server: 隔离服务及其清理故障注入状态。
        failure_stage: 待验证的原始输出失败操作。
        caplog: 附加清理异常的日志捕获工具。

    Returns:
        None  # 输出错误保持不变，清理错误已被单独记录
    """
    state = isolated_server
    state.cleanup_error = RuntimeError("测试 HTTP 清理另外失败")
    output, error_type, message = create_failed_output(failure_stage)
    with pytest.raises(error_type) as raised:
        await entry.serve_backend({"config_dir": str(state.directory), "port": 0}, True, output)
    assert str(raised.value) == message
    if failure_stage != "closed":
        assert raised.value is output.error
    assert state.task.done()
    assert state.listener.fileno() == -1
    assert "握手输出失败后的 HTTP 服务清理异常" in caplog.text
    assert "测试 HTTP 清理另外失败" in caplog.text


def run_main_handshake_failure(tmp_path, monkeypatch, failure_stage):
    """通过真实 main 和 asyncio.run 记录输出故障后的退出路径。

    Args:
        tmp_path: 临时配置和日志的根目录。
        monkeypatch: 应用、输出和环境变量的替换工具。
        failure_stage: write、flush 或 closed。

    Returns:
        dict(
            exit_code=2,  # 真实入口的失败退出码
            server_shutdown_calls=1,  # Uvicorn 有序退出调用数
            lifespan_cancellations=0,  # lifespan 被全局取消的次数
            host_shutdown_calls=2,  # 运行宿主退出调用数
            runtime_log="...",  # 正式日志的完整文本
            expected_error="...",  # 最初的输出异常消息
        )
    """
    import json

    state = SimpleNamespace(server_shutdown_calls=0, lifespan_cancellations=0, host_shutdown_calls=0)
    (tmp_path / "config.yaml").write_text("{}", encoding="utf-8")

    async def shutdown():
        """记录独立运行宿主的退出次数。

        Args:
            无外部参数。

        Returns:
            None  # 测试宿主已经完成退出
        """
        state.host_shutdown_calls += 1

    @asynccontextmanager
    async def lifespan(application):
        """记录实际 main 中的 lifespan 退出或取消。

        Args:
            application: 无业务接口的隔离应用。

        Returns:
            None  # 应用已退出，清理与取消情况已经登记
        """
        application.state.runtime_host = SimpleNamespace(shutdown=shutdown, cleanup_failed=False)
        application.state.shutdown_requested = asyncio.Event()
        try:
            yield
        except asyncio.CancelledError:
            state.lifespan_cancellations += 1
            raise
        finally:
            await shutdown()

    class ObservedServer(entry.DesktopServer):
        """记录真实 Uvicorn 是否执行有序退出入口。"""

        async def shutdown(self, sockets=None):
            """登记退出调用并执行原有 HTTP 关闭顺序。

            Args:
                sockets: 本次服务使用的监听套接字列表。

            Returns:
                None  # HTTP 服务和运行宿主已结束
            """
            state.server_shutdown_calls += 1
            await super().shutdown(sockets=sockets)

    # 给真实 main 注入临时配置和失败输出，不替换 asyncio.run。
    output, _, message = create_failed_output(failure_stage)
    bootstrap = json.dumps({"config_dir": str(tmp_path), "port": 0, "token": "isolated-handshake-test-token-00000000"})
    with monkeypatch.context() as scope:
        scope.setattr(entry, "DesktopServer", ObservedServer)
        scope.setattr(entry, "create_app", lambda *args: FastAPI(lifespan=lifespan))
        scope.setattr(entry.sys, "argv", ["backend", "--desktop"])
        scope.setattr(entry.sys, "stdin", SimpleNamespace(buffer=io.BytesIO((bootstrap + "\n").encode())))
        scope.setattr(entry.sys, "stdout", output)
        scope.setenv("BELTVISION_LOG_DIRECTORY", str(tmp_path / "log"))
        scope.setenv("BELTVISION_DIAGNOSTIC_LOG", str(tmp_path / "diagnostic.log"))
        exit_code = entry.main()

    # 返回已关闭的日志和真实退出观察，不保留临时输出处理器。
    runtime_log = "\n".join(path.read_text(encoding="utf-8") for path in (tmp_path / "log").glob("*.log"))
    return {
        "exit_code": exit_code,
        "server_shutdown_calls": state.server_shutdown_calls,
        "lifespan_cancellations": state.lifespan_cancellations,
        "host_shutdown_calls": state.host_shutdown_calls,
        "runtime_log": runtime_log,
        "expected_error": message,
    }


@pytest.mark.parametrize("failure_stage", ["write", "flush", "closed"])
def test_actual_main_finishes_server_before_asyncio_runner_cleanup(tmp_path, monkeypatch, caplog, failure_stage):
    """真实入口在报告握手错误前完成 HTTP 有序退出。

    Args:
        tmp_path: 独立配置和日志目录。
        monkeypatch: 入口依赖与输出替换工具。
        caplog: INFO 级别运行日志捕获工具。
        failure_stage: 待验证的输出失败操作。

    Returns:
        None  # 退出码和输出首因保留，无需 asyncio.run 取消 lifespan
    """
    import logging

    caplog.set_level(logging.INFO)
    result = run_main_handshake_failure(tmp_path, monkeypatch, failure_stage)
    assert result["exit_code"] == 2
    assert result["expected_error"] in result["runtime_log"]
    assert result["server_shutdown_calls"] == 1
    assert result["lifespan_cancellations"] == 0
    assert result["host_shutdown_calls"] >= 1
    assert "Finished server process" in result["runtime_log"]
    assert "asyncio.exceptions.CancelledError" not in result["runtime_log"]
