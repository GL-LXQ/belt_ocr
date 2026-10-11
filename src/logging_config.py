"""配置按本地日期保存的正式后端日志。"""

from copy import copy
from datetime import datetime
import logging
import os
from pathlib import Path
import re
import sys
import traceback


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

        # 从既有日志参数中提取身份，避免要求业务模块改动日志调用方式。
        machine_match = re.search(r"(?:^|\s)machine_id=([^\s,，]+)", message)
        cycle_match = re.search(r"(?:^|\s)cycle_id=([^\s,，]+)", message)
        if machine_id is None and machine_match:
            machine_id = machine_match.group(1)
        if cycle_id is None and cycle_match:
            cycle_id = cycle_match.group(1)
        message = re.sub(r"\s*machine_id=[^\s,，]+", "", message)
        message = re.sub(r"\s*cycle_id=[^\s,，]+", "", message)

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
            traceback_text = getattr(record, "traceback_text", None)
            if traceback_text:
                message += "\n" + traceback_text

        # 交给标准格式器处理时间、级别和完整堆栈。
        formatted_record.msg = prefix + message
        formatted_record.args = ()
        return super().format(formatted_record)


class DetailedLogFilter(logging.Filter):
    """筛选业务调试、逐帧调试和始终保存的故障现场。"""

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
        """独立检查普通调试、逐帧调试和故障记录。

        Args:
            record: 待写入详细文件的日志记录。

        Returns:
            True  # 写入详细文件
            False  # 忽略本条记录
        """
        # 无论调试开关如何设置，始终保存故障原文和堆栈。
        if record.levelno >= logging.ERROR or record.exc_info:
            return True
        if getattr(record, "traceback_text", None):
            return True

        # 逐帧日志独立开启，普通调试不放行逐帧明细。
        if getattr(record, "frame_debug", False):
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
        self.setFormatter(RuntimeLogFormatter())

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
        except Exception as error:
            report_log_io_error(f"运行日志写入失败，文件：{log_path}，原因：{error}")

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
                except (OSError, ValueError) as error:
                    report_log_io_error(f"正式运行日志关闭失败，文件：{self.log_path}，原因：{error}")
        finally:
            self.release()
            super().close()


def configure_runtime_logging(log_directory: Path) -> DailyLogHandler:
    """配置正式日志、详细日志和控制台，同一目录只添加一次。

    Args:
        log_directory: 正式日志的根目录。

    Returns:
        DailyLogHandler(...)  # 已接入根 logger 的正式文件处理器
    """
    # 设置普通业务调试级别，保持第三方日志默认 INFO。
    debug_enabled = os.environ.get("BELTVISION_LOG_DEBUG", "").lower() in {
        "1", "true", "yes",
    }
    logging.getLogger("src").setLevel(logging.DEBUG if debug_enabled else logging.INFO)
    # 统一已有控制台格式，将控制台接收级别固定为 INFO。
    log_directory = log_directory.resolve()
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    for handler in root_logger.handlers:
        if type(handler) is logging.StreamHandler:
            handler.setLevel(logging.INFO)
            handler.setFormatter(RuntimeLogFormatter())

    # 复用同一目录的已有正式文件处理器。
    for handler in root_logger.handlers:
        if isinstance(handler, DailyLogHandler) and handler.log_directory == log_directory:
            runtime_handler = handler
            break
    else:
        runtime_handler = DailyLogHandler(log_directory)
        root_logger.addHandler(runtime_handler)

    # 详细文件始终接收故障现场，调试明细按开关筛选。
    if not any(
        isinstance(handler, DailyLogHandler)
        and handler.log_directory == (log_directory / "debug").resolve()
        for handler in root_logger.handlers
    ):
        detail_handler = DailyLogHandler(log_directory / "debug")
        detail_handler.setLevel(logging.DEBUG)
        detail_handler.setFormatter(RuntimeLogFormatter(detailed=True))
        detail_handler.addFilter(DetailedLogFilter(debug_enabled))
        root_logger.addHandler(detail_handler)
    logging.getLogger(__name__).info("已启用正式运行日志，目录：%s", log_directory)
    return runtime_handler


def configure_ocr_frame_debug(enabled: bool) -> None:
    """独立切换 OCR 逐帧日志，不修改正式日志接收级别。

    Args:
        enabled: 是否开启 OCR 逐帧调试日志。

    Returns:
        None  # 逐帧日志器已按开关设置级别
    """
    logger = logging.getLogger("src.text_recognizer")
    ordinary_debug_enabled = os.environ.get("BELTVISION_LOG_DEBUG", "").lower() in {
        "1", "true", "yes",
    }
    logger.setLevel(logging.DEBUG if enabled or ordinary_debug_enabled else logging.INFO)


def close_runtime_logging(log_directory: Path) -> None:
    """移除并关闭当前运行目录的正式和详细日志。

    Args:
        log_directory: 本次运行使用的正式日志目录。

    Returns:
        None  # 两个文件处理器已移除并关闭
    """
    directories = {log_directory.resolve(), (log_directory / "debug").resolve()}
    root_logger = logging.getLogger()
    for handler in root_logger.handlers[:]:
        if isinstance(handler, DailyLogHandler) and handler.log_directory in directories:
            root_logger.removeHandler(handler)
            handler.close()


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
