"""验证正式日志跨日写入、异常定位和文件故障处理。"""

from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import io
import logging
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.database import Database
from src.repo.abnormal_event_repo import AbnormalEventRepo
from src.logging_config import DailyLogHandler, configure_runtime_logging, summarize_log_reason


@pytest.fixture
def runtime_handler(tmp_path, caplog):
    """将本次测试的正式日志接入临时目录。

    Args:
        tmp_path: pytest 临时目录。
        caplog: pytest 日志捕获工具。

    Returns:
        DailyLogHandler(...)  # 测试结束后移除并关闭的文件处理器
    """
    caplog.set_level(logging.INFO)
    handler = configure_runtime_logging(tmp_path)
    try:
        yield handler
    finally:
        logging.getLogger().removeHandler(handler)
        handler.close()


def test_daily_logs_append_unicode_levels_and_traceback(runtime_handler, tmp_path):
    """验证正式日志即时写入、中文、级别、堆栈及追加模式。

    Args:
        runtime_handler: 当前临时目录的正式文件处理器。
        tmp_path: pytest 临时目录。

    Returns:
        None  # 当天日志完整保留已有内容和新消息
    """
    # 检查初始化即生成当天日志。
    log_path = tmp_path / datetime.now().strftime("%Y-%m-%d.log")
    assert "已启用正式运行日志" in log_path.read_text(encoding="utf-8")
    logger = logging.getLogger("test.daily")
    logger.info("普通中文消息")
    logger.warning("告警中文消息")
    logger.error("错误中文消息")
    logger.debug("不应保存的调试消息")

    # 输出异常堆栈，并在关闭文件后继续追加。
    try:
        raise RuntimeError("用于验证的异常")
    except RuntimeError:
        logger.exception("异常中文消息")
    runtime_handler.close()
    logger.info("重新打开后追加")
    log_text = log_path.read_text(encoding="utf-8")
    for expected in [
        "INFO test.daily 普通中文消息",
        "WARNING test.daily 告警中文消息",
        "ERROR test.daily 错误中文消息",
        "Traceback (most recent call last)",
        "RuntimeError: 用于验证的异常",
        "重新打开后追加",
    ]:
        assert expected in log_text
    assert "不应保存的调试消息" not in log_text


def test_daily_logs_switch_both_directions(runtime_handler, tmp_path):
    """验证日期前进和回退均写入对应本地日期文件。

    Args:
        runtime_handler: 当前临时目录的正式文件处理器。
        tmp_path: pytest 临时目录。

    Returns:
        None  # 两天的日志各自保存，回退记录追加到原文件
    """
    for local_time, message in [
        (datetime(2026, 10, 5, 23, 59, 59), "午夜之前"),
        (datetime(2026, 10, 6, 0, 0, 1), "午夜之后"),
        (datetime(2026, 10, 5, 23, 59, 59), "延迟定位记录"),
    ]:
        record = logging.LogRecord("test.daily", logging.INFO, __file__, 0, message, (), None)
        record.created = local_time.timestamp()
        runtime_handler.handle(record)

    # 核对日期文件名与日志内容一致。
    previous_text = (tmp_path / "2026-10-05.log").read_text(encoding="utf-8")
    following_text = (tmp_path / "2026-10-06.log").read_text(encoding="utf-8")
    assert "午夜之前" in previous_text and "延迟定位记录" in previous_text
    assert "午夜之后" not in previous_text
    assert "午夜之后" in following_text and "延迟定位记录" not in following_text


def test_logging_initialization_reuses_handler(runtime_handler, tmp_path):
    """验证同目录重复初始化不重复写入日志。

    Args:
        runtime_handler: 当前临时目录的正式文件处理器。
        tmp_path: pytest 临时目录。

    Returns:
        None  # 处理器被复用且定位消息只出现一次
    """
    assert configure_runtime_logging(tmp_path) is runtime_handler
    logging.getLogger("test.daily").info("只能出现一次")
    assert runtime_handler.log_path.read_text(encoding="utf-8").count("只能出现一次") == 1


def test_unwritable_directory_recovers_on_next_record(tmp_path, capsys):
    """验证目录不可写时输出错误，并在恢复后继续写入。

    Args:
        tmp_path: pytest 临时目录。
        capsys: pytest 标准流捕获工具。

    Returns:
        None  # 首条失败未抛出异常，恢复后的消息写入成功
    """
    # 使用同名普通文件阻止日志目录创建。
    log_directory = tmp_path / "blocked"
    log_directory.write_text("占用目录名", encoding="utf-8")
    handler = DailyLogHandler(log_directory)
    record = logging.LogRecord("test.daily", logging.INFO, __file__, 0, "恢复消息", (), None)
    try:
        handler.handle(record)
        assert "正式运行日志写入失败" in capsys.readouterr().err

        # 移除占位文件后，由下一条日志重新创建目录。
        log_directory.unlink()
        handler.handle(record)
        assert "恢复消息" in handler.log_path.read_text(encoding="utf-8")
    finally:
        handler.close()


def test_write_and_close_failures_do_not_escape(runtime_handler, monkeypatch, capsys):
    """验证磁盘写入和关闭故障只输出到 stderr。

    Args:
        runtime_handler: 当前临时目录的正式文件处理器。
        monkeypatch: pytest 属性替换工具。
        capsys: pytest 标准流捕获工具。

    Returns:
        None  # 文件错误未传播到业务调用方
    """
    # 替换已经打开的文件，模拟磁盘写入和关闭失败。
    runtime_handler.close()
    failing_stream = Mock()
    failing_stream.write.side_effect = OSError("磁盘已满")
    failing_stream.close.side_effect = OSError("关闭失败")
    monkeypatch.setattr(runtime_handler, "stream", failing_stream)
    logging.getLogger("test.daily").error("业务继续执行")
    runtime_handler.close()

    # 核对故障提示保留路径，关闭后释放文件引用。
    errors = capsys.readouterr().err
    assert "磁盘已满" in errors and "关闭失败" in errors
    assert str(runtime_handler.log_path) in errors
    assert runtime_handler.stream is None


@pytest.mark.parametrize(
    "provided_time",
    [None, 0.0, datetime(2026, 10, 5, 23, 59, 58).timestamp()],
)
def test_abnormal_event_time_survives_write_lock_wait_across_midnight(
    runtime_handler,
    tmp_path,
    monkeypatch,
    caplog,
    provided_time,
):
    """验证默认时间和显式时间在跨日等待写锁后仍用于入库和定位日志。

    Args:
        runtime_handler: 当前临时目录的正式文件处理器。
        tmp_path: pytest 临时目录。
        monkeypatch: pytest 时间及仓储替换工具。
        caplog: pytest 日志捕获工具。
        provided_time: 显式业务时间；None 表示省略时间参数。

    Returns:
        None  # 数据库和定位日志保留等待写锁前的时间，零时间未被替换
    """
    # 创建独立异常表及数据库对象。
    database_path = tmp_path / "events.sqlite3"
    with closing(sqlite3.connect(database_path)) as connection, connection:
        AbnormalEventRepo.initialize_schema(connection)
    database = Database(
        SimpleNamespace(database_path=database_path, recovery_path=database_path)
    )
    decision_time = datetime(2026, 10, 5, 23, 59, 59, 999000).timestamp()
    current_time = [decision_time]
    monkeypatch.setattr("src.database.time.time", lambda: current_time[0])
    expected_time = decision_time if provided_time is None else provided_time

    # 在真实线程锁之前观察保存调用已进入等待。
    original_lock = database._abnormal_event_write_lock
    lock_waiting = threading.Event()

    @contextmanager
    def observe_write_lock():
        """通知测试保存调用已抵达写锁，并等待真实写锁放行。

        Args:
            无外部参数。

        Returns:
            None  # 上下文期间持有原始异常写锁
        """
        lock_waiting.set()
        with original_lock:
            yield

    monkeypatch.setattr(database, "_abnormal_event_write_lock", observe_write_lock())
    time_arguments = {} if provided_time is None else {"create_time": provided_time}

    # 占用写锁并等待同步保存调用阻塞，跨午夜后才放行 INSERT。
    with ThreadPoolExecutor(max_workers=1) as executor:
        original_lock.acquire()
        try:
            saved_event_future = executor.submit(
                database.save_abnormal_event,
                "OCR 识别超时",
                machine_id="1",
                cycle_id="session-test",
                detail="大段补充信息",
                traceback_text="Traceback: 仅保存在详情中的技术内容",
                **time_arguments,
            )
            assert lock_waiting.wait(2)
            assert not saved_event_future.done()
            current_time[0] = datetime(2026, 10, 6, 0, 0, 2).timestamp()
            logging.getLogger("test.daily").info("第二天普通日志")
        finally:
            original_lock.release()
        abnormal_event_id = saved_event_future.result(timeout=2)

    # 查询真实入库记录，核对初始时间和业务字段。
    saved_event = database.abnormal_event_repo.get_event(abnormal_event_id)
    assert saved_event["create_time"] == saved_event["update_time"] == expected_time
    assert saved_event["traceback_text"] == "Traceback: 仅保存在详情中的技术内容"
    assert abnormal_event_id == 1

    # 定位日志使用业务日期，补充信息和堆栈保留在数据库。
    log_name = datetime.fromtimestamp(expected_time).strftime("%Y-%m-%d.log")
    log_text = (tmp_path / log_name).read_text(encoding="utf-8")
    for field in [
        "abnormal_event_id=1",
        "machine_id=1",
        "cycle_id=session-test",
        "原因：OCR 识别超时",
    ]:
        assert field in log_text
    assert "secret_payload" not in log_text
    assert "仅保存在详情中的技术内容" not in log_text
    assert "abnormal_event_id" not in (tmp_path / "2026-10-06.log").read_text(
        encoding="utf-8"
    )
    event_record = next(
        record for record in caplog.records if "abnormal_event_id=" in record.msg
    )
    assert event_record.created == expected_time
    assert event_record.msecs == pytest.approx(
        (expected_time - int(expected_time)) * 1000
    )


def test_failed_insert_has_no_success_log(tmp_path, caplog):
    """验证异常插入失败时不输出成功定位信息。

    Args:
        tmp_path: pytest 临时目录。
        caplog: pytest 日志捕获工具。

    Returns:
        None  # 数据库错误保留，日志没有虚假成功记录
    """
    database = Database(SimpleNamespace(database_path=tmp_path / "data", recovery_path=tmp_path / "missing"))
    caplog.set_level(logging.INFO)
    with pytest.raises(sqlite3.OperationalError):
        database.save_abnormal_event("插入失败")
    assert "异常事件已记录" not in caplog.text


def test_event_reason_summary_preserves_database_content(tmp_path, caplog):
    """验证嵌入堆栈仅在日志中缩短，数据库保留原始原因和载荷。

    Args:
        tmp_path: pytest 临时目录。
        caplog: pytest 日志捕获工具。

    Returns:
        None  # 定位日志为单行摘要，原始原因与载荷未改变
    """
    # 创建独立异常表和包含远端堆栈的原始原因。
    database_path = tmp_path / "events.sqlite3"
    with sqlite3.connect(database_path) as connection:
        AbnormalEventRepo.initialize_schema(connection)
    database = Database(
        SimpleNamespace(database_path=database_path, recovery_path=database_path)
    )
    remote_traceback = 'Traceback (most recent call last):\n  File "worker.py", line 10\nRuntimeError: 模型执行失败\n'
    reason = f"OCR recognition 故障：{('error', remote_traceback)}"
    detail = "额外的故障排查信息"

    # 保存真实记录并核对日志摘要。
    caplog.set_level(logging.INFO)
    event_id = database.save_abnormal_event(
        reason, machine_id="1", cycle_id="test-cycle", detail=detail
    )
    message = caplog.records[-1].getMessage()
    assert message.endswith("原因：RuntimeError: 模型执行失败")
    assert "Traceback" not in message and "worker.py" not in message
    assert "original_error" not in message

    # 直接读取数据库，确认日志整理没有改写数据。
    with sqlite3.connect(database_path) as connection:
        saved_reason, saved_detail = connection.execute(
            "SELECT reason, detail FROM abnormal_events WHERE abnormal_event_id = ?",
            (event_id,),
        ).fetchone()
    assert saved_reason == reason
    assert saved_detail == detail
    assert summarize_log_reason("第一行\n第二行") == "第一行；第二行"
    assert summarize_log_reason("长" * 301) == "长" * 300 + "…"


def test_diagnostic_file_keeps_timing_debug_without_collecting_all_debug(tmp_path, monkeypatch, caplog):
    """验证专项时序 DEBUG 与正式 INFO 日志各自写入并释放文件。

    Args:
        tmp_path: pytest 临时目录。
        monkeypatch: pytest 入口和环境变量替换工具。
        caplog: pytest 日志捕获工具。

    Returns:
        None  # 专项文件保留时序，普通 DEBUG 不落文件，stdout 未被污染
    """
    from src.api import __main__ as entry

    async def log_backend(options, desktop, output):
        """输出业务、普通调试和时序记录。

        Args:
            options: 入口解析后的配置。
            desktop: 桌面启动标记。
            output: 握手消息使用的原始 stdout。

        Returns:
            0  # 模拟后端正常退出
        """
        logging.getLogger("src.runtime.machine_runtime").info("业务节点测试")
        logging.getLogger("src.runtime.machine_runtime").debug("普通内部状态测试")
        logging.getLogger("cycle.timing").debug("时序测试 trace=CYCLE_STARTED")
        return 0

    # 开启 DEBUG 捕获和专项文件，不启动设备或 HTTP。
    caplog.set_level(logging.DEBUG)
    diagnostic_path = tmp_path / "cycle-timing.log"
    timing_logger = logging.getLogger("cycle.timing")
    previous_state = (timing_logger.level, timing_logger.propagate, list(timing_logger.handlers))
    output = io.StringIO()
    monkeypatch.setattr(entry.sys, "stdout", output)
    monkeypatch.setattr(entry.sys, "argv", ["backend"])
    monkeypatch.setattr(entry, "serve_backend", log_backend)
    monkeypatch.setenv("BELTVISION_LOG_DIRECTORY", str(tmp_path / "log"))
    monkeypatch.setenv("BELTVISION_DIAGNOSTIC_LOG", str(diagnostic_path))
    assert entry.main() == 0

    # 检查两个文件的内容范围和退出后的日志状态。
    diagnostic_text = diagnostic_path.read_text(encoding="utf-8")
    formal_text = next((tmp_path / "log").glob("*.log")).read_text(encoding="utf-8")
    assert "业务节点测试" in diagnostic_text and "业务节点测试" in formal_text
    assert "时序测试" in diagnostic_text and "时序测试" not in formal_text
    assert "普通内部状态测试" not in diagnostic_text + formal_text
    assert "时序测试" not in caplog.text
    assert output.getvalue() == ""
    assert (timing_logger.level, timing_logger.propagate, timing_logger.handlers) == previous_state
    diagnostic_path.rename(diagnostic_path.with_suffix(".closed"))


@pytest.mark.parametrize("exception_type", [RuntimeError, TypeError, ValueError, OSError])
def test_entry_logs_unexpected_exception_and_releases_file(tmp_path, monkeypatch, caplog, exception_type):
    """验证主流程异常记录完整堆栈并释放正式日志文件。

    Args:
        tmp_path: pytest 临时目录。
        monkeypatch: pytest 入口参数和运行函数替换工具。
        caplog: pytest 日志捕获工具。
        exception_type: 从后端运行流程传播出的异常类型。

    Returns:
        None  # 退出码为 2，文件包含堆栈且可以重命名
    """
    from src.api import __main__ as entry

    async def fail_backend(options, desktop, output):
        """模拟传播到主流程的未预期异常。

        Args:
            options: 入口解析后的配置。
            desktop: 桌面启动标记。
            output: 原始 stdout。

        Returns:
            None  # 本测试直接抛出指定的异常类型
        """
        raise exception_type("主流程测试故障")

    # 使用独立日志目录运行入口，不启动 HTTP 或现场监测。
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(entry.sys, "argv", ["backend"])
    monkeypatch.setenv("BELTVISION_LOG_DIRECTORY", str(tmp_path))
    monkeypatch.delenv("BELTVISION_DIAGNOSTIC_LOG", raising=False)
    monkeypatch.setattr(entry, "serve_backend", fail_backend)
    original_output = entry.sys.stdout
    assert entry.main() == 2
    assert entry.sys.stdout is original_output

    # 检查完整异常堆栈及处理器资源释放。
    log_path = next(tmp_path.glob("????-??-??.log"))
    log_text = log_path.read_text(encoding="utf-8")
    assert log_text.count("Traceback (most recent call last)") == 1
    assert f"{exception_type.__name__}: 主流程测试故障" in log_text
    assert "后端启动失败" not in log_text
    assert not any(
        isinstance(handler, DailyLogHandler) and handler.log_directory == tmp_path.resolve()
        for handler in logging.getLogger().handlers
    )
    log_path.rename(log_path.with_suffix(".closed"))


@pytest.mark.parametrize(
    ("failure_case", "expected_reason"),
    [
        ("invalid_json", "Expecting value"),
        ("missing_configuration", "配置目录必须包含 config.yaml。"),
        ("invalid_port", "端口必须是 0 到 65535 的整数。"),
        ("socket_creation", "测试监听故障"),
        ("socket_bind", "测试监听故障"),
        ("socket_listen", "测试监听故障"),
    ],
)
def test_entry_reports_expected_startup_errors(tmp_path, monkeypatch, caplog, failure_case, expected_reason):
    """验证明确的启动错误使用简短日志并关闭已创建的监听套接字。

    Args:
        tmp_path: pytest 临时目录。
        monkeypatch: pytest 启动参数和套接字替换工具。
        caplog: pytest 日志捕获工具。
        failure_case: 启动消息、配置或监听失败场景。
        expected_reason: 日志中应保留的具体错误原因。

    Returns:
        None  # 返回 2，日志没有 traceback，应用未创建
    """
    from src.api import __main__ as entry

    # 准备独立配置路径和启动参数。
    if failure_case != "missing_configuration":
        (tmp_path / "config.yaml").write_text("{}", encoding="utf-8")
    arguments = ["backend", "--config-dir", str(tmp_path)]
    if failure_case == "invalid_port":
        arguments.extend(["--port", "65536"])
    if failure_case == "invalid_json":
        arguments = ["backend", "--desktop"]
        monkeypatch.setattr(entry.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"not-json\n")))
    monkeypatch.setattr(entry.sys, "argv", arguments)

    # 替换入口模块的套接字接口，模拟监听操作失败。
    listener = Mock()
    create_socket = Mock(return_value=listener)
    if failure_case == "socket_creation":
        create_socket.side_effect = OSError("测试监听故障")
    elif failure_case == "socket_bind":
        listener.bind.side_effect = OSError("测试监听故障")
    elif failure_case == "socket_listen":
        listener.listen.side_effect = OSError("测试监听故障")
    monkeypatch.setattr(
        entry,
        "socket",
        SimpleNamespace(
            AF_INET=entry.socket.AF_INET,
            SOCK_STREAM=entry.socket.SOCK_STREAM,
            socket=create_socket,
        ),
    )

    # 在创建应用前执行启动错误分支。
    create_application = Mock(side_effect=AssertionError("不应创建应用"))
    monkeypatch.setattr(entry, "create_app", create_application)
    monkeypatch.setenv("BELTVISION_LOG_DIRECTORY", str(tmp_path / "log"))
    monkeypatch.delenv("BELTVISION_DIAGNOSTIC_LOG", raising=False)
    caplog.set_level(logging.INFO)
    assert entry.main() == 2
    create_application.assert_not_called()

    # 核对简短错误和监听套接字释放结果。
    log_path = next((tmp_path / "log").glob("????-??-??.log"))
    log_text = log_path.read_text(encoding="utf-8")
    assert "后端启动失败" in log_text
    assert expected_reason in log_text
    assert "Traceback" not in log_text
    if failure_case in {"socket_bind", "socket_listen"}:
        listener.close.assert_called_once_with()
    else:
        listener.close.assert_not_called()


def test_application_creation_error_keeps_traceback_and_closes_listener(tmp_path, monkeypatch, caplog):
    """验证应用创建错误不被启动校验捕获，并释放监听套接字。

    Args:
        tmp_path: pytest 临时目录。
        monkeypatch: pytest 应用创建和套接字替换工具。
        caplog: pytest 日志捕获工具。

    Returns:
        None  # 返回 2，保留 TypeError 堆栈且监听套接字已关闭
    """
    from src.api import __main__ as entry

    # 准备可以通过启动校验的配置和监听套接字。
    (tmp_path / "config.yaml").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(entry.sys, "argv", ["backend", "--config-dir", str(tmp_path)])
    listener = Mock()
    monkeypatch.setattr(
        entry,
        "socket",
        SimpleNamespace(
            AF_INET=entry.socket.AF_INET,
            SOCK_STREAM=entry.socket.SOCK_STREAM,
            socket=Mock(return_value=listener),
        ),
    )

    # 在应用创建阶段注入未预期异常。
    monkeypatch.setattr(entry, "create_app", Mock(side_effect=TypeError("应用创建故障")))
    monkeypatch.setenv("BELTVISION_LOG_DIRECTORY", str(tmp_path / "log"))
    monkeypatch.delenv("BELTVISION_DIAGNOSTIC_LOG", raising=False)
    caplog.set_level(logging.INFO)
    assert entry.main() == 2

    # 核对异常堆栈没有丢失或重复，监听套接字已关闭。
    log_path = next((tmp_path / "log").glob("????-??-??.log"))
    log_text = log_path.read_text(encoding="utf-8")
    assert log_text.count("Traceback (most recent call last)") == 1
    assert "TypeError: 应用创建故障" in log_text
    assert "后端启动失败" not in log_text
    listener.close.assert_called_once_with()


def test_format_exception_traceback_preserves_real_chain_only():
    """仅格式化真实异常堆栈，并保留原始异常链。

    Args:
        无外部参数。

    Returns:
        None  # 未抛出的异常为空，真实异常包含现场和首因
    """
    from src.logging_config import format_exception_traceback

    assert format_exception_traceback(ValueError("尚未抛出")) is None

    # 在同一现场创建带首因的真实异常。
    try:
        try:
            raise ValueError("原始故障")
        except ValueError as error:
            raise RuntimeError("业务包装") from error
    except RuntimeError as error:
        traceback_text = format_exception_traceback(error)
        assert str(error) == "业务包装"

    # 核对堆栈完整保留两层异常及发生位置。
    assert "test_format_exception_traceback_preserves_real_chain_only" in traceback_text
    assert "ValueError: 原始故障" in traceback_text
    assert "RuntimeError: 业务包装" in traceback_text
