"""根据同一张图片中最宽文字组的位置判断周期方向。"""


def determine_group_orientation(plans: list[dict]) -> dict:
    """优先从三组图片判向，没有可用三组图片时使用两组图片。

    Args:
        plans: 按周期图片顺序保存的裁剪计划，包含筛选后的 initial_groups。

    Returns:
        direction 为 0、180 或 None，image_index 为所选图片索引，candidates 保存各图片的判向依据。
    """
    # 按原始图片顺序整理初步文字组的位置和尺寸。
    candidates = []
    for image_index, plan in enumerate(plans):
        groups = [
            {
                "x_min": group["x_min"],
                "x_max": group["x_max"],
                "width": group["x_max"] - group["x_min"],
                "height": group["y_max"] - group["y_min"],
            }
            for group in sorted(plan["initial_groups"], key=lambda group: group["x_min"])
        ]

        # 计算整组高度差和两组候选的宽度差。
        group_count = len(groups)
        widths = [group["width"] for group in groups]
        heights = [group["height"] for group in groups]
        height_difference = max(heights) - min(heights) if heights else 0.0
        width_difference = abs(widths[0] - widths[1]) if group_count == 2 else None

        # 仅使用两组或三组图片中位于首尾的唯一最宽组判向。
        reason = None
        direction = None
        widest_group_index = None
        if group_count < 2:
            reason = "有效文字组不足两个"
        elif group_count > 3:
            reason = "有效文字组数量不是两个或三个"
        elif widths.count(max(widths)) != 1:
            reason = "无法确定唯一最宽文字组"
        else:
            widest_group_index = widths.index(max(widths))
            if widest_group_index == 0:
                direction = 0
            elif widest_group_index == group_count - 1:
                direction = 180
            else:
                reason = "最宽文字组位于中间"

        # 保存各图片的尺寸、方向和不可用原因。
        candidates.append({
            "image_index": image_index,
            "group_count": group_count,
            "groups": groups,
            "height_difference": height_difference,
            "width_difference": width_difference,
            "widest_group_index": widest_group_index,
            "direction": direction,
            "reason": reason,
        })

    # 三组按高度差和原顺序排序，两组再优先选择宽度差大的图片。
    candidates.sort(key=lambda candidate: (
        0 if candidate["group_count"] == 3 else 1 if candidate["group_count"] == 2 else 2,
        candidate["height_difference"],
        -candidate["width_difference"] if candidate["group_count"] == 2 else 0,
        candidate["image_index"],
    ))
    selected = next((candidate for candidate in candidates if candidate["reason"] is None), None)

    # 返回完整候选记录，方向未知时保留各图片的拒绝原因。
    return {
        "direction": selected["direction"] if selected is not None else None,
        "status": "reliable" if selected is not None else "unknown",
        "image_index": selected["image_index"] if selected is not None else None,
        "selected": selected,
        "selection_rule": "三组优先按整组高度差、原始顺序；两组兜底按整组高度差、宽度差、原始顺序",
        "candidates": candidates,
        "reason": None if selected is not None else "所有图片均不满足文字组判向条件",
    }
