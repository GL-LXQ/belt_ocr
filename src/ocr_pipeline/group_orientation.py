"""根据同一张图片中文字组的宽度排列判断周期方向。"""


def determine_group_orientation(
    plans: list[dict], zero_degree_width_order: str, minimum_width_difference: float
) -> dict:
    """按组数、整组高度差和相邻宽度差选择判向图片。

    Args:
        plans: 按周期图片顺序保存的裁剪计划，包含筛选后的 initial_groups。
        zero_degree_width_order: 对应 0° 的宽度顺序，ascending 或 descending。
        minimum_width_difference: 每对相邻组所需的最小宽度差，单位像素。

    Returns:
        方向结果、所选图片索引、排序依据和每张候选图片的判断记录。
    """
    # 按原始图片顺序整理各组位置、宽高和相邻宽度差。
    candidates = []
    for image_index, plan in enumerate(plans):
        groups = [
            {
                "x_min": group["x_min"],
                "x_max": group["x_max"],
                "width": group["x_max"] - group["x_min"],
                "height": group["y_max"] - group["y_min"],
            }
            for group in sorted(
                plan["initial_groups"], key=lambda group: group["x_min"]
            )
        ]
        differences = [
            following["width"] - current["width"]
            for current, following in zip(groups, groups[1:])
        ]
        heights = [group["height"] for group in groups]
        height_difference = max(heights) - min(heights) if heights else 0.0
        minimum_difference = min(map(abs, differences)) if differences else 0.0

        # 拒绝数量异常、相邻宽度差不足或宽度排列不单调的图片。
        reason = None
        width_order = None
        if len(groups) < 2:
            reason = "有效文字组不足两个"
        elif len(groups) > 4:
            reason = "有效文字组超过四个"
        elif minimum_difference < minimum_width_difference:
            reason = "相邻文字组宽度差不足"
        elif all(difference > 0 for difference in differences):
            width_order = "ascending"
        elif all(difference < 0 for difference in differences):
            width_order = "descending"
        else:
            reason = "文字组宽度不是连续递增或连续递减"
        candidates.append({
            "image_index": image_index,
            "group_count": len(groups),
            "groups": groups,
            "height_difference": height_difference,
            "minimum_width_difference": minimum_difference,
            "width_order": width_order,
            "reason": reason,
        })

    # 严格按组数、整组高度差、最小相邻宽度差和原始顺序排列候选。
    candidates.sort(key=lambda candidate: (
        -candidate["group_count"],
        candidate["height_difference"],
        -candidate["minimum_width_difference"],
        candidate["image_index"],
    ))
    selected = next(
        (candidate for candidate in candidates if not candidate["reason"]), None
    )
    direction = None
    if selected is not None:
        direction = 0 if selected["width_order"] == zero_degree_width_order else 180

    # 返回完整候选记录，方向未知时保留各图片的拒绝原因。
    return {
        "direction": direction,
        "status": "reliable" if selected is not None else "unknown",
        "image_index": selected["image_index"] if selected is not None else None,
        "selected": selected,
        "selection_rule": "组数多、整组高度差小、最小相邻宽度差大、原始顺序靠前",
        "zero_degree_width_order": zero_degree_width_order,
        "minimum_width_difference": minimum_width_difference,
        "candidates": candidates,
        "reason": None if selected is not None else "所有图片均不满足文字组判向条件",
    }
