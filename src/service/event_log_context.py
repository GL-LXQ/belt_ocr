"""在单日运行日志中定位异常事件，按完整日志记录截取上下文。"""

import re
from collections import deque
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import BinaryIO


CONTEXT_LINES = 40
MAX_CONTEXT_BYTES = 256 * 1024
TIMESTAMP_WINDOW_SECONDS = 5 * 60
MATCH_PRIORITY = {
    "abnormal_event_id": 0,
    "cycle_id": 1,
    "timestamp": 2,
}
LOG_TIMESTAMP_PATTERN = re.compile(rb"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:[,.]\d+)?)\s")


def iter_log_lines(log_file: BinaryIO) -> Iterator[tuple[int, bytes]]:
    """逐行返回文件位置和原文，超长单行仅保留上限加一个字节。"""
    # 读取打开时已有的字节，持续追加的日志留给下次查询。
    read_offset = log_file.tell()
    file_size = log_file.seek(0, 2)
    log_file.seek(read_offset)
    while read_offset < file_size:
        line = log_file.readline(min(MAX_CONTEXT_BYTES + 1, file_size - read_offset))
        if not line:
            return
        line_offset = read_offset
        read_offset += len(line)

        # 跳过超长单行的剩余部分，下次读取从新行开始。
        line_chunk = line
        while read_offset < file_size and len(line_chunk) == MAX_CONTEXT_BYTES + 1 and not line_chunk.endswith(b"\n"):
            line_chunk = log_file.readline(min(MAX_CONTEXT_BYTES + 1, file_size - read_offset))
            read_offset += len(line_chunk)
        yield line_offset, line


def find_log_match(log_file: BinaryIO, event: dict, event_time: datetime) -> tuple[int, int, str] | None:
    """在当日日志中按异常编号、完整周期编号和本地时间择优定位。

    Args:
        log_file: 当日日志的二进制流。
        event: 带异常主键和可选周期编号的记录。
        event_time: 最近一次发生的本地时间。

    Returns:
        上文起点、定位行位置和命中方式，无可定位内容时返回空值。
    """
    event_id_pattern = re.compile(rb"(?<!\w)abnormal_event_id=" + str(event["abnormal_event_id"]).encode() + rb"(?!\w)")
    cycle_id_bytes = (event["cycle_id"] or "").encode()
    cycle_id_pattern = (
        re.compile(rb"(?<![\w-])" + re.escape(cycle_id_bytes) + rb"(?![\w-])") if cycle_id_bytes else None
    )
    line_offsets = deque(maxlen=CONTEXT_LINES + 1)
    best_match = None
    best_score = (len(MATCH_PRIORITY), float("inf"))
    last_timestamp_bytes = None
    time_gap_seconds = float("inf")

    # 只保留上下文起点和最佳命中位置，重复编号按最近发生时间选取。
    for line_offset, line in iter_log_lines(log_file):
        line_offsets.append(line_offset)
        timestamp_match = LOG_TIMESTAMP_PATTERN.match(line)
        if timestamp_match and timestamp_match[1] != last_timestamp_bytes:
            last_timestamp_bytes = timestamp_match[1]
            try:
                log_time = datetime.fromisoformat(last_timestamp_bytes.decode())
                time_gap_seconds = abs((log_time - event_time).total_seconds())
            except ValueError:
                time_gap_seconds = float("inf")

        # 先匹配异常或周期编号，单靠时间只接受窗口内的记录。
        if b"abnormal_event_id=" in line and event_id_pattern.search(line):
            matched_by = "abnormal_event_id"
        elif cycle_id_pattern and cycle_id_bytes in line and cycle_id_pattern.search(line):
            matched_by = "cycle_id"
        elif timestamp_match and time_gap_seconds <= TIMESTAMP_WINDOW_SECONDS:
            matched_by = "timestamp"
        else:
            continue

        # 同一文件内优先取最接近发生时间的命中，时差相同时取最后一条。
        match_score = (MATCH_PRIORITY[matched_by], time_gap_seconds)
        if match_score <= best_score:
            best_score = match_score
            best_match = (line_offsets[0], line_offset, matched_by)
    return best_match


def read_log_excerpt(log_file: BinaryIO, context_offset: int, match_offset: int) -> tuple[str, int] | None:
    """截取定位点前后各约四十行，保留定位记录的完整堆栈。

    Args:
        log_file: 已完成定位的日志流。
        context_offset: 上文起始字节位置。
        match_offset: 命中行的字节位置。

    Returns:
        片段原文和从 1 开始的命中行号，定位记录本身超过上限时返回空值。
    """
    log_file.seek(context_offset)
    leading_lines = deque()
    leading_byte_count = 0
    trailing_bytes = bytearray()
    trailing_line_count = 0
    record_buffer_offset = 0

    for line_offset, line in iter_log_lines(log_file):
        # 上文优先保留距离命中点最近的行。
        if line_offset < match_offset:
            leading_lines.append(line)
            leading_byte_count += len(line)
            while leading_byte_count > MAX_CONTEXT_BYTES:
                leading_byte_count -= len(leading_lines.popleft())
            continue

        # 四十行之后只读到当前多行记录结束。
        if line_offset > match_offset and LOG_TIMESTAMP_PATTERN.match(line):
            if trailing_line_count > CONTEXT_LINES:
                break
            record_buffer_offset = len(trailing_bytes)

        # 超出响应上限时舍弃整条外围记录，定位记录过大时提示打开文件。
        if len(trailing_bytes) + len(line) > MAX_CONTEXT_BYTES:
            if not record_buffer_offset:
                return None
            del trailing_bytes[record_buffer_offset:]
            break
        trailing_bytes.extend(line)
        trailing_line_count += 1

    # 将剩余空间分给上文，按文件顺序还原原始换行。
    while leading_byte_count + len(trailing_bytes) > MAX_CONTEXT_BYTES:
        leading_byte_count -= len(leading_lines.popleft())
    excerpt = (b"".join(leading_lines) + trailing_bytes).decode("utf-8", errors="replace")
    return (
        excerpt,
        len(leading_lines) + 1,
    )


def read_event_log_context(log_directory: Path, event: dict) -> dict:
    """读取最近发生日期的详细日志或摘要，并返回有限大小的上下文。

    Args:
        log_directory: 正式运行日志根目录。
        event: 已查到的异常记录。

    Returns:
        status、file、matched_by、片段内行号 match_line、text 和中文状态提示。
    """
    last_occurred_time = event["last_occurred_time"]
    event_time = (
        datetime.fromisoformat(last_occurred_time).astimezone()
        if last_occurred_time else datetime.fromtimestamp(event["create_time"])
    )
    log_filename = f"{event_time.date().isoformat()}.log"
    log_context = {
        "status": "missing",
        "file": None,
        "matched_by": None,
        "match_line": None,
        "text": "",
        "message": "当日日志已过期或不存在。",
    }

    # 先查详细日志，摘要只有命中更高优先级时才替换片段。
    best_priority = len(MATCH_PRIORITY)
    for log_path in (log_directory / "debug" / log_filename, log_directory / log_filename):
        try:
            log_file = log_path.open("rb")
        except FileNotFoundError:
            continue
        with log_file:
            relative_path = log_path.relative_to(log_directory).as_posix()
            if log_context["file"] is None:
                log_context.update(status="unmatched", file=relative_path, message="当日日志中没有可定位的记录。")
            log_match = find_log_match(log_file, event, event_time.replace(tzinfo=None))
            if log_match is None:
                continue

            # 同级命中沿用先查到的详细日志。
            context_offset, match_offset, matched_by = log_match
            match_priority = MATCH_PRIORITY[matched_by]
            if match_priority >= best_priority:
                continue
            best_priority = match_priority
            log_context.update(file=relative_path, matched_by=matched_by)

            # 返回完整定位记录，过大的堆栈交由桌面日志文件查看。
            excerpt = read_log_excerpt(log_file, context_offset, match_offset)
            if excerpt is None:
                log_context.update(
                    status="too_large",
                    match_line=None,
                    text="",
                    message="此条日志超过 256 KiB，请打开相关日志查看完整记录。",
                )
            else:
                excerpt_text, match_line = excerpt
                log_context.update(status="available", match_line=match_line, text=excerpt_text, message="")
            if matched_by == "abnormal_event_id":
                break
    return log_context
