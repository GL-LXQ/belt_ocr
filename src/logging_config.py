"""配置按本地日期保存的正式后端日志。"""

from copy import copy
from datetime import date, datetime, timedelta
import logging
from logging.handlers import QueueHandler, QueueListener
import os
from pathlib import Path
from queue import SimpleQueue
import re
import sys
import threading
import time
import traceback
from collections.abc import Iterable


# 正式运行日志支持的级别名称，统一按大写比较。
SUPPORTED_LOG_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


def get_runtime_log_directory() -> Path:
    """优先使用启动方指定的日志目录，其次使用隔离配置目录，默认写入仓库 log。"""
    log_directory = os.environ.get("BELTVISION_LOG_DIRECTORY")
    if log_directory:
        return Path(log_directory)

    configuration = os.environ.get("BELTVISION_CONFIG_DIR")
    if configuration is not None:
        directory = Path(configuration)
        if not directory.is_absolute():
            raise ValueError("BELTVISION_CONFIG_DIR 必须使用绝对路径。")
        return directory / "log"
    return Path(__file__).resolve().parents[1] / "log"


def format_log_prefix(machine_id=None, cycle_id=None, scope="系统") -> str:
    """根据当前日志携带的身份生成短标识。

    Args:
        machine_id: 当前操作的机器编号，没有时为 None。
        cycle_id: 当前操作的完整周期编号，没有时为 None。
        scope: 没有机器归属时使用的全局范围。

    Returns:
        "【机1·07e3da17】"  # 机器和周期标识
        "【机1】"  # 机器标识
        "【系统】"  # 全局标识
    """
    if machine_id is not None and machine_id != "":
        cycle_suffix = f"·{cycle_id[:8]}" if cycle_id else ""
        return f"【机{machine_id}{cycle_suffix}】"
    if cycle_id:
        return f"【周期{cycle_id[:8]}】"
    return f"【{scope}】"


class RuntimeLogFormatter(logging.Formatter):
    """分别生成单行业务摘要和保留原始现场的详细记录。"""

    def __init__(self, detailed: bool = False):
        """选择摘要或诊断格式。

        Args:
            detailed: 是否保留完整模块路径、身份和堆栈。

        Returns:
            None  # 格式器已初始化
        """
        self.detailed = detailed
        module_format = "%(name)s:%(lineno)d" if detailed else "%(module_name)s"
        super().__init__(f"%(asctime)s %(levelname)s {module_format} %(message)s",
                         datefmt="%Y-%m-%d %H:%M:%S")

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        """异常定位行使用业务时间的微秒值。"""
        if getattr(record, "abnormal_event_id", None):
            return datetime.fromtimestamp(record.created).isoformat(sep=" ", timespec="microseconds")
        return super().formatTime(record, datefmt)

    def format(self, record: logging.LogRecord) -> str:
        """复制日志记录，生成当前输出流需要的消息和异常内容。

        Args:
            record: 包含日志参数和原始异常的记录。

        Returns:
            "2026-10-11 09:20:01 INFO machine_runtime 【机1】等待现场停止复位"
            # 正式单行日志；详细格式另附完整身份和堆栈
        """
        # 复制共享记录，保留其他处理器需要的异常现场。
        formatted_record = copy(record)
        formatted_record.exc_text = None
        formatted_record.module_name = record.name.rsplit(".", 1)[-1]
        message = record.getMessage()
        machine_id = getattr(record, "machine_id", None)
        cycle_id = getattr(record, "cycle_id", None)

        # 从既有日志参数中提取身份，兼容空格和中英文逗号分隔。
        identity_pattern = re.compile(r"(?:^|[\s,，])(?P<name>machine_id|cycle_id)=(?P<value>[^\s,，]*)")
        identity_matches = list(identity_pattern.finditer(message))
        for identity_match in identity_matches:
            value = identity_match.group("value")
            if value in {"", "None"}:
                continue
            if identity_match.group("name") == "machine_id" and machine_id is None:
                machine_id = value
            if identity_match.group("name") == "cycle_id" and cycle_id is None:
                cycle_id = value
        message = identity_pattern.sub("", message)
        if identity_matches and identity_matches[0].start() == 0:
            message = re.sub(r"^[ \t]*(?:[，,][ \t]*)?", "", message, count=1)

        # 按明确身份或模块范围生成唯一前缀。
        scope = getattr(record, "log_scope", "系统")
        if record.name.startswith(("src.ocr_pipeline", "src.text_recognizer")):
            scope = "OCR"
        elif record.name == "src.modbus_client":
            scope = "IO"
        prefix = format_log_prefix(machine_id, cycle_id, scope)

        # 正式日志保留一行原因，详细日志保留原始消息和完整异常。
        if not self.detailed:
            if "Traceback (most recent call last)" in message:
                message = summarize_log_reason(message)
            if record.exc_info and "原因" not in message:
                message += "，原因：" + summarize_log_reason(record.exc_info[1])
            message = "；".join(message.splitlines())
            if cycle_id and getattr(record, "abnormal_event_id", None):
                message += f" [cycle_id={cycle_id}]"
            formatted_record.exc_info = None
            formatted_record.stack_info = None
        else:
            identity = []
            if machine_id is not None:
                identity.append(f"machine_id={machine_id}")
            if cycle_id:
                identity.append(f"cycle_id={cycle_id}")
            if identity:
                message += " [" + " ".join(identity) + "]"
            if getattr(record, "event_detail", None):
                message += "\n" + record.event_detail
            traceback_text = getattr(record, "traceback_text", None)
            if traceback_text:
                message += "\n" + traceback_text

        # 交给标准格式器处理时间、级别和完整堆栈。
        formatted_record.msg = prefix + message
        formatted_record.args = ()
        return super().format(formatted_record)


class DetailedLogFilter(logging.Filter):
    """筛选业务调试和始终保存的故障现场。"""

    def __init__(self, debug_enabled: bool):
        """保存普通调试开关。

        Args:
            debug_enabled: 是否接收普通业务 DEBUG 和 INFO 上下文。

        Returns:
            None  # 筛选器已初始化
        """
        super().__init__()
        self.debug_enabled = debug_enabled

    def filter(self, record: logging.LogRecord) -> bool:
        """检查普通业务调试和故障记录。

        Args:
            record: 待写入详细文件的日志记录。

        Returns:
            True  # 写入详细文件
            False  # 忽略本条记录
        """
        # 无论调试开关如何设置，始终保存故障原文和堆栈。
        if record.levelno >= logging.ERROR or record.exc_info or getattr(record, "abnormal_event_id", None):
            return True
        if getattr(record, "traceback_text", None):
            return True

        # 调试文件接收业务 DEBUG 及运行上下文，排除第三方 DEBUG。
        if record.levelno >= logging.INFO:
            return self.debug_enabled
        return self.debug_enabled and record.name.startswith("src.")


def report_log_io_error(message: str) -> None:
    """向标准错误流报告日志故障，并忽略输出流自身的 I/O 故障。

    Args:
        message: 包含日志路径和故障原因的提示文字。

    Returns:
        None  # 提示已尝试输出，不可写或已关闭的标准错误流不会中断业务
    """
    # 输出故障提示，忽略标准错误流不可写或已关闭的异常。
    try:
        print(message, file=sys.stderr)
    except (OSError, ValueError):
        pass


def format_exception_traceback(error: Exception) -> str | None:
    """格式化异常现场已有的完整 Python 堆栈。

    Args:
        error: 原始异常对象。

    Returns:
        "Traceback (most recent call last):\n...\nValueError: 失败\n"  # 完整堆栈
        None  # 异常没有现场堆栈
    """
    if error.__traceback__ is None:
        return None
    return "".join(traceback.format_exception(error))


class DailyLogHandler(logging.Handler):
    """按记录日期切换 UTF-8 日志文件，并按需清理过期日志。"""

    def __init__(self, log_directory: Path, retention_days: int | None = None):
        """保存日志目录并初始化文件状态。

        Args:
            log_directory: 正式日志的根目录。
            retention_days: 保留的自然日数量，包含当天，None 表示不清理。

        Returns:
            None  # 日志处理器已初始化，尚未打开文件
        """
        super().__init__(logging.INFO)
        self.log_directory = log_directory.resolve()
        self.retention_days = retention_days
        self.last_cleanup_date: date | None = None
        self.log_path = None
        self.stream = None
        self.setFormatter(RuntimeLogFormatter())
        self._lifecycle_lock = threading.Lock()
        self._log_queue = None
        self._queue_handler = None
        self._listener = None
        self._root_logger = None
        self._managed_root_handlers = []
        self._managed_file_handlers = [self]
        self._timing_filters = []
        self._accepting_records = False
        self._stopping = False
        self._stop_complete = threading.Event()
        self._stopped = False
        self.queue_depth = 0
        self.max_queue_depth = 0
        self.max_queue_delay_seconds = 0.0
        self.processed_record_count = 0
        self.addFilter(_ExcludeDiagnosticTimingFilter())

        # 初始化时按系统本地日期清理一次过期日志。
        if self.retention_days is not None:
            self.cleanup_expired_logs(datetime.now().date())

    def cleanup_expired_logs(self, current_date: date) -> None:
        """清理当前本地日期之前超出保留期的普通日志文件。

        Args:
            current_date: 本次清理采用的系统本地日期。

        Returns:
            None  # 已检查过期文件，清理故障仅输出到 stderr。
        """
        # 未启用清理或当天已检查时跳过扫描。
        if self.retention_days is None or self.last_cleanup_date == current_date:
            return

        # 登记本次清理日期，并计算包含当天的保留边界。
        self.last_cleanup_date = current_date
        first_retained_date = current_date - timedelta(days=self.retention_days - 1)

        # 只扫描日志目录当前一层的标准日期文件名。
        log_filename_pattern = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.log")
        try:
            with os.scandir(self.log_directory) as log_entries:
                for log_entry in log_entries:
                    if log_filename_pattern.fullmatch(log_entry.name) is None:
                        continue

                    # 跳过文件名中不存在的日历日期。
                    try:
                        log_date = date.fromisoformat(log_entry.name[:-4])
                    except ValueError:
                        continue

                    # 保留最近日志、未来日志和当前打开的文件。
                    log_path = Path(log_entry.path)
                    if log_date >= first_retained_date:
                        continue
                    if log_path == self.log_path and self.stream is not None:
                        continue

                    # 只删除普通文件，单个文件失败后继续处理其他文件。
                    try:
                        if log_entry.is_file(follow_symlinks=False):
                            log_path.unlink()
                    except OSError as error:
                        report_log_io_error(f"过期日志删除失败，文件：{log_path}，原因：{error}")
        except FileNotFoundError:
            return
        except OSError as error:
            report_log_io_error(f"日志目录清理失败，目录：{self.log_directory}，原因：{error}")

    def setLevel(self, level: int | str) -> None:
        """设置文件处理器级别，并同步根队列入口级别。

        Args:
            level: logging 级别数值或名称。

        Returns:
            None  # 文件处理器和根队列入口已设置级别
        """
        super().setLevel(level)
        if self._queue_handler is not None and self._queue_handler.is_primary_runtime_queue:
            self._queue_handler.setLevel(level)

    def emit(self, record: logging.LogRecord) -> None:
        """切换日志文件，按本地日期清理过期日志并写入记录。

        Args:
            record: logger 分发的日志记录。

        Returns:
            None  # 日志已刷新到文件，文件故障仅输出到 stderr
        """
        if self._stopped:
            report_log_io_error("正式运行日志监听器已停止，无法写入新的日志记录。")
            return

        # 根据日志记录的本地日期确定目标日期。
        log_date = datetime.fromtimestamp(record.created).date()
        current_date = None

        # 超出保留期的延迟日志写入当天文件，保留记录的原始时间。
        if self.retention_days is not None:
            current_date = datetime.now().date()
            first_retained_date = current_date - timedelta(days=self.retention_days - 1)
            if log_date < first_retained_date:
                log_date = current_date
        log_path = self.log_directory / f"{log_date.isoformat()}.log"
        try:
            # 日期切换时释放原文件，并打开目标日期文件。
            if self.log_path != log_path or self.stream is None:
                previous_stream, self.stream = self.stream, None
                if previous_stream is not None:
                    previous_stream.close()
                log_path.parent.mkdir(parents=True, exist_ok=True)
                self.stream = log_path.open("a", encoding="utf-8")
                self.log_path = log_path

            # 系统本地日期变化后，在首次写入时清理过期文件。
            if current_date is not None and self.last_cleanup_date != current_date:
                self.cleanup_expired_logs(current_date)

            # 写入完整消息和异常堆栈，并立即刷新。
            self.stream.write(self.format(record) + "\n")
            self.stream.flush()
        except Exception as error:
            report_log_io_error(f"运行日志写入失败，文件：{log_path}，原因：{error}")

    def create_queue_handler(self, diagnostic_only: bool = False) -> QueueHandler:
        """创建接入当前日志队列的处理器。

        Args:
            diagnostic_only: 是否将记录标记为仅供诊断日志使用。

        Returns:
            QueueHandler  # 将记录快速提交到后台队列的处理器
        """
        with self._lifecycle_lock:
            if self._log_queue is None or self._stopped:
                raise RuntimeError("正式运行日志监听器尚未启动或已经停止。")
            queue_handler = RuntimeQueueHandler(self._log_queue, self)
            if diagnostic_only:
                queue_handler.addFilter(_MarkDiagnosticTimingFilter())
            return queue_handler

    def _enqueue_record(self, record: logging.LogRecord) -> bool:
        """在生命周期锁内向日志队列提交一条记录。

        Args:
            record: 待交给后台监听线程的日志记录。

        Returns:
            True  # 记录已提交到队列
            False  # 监听器已停止，记录未提交
        """
        with self._lifecycle_lock:
            if not self._accepting_records or self._log_queue is None:
                return False
            record._runtime_enqueued_at = time.monotonic()
            self.queue_depth += 1
            self.max_queue_depth = max(self.max_queue_depth, self.queue_depth)
            try:
                self._log_queue.put_nowait(record)
            except Exception as error:
                self.queue_depth = max(0, self.queue_depth - 1)
                report_log_io_error(f"正式运行日志提交队列失败，原因：{error}")
                return False
            return True

    def stop(self) -> None:
        """停止接收日志，排空队列并关闭全部日志文件。

        Args:
            无外部参数。

        Returns:
            None  # 队列已排空，监听线程已退出，文件已关闭
        """
        with self._lifecycle_lock:
            if self._stopped:
                return
            if self._stopping:
                wait_for_stop = True
                listener = None
            else:
                wait_for_stop = False
                self._stopping = True
                self._accepting_records = False
                if self._root_logger is not None and self._queue_handler is not None:
                    self._root_logger.removeHandler(self._queue_handler)
                listener = self._listener

        if wait_for_stop:
            self._stop_complete.wait()
            return

        try:
            if listener is not None:
                try:
                    listener.stop()
                except Exception as error:
                    report_log_io_error(f"正式运行日志监听线程停止失败，原因：{error}")

            # 监听线程退出后关闭文件，并恢复原有根处理器。
            for file_handler in self._managed_file_handlers:
                file_handler._close_stream()
                file_handler._stopped = True
                if file_handler is not self:
                    logging.Handler.close(file_handler)
            if self._root_logger is not None:
                for root_handler in self._managed_root_handlers:
                    if root_handler not in self._root_logger.handlers:
                        self._root_logger.addHandler(root_handler)
            for listener_handler, timing_filter in self._timing_filters:
                listener_handler.removeFilter(timing_filter)
            with self._lifecycle_lock:
                self._listener = None
                self._queue_handler = None
                self._accepting_records = False
                self._stopped = True
        finally:
            self._stop_complete.set()

    def _close_stream(self) -> None:
        """关闭当前日志文件流。

        Args:
            无外部参数。

        Returns:
            None  # 当前文件流已关闭
        """
        self.acquire()
        try:
            previous_stream, self.stream = self.stream, None
            if previous_stream is not None:
                try:
                    previous_stream.close()
                except (OSError, ValueError) as error:
                    report_log_io_error(f"正式日志关闭失败，文件：{self.log_path}，原因：{error}")
        finally:
            self.release()

    def close(self) -> None:
        """关闭正式日志文件并释放处理器资源。

        Args:
            无外部参数。

        Returns:
            None  # 文件关闭已尝试，关闭故障仅输出到 stderr
        """
        self.stop()
        super().close()


class RuntimeQueueHandler(QueueHandler):
    """复制日志记录并快速提交到后台日志队列。"""

    def __init__(self, log_queue: SimpleQueue, owner: DailyLogHandler):
        """保存队列和所属的正式日志处理器。

        Args:
            log_queue: 后台日志监听线程消费的无界队列。
            owner: 负责队列生命周期的正式日志处理器。

        Returns:
            None  # 队列处理器已初始化
        """
        super().__init__(log_queue)
        self.runtime_log_handler = owner
        self.is_primary_runtime_queue = False

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        """复制日志记录并将格式化留给后台线程。

        Args:
            record: logger 创建的原始日志记录。

        Returns:
            logging.LogRecord  # 不改变调用线程中原记录的副本
        """
        return copy(record)

    def emit(self, record: logging.LogRecord) -> None:
        """将日志记录提交到无界队列。

        Args:
            record: logger 分发的日志记录。

        Returns:
            None  # 记录已提交或停止后的失败已报告
        """
        prepared_record = self.prepare(record)
        if not self.runtime_log_handler._enqueue_record(prepared_record):
            report_log_io_error("正式运行日志监听器已停止，新的日志记录未写入文件。")


class RuntimeQueueListener(QueueListener):
    """在线程中按 FIFO 顺序调用日志处理器并报告处理故障。"""

    def _monitor(self) -> None:
        """消费队列直到收到停止标记。

        Args:
            无外部参数。

        Returns:
            None  # 停止标记已处理，监听线程即将退出
        """
        while True:
            try:
                record = self.queue.get()
            except Exception as error:
                report_log_io_error(f"正式运行日志监听线程读取队列失败，原因：{error}")
                return
            if record is self._sentinel:
                return
            enqueue_time = getattr(record, "_runtime_enqueued_at", None)
            if enqueue_time is not None:
                queue_delay_seconds = time.monotonic() - enqueue_time
                self.runtime_log_handler.max_queue_delay_seconds = max(
                    self.runtime_log_handler.max_queue_delay_seconds,
                    queue_delay_seconds,
                )
            self.runtime_log_handler.queue_depth = max(
                0, self.runtime_log_handler.queue_depth - 1
            )
            for handler in self.handlers:
                if record.levelno < handler.level:
                    continue
                try:
                    handler.handle(record)
                except Exception as error:
                    report_log_io_error(
                        f"后台日志处理器执行失败，处理器：{type(handler).__name__}，原因：{error}"
                    )
            self.runtime_log_handler.processed_record_count += 1


class _ExcludeDiagnosticTimingFilter(logging.Filter):
    """过滤仅供诊断日志使用的时序记录。"""

    def filter(self, record: logging.LogRecord) -> bool:
        """判断记录是否应写入普通日志处理器。

        Args:
            record: 待过滤的日志记录。

        Returns:
            True  # 记录属于普通日志
            False  # 记录只供诊断日志使用
        """
        return not getattr(record, "_runtime_diagnostic_only", False)


class _MarkDiagnosticTimingFilter(logging.Filter):
    """标记仅供诊断日志使用的时序记录。"""

    def filter(self, record: logging.LogRecord) -> bool:
        """标记记录并允许其进入后台队列。

        Args:
            record: 待标记的日志记录。

        Returns:
            True  # 记录继续进入后台队列
        """
        record._runtime_diagnostic_only = True
        return True


def apply_runtime_log_level(level_name: str) -> int:
    """将已挂载的正式日志、详细日志和控制台切换到指定级别。

    Args:
        level_name: 日志级别名称，支持 DEBUG、INFO、WARNING、ERROR、CRITICAL。

    Returns:
        int：切换后的 logging 数值级别。
    """
    # 校验并转换日志级别名称。
    normalized_level = SUPPORTED_LOG_LEVELS.get(str(level_name).upper())
    if normalized_level is None:
        raise ValueError(f"不支持的日志级别：{level_name}，可选值：DEBUG、INFO、WARNING、ERROR、CRITICAL。")
    debug_enabled = normalized_level <= logging.DEBUG or os.environ.get("BELTVISION_LOG_DEBUG", "").lower() in {
        "1",
        "true",
        "yes",
    }

    # 更新业务日志器和根日志器级别。
    logging.getLogger("src").setLevel(logging.DEBUG if debug_enabled else normalized_level)
    root_logger = logging.getLogger()
    root_logger.setLevel(normalized_level)

    # 同步刷新已挂载的运行时文件队列和控制台处理器级别。
    queue_level = logging.DEBUG if debug_enabled else min(logging.INFO, normalized_level)
    for root_handler in root_logger.handlers:
        runtime_handler = getattr(root_handler, "runtime_log_handler", None)
        if isinstance(runtime_handler, DailyLogHandler) and not runtime_handler._stopped:
            runtime_handler.setLevel(max(logging.INFO, normalized_level))
            runtime_handler._queue_handler.setLevel(queue_level)
            for detail_handler in runtime_handler._managed_file_handlers[1:]:
                for log_filter in detail_handler.filters:
                    if isinstance(log_filter, DetailedLogFilter):
                        log_filter.debug_enabled = debug_enabled
        elif type(root_handler) is logging.StreamHandler:
            root_handler.setLevel(normalized_level)
    return normalized_level


def configure_runtime_logging(
    log_directory: Path,
    additional_handlers: Iterable[logging.Handler] = (),
    log_level: str | None = None,
    configuration_log_level: str | None = None,
) -> DailyLogHandler:
    """配置正式日志、详细日志和控制台，同一目录只添加一次。

    Args:
        log_directory: 正式日志的根目录。
        additional_handlers: 需要由后台监听线程消费的额外处理器。
        log_level: 命令行指定的日志级别，优先级最高。
        configuration_log_level: 配置文件中 logging.log_level 声明的日志级别。

    Returns:
        DailyLogHandler(...)  # 已接入根 logger 队列的正式文件处理器
    """
    # 按命令行、环境变量、配置文件和默认值的顺序确定日志级别。
    configured_level = log_level
    if configured_level is None:
        configured_level = os.environ.get("BELTVISION_LOG_LEVEL")
    if configured_level is None:
        configured_level = configuration_log_level
    if configured_level is None:
        configured_level = "INFO"
    # 只接受五种标准级别名，false、0 等非法取值直接报错。
    normalized_level = SUPPORTED_LOG_LEVELS.get(str(configured_level).upper())
    if normalized_level is None:
        raise ValueError(f"不支持的日志级别：{configured_level}，可选值：DEBUG、INFO、WARNING、ERROR、CRITICAL。")
    debug_enabled = normalized_level <= logging.DEBUG or os.environ.get("BELTVISION_LOG_DEBUG", "").lower() in {
        "1", "true", "yes",
    }
    # 普通调试开启时业务日志器接收 DEBUG，文件分离仍由处理器级别保证。
    logging.getLogger("src").setLevel(logging.DEBUG if debug_enabled else normalized_level)

    # pymodbus 只输出 WARNING 及以上级别的日志。
    logging.getLogger("pymodbus").setLevel(logging.WARNING)

    # 统一已有控制台格式，将控制台接收级别固定为 INFO。
    log_directory = log_directory.resolve()
    root_logger = logging.getLogger()
    root_logger.setLevel(normalized_level)

    # 已接入的同目录队列处理器直接复用，避免重复创建监听线程。
    runtime_handlers = []
    for root_handler in root_logger.handlers:
        runtime_handler = getattr(root_handler, "runtime_log_handler", None)
        if (
            isinstance(runtime_handler, DailyLogHandler)
            and runtime_handler.log_directory == log_directory
            and not runtime_handler._stopped
        ):
            queue_level = logging.DEBUG if debug_enabled else min(logging.INFO, normalized_level)
            # 正式文件保持 INFO 下限，详细文件单独接收 DEBUG。
            runtime_handler.setLevel(max(logging.INFO, normalized_level))
            runtime_handler._queue_handler.setLevel(queue_level)
            for detail_handler in runtime_handler._managed_file_handlers[1:]:
                for log_filter in detail_handler.filters:
                    if isinstance(log_filter, DetailedLogFilter):
                        log_filter.debug_enabled = debug_enabled
            return runtime_handler
        if isinstance(runtime_handler, DailyLogHandler) and runtime_handler not in runtime_handlers:
            runtime_handlers.append(runtime_handler)

    # 切换目录前停止全部旧日志上下文，清理队列入口和已关闭的文件处理器。
    for runtime_handler in runtime_handlers:
        runtime_handler.stop()
    for root_handler in root_logger.handlers[:]:
        if isinstance(root_handler, RuntimeQueueHandler):
            root_logger.removeHandler(root_handler)
        elif isinstance(root_handler, DailyLogHandler):
            root_logger.removeHandler(root_handler)
            root_handler.close()

    for handler in root_logger.handlers:
        if type(handler) is logging.StreamHandler:
            handler.setLevel(normalized_level)
            handler.setFormatter(RuntimeLogFormatter())

    # 创建新目录对应的正式和详细文件处理器，统一保留最近 30 个自然日日志。
    runtime_handler = DailyLogHandler(log_directory, retention_days=30)
    detail_directory = (log_directory / "debug").resolve()
    detail_handler = DailyLogHandler(detail_directory, retention_days=30)
    detail_handler.setLevel(logging.DEBUG)
    detail_handler.setFormatter(RuntimeLogFormatter(detailed=True))
    if not any(isinstance(item, DetailedLogFilter) for item in detail_handler.filters):
        detail_handler.addFilter(DetailedLogFilter(debug_enabled))

    # 将原有根处理器和两个文件处理器统一交给后台监听线程。
    managed_root_handlers = [
        handler for handler in root_logger.handlers if not isinstance(handler, DailyLogHandler)
    ]
    listener_handlers = []
    timing_filters = []
    for listener_handler in (*managed_root_handlers, *additional_handlers, runtime_handler, detail_handler):
        if listener_handler in listener_handlers:
            continue
        if listener_handler is not runtime_handler and not getattr(
            listener_handler, "_runtime_accept_timing", False
        ):
            timing_filter = _ExcludeDiagnosticTimingFilter()
            listener_handler.addFilter(timing_filter)
            timing_filters.append((listener_handler, timing_filter))
        listener_handlers.append(listener_handler)

    log_queue = SimpleQueue()
    queue_handler = RuntimeQueueHandler(log_queue, runtime_handler)
    queue_handler.is_primary_runtime_queue = True
    listener = RuntimeQueueListener(
        log_queue,
        *listener_handlers,
        respect_handler_level=True,
    )
    listener.runtime_log_handler = runtime_handler
    runtime_handler._log_queue = log_queue
    runtime_handler._queue_handler = queue_handler
    runtime_handler._listener = listener
    runtime_handler._root_logger = root_logger
    runtime_handler._managed_root_handlers = managed_root_handlers
    runtime_handler._managed_file_handlers = [runtime_handler, detail_handler]
    runtime_handler._timing_filters = timing_filters
    queue_level = logging.DEBUG if debug_enabled else min(logging.INFO, normalized_level)
    queue_handler.setLevel(queue_level)
    with runtime_handler._lifecycle_lock:
        runtime_handler._accepting_records = True
        for root_handler in list(root_logger.handlers):
            root_logger.removeHandler(root_handler)
        root_logger.addHandler(queue_handler)
        listener.start()

    logging.getLogger(__name__).info("已启用正式运行日志，目录：%s", log_directory)
    return runtime_handler


def close_runtime_logging(log_directory: Path) -> None:
    """移除并关闭当前运行目录的正式和详细日志。

    Args:
        log_directory: 本次运行使用的正式日志目录。

    Returns:
        None  # 两个文件处理器已移除并关闭
    """
    directories = {log_directory.resolve(), (log_directory / "debug").resolve()}
    root_logger = logging.getLogger()
    runtime_handlers = []
    for root_handler in root_logger.handlers:
        runtime_handler = getattr(root_handler, "runtime_log_handler", None)
        if (
            isinstance(runtime_handler, DailyLogHandler)
            and runtime_handler.log_directory in directories
            and runtime_handler not in runtime_handlers
        ):
            runtime_handlers.append(runtime_handler)

    # 先停止上下文，确保队列排空且监听线程退出。
    for runtime_handler in runtime_handlers:
        runtime_handler.stop()

    # 清理 root logger 上残留的队列入口和文件处理器。
    for root_handler in root_logger.handlers[:]:
        runtime_handler = getattr(root_handler, "runtime_log_handler", None)
        is_runtime_queue = (
            isinstance(root_handler, RuntimeQueueHandler)
            and isinstance(runtime_handler, DailyLogHandler)
            and runtime_handler.log_directory in directories
        )
        is_runtime_file = (
            isinstance(root_handler, DailyLogHandler)
            and root_handler.log_directory in directories
        )
        if is_runtime_queue or is_runtime_file:
            root_logger.removeHandler(root_handler)
            root_handler.close()


def summarize_log_reason(reason: object) -> str:
    """将原因整理为单行日志摘要，不修改原始原因。

    Args:
        reason: 已有的异常对象或原因文字。

    Returns:
        "RuntimeError: OCR进程异常退出"  # 日志显示的原因摘要
    """
    # 提取嵌入堆栈最后的异常说明。
    message = str(reason)
    if "Traceback (most recent call last)" in message:
        lines = message.replace("\\n", "\n").splitlines()
        message = next(
            (line.strip(" '\"(),") for line in reversed(lines) if line.strip(" '\"(),")),
            message,
        )

    # 合并普通多行原因，并限制单条摘要长度。
    message = "；".join(line.strip() for line in message.splitlines() if line.strip())
    return message if len(message) <= 300 else message[:300] + "…"
