"""保存现场周期调试原图、结构化判定数据并生成独立离线 HTML 报告。"""

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import shutil
import threading
from time import monotonic

import cv2
import numpy as np

from src.camera.hikrobot_sdk import CameraFrame, convert_mono8_frame_to_array
from src.debug.cycle_debug_report_template import render_cycle_debug_html
from src.models import Cycle, CycleFrame, OCRResult
from src.ocr_pipeline.config import DiagnosticsConfig
from src.yaml_document import load_yaml_document


logger = logging.getLogger(__name__)

# 周期调试 JPEG 编码质量和后台排队上限。
DEBUG_JPEG_QUALITY = 85
MAX_PENDING_DEBUG_REPORTS = 8
_REPORT_INDEX_LOCK = threading.Lock()


def resolve_debug_report_settings(configuration_directory: Path) -> tuple[bool, Path, int]:
    """从配置目录读取周期调试报告的开关、输出路径和保留轮数。

    Args:
        configuration_directory: 包含 config.yaml 的配置目录。

    Returns:
        (
            False,  # 是否启用周期调试报告
            Path("/project/debug_cycles"),  # 解析后的报告根目录
            20,  # 滚动保留的最大周期数量
        )
    """
    # 读取配置中的 diagnostics 段落，缺失时使用默认值。
    resolved_directory = configuration_directory.resolve()
    configuration_path = resolved_directory / "config.yaml"
    section = {}
    if configuration_path.is_file():
        document = load_yaml_document(configuration_path)
        section = document.get("diagnostics") or {}

    # 校验配置并将相对输出目录解析为绝对路径。
    diagnostics = DiagnosticsConfig.model_validate(section)
    output_directory = (resolved_directory / diagnostics.output_dir).resolve()
    return (
        diagnostics.enabled,
        output_directory,
        diagnostics.max_cycles,
    )


def _write_text_atomically(file_path: Path, content: str) -> None:
    """使用同目录临时文件原子写入 UTF-8 文本。"""
    # 确保父目录存在并写入临时文件。
    file_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = file_path.with_name(f".{file_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        temporary_path.write_text(content, encoding="utf-8")
        os.replace(temporary_path, file_path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink(missing_ok=True)


def _format_js_assignment(variable_name: str, serialized: str) -> str:
    """将已序列化的 JSON 转成适用于 file:// 的脚本赋值文本。"""
    serialized = serialized.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    return f"window.{variable_name} = {serialized};\n"


def _build_manifest_entry(folder_name: str, report: dict) -> dict:
    """从单轮报告中提取总入口下拉列表所需的精简摘要。"""
    # 整理周期身份、停拍原因和漏斗计数。
    funnel = report.get("funnel") or {}
    ocr_final = report.get("ocr_final") or {}
    return {
        "folder": folder_name,
        "cycle_id": report.get("cycle_id", ""),
        "machine_id": report.get("machine_id", ""),
        "machine_name": report.get("machine_name", ""),
        "start_time": report.get("start_time", ""),
        "local_time_text": report.get("local_time_text", ""),
        "stop_reason": report.get("stop_reason"),
        "status": report.get("status", ""),
        "captured": int(funnel.get("captured", 0)),
        "passed_displacement": int(funnel.get("passed_displacement", 0)),
        "entered_ocr": int(funnel.get("entered_ocr", 0)),
        "evidence": int(funnel.get("evidence", 0)),
        "needs_review": bool(ocr_final.get("review_reason")),
        "has_error": bool(report.get("capture_error") or ocr_final.get("error")),
    }


def _scan_cycle_reports(output_directory: Path) -> list[tuple[Path, dict]]:
    """扫描调试根目录中含有效 report.json 的周期目录，按最新优先排序。"""
    # 仅收集包含合法 report.json 的直接子目录，跳过用户其他文件。
    if not output_directory.is_dir():
        return []
    entries: list[tuple[str, str, Path, dict]] = []
    for child in output_directory.iterdir():
        if not child.is_dir():
            continue
        report_path = child / "report.json"
        if not report_path.is_file():
            continue
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(report, dict) or not report.get("cycle_id"):
            continue
        entries.append((
            str(report.get("start_time") or ""),
            child.name,
            child,
            report,
        ))

    # 按周期开始时间和目录名倒序排列，最新周期排在最前。
    entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [(item[2], item[3]) for item in entries]


def _write_debug_report_index(
    output_directory: Path,
    cycle_reports: list[tuple[Path, dict]],
    *,
    refresh_html: bool = False,
) -> Path:
    """用本次扫描结果更新总入口，调用方持有报告索引锁。"""
    manifest = [_build_manifest_entry(folder.name, report) for folder, report in cycle_reports]
    serialized_manifest = json.dumps(manifest, ensure_ascii=False, separators=(",", ":"))
    index_path = output_directory / "index.html"
    index_exists = index_path.is_file()
    if index_exists and refresh_html:
        _write_text_atomically(index_path, render_cycle_debug_html(mode="index"))
    _write_text_atomically(
        output_directory / "manifest.js",
        _format_js_assignment("__CYCLE_DEBUG_MANIFEST__", serialized_manifest),
    )
    # 首次发布时先写清单，保证入口一旦可打开就能读取清单。
    if not index_exists:
        _write_text_atomically(index_path, render_cycle_debug_html(mode="index"))
    return index_path


def ensure_debug_report_index(output_directory: Path) -> Path:
    """返回调试总入口路径，缺失时按现有周期报告建立入口。

    Args:
        output_directory: 周期调试报告根目录。

    Returns:
        Path("/project/debug_cycles/index.html")  # 已存在的总入口文件绝对路径
    """
    # 已存在的总入口由后台写入器更新，打开时直接返回路径。
    resolved_directory = output_directory.resolve()
    index_path = resolved_directory / "index.html"
    if index_path.is_file():
        return index_path

    # 仅创建缺失的入口，和后台发布、裁剪使用同一把锁。
    with _REPORT_INDEX_LOCK:
        if index_path.is_file():
            return index_path
        return _write_debug_report_index(resolved_directory, _scan_cycle_reports(resolved_directory))


def _sanitize_folder_token(text: str) -> str:
    """将机器编号等标识清洗为安全目录片段。"""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_")
    return cleaned or "unknown"


def _allocate_cycle_directory(output_directory: Path, cycle: dict) -> Path:
    """按本地时间、机器和周期短编号生成不重名的周期子目录。"""
    # 使用本地时间前缀便于按目录名直观查看顺序。
    timestamp_text = str(cycle.get("local_time_text") or "")
    compact_time = re.sub(r"[^0-9]", "", timestamp_text)[:14]
    if len(compact_time) < 14:
        compact_time = datetime.now().strftime("%Y%m%d%H%M%S")
    date_part = compact_time[:8]
    time_part = compact_time[8:14]
    machine_token = _sanitize_folder_token(f"M{cycle.get('machine_id', '')}")
    cycle_token = _sanitize_folder_token(str(cycle.get("cycle_id", ""))[:8])
    base_name = f"{date_part}_{time_part}_{machine_token}_{cycle_token}"

    # 同名目录已存在时追加递增序号。
    candidate = output_directory / base_name
    suffix = 2
    while candidate.exists():
        candidate = output_directory / f"{base_name}_{suffix}"
        suffix += 1
    return candidate


def build_cycle_debug_report(
    cycle: Cycle,
    machine_name: str,
    cycle_frames: tuple[CycleFrame, ...],
    frame_debug_records: dict[int, dict],
    qualified_frame_limit: int,
    thresholds: dict,
    *,
    processing_stats: object | None = None,
    ocr_debug: dict | None = None,
    ocr_result: OCRResult | None = None,
    ocr_elapsed_ms: float | None = None,
    total_elapsed_ms: float | None = None,
    capture_error: str | None = None,
    ocr_error: str | None = None,
    enhanced_frame_ids: set[str] | None = None,
    machine_context: dict | None = None,
) -> dict:
    """将单轮采集、初筛、位移和 OCR 明细整理为统一报告字典。

    Args:
        cycle: 本轮周期业务对象。
        machine_name: 所属机器显示名称。
        cycle_frames: 本轮采集的全部原始周期帧，按采集顺序排列。
        frame_debug_records: 按 1 起始采集序号索引的逐帧初筛明细。
        qualified_frame_limit: 本轮允许进入 OCR 的合格帧数量上限。
        thresholds: 本轮实际生效的初筛、位移和终选阈值字典。
        processing_stats: 本轮图片准备阶段统计对象，可选。
        ocr_debug: OCR 终选阶段收集的逐帧识别行、检测、判向和投票明细，可选。
        ocr_result: 本轮 OCR 结果对象，失败时为 None。
        ocr_elapsed_ms: 本轮 OCR 推理耗时毫秒数，未执行时为 None。
        total_elapsed_ms: 从 START 到提交报告的单调时钟耗时。
        capture_error: 相机采集失败的原因。
        ocr_error: 本轮 OCR 或准备失败原因，正常时为 None。
        enhanced_frame_ids: 已生成增强调试图的帧编号集合，可选。
        machine_context: 本轮生效的相机 ROI、曝光和增益参数，可选。

    Returns:
        包含周期头、耗时、采集帧率、漏斗计数、OCR 终选和逐帧明细的字典。
    """
    # 计算本地展示时间，供目录命名和页面标题使用。
    local_start_time = datetime.fromisoformat(cycle.start_time).astimezone()
    local_time_text = local_start_time.strftime("%Y-%m-%d %H:%M:%S")

    # 整理最终证据帧集合和每张证据帧对应的最终文字。
    evidence_texts_by_frame: dict[str, list[str]] = {}
    if ocr_result is not None:
        for text, frame_ids in zip(ocr_result.recognized_lines, ocr_result.line_frame_ids):
            for frame_id in frame_ids:
                evidence_texts_by_frame.setdefault(frame_id, []).append(text)
    selected_evidence_ids = set(evidence_texts_by_frame)
    if ocr_result is not None:
        selected_evidence_ids.update(frame.frame_id for frame in ocr_result.selected_frames)
    per_frame_ocr_lines = (ocr_debug or {}).get("per_frame_lines") or {}
    per_frame_detection = (ocr_debug or {}).get("per_frame_detection") or {}
    sent_frame_ids = set((ocr_debug or {}).get("sent_frame_ids", ()))

    # 建立帧编号到 1 起始序号的映射，并整理判向候选。
    frame_index_by_id = {
        cycle_frame.frame_id: frame_index
        for frame_index, cycle_frame in enumerate(cycle_frames, start=1)
    }
    raw_orientation = (ocr_debug or {}).get("orientation")
    orientation_by_frame: dict[str, dict] = {}
    orientation_payload = None
    if isinstance(raw_orientation, dict):
        candidates = []
        for candidate in raw_orientation.get("candidates") or ():
            frame_id = candidate.get("frame_id")
            enriched = {
                **candidate,
                "frame_index": frame_index_by_id.get(frame_id),
            }
            candidates.append(enriched)
            if frame_id is not None:
                orientation_by_frame[frame_id] = enriched
        selected_frame_id = raw_orientation.get("selected_frame_id")
        orientation_payload = {
            "direction": raw_orientation.get("direction"),
            "status": raw_orientation.get("status"),
            "selected_frame_id": selected_frame_id,
            "selected_frame_index": frame_index_by_id.get(selected_frame_id),
            "voting_group_count": raw_orientation.get("voting_group_count"),
            "votes": dict(raw_orientation.get("votes") or {"0": 0, "180": 0}),
            "reason": raw_orientation.get("reason"),
            "candidates": candidates,
        }

    # 按采集顺序合并每帧的采集、初筛和 OCR 明细。
    capture_start_time = getattr(cycle, "capture_start_time", None)
    frames_payload: list[dict] = []
    for frame_index, cycle_frame in enumerate(cycle_frames, start=1):
        source_record = frame_debug_records.get(frame_index) or {}
        relative_ms = (
            round(max(0.0, (cycle_frame.captured_monotonic - capture_start_time) * 1000), 1)
            if capture_start_time is not None else None
        )
        stage_outcome = source_record.get("stage_outcome") or "unscreened"
        if cycle_frame.frame_id in sent_frame_ids:
            stage_outcome = "evidence" if cycle_frame.frame_id in selected_evidence_ids else "ocr"

        # 整理进入 OCR 帧的逐行识别状态、检测框和判向归属。
        ocr_payload = None
        if (
            cycle_frame.frame_id in per_frame_ocr_lines
            or cycle_frame.frame_id in per_frame_detection
            or stage_outcome in ("ocr", "evidence")
        ):
            frame_lines = per_frame_ocr_lines.get(cycle_frame.frame_id) or []
            ocr_payload = {
                "lines": frame_lines,
                "is_evidence": cycle_frame.frame_id in selected_evidence_ids,
                "evidence_texts": evidence_texts_by_frame.get(cycle_frame.frame_id, []),
                "detection": per_frame_detection.get(cycle_frame.frame_id),
                "orientation": orientation_by_frame.get(cycle_frame.frame_id),
            }

        # 写入单帧完整追踪记录。
        camera_frame = cycle_frame.camera_frame
        has_enhanced = bool(enhanced_frame_ids and cycle_frame.frame_id in enhanced_frame_ids)
        frames_payload.append({
            "frame_index": frame_index,
            "frame_id": cycle_frame.frame_id,
            "frame_number": getattr(camera_frame, "frame_number", None),
            "captured_at": cycle_frame.captured_at,
            "relative_ms": relative_ms,
            "lost_packet_count": getattr(camera_frame, "lost_packet_count", 0),
            "roi_size": source_record.get("roi_size") or [
                getattr(camera_frame, "width", 0),
                getattr(camera_frame, "height", 0),
            ],
            "image_path": f"frames/{frame_index:03d}.jpg",
            "enhanced_image_path": f"frames_enhanced/{frame_index:03d}.jpg" if has_enhanced else None,
            "stage_outcome": stage_outcome,
            "no_text": source_record.get("no_text"),
            "edge": source_record.get("edge"),
            "displacement": source_record.get("displacement"),
            "ocr": ocr_payload,
        })

    # 直接由逐帧明细统计各关漏斗，保证顶部漏斗与列表完全一致。
    captured_count = len(frames_payload)
    discarded_no_text = sum(1 for item in frames_payload if item["stage_outcome"] == "discard_no_text")
    passed_no_text = sum(
        1 for item in frames_payload if item["no_text"] is not None and not item["no_text"].get("excluded")
    )
    discarded_edge = sum(1 for item in frames_payload if item["stage_outcome"] == "discard_edge")
    passed_edge = sum(
        1 for item in frames_payload if item["edge"] is not None and not item["edge"].get("excluded")
    )
    discarded_displacement = sum(1 for item in frames_payload if item["stage_outcome"] == "discard_displacement")
    truncated_count = sum(1 for item in frames_payload if item["stage_outcome"] == "truncated")
    entered_ocr = sum(1 for item in frames_payload if item["stage_outcome"] in ("ocr", "evidence"))
    pending_ocr = sum(1 for item in frames_payload if item["stage_outcome"] == "passed_screening")
    unscreened_count = sum(1 for item in frames_payload if item["stage_outcome"] == "unscreened")
    qualified_frames = [
        item for item in frames_payload if item["stage_outcome"] in ("passed_screening", "ocr", "evidence")
    ]
    passed_displacement = truncated_count + len(qualified_frames)
    evidence_count = sum(1 for item in frames_payload if item["stage_outcome"] == "evidence")

    # 整理采集摘要和各阶段耗时。
    capture_summary = cycle.capture_summary or {}
    capture_duration_seconds = capture_summary.get("capture_duration_seconds")
    capture_ms = round(capture_duration_seconds * 1000, 1) if capture_duration_seconds is not None else None
    screening_ms = capture_summary.get("screening_elapsed_ms")
    if screening_ms is None and processing_stats is not None:
        screening_ms = (
            getattr(processing_stats, "roi_elapsed_ms", 0.0)
            + getattr(processing_stats, "no_text_elapsed_ms", 0.0)
            + getattr(processing_stats, "edge_elapsed_ms", 0.0)
        )
    enhancement_ms = getattr(processing_stats, "enhancement_elapsed_ms", None) if processing_stats is not None else None

    # 整理整轮 OCR 终选状态、判向和候选投票。
    ocr_final = {
        "executed": entered_ocr > 0,
        "error": ocr_error,
        "min_confidence": thresholds.get("final_text_min_confidence"),
        "orientation_unknown": bool((ocr_debug or {}).get("orientation_unknown", False)),
        "orientation": orientation_payload,
        "recognized_lines": list(ocr_result.recognized_lines) if ocr_result is not None else [],
        "backup_lines": list(ocr_result.backup_lines) if ocr_result is not None else [],
        "recognized_confidences": (
            [float(value) for value in getattr(ocr_result, "recognized_confidences", ())]
            if ocr_result is not None else []
        ),
        "line_frame_ids": (
            [list(frame_ids) for frame_ids in ocr_result.line_frame_ids]
            if ocr_result is not None else []
        ),
        "review_reason": ocr_result.review_reason if ocr_result is not None else None,
        "votes_by_category": (ocr_debug or {}).get("votes_by_category") or {},
    }

    # 整理本轮频率读数摘要。
    frequency_readings = list(getattr(cycle, "measurement_frequencies", ()) or ())
    frequency_payload = None
    if frequency_readings:
        values_hz = [round(float(reading.value_hz), 2) for reading in frequency_readings]
        frequency_payload = {
            "latest_hz": values_hz[-1],
            "count": len(values_hz),
            "values_hz": values_hz,
        }

    # 根据执行结果确定本轮状态标识。
    if capture_error:
        status = "capture_failed"
    elif ocr_error:
        status = "ocr_failed"
    elif not captured_count:
        status = "capture_failed"
    elif entered_ocr == 0:
        status = "no_qualified"
    elif ocr_final["review_reason"]:
        status = "review"
    else:
        status = "completed"

    return {
        "schema_version": 1,
        "cycle_id": cycle.cycle_id,
        "machine_id": cycle.machine_id,
        "machine_name": machine_name,
        "camera_serial": cycle.camera_serial,
        "start_time": cycle.start_time,
        "local_time_text": local_time_text,
        "status": status,
        "capture_error": capture_error,
        "stop_reason": capture_summary.get("stop_reason"),
        "qualified_frame_limit": qualified_frame_limit,
        "timings": {
            "total_elapsed_ms": total_elapsed_ms,
            "start_to_first_frame_ms": capture_summary.get("start_to_first_frame_ms"),
            "start_to_first_qualified_frame_ms": qualified_frames[0]["relative_ms"] if qualified_frames else None,
            "start_to_last_qualified_frame_ms": qualified_frames[-1]["relative_ms"] if qualified_frames else None,
            "start_to_capture_end_ms": capture_summary.get("read_loop_finished_ms"),
            "capture_ms": capture_ms,
            "fps_prepare_ms": capture_summary.get("fps_prepare_ms"),
            "screening_ms": round(screening_ms, 1) if screening_ms is not None else None,
            "enhancement_ms": round(enhancement_ms, 1) if enhancement_ms is not None else None,
            "ocr_ms": round(ocr_elapsed_ms, 1) if ocr_elapsed_ms is not None else None,
            "ocr_stages": (ocr_debug or {}).get("timing"),
        },
        "capture": {
            "target_capture_fps": capture_summary.get("target_capture_fps"),
            "accepted_capture_fps": capture_summary.get("accepted_capture_fps"),
            "resulting_frame_rate_fps": capture_summary.get("resulting_frame_rate_fps"),
            "actual_frame_rate_fps": capture_summary.get("actual_frame_rate_fps"),
            "received_frame_count": capture_summary.get("received_frame_count"),
            "retained_frame_count": capture_summary.get("retained_frame_count", captured_count),
            "cold_start_skipped_frame_count": int(capture_summary.get("cold_start_skipped_frame_count", 0)),
            "cold_start_retained_frame_count": capture_summary.get("cold_start_retained_frame_count"),
            "cold_start_duration_ms": capture_summary.get("cold_start_duration_ms"),
            "cold_start_interval_ms": capture_summary.get("cold_start_interval_ms"),
            "abnormal_image_count": int(capture_summary.get("abnormal_image_count", 0)),
            "packet_loss_frame_count": int(capture_summary.get("packet_loss_frame_count", 0)),
            "lost_packet_count": int(capture_summary.get("lost_packet_count", 0)),
            "invalid_payload_frame_count": int(capture_summary.get("invalid_payload_frame_count", 0)),
            "capture_timeout_ms": capture_summary.get("capture_timeout_ms"),
            "frame_number_gap_count": int(capture_summary.get("frame_number_gap_count", 0)),
            "possible_missing_frame_count": int(capture_summary.get("possible_missing_frame_count", 0)),
            "max_frame_interval_ms": capture_summary.get("max_frame_interval_ms"),
        },
        "hardware": dict(machine_context) if machine_context else None,
        "frequency": frequency_payload,
        "thresholds": dict(thresholds),
        "funnel": {
            "captured": captured_count,
            "passed_no_text": passed_no_text,
            "discarded_no_text": discarded_no_text,
            "passed_edge": passed_edge,
            "discarded_edge": discarded_edge,
            "passed_displacement": passed_displacement,
            "discarded_displacement": discarded_displacement,
            "truncated": truncated_count,
            "qualified": len(qualified_frames),
            "passed_screening": pending_ocr,
            "unscreened": unscreened_count,
            "entered_ocr": entered_ocr,
            "evidence": evidence_count,
        },
        "ocr_final": ocr_final,
        "frames": frames_payload,
    }


def submit_machine_cycle_debug_report(
    debug_writer: "CycleDebugReportWriter | None",
    cycle: Cycle,
    machine_config: object,
    app_config: object,
    text_recognizer: object,
    cycle_frames: tuple[CycleFrame, ...],
    frame_debug_records: dict[int, dict],
    *,
    processing_stats: object | None = None,
    ocr_debug: dict | None = None,
    ocr_result: OCRResult | None = None,
    ocr_elapsed_ms: float | None = None,
    capture_error: str | None = None,
    ocr_error: str | None = None,
    prepared_frames: tuple | None = None,
    raw_frames: tuple[CameraFrame, ...] = (),
) -> None:
    """整理单机周期调试上下文并异步提交写盘，异常仅记日志不影响生产流程。

    Args:
        debug_writer: 周期调试报告写入器，未开启调试时为 None。
        cycle: 当前周期业务对象。
        machine_config: 本机运行快照，包括采集区域、位移条带和相机参数。
        app_config: 公共运行配置，用于提取合格帧上限及默认相机参数。
        text_recognizer: 文本识别器，用于读取本轮生效的调试阈值。
        cycle_frames: 本轮采集的全部原始周期帧。
        frame_debug_records: 按 1 起始序号索引的逐帧初筛明细。
        processing_stats: 本轮图片准备统计，可选。
        ocr_debug: OCR 终选阶段收集的调试明细，可选。
        ocr_result: 本轮 OCR 结果对象，失败时为 None。
        ocr_elapsed_ms: 本轮 OCR 推理耗时毫秒数，可选。
        capture_error: 相机采集失败的原因，可选。
        ocr_error: 本轮 OCR 或准备失败原因，可选。
        prepared_frames: 进入 OCR 的增强帧元组，可选。
        raw_frames: 尚未生成周期帧时可用于恢复诊断的原始相机帧。

    Returns:
        None  # 已提交后台写入或因未开启/异常跳过
    """
    if debug_writer is None:
        return
    if (
        not cycle_frames and not raw_frames and capture_error is None and ocr_error is None
        and cycle.capture_summary.get("retained_frame_count") != 0
    ):
        return

    # 在提交边界计时，采集与初筛的重叠时间只计一次。
    capture_start_time = getattr(cycle, "capture_start_time", None)
    total_elapsed_ms = (monotonic() - capture_start_time) * 1000 if capture_start_time is not None else None

    def build_report() -> tuple[dict, tuple[CycleFrame, ...], dict[int, np.ndarray] | None]:
        # 初筛未生成周期帧时，按采集顺序从原始帧恢复报告图片。
        report_frames = cycle_frames
        if not report_frames and raw_frames:
            report_frames = tuple(
                text_recognizer.create_cycle_frame(
                    cycle.cycle_id,
                    cycle.capture_id,
                    cycle.camera_serial,
                    raw_frame,
                    sensor_roi_y=machine_config.camera_region[1],
                )
                for raw_frame in raw_frames
            )

        # 收集本轮进入 OCR 帧对应的增强图映射。
        enhanced_frame_ids: set[str] = set()
        enhanced_images: dict[int, np.ndarray] = {}
        if prepared_frames:
            frame_index_by_id = {
                cycle_frame.frame_id: frame_index
                for frame_index, cycle_frame in enumerate(report_frames, start=1)
            }
            for prepared_frame in prepared_frames:
                frame_index = frame_index_by_id.get(prepared_frame.frame_id)
                enhanced_image = getattr(prepared_frame, "enhanced_image", None)
                if frame_index is not None and enhanced_image is not None:
                    enhanced_frame_ids.add(prepared_frame.frame_id)
                    enhanced_images[frame_index] = enhanced_image

        # 汇总本轮相机硬件参数。
        exposure_time_us = (
            machine_config.camera_exposure_time_us
            if machine_config.camera_exposure_time_us is not None
            else getattr(app_config, "camera_exposure_time_us", None)
        )
        camera_gain = (
            machine_config.camera_gain
            if machine_config.camera_gain is not None
            else getattr(app_config, "camera_gain", None)
        )
        machine_context = {
            "camera_region": list(machine_config.camera_region),
            "camera_exposure_time_us": exposure_time_us,
            "camera_gain": camera_gain,
        }
        # 从本机快照读取相位阈值和条带绝对行号。
        get_thresholds = getattr(text_recognizer, "get_debug_thresholds", None)
        thresholds = {
            **(get_thresholds() if callable(get_thresholds) else {}),
            **asdict(machine_config.displacement_filter),
        }

        # 组装周期调试报告。
        report = build_cycle_debug_report(
            cycle,
            machine_config.machine_name,
            report_frames,
            frame_debug_records,
            app_config.capture_qualified_frame_count,
            thresholds,
            processing_stats=processing_stats,
            ocr_debug=ocr_debug,
            ocr_result=ocr_result,
            ocr_elapsed_ms=ocr_elapsed_ms,
            total_elapsed_ms=total_elapsed_ms,
            capture_error=capture_error,
            ocr_error=ocr_error,
            enhanced_frame_ids=enhanced_frame_ids,
            machine_context=machine_context,
        )
        return report, report_frames, enhanced_images or None

    try:
        debug_writer.submit_report_factory(cycle.cycle_id, build_report)
    except Exception as error:
        logger.warning(
            "周期调试报告组装失败 machine_id=%s cycle_id=%s，原因：%s",
            cycle.machine_id,
            cycle.cycle_id,
            error,
        )


class CycleDebugReportWriter:
    """在独立单线程中异步落盘周期调试图片、报告和滚动清理。"""

    def __init__(self, output_directory: Path, max_cycles: int = 20) -> None:
        """初始化调试报告写入器和单线程后台执行器。

        Args:
            output_directory: 周期调试报告根目录。
            max_cycles: 滚动保留的最大周期报告目录数。

        Returns:
            None  # 写入器已初始化，尚未创建目录
        """
        # 保存根目录和保留上限，并初始化单线程执行器。
        self.output_directory = output_directory.resolve()
        self.max_cycles = max(1, int(max_cycles))
        self._lock = threading.Lock()
        self._pending_count = 0
        self._closed = False
        self._index_refreshed = False
        self._executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="cycle-debug-report",
        )

    def submit_cycle_report(
        self,
        report: dict,
        cycle_frames: tuple[CycleFrame, ...],
        *,
        enhanced_images: dict[int, np.ndarray] | None = None,
    ) -> Future | None:
        """非阻塞提交一轮调试报告，排队过满或已关闭时跳过。

        Args:
            report: build_cycle_debug_report 生成的结构化报告字典。
            cycle_frames: 本轮采集的全部原始周期帧。
            enhanced_images: 可选的按 1 起始序号索引的增强图字典，仅包含进入 OCR 的帧。

        Returns:
            Future  # 后台写盘任务句柄；跳过或关闭时返回 None
        """
        return self.submit_report_factory(
            report.get("cycle_id", ""),
            lambda: (report, cycle_frames, enhanced_images),
        )

    def submit_report_factory(
        self,
        cycle_id: str,
        build_report: Callable[[], tuple[dict, tuple[CycleFrame, ...], dict[int, np.ndarray] | None]],
    ) -> Future | None:
        """先预留一个写盘名额，再组装并提交报告。

        Args:
            cycle_id: 用于记录报告丢弃原因的周期编号。
            build_report: 返回报告、原始周期帧和增强图，队列满时不调用。

        Returns:
            后台写盘任务句柄，队列满或写入器关闭时为空。
        """
        with self._lock:
            if self._closed:
                return None
            if self._pending_count >= MAX_PENDING_DEBUG_REPORTS:
                logger.warning(
                    "周期调试报告写盘队列已满，跳过本轮落盘 cycle_id=%s",
                    cycle_id,
                )
                return None
            self._pending_count += 1

        future = None
        try:
            # 写盘任务仅保留原帧与增强图，不持有业务周期对象。
            report, cycle_frames, enhanced_images = build_report()
            frame_entries = [
                (frame_index, cycle_frame.camera_frame)
                for frame_index, cycle_frame in enumerate(cycle_frames, start=1)
            ]
            enhanced_entries = sorted(enhanced_images.items()) if enhanced_images else []
            with self._lock:
                if self._closed:
                    return None
                future = self._executor.submit(
                    self._write_cycle_report_safe,
                    report,
                    frame_entries,
                    enhanced_entries,
                )
        finally:
            if future is None:
                self._release_pending_report()

        # 回调在锁外注册，处理已完成或未开写就被取消的任务。
        future.add_done_callback(self._release_pending_report)
        return future

    def _release_pending_report(self, _future: Future | None = None) -> None:
        with self._lock:
            self._pending_count -= 1

    def _write_cycle_report_safe(
        self,
        report: dict,
        frame_entries: list[tuple[int, CameraFrame]],
        enhanced_entries: list[tuple[int, np.ndarray]] | None = None,
    ) -> Path | None:
        """执行落盘并吞掉异常，确保调试写盘不影响生产周期。"""
        # 关闭后，刚出队但尚未写盘的任务同样跳过。
        with self._lock:
            if self._closed:
                return None
        try:
            return self.write_cycle_report(
                report,
                frame_entries,
                enhanced_entries=enhanced_entries,
            )
        except Exception as error:
            logger.warning(
                "周期调试报告写入失败 cycle_id=%s，原因：%s",
                report.get("cycle_id"),
                error,
            )
            return None

    def write_cycle_report(
        self,
        report: dict,
        frame_entries: list[tuple[int, CameraFrame]],
        *,
        enhanced_entries: list[tuple[int, np.ndarray]] | None = None,
    ) -> Path:
        """同步完成单轮调试图片编码、报告落盘、滚动清理和总入口更新。

        Args:
            report: 结构化周期调试报告字典。
            frame_entries: 按 1 起始序号排列的相机帧列表。
            enhanced_entries: 可选的按 1 起始序号排列的增强图列表。

        Returns:
            Path("/project/debug_cycles/20261124_111208_M1_a1b2c3d4")  # 本轮调试目录
        """
        # 为本轮独占目录名称，图片写入期间尚无 report.json 可供索引读取。
        self.output_directory.mkdir(parents=True, exist_ok=True)
        with _REPORT_INDEX_LOCK:
            cycle_directory = _allocate_cycle_directory(self.output_directory, report)
            cycle_directory.mkdir()

        try:
            serialized_report = json.dumps(report, ensure_ascii=False, separators=(",", ":"))
            self._write_cycle_files(cycle_directory, serialized_report, frame_entries, enhanced_entries)
        except Exception:
            self._remove_incomplete_cycle(cycle_directory)
            raise

        # 最后发布 report.json。索引写成功后才裁剪旧报告，写失败只撤回本轮。
        with _REPORT_INDEX_LOCK:
            try:
                _write_text_atomically(cycle_directory / "report.json", serialized_report)
                cycle_reports = _scan_cycle_reports(self.output_directory)
                _write_debug_report_index(
                    self.output_directory,
                    cycle_reports[:self.max_cycles],
                    refresh_html=not self._index_refreshed,
                )
                self._index_refreshed = True
            except Exception:
                self._remove_incomplete_cycle(cycle_directory)
                raise

            for stale_directory, _ in cycle_reports[self.max_cycles:]:
                try:
                    shutil.rmtree(stale_directory)
                except OSError as error:
                    logger.warning("清理旧周期调试目录失败：%s，原因：%s", stale_directory, error)

        return cycle_directory

    def _write_cycle_files(
        self,
        cycle_directory: Path,
        serialized_report: str,
        frame_entries: list[tuple[int, CameraFrame]],
        enhanced_entries: list[tuple[int, np.ndarray]] | None,
    ) -> None:
        """写入单轮查看所需图片、脚本和页面，留待调用方发布。"""
        frames_directory = cycle_directory / "frames"
        frames_directory.mkdir()

        # 将本轮全部原始 ROI 帧编码为轻量 JPG 写入子目录。
        encode_params = [int(cv2.IMWRITE_JPEG_QUALITY), DEBUG_JPEG_QUALITY]
        for frame_index, camera_frame in frame_entries:
            image_array = convert_mono8_frame_to_array(camera_frame)
            encoded_ok, encoded_bytes = cv2.imencode(".jpg", image_array, encode_params)
            if not encoded_ok:
                raise ValueError(f"调试图片编码失败 frame_index={frame_index}")
            (frames_directory / f"{frame_index:03d}.jpg").write_bytes(encoded_bytes.tobytes())

        # 将进入 OCR 的增强图写入独立目录，供单帧切换对比。
        if enhanced_entries:
            enhanced_directory = cycle_directory / "frames_enhanced"
            enhanced_directory.mkdir(parents=True, exist_ok=True)
            for frame_index, enhanced_image in enhanced_entries:
                image_to_encode = (
                    cv2.cvtColor(enhanced_image, cv2.COLOR_BGRA2BGR)
                    if enhanced_image.ndim == 3 and enhanced_image.shape[2] == 4
                    else enhanced_image
                )
                encoded_ok, encoded_bytes = cv2.imencode(".jpg", image_to_encode, encode_params)
                if not encoded_ok:
                    raise ValueError(f"增强调试图片编码失败 frame_index={frame_index}")
                (enhanced_directory / f"{frame_index:03d}.jpg").write_bytes(encoded_bytes.tobytes())

        # 脚本复用报告序列化结果，供浏览器直接从文件打开。
        _write_text_atomically(
            cycle_directory / "data.js",
            _format_js_assignment("__CYCLE_DEBUG_DATA__", serialized_report),
        )
        _write_text_atomically(
            cycle_directory / "index.html",
            render_cycle_debug_html(mode="single"),
        )

    def _remove_incomplete_cycle(self, cycle_directory: Path) -> None:
        """清除本轮残留文件，并保留最初的写盘异常。"""
        try:
            shutil.rmtree(cycle_directory)
        except OSError as error:
            logger.warning("清理未完成周期调试目录失败：%s，原因：%s", cycle_directory, error)

    def close(self) -> None:
        """停止接收新报告，取消队列中未开写的任务并等待在途任务。

        Args:
            无外部参数。

        Returns:
            None  # 后台写盘线程已退出
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._executor.shutdown(wait=True, cancel_futures=True)
