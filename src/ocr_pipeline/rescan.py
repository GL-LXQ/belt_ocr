"""在单个 OCR Worker 内完成全帧双向筛选和终选。"""

from statistics import fmean

import cv2
import numpy as np

from .ocr_engine import BeltOCREngine
from .types import RescanResult
from src.models import OCRResult
from src.text_recognizer import TextRecognizer


class RescanImageDecodeError(Exception):
    """证据图片无法解码，当前周期无法重扫。"""


def score_rescan_result(result: OCRResult) -> tuple[bool, int, int, float]:
    """按 OCR 是否通过、命中类别数、累计票数和正式字平均置信度评分。"""
    # 所有超过八位的文字都属于同一类。
    categories = {min(len(text), 9) for text in result.recognized_lines}
    confidence = fmean(result.recognized_confidences) if result.recognized_confidences else 0.0
    return result.review_reason is None, len(categories), result.recognized_vote_count, confidence


def select_rescan_text(results: tuple[list[dict], list[dict]], minimum_confidence: float) -> RescanResult | None:
    """仅返回严格胜出且同时识别出长码和 8 位编号的正式文字及来源帧。

    Args:
        results: 两个方向累计的识别结果，每帧带整轮原图索引。
        minimum_confidence: 正式文字的最低置信度。

    Returns:
        胜出方向的正式文字与去重来源帧，或无有效结果。
    """
    direction_results = [TextRecognizer.select_cycle_text(frames, minimum_confidence) for frames in results]
    first, second = map(score_rescan_result, direction_results)
    if first == second:
        return None
    winner = direction_results[0 if first > second else 1]
    if winner.review_reason is not None:
        return None
    return RescanResult(winner.recognized_lines, tuple(int(frame_id) for frame_id in winner.evidence_frame_ids))


def receive_rescan_images(
    connection, indices: list[int], engine: BeltOCREngine,
) -> list[tuple[np.ndarray, dict]] | None:
    """读取一批已经鉴权的原图字节，增强整张硬件 ROI。"""
    payload = connection.recv()
    if payload is None:
        return None
    if not isinstance(payload, tuple) or len(payload) != len(indices):
        raise ValueError("重扫图片数量与当前批次不匹配")

    prepared = []
    for index, image_bytes in zip(indices, payload):
        image = None
        try:
            if image_bytes:
                image = cv2.imdecode(np.frombuffer(image_bytes, dtype=np.uint8), cv2.IMREAD_UNCHANGED)
        except cv2.error as error:
            raise RescanImageDecodeError(f"第 {index + 1} 张证据图片无法解码") from error
        if image is None:
            raise RescanImageDecodeError(f"第 {index + 1} 张证据图片无法解码")

        enhanced = engine.preprocessor.process(image)
        prepared.append((enhanced.image, {
            "roi_width": image.shape[1],
            "roi_height": image.shape[0],
            "off_x": 0,
            "off_y": 0,
            "scale_x": enhanced.scale_x,
            "scale_y": enhanced.scale_y,
            "output_scale_x": 1.0,
            "output_scale_y": 1.0,
            "source_path": None,
        }))
    return prepared


def _recognize_rescan_direction(
    engine: BeltOCREngine, images: list[np.ndarray], metadata: list[dict], frame_indices: list[int],
) -> list[dict]:
    """处理一批同向图像，仅识别有有效一检组且无组贴边的帧。

    Args:
        engine: 批内复用的 OCR 引擎。
        images: 已增强并转至待识别方向的本批图片。
        metadata: 本批图片坐标还原参数。
        frame_indices: 本批图片在整轮中的索引。

    Returns:
        按帧序排列的文字块和基于整轮帧索引的字符串编号。
    """
    plans = engine.backend.detect_rescan_batch(images)
    selected = [offset for offset, (_, plan) in enumerate(plans) if plan["crops"]]
    if not selected:
        return []
    detected = engine.backend.recognize_rescan_batch(
        [images[offset] for offset in selected], [plans[offset] for offset in selected],
    )
    return [
        {"frame_id": str(frame_indices[offset]), "blocks": engine.build_result(lines, metadata[offset])["blocks"]}
        for offset, lines in zip(selected, detected)
    ]


def run_rescan_request(connection, request_id: int, frame_count: int, engine: BeltOCREngine) -> None:
    """逐批对双方向图片完成检测识别，收齐整轮文字后择优。

    Args:
        connection: Worker 的私有 IPC 子端。
        request_id: 当前请求编号。
        frame_count: 按采集顺序排列的证据图片总数。
        engine: 批内复用的已初始化 OCR 引擎。

    Returns:
        通过 IPC 发送胜出文字及来源帧，证据解码错误单独反馈后继续等待下一周期。
    """
    configuration = engine.config.ocr
    batch_size = configuration.image_batch_size
    results = ([], [])
    try:
        # 同一批原图增强一次，分别完成两个方向的识别后释放像素。
        for start in range(0, frame_count, batch_size):
            end = min(start + batch_size, frame_count)
            indices = list(range(start, end))
            prepared = receive_rescan_images(connection, indices, engine)
            if prepared is None:
                connection.send(("rescan_cancelled", request_id, None))
                return
            images = [image for image, _ in prepared]
            metadata = [image_metadata for _, image_metadata in prepared]
            del prepared
            results[0].extend(_recognize_rescan_direction(engine, images, metadata, indices))
            images = [cv2.rotate(image, cv2.ROTATE_180) for image in images]
            results[1].extend(_recognize_rescan_direction(engine, images, metadata, indices))
            del images, metadata
            if end < frame_count:
                connection.send(("rescan_batch_done", request_id, end))
    except RescanImageDecodeError as error:
        connection.send(("rescan_image_error", request_id, str(error)))
        return

    selection = select_rescan_text(results, configuration.final_text_min_confidence)
    connection.send(("rescan_complete", request_id, selection))
