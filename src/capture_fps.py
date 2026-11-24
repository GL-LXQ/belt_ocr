"""校验单机固定采集帧率。"""

from math import isfinite


def validate_capture_fps(value: object) -> float:
    """校验并返回大于零的有限帧率。

    Args:
        value: 配置值或旧时间表的首档帧率。

    Returns:
        原始单位为 FPS 的浮点帧率。
    """
    # 将有限数值统一转换成浮点帧率。
    if type(value) not in (int, float):
        raise ValueError("固定帧率必须为有限数值。")
    try:
        capture_fps = float(value)
    except OverflowError as error:
        raise ValueError("固定帧率必须为有限数值。") from error
    if not isfinite(capture_fps):
        raise ValueError("固定帧率必须为有限数值。")

    # 拒绝零和负帧率。
    if capture_fps <= 0:
        raise ValueError("固定帧率必须大于零。")
    return capture_fps
