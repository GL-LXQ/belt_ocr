"""验证正式日志和详细日志的级别、标识及异常保留规则。"""

from datetime import datetime
import logging

from src.logging_config import (
    RuntimeLogFormatter,
    close_runtime_logging,
    configure_runtime_logging,
    configure_ocr_frame_debug,
    format_log_prefix,
)


def test_format_log_prefix_uses_short_cycle_identifier() -> None:
    assert format_log_prefix(1, "07e3da173ed140bb80d2a76b3bce3e3f") == "【机1·07e3da17】"
    assert format_log_prefix(2) == "【机2】"
    assert format_log_prefix(scope="OCR") == "【OCR】"


def test_runtime_formatter_preserves_full_cycle_id_once() -> None:
    record = logging.LogRecord(
        "src.runtime.machine_runtime",
        logging.INFO,
        __file__,
        1,
        "周期开始，完整周期ID=%s machine_id=%s cycle_id=%s",
        ("07e3da173ed140bb80d2a76b3bce3e3f", 1, "07e3da173ed140bb80d2a76b3bce3e3f"),
        None,
    )

    message = RuntimeLogFormatter().format(record)

    assert "【机1·07e3da17】" in message
    assert "完整周期ID=07e3da173ed140bb80d2a76b3bce3e3f" in message
    assert "machine_id=1" not in message
    assert "cycle_id=07e3da173ed140bb80d2a76b3bce3e3f" not in message


def test_debug_file_is_separate_from_formal_file(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("BELTVISION_LOG_DEBUG", raising=False)
    logger = logging.getLogger("src.runtime.machine_runtime")
    handler = configure_runtime_logging(tmp_path)
    logger.info("周期开始 machine_id=%s cycle_id=%s", 1, "cycle-1")
    logger.debug("内部细节 machine_id=%s cycle_id=%s", 1, "cycle-1")
    logger.error("周期失败 machine_id=%s cycle_id=%s", 1, "cycle-1")
    close_runtime_logging(tmp_path)

    log_date = datetime.now().strftime("%Y-%m-%d")
    formal_text = (tmp_path / f"{log_date}.log").read_text(encoding="utf-8")
    detail_text = (tmp_path / "debug" / f"{log_date}.log").read_text(encoding="utf-8")

    assert "周期开始" in formal_text
    assert "内部细节" not in formal_text
    assert "周期失败" in formal_text
    assert "周期失败" in detail_text
    assert "内部细节" not in detail_text
    assert handler.log_directory == tmp_path.resolve()


def test_ocr_frame_debug_does_not_change_formal_handler_level(tmp_path) -> None:
    handler = configure_runtime_logging(tmp_path)
    assert handler.level == logging.INFO
    close_runtime_logging(tmp_path)


def test_ordinary_debug_writes_only_to_detail_file(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("BELTVISION_LOG_DEBUG", "1")
    logger = logging.getLogger("src.runtime.machine_runtime")
    configure_runtime_logging(tmp_path)
    logger.debug("后台队列细节 machine_id=%s cycle_id=%s", 1, "cycle-2")
    close_runtime_logging(tmp_path)

    log_date = datetime.now().strftime("%Y-%m-%d")
    formal_text = (tmp_path / f"{log_date}.log").read_text(encoding="utf-8")
    detail_text = (tmp_path / "debug" / f"{log_date}.log").read_text(encoding="utf-8")

    assert "后台队列细节" not in formal_text
    assert "后台队列细节" in detail_text


def test_frame_debug_is_independent_from_ordinary_debug(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("BELTVISION_LOG_DEBUG", raising=False)
    configure_runtime_logging(tmp_path)
    configure_ocr_frame_debug(True)
    logging.getLogger("src.text_recognizer").debug(
        "第001张图片 frame_id=frame-1",
        extra={"frame_debug": True},
    )
    configure_ocr_frame_debug(False)
    close_runtime_logging(tmp_path)

    log_date = datetime.now().strftime("%Y-%m-%d")
    formal_text = (tmp_path / f"{log_date}.log").read_text(encoding="utf-8")
    detail_text = (tmp_path / "debug" / f"{log_date}.log").read_text(encoding="utf-8")

    assert "第001张图片" not in formal_text
    assert "第001张图片" in detail_text
