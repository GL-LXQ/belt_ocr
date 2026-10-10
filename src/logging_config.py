"""配置按本地日期保存的正式后端日志。"""

from datetime import datetime
import logging
from pathlib import Path
import sys
import traceback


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

    def emit(self, record: logging.LogRecord) -> None:
        """切换到记录日期对应的文件并写入日志。

        Args:
            record: logger 分发的日志记录。

        Returns:
            None  # 日志已刷新到文件，文件故障仅输出到 stderr
        """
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
        except OSError as error:
            report_log_io_error(f"正式运行日志写入失败，文件：{log_path}，原因：{error}")

    def close(self) -> None:
        """关闭正式日志文件并释放处理器资源。

        Args:
            无外部参数。

        Returns:
            None  # 文件关闭已尝试，关闭故障仅输出到 stderr
        """
        # 在处理器锁内取出并关闭当前文件。
        self.acquire()
        try:
            previous_stream, self.stream = self.stream, None
            if previous_stream is not None:
                try:
                    previous_stream.close()
                except OSError as error:
                    report_log_io_error(f"正式运行日志关闭失败，文件：{self.log_path}，原因：{error}")
        finally:
            self.release()
            super().close()


def configure_runtime_logging(log_directory: Path) -> DailyLogHandler:
    """将正式文件日志接入根 logger，同一目录只添加一次。

    Args:
        log_directory: 正式日志的根目录。

    Returns:
        DailyLogHandler(...)  # 已接入根 logger 的正式文件处理器
    """
    # 复用同一目录的已有正式文件处理器。
    log_directory = log_directory.resolve()
    root_logger = logging.getLogger()
    for handler in root_logger.handlers:
        if isinstance(handler, DailyLogHandler) and handler.log_directory == log_directory:
            return handler

    # 添加正式文件处理器，并写入本次启动记录。
    handler = DailyLogHandler(log_directory)
    if logging.getLogger("src.text_recognizer").isEnabledFor(logging.DEBUG):
        handler.setLevel(logging.DEBUG)
    root_logger.addHandler(handler)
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
    for handler in logging.getLogger().handlers:
        if isinstance(handler, DailyLogHandler):
            handler.setLevel(logging.DEBUG if enabled else logging.INFO)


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
