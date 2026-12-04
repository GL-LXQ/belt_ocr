"""封装周期调试数据的轻量采集、坐标还原与结果整理函数。"""

import math


def _restore_point_to_roi(point_x: float, point_y: float, metadata: dict) -> list[int]:
    """将增强图坐标点还原到原图坐标系。"""
    scale_x = float(metadata.get("scale_x", 1.0)) or 1.0
    scale_y = float(metadata.get("scale_y", 1.0)) or 1.0
    roi_width = int(metadata.get("roi_width", 0))
    roi_height = int(metadata.get("roi_height", 0))
    off_x = float(metadata.get("off_x", 0.0))
    off_y = float(metadata.get("off_y", 0.0))
    output_scale_x = float(metadata.get("output_scale_x", 1.0))
    output_scale_y = float(metadata.get("output_scale_y", 1.0))

    # 撤销预处理缩放并限制在 ROI 范围内。
    restored_x = round(point_x / scale_x)
    restored_y = round(point_y / scale_y)
    if roi_width > 0:
        restored_x = min(max(restored_x, 0), roi_width)
    if roi_height > 0:
        restored_y = min(max(restored_y, 0), roi_height)
    return [
        round((restored_x + off_x) * output_scale_x),
        round((restored_y + off_y) * output_scale_y),
    ]


def _restore_polygon_to_roi(
    polygon,
    metadata: dict,
    inverse_transform: list[list[float]] | None = None,
) -> list[list[int]]:
    """将增强图或二检局部四边形还原到原图坐标系。"""
    points = []
    for raw_point in polygon:
        point_x = float(raw_point[0])
        point_y = float(raw_point[1])
        if inverse_transform is not None:
            row_x, row_y = inverse_transform
            transformed_x = row_x[0] * point_x + row_x[1] * point_y + row_x[2]
            transformed_y = row_y[0] * point_x + row_y[1] * point_y + row_y[2]
            point_x, point_y = transformed_x, transformed_y
        points.append(_restore_point_to_roi(point_x, point_y, metadata))
    return points


def _build_group_summary(group: dict, metadata: dict) -> dict:
    """将初步文字组的包围范围转换为原图坐标摘要。"""
    top_left = _restore_point_to_roi(float(group["x_min"]), float(group["y_min"]), metadata)
    bottom_right = _restore_point_to_roi(float(group["x_max"]), float(group["y_max"]), metadata)
    return {
        "bbox": [top_left[0], top_left[1], bottom_right[0], bottom_right[1]],
        "width": max(0, bottom_right[0] - top_left[0]),
        "height": max(0, bottom_right[1] - top_left[1]),
        "box_count": len(group.get("first_box_indices", ())),
    }


def build_worker_cycle_diagnostics(
    cycle_frames: list[str],
    cycle_images: list[tuple],
    events: list[dict],
) -> dict:
    """将单轮诊断回调事件整理为原图坐标系的轻量 JSON 字典。

    Args:
        cycle_frames: 按采集顺序排列的帧编号列表。
        cycle_images: 按采集顺序排列的增强图和坐标元数据。
        events: 后端诊断回调按时间顺序产出的事件列表。

    Returns:
        包含 orientation、per_frame_detection 和 timing 的可序列化字典。
    """
    # 按帧编号建立逐帧检测诊断容器。
    metadatas = [metadata for _, metadata in cycle_images]
    per_frame_detection: dict[str, dict] = {
        frame_id: {
            "first_polygons": [],
            "initial_groups": [],
            "filtered_initial_groups": [],
            "crops": [],
            "full_image_fallback": False,
            "second_detection_completed": False,
            "second_boxes": [],
            "second_merge_sources": [],
            "second_skipped_boxes": [],
        }
        for frame_id in cycle_frames
    }
    inverse_transforms: dict[tuple[int, int], list[list[float]]] = {}
    orientation_event: dict | None = None
    first_det_ms = 0.0
    second_det_ms = 0.0
    rec_ms: float | None = None

    # 逐条提取一检、聚组、判向、二检和耗时信息。
    for event in events:
        stage = event.get("stage")
        if stage == "detection_pass" and event.get("status") == "success":
            pass_name = event.get("pass_name")
            if pass_name == "first":
                first_det_ms += float(event.get("elapsed_ms") or 0.0)
                for image_index, polygons in zip(
                    event.get("image_indices", ()),
                    event.get("polygons_by_image", ()),
                ):
                    if 0 <= image_index < len(cycle_frames):
                        frame_id = cycle_frames[image_index]
                        metadata = metadatas[image_index]
                        per_frame_detection[frame_id]["first_polygons"] = [
                            _restore_polygon_to_roi(polygon, metadata) for polygon in polygons
                        ]
            elif pass_name == "second":
                second_det_ms += float(event.get("elapsed_ms") or 0.0)
                image_indices = event.get("image_indices") or ()
                crop_index = event.get("crop_index")
                preprocessing = event.get("preprocessing") or {}
                transform = preprocessing.get("inverse_transform")
                if image_indices and crop_index is not None and transform is not None:
                    image_index = image_indices[0]
                    inverse_transforms[(image_index, crop_index)] = transform

                    # 每个裁剪组在拆框前追加原框，成功零框也留下空列表。
                    polygons_by_image = event.get("polygons_by_image")
                    if polygons_by_image and 0 <= image_index < len(cycle_frames):
                        frame_record = per_frame_detection[cycle_frames[image_index]]
                        raw_polygons = frame_record.setdefault("second_raw_polygons", [])
                        metadata = metadatas[image_index]
                        raw_polygons.extend(
                            _restore_polygon_to_roi(polygon, metadata, transform) for polygon in polygons_by_image[0]
                        )
        elif stage == "detection_crop_plan":
            image_index = event.get("image_index")
            plan = event.get("plan") or {}
            if image_index is not None and 0 <= image_index < len(cycle_frames):
                frame_id = cycle_frames[image_index]
                metadata = metadatas[image_index]
                frame_record = per_frame_detection[frame_id]
                frame_record["initial_groups"] = [
                    _build_group_summary(group, metadata)
                    for group in plan.get("initial_groups", ())
                ]
                frame_record["filtered_initial_groups"] = [
                    _build_group_summary(group, metadata)
                    for group in plan.get("filtered_initial_groups", ())
                ]

                # 分别保留横向合并组与扩边后的实际裁剪区。
                crop_groups = []
                for group in plan.get("crop_groups", ()):
                    left = _restore_point_to_roi(float(group["x_min"]), 0.0, metadata)[0]
                    right = _restore_point_to_roi(float(group["x_max"]), 0.0, metadata)[0]
                    crop_groups.append({
                        "x1": left,
                        "x2": right,
                        "width": max(0, right - left),
                        "box_count": len(group["first_box_indices"]),
                    })
                frame_record["crop_groups"] = crop_groups
                crops = []
                for crop in plan.get("crops", ()):
                    left = _restore_point_to_roi(float(crop["crop_x1"]), 0.0, metadata)[0]
                    right = _restore_point_to_roi(float(crop["crop_x2"]), 0.0, metadata)[0]
                    crops.append({
                        "x1": left,
                        "x2": right,
                        "width": max(0, right - left),
                    })
                frame_record["crops"] = crops
                frame_record["full_image_fallback"] = bool(plan.get("full_image_fallback", False))

                # 透传一检聚组、合并和扩边门槛，供离线一检图例直接对照。
                parameters = plan.get("parameters") or {}
                group_parameters = {
                    target: int(parameters[source])
                    for source, target in (
                        ("det_initial_group_gap_px", "initial_group_gap_px"),
                        ("det_crop_group_gap_px", "crop_group_gap_px"),
                        ("det_crop_margin_px", "crop_margin_px"),
                    )
                    if parameters.get(source) is not None
                }
                if group_parameters:
                    frame_record["group_parameters"] = group_parameters
        elif stage == "orientation":
            orientation_event = event
        elif stage == "second_detection_box_split":
            image_index = event["image_index"]
            frame_record = per_frame_detection[cycle_frames[image_index]]
            split_changes = frame_record.setdefault("second_split_changes", [])

            # 来源索引只在当前裁剪组内有效，单输出框按显式削边来源区分原样透传。
            polygons_by_source = {}
            for source_index, polygon in zip(event["source_box_indices"], event["polygons"]):
                polygons_by_source.setdefault(source_index, []).append(polygon)
            trimmed_sources = set(event.get("trimmed_source_box_indices", ()))
            metadata = metadatas[image_index]
            transform = inverse_transforms.get((image_index, event["crop_index"]))
            for source_index, output_polygons in polygons_by_source.items():
                if len(output_polygons) == 1 and source_index not in trimmed_sources:
                    continue
                source_polygon = event["raw_polygons"][source_index]
                split_changes.append({
                    "kind": "split" if len(output_polygons) > 1 else "trimmed",
                    "source_polygon": _restore_polygon_to_roi(source_polygon, metadata, transform),
                    "output_polygons": [
                        _restore_polygon_to_roi(polygon, metadata, transform) for polygon in output_polygons
                    ],
                })
        elif stage == "second_detection_box_merge":
            image_index = event.get("image_index")
            crop_index = event.get("crop_index")
            if image_index is not None and 0 <= image_index < len(cycle_frames):
                transform = inverse_transforms.get((image_index, crop_index))
                raw_polygons = event.get("raw_polygons") or ()
                metadata = metadatas[image_index]
                frame_record = per_frame_detection[cycle_frames[image_index]]
                for members in event.get("source_box_indices", ()):
                    if len(members) <= 1:
                        continue
                    for member_index in members:
                        if 0 <= member_index < len(raw_polygons):
                            frame_record["second_merge_sources"].append(
                                _restore_polygon_to_roi(raw_polygons[member_index], metadata, transform)
                            )
        elif stage == "detection_final":
            image_index = event.get("image_index")
            summary = event.get("summary") or {}
            if image_index is not None and 0 <= image_index < len(cycle_frames):
                frame_id = cycle_frames[image_index]
                metadata = metadatas[image_index]
                frame_record = per_frame_detection[frame_id]
                frame_record["second_detection_completed"] = True
                frame_record["second_boxes"] = [
                    {
                        "polygon": _restore_polygon_to_roi(candidate["polygon"], metadata),
                        "merged": len(candidate.get("source_box_indices", ())) > 1,
                        "source_count": len(candidate.get("source_box_indices", ())),
                    }
                    for candidate in summary.get("candidates", ())
                ]
                frame_record["second_skipped_boxes"] = [
                    {
                        "polygon": _restore_polygon_to_roi(
                            skipped["polygon"],
                            metadata,
                            inverse_transforms.get((image_index, skipped.get("crop_index"))),
                        ),
                        "ratio": round(float(skipped.get("ratio", 0.0)), 2),
                    }
                    for skipped in summary.get("skipped_boxes", ())
                ]
        elif stage == "cycle_timing":
            if event.get("recognition_started"):
                rec_ms = float(event.get("recognition_elapsed_ms") or 0.0)

    # 整理周期判向投票明细，并将图片索引映射为帧编号。
    orientation_summary = None
    orientation_ms = None
    if orientation_event is not None:
        raw_candidates = orientation_event.get("candidates") or []
        valid_candidates = [item for item in raw_candidates if item.get("direction") is not None]
        voting_group_count = valid_candidates[0]["group_count"] if valid_candidates else None
        selected_index = orientation_event.get("image_index")
        compact_candidates = []
        votes = {
            "0": 0,
            "180": 0,
        }
        for item in raw_candidates:
            image_index = item.get("image_index")
            if image_index is None or not (0 <= image_index < len(cycle_frames)):
                continue
            direction = item.get("direction")
            voted = direction is not None and item.get("group_count") == voting_group_count
            if voted and str(direction) in votes:
                votes[str(direction)] += 1
            compact_candidates.append({
                "frame_id": cycle_frames[image_index],
                "group_count": int(item.get("group_count", 0)),
                "widths": [round(float(group["width"])) for group in item.get("groups", ())],
                "height_difference": round(float(item.get("height_difference", 0.0)), 1),
                "width_difference": (
                    round(float(item["width_difference"]), 1)
                    if item.get("width_difference") is not None else None
                ),
                "direction": direction,
                "voted": voted,
                "is_selected": selected_index == image_index,
                "reason": item.get("reason"),
            })
        if orientation_event.get("elapsed_ms") is not None:
            orientation_ms = round(float(orientation_event["elapsed_ms"]), 1)
        orientation_summary = {
            "direction": orientation_event.get("direction"),
            "status": orientation_event.get("status"),
            "selected_frame_id": (
                cycle_frames[selected_index]
                if selected_index is not None and 0 <= selected_index < len(cycle_frames) else None
            ),
            "voting_group_count": voting_group_count,
            "votes": votes,
            "reason": orientation_event.get("reason"),
            "candidates": compact_candidates,
        }

    # 返回完整轻量诊断数据。
    return {
        "orientation": orientation_summary,
        "per_frame_detection": per_frame_detection,
        "timing": {
            "first_det_ms": round(first_det_ms, 1) if first_det_ms > 0 else None,
            "orientation_ms": orientation_ms,
            "second_det_ms": round(second_det_ms, 1) if second_det_ms > 0 else None,
            "rec_ms": round(rec_ms, 1) if rec_ms is not None else None,
        },
    }


def record_orientation_unknown_debug(ocr_debug: dict, frames: tuple) -> None:
    """在文字方向未明提前返回复核时回填周期 OCR 调试占位字段。

    Args:
        ocr_debug: 当前周期 OCR 调试字典。
        frames: 进入 OCR 的合格周期帧元组。

    Returns:
        None  # 原地更新 ocr_debug
    """
    ocr_debug.update({
        "orientation_unknown": True,
        "per_frame_lines": {frame.frame_id: [] for frame in frames},
        "votes_by_category": {},
    })


def create_line_debug_entry(raw_text: str, raw_confidence: object, bbox: list) -> dict:
    """构造单条 OCR 识别行的初始调试记录。

    Args:
        raw_text: 模型原始识别文字。
        raw_confidence: 模型原始置信度，可能为非法或非有限值。
        bbox: 原图坐标包围框。

    Returns:
        包含原始文字、安全置信度、框坐标和初始状态的字典。
    """
    # 将非法或非有限置信度归一化为 0.0，避免调试序列化异常。
    safe_confidence = (
        float(raw_confidence)
        if (
            not isinstance(raw_confidence, bool)
            and isinstance(raw_confidence, (int, float))
            and math.isfinite(raw_confidence)
        )
        else 0.0
    )
    return {
        "raw_text": raw_text,
        "normalized_text": "",
        "confidence": round(safe_confidence, 4),
        "bbox": list(bbox),
        "category": None,
        "status": "invalid_bbox",
    }


def record_column_selection_debug(
    debug_entry_by_candidate: dict[int, dict],
    column_id: int,
    column: list[dict],
    winning_category: str,
    is_tied: bool,
) -> None:
    """回填单图归列阶段各候选行的列编号、胜出类别及平票标记。

    Args:
        debug_entry_by_candidate: 候选对象 id 到调试条目的映射。
        column_id: 从左到右的 1 起始列编号。
        column: 属于当前列的候选行列表。
        winning_category: 当前列票数最高的类别名称。
        is_tied: 当前列最高票数是否并列。

    Returns:
        None  # 原地补充调试条目的归列信息
    """
    column_winner = None if is_tied else winning_category
    for line in column:
        debug_entry = debug_entry_by_candidate.get(id(line))
        if debug_entry is not None:
            debug_entry["column_id"] = column_id
            debug_entry["column_winner"] = column_winner
            debug_entry["column_tied"] = is_tied


def record_final_selection_debug(
    ocr_debug: dict,
    per_frame_debug_lines: dict[str, list[dict]],
    votes_by_text: dict[str, list[dict]],
    ranked_candidates: list[dict],
    selected_candidates: list[dict],
    debug_entry_by_candidate: dict[int, dict],
) -> None:
    """回填最终证据状态并汇总四类候选的跨帧投票明细。

    Args:
        ocr_debug: 当前周期 OCR 调试字典。
        per_frame_debug_lines: 按 frame_id 索引的逐帧识别行调试列表。
        votes_by_text: 每种内容的全部投票行。
        ranked_candidates: 按实际票序排列的各内容最高置信度行。
        selected_candidates: 最终胜出的候选行列表。
        debug_entry_by_candidate: 候选对象 id 到调试条目的映射。

    Returns:
        None  # 原地更新 ocr_debug 中的 per_frame_lines 和 votes_by_category
    """
    # 标记最终选中的证据行状态。
    winning_texts = {line["recognized_text"] for line in selected_candidates}
    for candidate in selected_candidates:
        debug_entry = debug_entry_by_candidate[id(candidate)]
        debug_entry["status"] = "evidence"

    # 按实际票序记录次数、最高置信度和去重来源帧。
    votes_by_category = {category: [] for category in (">8 位", "8 位", "3 位", "2 位")}
    for candidate in ranked_candidates:
        text = candidate["recognized_text"]
        supporters = votes_by_text[text]
        votes_by_category[candidate["category"]].append({
            "text": text,
            "votes": len(supporters),
            "max_confidence": round(candidate["confidence"], 4),
            "winner": text in winning_texts,
            "frame_ids": list(dict.fromkeys(line["frame_id"] for line in supporters)),
        })

    # 将完整逐帧识别行和投票明细写入调试容器。
    ocr_debug.update({
        "orientation_unknown": False,
        "per_frame_lines": per_frame_debug_lines,
        "votes_by_category": votes_by_category,
    })


def build_detection_final_diagnostic_event(
    image_index: int,
    raw_box_count: int,
    merged_box_count: int,
    final_boxes: list[dict],
    skipped_boxes: list[dict] | None,
    candidates: list[dict],
    *,
    split_box_count: int,
) -> dict:
    """整理单张图片第二次检测完成后的诊断事件字典。

    Args:
        image_index: 周期内的图片顺序索引。
        raw_box_count: 第二次检测返回的原始框数量。
        merged_box_count: 第二次检测合并后的框数量。
        final_boxes: 通过裁剪校验的最终文字框摘要列表。
        skipped_boxes: 因高宽比超限跳过的二检框列表。
        candidates: 第二次检测的候选框列表。
        split_box_count: 拆分后交给左右合并的框数量。

    Returns:
        stage 为 detection_final 的可序列化事件字典。
    """
    return {
        "stage": "detection_final",
        "image_index": image_index,
        "summary": {
            "status": "success",
            "raw_box_count": raw_box_count,
            "second_det_raw_box_count": raw_box_count,
            "second_det_split_box_count": split_box_count,
            "second_det_merged_box_count": merged_box_count,
            "box_count": len(final_boxes),
            "skipped_boxes": skipped_boxes,
            "candidates": [
                {
                    **candidate,
                    "original_polygon": candidate["original_polygon"].tolist(),
                    "polygon": candidate["polygon"].tolist(),
                }
                for candidate in candidates
            ],
            "final_boxes": final_boxes,
        },
    }


def build_cycle_timing_diagnostic_event(
    cycle_timing: dict,
    prepared_batches: list[dict],
    failure_stage: str | None,
    cycle_failed: bool,
) -> dict:
    """整理周期推理结束时的阶段耗时诊断事件字典。

    Args:
        cycle_timing: 周期累计识别耗时与关键时间戳字典。
        prepared_batches: 已完成预处理的检测批次列表。
        failure_stage: 发生异常时的阶段名称。
        cycle_failed: 当前周期是否发生模型异常。

    Returns:
        stage 为 cycle_timing 的事件字典。
    """
    recognition_started_at = cycle_timing.get("first_recognition_started_at")
    first_returned_at = cycle_timing.get("first_detection_returned_at")
    all_ready_at = cycle_timing.get("all_detection_ready_at")
    return {
        "stage": "cycle_timing",
        "recognition_elapsed_ms": cycle_timing["recognition_elapsed_ms"],
        "recognition_started": recognition_started_at is not None,
        "failure_stage": failure_stage if cycle_failed else None,
        "intermediate_elapsed_ms": sum(
            batch["timing"].get("intermediate_elapsed_ms", 0.0)
            for batch in prepared_batches
        ),
        "detection_to_recognition_elapsed_ms": (
            (recognition_started_at - all_ready_at) * 1000
            if recognition_started_at is not None else None
        ),
        "first_detection_to_recognition_elapsed_ms": (
            (recognition_started_at - first_returned_at) * 1000
            if recognition_started_at is not None else None
        ),
        "elapsed_scope": "实际执行时间含诊断保存；中间时间不含批次间等待",
        "detection_model_scope": "模型调用含包装器及内部概率图导出",
    }
