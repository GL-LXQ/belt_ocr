"""验证日志故障提示自身失败时仍完成既有资源释放。"""

from datetime import datetime
import io
import logging
import os
from pathlib import Path
import sys

import pytest

from src.api import __main__ as entry
from src.logging_config import DailyLogHandler


@pytest.fixture(params=["healthy", "broken_pipe", "closed"])
def stderr_sink(request):
    """创建真实可写、断开管道或已关闭的标准错误流。

    Args:
        request: 当前测试请求，参数指定输出流状态。

    Returns:
        ("healthy", StringIO(...))  # 状态名称和测试拥有的输出流
    """
    sink_kind = request.param
    if sink_kind == "broken_pipe":
        read_descriptor, write_descriptor = os.pipe()
        os.close(read_descriptor)
        stream = io.TextIOWrapper(
            io.FileIO(write_descriptor, "w", closefd=True), encoding="utf-8", write_through=True
        )
    else:
        stream = io.StringIO()
        if sink_kind == "closed":
            stream.close()
    yield sink_kind, stream
    stream.close()


def test_formal_log_write_error_continues_when_stderr_is_unavailable(tmp_path, monkeypatch, stderr_sink):
    """验证真实目录错误的提示不会通过失效标准错误流传播。

    Args:
        tmp_path: pytest 临时目录。
        monkeypatch: pytest 属性替换工具。
        stderr_sink: 真实测试输出流及状态。

    Returns:
        None  # 文件错误已隔离，可写标准错误流保留原提示
    """
    blocked_directory = tmp_path / "blocked"
    blocked_directory.write_text("占用目录名", encoding="utf-8")
    handler = DailyLogHandler(blocked_directory)
    sink_kind, stream = stderr_sink
    monkeypatch.setattr(sys, "stderr", stream)
    record = logging.LogRecord("test.log", logging.ERROR, __file__, 0, "业务继续执行", (), None)
    try:
        handler.handle(record)
        assert handler.stream is None
        if sink_kind == "healthy":
            assert "正式运行日志写入失败" in stream.getvalue()
            assert str(blocked_directory) in stream.getvalue()
    finally:
        handler.close()


@pytest.mark.skipif(not Path("/dev/full").exists(), reason="需要 Linux ENOSPC 测试端点")
def test_formal_log_close_error_releases_real_stream_with_unavailable_stderr(tmp_path, monkeypatch, stderr_sink):
    """验证真实磁盘满关闭错误不会阻止文件和处理器释放。

    Args:
        tmp_path: pytest 临时目录。
        monkeypatch: pytest 属性替换工具。
        stderr_sink: 真实测试输出流及状态。

    Returns:
        None  # 文件与处理器均已关闭，可写标准错误流保留原提示
    """
    (tmp_path / datetime.now().strftime("%Y-%m-%d.log")).symlink_to("/dev/full")
    handler = DailyLogHandler(tmp_path)
    record = logging.LogRecord("test.log", logging.ERROR, __file__, 0, "磁盘满记录", (), None)
    sink_kind, stream = stderr_sink
    try:
        # 首次写入使用可写错误流，留下真实文件的待刷新数据。
        handler.handle(record)
        original_stream = handler.stream
        assert original_stream is not None and not original_stream.closed
        monkeypatch.setattr(sys, "stderr", stream)
        handler.close()
        assert original_stream.closed
        assert handler.stream is None
        assert handler._closed
        if sink_kind == "healthy":
            assert "正式运行日志关闭失败" in stream.getvalue()
            assert str(handler.log_path) in stream.getvalue()
    finally:
        handler.close()


@pytest.mark.parametrize("failure_phase", ["formal_initialization", "diagnostic_close"])
def test_main_restores_all_log_ownership_after_stderr_io_failure(
    tmp_path, monkeypatch, caplog, stderr_sink, failure_phase
):
    """验证真实入口经过日志故障后恢复处理器、stdout 和时序日志状态。

    Args:
        tmp_path: pytest 临时目录。
        monkeypatch: pytest 属性和环境替换工具。
        caplog: pytest 日志捕获工具。
        stderr_sink: 真实测试输出流及状态。
        failure_phase: 正式日志初始化或诊断日志关闭故障。

    Returns:
        None  # 返回原退出码 2，所有本次日志资源已释放且全局状态已恢复
    """
    if failure_phase == "diagnostic_close" and not Path("/dev/full").exists():
        pytest.skip("需要 Linux ENOSPC 测试端点")
    root_logger = logging.getLogger()
    timing_logger = logging.getLogger("cycle.timing")
    previous_handlers = list(root_logger.handlers)
    previous_timing = (timing_logger.level, timing_logger.propagate, list(timing_logger.handlers))
    owned_resources = {}
    output = io.StringIO()
    sink_kind, stream = stderr_sink
    healthy_stderr = io.StringIO()
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(sys, "stdout", output)
    monkeypatch.setattr(sys, "stderr", healthy_stderr)
    monkeypatch.setattr(sys, "argv", ["backend", "--config-dir", str(tmp_path / "absent-config")])
    original_configure = entry.configure_runtime_logging
    original_serve = entry.serve_backend

    def capture_formal_handler(log_directory):
        """记录实际创建的处理器以核对入口的资源释放。

        Args:
            log_directory: 入口选定的日志目录。

        Returns:
            DailyLogHandler(...)  # 未修改的原始正式处理器
        """
        handler = original_configure(log_directory)
        owned_resources["formal_handler"] = handler
        owned_resources["formal_stream"] = handler.stream
        return handler

    async def fail_diagnostic_storage_before_close(options, desktop, original_output):
        """完成真实配置校验后仅在诊断关闭边界注入内核磁盘满故障。

        Args:
            options: 入口解析出的临时配置。
            desktop: 桌面启动模式。
            original_output: 入口保留的握手输出流。

        Returns:
            2  # 临时配置目录缺失的原始退出码
        """
        result = await original_serve(options, desktop, original_output)
        diagnostic_handler = next(
            handler for handler in root_logger.handlers if isinstance(handler, logging.FileHandler)
            and handler.baseFilename == str(diagnostic_path)
        )
        owned_resources["diagnostic_handler"] = diagnostic_handler
        owned_resources["diagnostic_stream"] = diagnostic_handler.stream

        # 将已打开文件的写入端切换到真实 ENOSPC 端点，仅让关闭时刷新失败。
        full_descriptor = os.open("/dev/full", os.O_WRONLY)
        try:
            os.dup2(full_descriptor, diagnostic_handler.stream.fileno())
        finally:
            os.close(full_descriptor)
        diagnostic_handler.stream.write("关闭前未刷新数据")
        monkeypatch.setattr(sys, "stderr", stream)
        return result

    # 仅使用临时路径，配置缺失时真实入口不会创建应用或访问设备和数据库。
    if failure_phase == "formal_initialization":
        log_directory = tmp_path / "blocked"
        log_directory.write_text("占用目录名", encoding="utf-8")
        monkeypatch.setenv("BELTVISION_LOG_DIRECTORY", str(log_directory))
        monkeypatch.delenv("BELTVISION_DIAGNOSTIC_LOG", raising=False)
        monkeypatch.setattr(sys, "stderr", stream)
    else:
        diagnostic_path = tmp_path / "diagnostic.log"
        monkeypatch.setenv("BELTVISION_LOG_DIRECTORY", str(tmp_path / "log"))
        monkeypatch.setenv("BELTVISION_DIAGNOSTIC_LOG", str(diagnostic_path))
        monkeypatch.setattr(entry, "serve_backend", fail_diagnostic_storage_before_close)
    monkeypatch.setattr(entry, "configure_runtime_logging", capture_formal_handler)
    try:
        assert entry.main() == 2
        assert sys.stdout is output
        assert root_logger.handlers == previous_handlers
        assert (timing_logger.level, timing_logger.propagate, timing_logger.handlers) == previous_timing
        assert owned_resources["formal_handler"]._closed
        assert owned_resources["formal_handler"].stream is None
        if owned_resources["formal_stream"] is not None:
            assert owned_resources["formal_stream"].closed
        if failure_phase == "diagnostic_close":
            assert owned_resources["diagnostic_handler"]._closed
            assert owned_resources["diagnostic_handler"].stream is None
            assert owned_resources["diagnostic_stream"].closed
        if sink_kind == "healthy":
            expected_message = "正式运行日志写入失败" if failure_phase == "formal_initialization" else "运行诊断日志关闭失败"
            assert expected_message in stream.getvalue()
    finally:
        # 即使旧实现失败，也释放测试拥有的资源，避免污染后续断言。
        sys.stdout = output
        sys.stderr = healthy_stderr
        timing_logger.setLevel(previous_timing[0])
        timing_logger.propagate = previous_timing[1]
        for handler in list(timing_logger.handlers):
            if handler not in previous_timing[2]:
                timing_logger.removeHandler(handler)
        for handler in list(root_logger.handlers):
            if handler not in previous_handlers:
                root_logger.removeHandler(handler)
                handler.close()


def test_unexpected_stderr_error_is_not_suppressed(tmp_path, monkeypatch):
    """验证新边界不会掩盖不属于 I/O 或关闭流的未知错误。

    Args:
        tmp_path: pytest 临时目录。
        monkeypatch: pytest 属性替换工具。

    Returns:
        None  # 未知 RuntimeError 保留原对象并继续传播
    """
    unexpected_error = RuntimeError("未知输出故障")

    class UnexpectedErrorStream:
        """仅用于验证未知错误不被扩大捕获的输出端。"""

        def write(self, text):
            """抛出需要保留的未知故障。

            Args:
                text: 正在写入的提示文字。

            Returns:
                None  # 此测试直接抛出同一个未知异常
            """
            raise unexpected_error

    blocked_directory = tmp_path / "blocked"
    blocked_directory.write_text("占用目录名", encoding="utf-8")
    handler = DailyLogHandler(blocked_directory)
    record = logging.LogRecord("test.log", logging.ERROR, __file__, 0, "业务消息", (), None)
    monkeypatch.setattr(sys, "stderr", UnexpectedErrorStream())
    try:
        with pytest.raises(RuntimeError) as caught:
            handler.handle(record)
        assert caught.value is unexpected_error
    finally:
        handler.close()
