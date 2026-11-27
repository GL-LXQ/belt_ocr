"""验证后端启动按配置、命令行和环境变量确定日志级别。"""

from contextlib import contextmanager
from datetime import datetime
import io
import json
import logging
import sys
from types import SimpleNamespace

import pytest

from src.api import __main__ as backend_main


@contextmanager
def preserve_logging_state():
    """保存并在退出时恢复根日志器和业务日志器状态。"""
    root_logger = logging.getLogger()
    src_logger = logging.getLogger("src")
    original_handlers = list(root_logger.handlers)
    original_root_level = root_logger.level
    original_src_level = src_logger.level
    try:
        yield
    finally:
        for handler in list(root_logger.handlers):
            root_logger.removeHandler(handler)
        for handler in original_handlers:
            root_logger.addHandler(handler)
        root_logger.setLevel(original_root_level)
        src_logger.setLevel(original_src_level)


def prepare_startup_environment(tmp_path, monkeypatch, log_level):
    """写出最小配置文件并准备后端启动目录环境。"""
    configuration_directory = tmp_path / "config"
    configuration_directory.mkdir()
    (configuration_directory / "config.yaml").write_text(
        f"logging:\n  log_level: {log_level}\n", encoding="utf-8"
    )
    monkeypatch.setenv("BELTVISION_LOG_DIRECTORY", str(tmp_path / "log"))
    monkeypatch.delenv("BELTVISION_LOG_LEVEL", raising=False)
    monkeypatch.delenv("BELTVISION_LOG_DEBUG", raising=False)
    monkeypatch.delenv("BELTVISION_DIAGNOSTIC_LOG", raising=False)
    return configuration_directory


def capture_backend_options(monkeypatch):
    """替换后端服务函数并返回记录启动选项的字典。"""
    captured_options = {}

    async def fake_serve_backend(options, desktop, output):
        captured_options.update(options)
        return 0

    monkeypatch.setattr(backend_main, "serve_backend", fake_serve_backend)
    return captured_options


@pytest.mark.parametrize(
    "argument_level, environment_level, expected_level",
    [
        (None, None, logging.DEBUG),
        ("error", "WARNING", logging.ERROR),
    ],
)
def test_backend_startup_applies_log_level_priority(
    argument_level, environment_level, expected_level, tmp_path, monkeypatch
):
    """验证启动时读取配置目录的日志级别，命令行和环境变量优先。"""
    configuration_directory = prepare_startup_environment(tmp_path, monkeypatch, "DEBUG")
    if environment_level is not None:
        monkeypatch.setenv("BELTVISION_LOG_LEVEL", environment_level)
    arguments = ["backend", "--config-dir", str(configuration_directory)]
    if argument_level is not None:
        arguments += ["--log-level", argument_level]
    monkeypatch.setattr(sys, "argv", arguments)
    captured_options = capture_backend_options(monkeypatch)

    with preserve_logging_state():
        exit_code = backend_main.main()
        applied_src_level = logging.getLogger("src").level
        applied_root_level = logging.getLogger().level

    assert exit_code == 0
    assert captured_options["config_dir"] == str(configuration_directory)
    assert applied_src_level == expected_level
    assert applied_root_level == expected_level


def test_backend_startup_reads_desktop_bootstrap_configuration(tmp_path, monkeypatch):
    """验证桌面模式使用启动消息中的配置目录读取日志级别。"""
    configuration_directory = prepare_startup_environment(tmp_path, monkeypatch, "WARNING")
    bootstrap = {
        "config_dir": str(configuration_directory),
        "token": "a" * 32,
        "host": "127.0.0.1",
        "port": 0,
        "parent_pid": 1234,
    }
    monkeypatch.setattr(
        sys,
        "stdin",
        SimpleNamespace(buffer=io.BytesIO(json.dumps(bootstrap).encode("utf-8") + b"\n")),
    )
    monkeypatch.setattr(sys, "argv", ["backend", "--desktop"])
    captured_options = capture_backend_options(monkeypatch)

    with preserve_logging_state():
        exit_code = backend_main.main()
        applied_src_level = logging.getLogger("src").level

    assert exit_code == 0
    assert captured_options["config_dir"] == str(configuration_directory)
    assert captured_options["token"] == "a" * 32
    assert applied_src_level == logging.WARNING


def test_backend_startup_failure_reason_enters_formal_log(tmp_path, monkeypatch):
    """验证配置解析失败时后端退出并把原因写入正式日志。"""
    configuration_directory = tmp_path / "config"
    configuration_directory.mkdir()
    (configuration_directory / "config.yaml").write_text("logging: [", encoding="utf-8")
    log_directory = tmp_path / "log"
    monkeypatch.setenv("BELTVISION_CONFIG_DIR", str(configuration_directory))
    monkeypatch.setenv("BELTVISION_LOG_DIRECTORY", str(log_directory))
    monkeypatch.delenv("BELTVISION_LOG_LEVEL", raising=False)
    monkeypatch.delenv("BELTVISION_LOG_DEBUG", raising=False)
    monkeypatch.delenv("BELTVISION_DIAGNOSTIC_LOG", raising=False)
    monkeypatch.setattr(sys, "argv", ["backend", "--config-dir", str(configuration_directory)])
    captured_options = capture_backend_options(monkeypatch)

    with preserve_logging_state():
        exit_code = backend_main.main()

    assert exit_code == 2
    assert captured_options == {}
    log_text = (log_directory / f"{datetime.now().strftime('%Y-%m-%d')}.log").read_text(encoding="utf-8")
    assert "后端启动失败" in log_text
    assert "配置文件解析失败" in log_text
    assert not (configuration_directory / "log").exists()
