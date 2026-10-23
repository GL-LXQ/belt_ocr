"""收集当前周期实际执行的 CLS 输入和结果。"""

import logging


logger = logging.getLogger(__name__)


class ClassificationDiagnosticsCollector:
    """为一次周期调用保存 CLS 证据及原图坐标。"""

    def __init__(self, cycle_id: str, frame_ids: list[str], images: list):
        """记录当前周期的来源帧和坐标元数据，初始化诊断结果。"""
        # 保存输入帧编号及其坐标还原参数。
        self.frame_ids = frame_ids
        self.metadata = [metadata for image, metadata in images]

        # 为当前周期建立独立的分类轮次和方向记录。
        self.diagnostics = {
            "cycle_id": cycle_id,
            "rounds": [],
            "direction": None,
            "reason": None,
        }

    def collect_event(self, event: dict) -> None:
        """收集一次 CLS 事件，记录收集错误并继续原有判断。

        Args:
            event: 核心判断流程发出的输入、分类结果或最终方向事件。

        Returns:
            None，诊断内容保存在当前收集器中。
        """
        try:
            if event["stage"] == "classification_input":
                # 登记本轮实际输入及候选数量。
                round_number = event["call_number"]
                round_record = {
                    "call_number": round_number,
                    "candidate_count": len(event["regions"]),
                    "candidates": [],
                }
                self.diagnostics["rounds"].append(round_record)

                # 将增强图检测框坐标还原到对应的原始图片。
                for candidate_number, region in enumerate(event["regions"], start=1):
                    metadata = self.metadata[region.image_index]
                    original_polygon = region.polygon.astype(float).copy()
                    for axis_index, axis_name in enumerate(("x", "y")):
                        original_polygon[:, axis_index] = (
                            original_polygon[:, axis_index] / metadata[f"scale_{axis_name}"]
                            + metadata[f"off_{axis_name}"]
                        ) * metadata[f"output_scale_{axis_name}"]

                    # 复制实际输入像素，保留来源编号和诊断目录内的相对路径。
                    round_record["candidates"].append({
                        "image_index": region.image_index,
                        "frame_id": self.frame_ids[region.image_index],
                        "line_index": region.line_index,
                        "original_polygon": original_polygon.tolist(),
                        "input_path": (
                            f"round_{round_number:02d}/candidate_{candidate_number:02d}.png"
                        ),
                        "image": region.image.copy(),
                    })
            elif event["stage"] == "classification":
                # 将原始置信度、方向和耗时合并到本轮输入记录。
                round_record = self.diagnostics["rounds"][-1]
                round_record["elapsed_ms"] = event["elapsed_ms"]
                round_record["confidence_threshold"] = event["confidence_threshold"]
                for candidate, result in zip(round_record["candidates"], event["candidates"]):
                    candidate.update(result)
            elif event["stage"] == "orientation":
                # 保存最终方向或未确认原因及实际模型调用次数。
                self.diagnostics.update({
                    name: event[name]
                    for name in ("direction", "reason", "status", "cls_calls")
                })
        except Exception:
            logger.exception(
                "CLS 诊断收集失败 cycle_id=%s stage=%s",
                self.diagnostics["cycle_id"],
                event["stage"],
            )
