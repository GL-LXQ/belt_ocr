"""配置按本地日期保存的正式后端日志。"""

import copy
from datetime import datetime
import logging
from logging.handlers import QueueHandler, QueueListener
from pathlib import Path
from queue import SimpleQueue
import sys
import threading
import traceback
from collections.abc import Iterable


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
    """按记录日期切换 UTF-8 日志文件。"""

    def __init__(self, log_directory: Path):
        """保存日志目录并初始化文件状态。

        Args:
            log_directory: 正式日志的根目录。

        Returns:
            None  # 日志处理器已初始化，尚未打开文件
        """
        super().__init__(logging.INFO)
        self.log_directory = log_directory.resolve()
        self.log_path = None
        self.stream = None
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        self._lifecycle_lock = threading.Lock()
        self._log_queue = None
        self._queue_handler = None
        self._listener = None
        self._root_logger = None
        self._managed_root_handlers = []
        self._timing_filters = []
        self._accepting_records = False
        self._stopping = False
        self._stop_complete = threading.Event()
        self._stopped = False
        self.addFilter(_ExcludeDiagnosticTimingFilter())

    def setLevel(self, level: int | str) -> None:
        """设置正式日志级别并同步根队列入口级别。

        Args:
            level: logging 级别数值或名称。

        Returns:
            None  # 正式文件处理器和根队列入口已使用相同级别
        """
        super().setLevel(level)
        if self._queue_handler is not None and self._queue_handler.is_primary_runtime_queue:
            self._queue_handler.setLevel(self.level)

    def emit(self, record: logging.LogRecord) -> None:
        """切换到记录日期对应的文件并写入日志。

        Args:
            record: logger 分发的日志记录。

        Returns:
            None  # 日志已刷新到文件，文件故障仅输出到 stderr
        """
        # 停止后到达的记录改为报告到标准错误流。
        if self._stopped:
            report_log_io_error("正式运行日志监听器已停止，无法写入新的日志记录。")
            return

        # 根据日志记录的本地日期确定文件路径。
        log_date = datetime.fromtimestamp(record.created).strftime("%Y-%m-%d")
        log_path = self.log_directory / f"{log_date}.log"
        try:
            # 日期切换时释放原文件，并打开目标日期文件。
            if self.log_path != log_path or self.stream is None:
                previous_stream, self.stream = self.stream, None
                if previous_stream is not None:
                    previous_stream.close()
                log_path.parent.mkdir(parents=True, exist_ok=True)
                self.stream = log_path.open("a", encoding="utf-8")
                self.log_path = log_path

            # 写入完整消息和异常堆栈，并立即刷新。
            self.stream.write(self.format(record) + "\n")
            self.stream.flush()
        except (OSError, ValueError) as error:
            report_log_io_error(f"正式运行日志写入失败，文件：{log_path}，原因：{error}")

    def create_queue_handler(self, diagnostic_only: bool = False) -> QueueHandler:
        """创建接入当前日志队列的处理器。

        Args:
            diagnostic_only: 是否将记录标记为仅供诊断日志使用。

        Returns:
            QueueHandler  # 将日志记录快速提交到后台队列的处理器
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
            False  # 监听器已经停止，记录未提交
        """
        with self._lifecycle_lock:
            if not self._accepting_records or self._log_queue is None:
                return False
            try:
                self._log_queue.put_nowait(record)
            except Exception as error:
                report_log_io_error(f"正式运行日志提交队列失败，原因：{error}")
                return False
            return True

    def stop(self) -> None:
        """停止接收日志、排空队列并关闭正式日志文件。

        Args:
            无外部参数。

        Returns:
            None  # 队列已排空，监听线程已退出，正式日志文件已关闭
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
            # 先等待后台线程处理完停止前已经入队的全部记录。
            if listener is not None:
                try:
                    listener.stop()
                except Exception as error:
                    report_log_io_error(f"正式运行日志监听线程停止失败，原因：{error}")

            # 监听线程退出后关闭正式日志文件并恢复原有根处理器。
            self.acquire()
            try:
                previous_stream, self.stream = self.stream, None
                if previous_stream is not None:
                    try:
                        previous_stream.close()
                    except (OSError, ValueError) as error:
                        report_log_io_error(f"正式运行日志关闭失败，文件：{self.log_path}，原因：{error}")
                self._stopped = True
                if self._root_logger is not None:
                    for handler in self._managed_root_handlers:
                        if handler not in self._root_logger.handlers:
                            self._root_logger.addHandler(handler)
                for handler, timing_filter in self._timing_filters:
                    handler.removeFilter(timing_filter)
                self._listener = None
                self._queue_handler = None
                self._accepting_records = False
            finally:
                self.release()
        finally:
            self._stop_complete.set()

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
    """将日志记录复制后快速送入正式日志队列。"""

    def __init__(self, log_queue: SimpleQueue, owner: DailyLogHandler):
        """保存队列和所属正式日志处理器。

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
        """复制日志记录并将格式化留给后台处理器。

        Args:
            record: logger 创建的原始日志记录。

        Returns:
            logging.LogRecord  # 不改变调用线程中原记录的副本
        """
        return copy.copy(record)

    def emit(self, record: logging.LogRecord) -> None:
        """在生命周期锁内将日志记录提交到无界队列。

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
            None  # 队列停止标记已处理，监听线程即将退出
        """
        while True:
            try:
                record = self.queue.get()
            except Exception as error:
                report_log_io_error(f"正式运行日志监听线程读取队列失败，原因：{error}")
                return
            if record is self._sentinel:
                return
            for handler in self.handlers:
                if record.levelno < handler.level:
                    continue
                try:
                    handler.handle(record)
                except Exception as error:
                    report_log_io_error(
                        f"后台日志处理器执行失败，处理器：{type(handler).__name__}，原因：{error}"
                    )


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
            True  # 记录继续进入日志队列
        """
        record._runtime_diagnostic_only = True
        return True


def configure_runtime_logging(
    log_directory: Path,
    additional_handlers: Iterable[logging.Handler] = (),
) -> DailyLogHandler:
    """将正式日志和已有根处理器接入后台队列，同一目录只添加一次。

    Args:
        log_directory: 正式日志的根目录。
        additional_handlers: 需要由后台监听线程消费的额外处理器。

    Returns:
        DailyLogHandler(...)  # 已接入根 logger 队列的正式文件处理器
    """
    # 复用同一目录的已有正式文件处理器。
    log_directory = log_directory.resolve()
    root_logger = logging.getLogger()
    existing_daily_handler = None
    for handler in root_logger.handlers:
        managed_handler = getattr(handler, "runtime_log_handler", None)
        if isinstance(managed_handler, DailyLogHandler) and managed_handler.log_directory == log_directory:
            return managed_handler
        if (
            isinstance(handler, DailyLogHandler)
            and handler.log_directory == log_directory
            and not handler._stopped
        ):
            existing_daily_handler = handler

    # 收集原有根处理器，由后台线程统一消费，避免调用线程执行 I/O。
    handler = existing_daily_handler or DailyLogHandler(log_directory)
    managed_root_handlers = list(root_logger.handlers)
    listener_handlers = []
    timing_filters = []
    for listener_handler in (*managed_root_handlers, *additional_handlers, handler):
        if listener_handler in listener_handlers:
            continue
        if listener_handler is not handler and not getattr(listener_handler, "_runtime_accept_timing", False):
            timing_filter = _ExcludeDiagnosticTimingFilter()
            listener_handler.addFilter(timing_filter)
            timing_filters.append((listener_handler, timing_filter))
        listener_handlers.append(listener_handler)

    # 创建队列和后台监听线程。
    log_queue = SimpleQueue()
    queue_handler = RuntimeQueueHandler(log_queue, handler)
    queue_handler.is_primary_runtime_queue = True
    listener = RuntimeQueueListener(log_queue, *listener_handlers, respect_handler_level=True)
    handler._log_queue = log_queue
    handler._queue_handler = queue_handler
    handler._listener = listener
    handler._root_logger = root_logger
    handler._managed_root_handlers = managed_root_handlers
    handler._timing_filters = timing_filters
    with handler._lifecycle_lock:
        handler._accepting_records = True
        for existing_handler in managed_root_handlers:
            root_logger.removeHandler(existing_handler)
        root_logger.addHandler(queue_handler)
        listener.start()

    # 添加正式文件处理器，并写入本次启动记录。
    if logging.getLogger("src.text_recognizer").isEnabledFor(logging.DEBUG):
        handler.setLevel(logging.DEBUG)
    queue_handler.setLevel(handler.level)
    logging.getLogger(__name__).info("已启用正式运行日志，目录：%s", log_directory)
    return handler


def configure_ocr_frame_debug(enabled: bool) -> None:
    """切换 OCR 逐帧 DEBUG 日志及正式文件接收级别。

    Args:
        enabled: 是否开启 OCR 逐帧调试日志。

    Returns:
        None  # OCR 日志器和正式文件处理器已按开关设置级别
    """
    ocr_logger = logging.getLogger("src.text_recognizer")
    ocr_logger.setLevel(logging.DEBUG if enabled else logging.NOTSET)
    seen_handlers = set()
    for handler in logging.getLogger().handlers:
        daily_handler = handler if isinstance(handler, DailyLogHandler) else getattr(
            handler, "runtime_log_handler", None
        )
        if isinstance(daily_handler, DailyLogHandler) and id(daily_handler) not in seen_handlers:
            daily_handler.setLevel(logging.DEBUG if enabled else logging.INFO)
            if isinstance(handler, RuntimeQueueHandler):
                handler.setLevel(daily_handler.level)
            seen_handlers.add(id(daily_handler))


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
        message = next(line.strip(" '\"(),") for line in reversed(lines) if line.strip(" '\"(),"))

    # 合并普通多行原因，并限制单条摘要长度。
    message = "；".join(line.strip() for line in message.splitlines() if line.strip())
    return message if len(message) <= 300 else message[:300] + "…"
