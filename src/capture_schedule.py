"""定义每台机器的分段拍摄时间表和保存校验。"""

import json
import math
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class CaptureScheduleStep:
    """保存从本轮相机就绪开始计算的生效时间和帧率。"""

    after_ms: int
    fps: float


def parse_capture_schedule(schedule: list[dict]) -> tuple[CaptureScheduleStep, ...]:
    """校验时间表并生成不可修改的本轮配置。

    Args:
        schedule: 按生效顺序填写的 after_ms、fps 列表；忽略旧曝光字段。

    Returns:
        时间有序、帧率不下降的档位元组；非法输入抛出 ValueError。
    """
    # 检查时间表是否为空。
    if not isinstance(schedule, list) or not schedule:
        raise ValueError("请至少配置一档拍摄参数，第一档从 0 毫秒开始。")
    capture_steps = []
    for step_number, step_data in enumerate(schedule, start=1):
        # 检查当前档位的字段。
        if not isinstance(step_data, dict) or set(step_data) not in (
            {"after_ms", "fps"},
            {"after_ms", "fps", "exposure_time_us"},
        ):
            raise ValueError(f"第 {step_number} 档必须包含生效时间和帧率。")

        # 生效时间使用非负整数毫秒，首档必须从零开始。
        after_ms = step_data["after_ms"]
        fps = step_data["fps"]
        if type(after_ms) is not int or after_ms < 0:
            raise ValueError(f"第 {step_number} 档生效时间必须是非负整数毫秒。")
        if step_number == 1 and after_ms != 0:
            raise ValueError("第一档生效时间必须是 0 毫秒。")

        # 帧率只接受大于零的有限数值。
        if isinstance(fps, bool) or not isinstance(fps, (int, float)):
            raise ValueError(f"第 {step_number} 档帧率必须是大于零的有限数值。")
        try:
            fps = float(fps)
        except OverflowError as error:
            raise ValueError(f"第 {step_number} 档帧率必须是大于零的有限数值。") from error
        if not math.isfinite(fps) or fps <= 0:
            raise ValueError(f"第 {step_number} 档帧率必须是大于零的有限数值。")

        # 检查后续档位的排列顺序。
        if capture_steps and after_ms <= capture_steps[-1].after_ms:
            raise ValueError(f"第 {step_number} 档生效时间必须晚于上一档。")
        if capture_steps and fps < capture_steps[-1].fps:
            raise ValueError(f"第 {step_number} 档帧率不能低于上一档。")
        capture_steps.append(CaptureScheduleStep(after_ms=after_ms, fps=fps))
    return tuple(capture_steps)


def clean_capture_schedule_json(schedule_json: str) -> str:
    """清洗合法档位的旧曝光字段，保留无法通过校验的原始内容。

    Args:
        schedule_json: 数据库中的时间表 JSON 文本。

    Returns:
        合法档位仅保留 after_ms、fps；非法内容原样返回。
    """
    # 解析合法档位，空数组保持未配置状态。
    try:
        schedule = json.loads(schedule_json)
        if schedule == []:
            return "[]"
        steps = parse_capture_schedule(schedule)
    except ValueError:
        return schedule_json

    # 将合法时间表编码为只含时间和帧率的 JSON。
    return json.dumps([asdict(step) for step in steps], ensure_ascii=False, allow_nan=False)
