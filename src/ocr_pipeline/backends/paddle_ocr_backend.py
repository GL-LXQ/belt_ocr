from __future__ import annotations

import logging
import math
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import Any

import cv2
import numpy as np

from ..config import OCRConfig
from ..group_orientation import determine_group_orientation
from ..second_detection_box_merge import merge_second_detection_boxes
from ..second_detection_image import prepare_second_detection_image
from ..types import OCRLine, TextOrientationUnknownError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TextRegion:
    """保存文字区域及其来源图片和原始检测框。"""

    image_index: int
    line_index: int
    polygon: np.ndarray
    image: np.ndarray


class PaddleOCRBackend:
    """使用 PaddleOCR 独立检测和识别模块执行跨图片文字区域批量识别。"""

    def __init__(self, configuration: OCRConfig):
        """按配置加载并复用文字检测和识别模型。

        Args:
            configuration: OCR 模型、设备、批大小及检测参数配置。

        Returns:
            None  # 检测和识别模型已加载并可重复执行推理
        """
        # 在导入 PaddleOCR 前设置项目模型缓存目录。
        model_cache_directory = (
            Path(__file__).resolve().parents[3] / ".cache" / "paddlex"
        )
        os.environ.setdefault("PADDLE_PDX_CACHE_HOME", str(model_cache_directory))

        try:
            from paddleocr import (
                TextDetection,
                TextRecognition,
            )
        except ImportError as exc:
            raise RuntimeError(
                "未安装 PaddleOCR/PaddlePaddle。请在项目根目录运行 uv sync。"
            ) from exc

        # 分别准备检测和识别模型的加载配置。
        detection_kwargs: dict[str, Any] = {
            "model_name": configuration.detection_model,
            "device": configuration.device,
            "enable_hpi": configuration.enable_hpi,
            "enable_mkldnn": configuration.enable_mkldnn,
        }
        recognition_kwargs: dict[str, Any] = {
            "model_name": configuration.recognition_model,
            "device": configuration.device,
            "enable_hpi": configuration.enable_hpi,
            "enable_mkldnn": configuration.enable_mkldnn,
        }

        # 应用自定义模型目录和统一推理引擎。
        if configuration.detection_model_dir:
            detection_kwargs["model_dir"] = configuration.detection_model_dir
        if configuration.recognition_model_dir:
            recognition_kwargs["model_dir"] = configuration.recognition_model_dir
        if configuration.engine:
            detection_kwargs["engine"] = configuration.engine
            recognition_kwargs["engine"] = configuration.engine

        # 收集配置中已填写的文字检测参数。
        self._detection_kwargs = {
            name: value for name, value in (
                ("limit_side_len", configuration.text_det_limit_side_len),
                ("limit_type", configuration.text_det_limit_type),
                ("thresh", configuration.text_det_thresh),
                ("box_thresh", configuration.text_det_box_thresh),
                ("unclip_ratio", configuration.text_det_unclip_ratio),
            ) if value is not None
        }

        # 加载检测和识别模型，并保存各自的批大小。
        self._detection = TextDetection(**detection_kwargs, **self._detection_kwargs)
        self._recognition = TextRecognition(**recognition_kwargs)
        self._image_batch_size = configuration.image_batch_size
        self._recognition_batch_size = configuration.recognition_batch_size
        # 保存两阶段检测的横向聚合配置。
        self._det_initial_group_gap_px = configuration.det_initial_group_gap_px
        self._det_crop_group_gap_px = configuration.det_crop_group_gap_px
        self._det_crop_margin_px = configuration.det_crop_margin_px

        # 保存初步文字组的尺寸筛选阈值。
        self._det_initial_group_min_width_px = (
            configuration.det_initial_group_min_width_px
        )
        self._det_initial_group_min_height_px = (
            configuration.det_initial_group_min_height_px
        )

        # 保存当前图片批次内的裁剪去重配置。
        self._det_crop_dedup_enabled = configuration.det_crop_dedup_enabled
        self._det_crop_dedup_width_ratio = configuration.det_crop_dedup_width_ratio
        self._det_crop_dedup_keep_count = configuration.det_crop_dedup_keep_count
        self._second_det_box_merge = configuration.second_det_box_merge

    @staticmethod
    def _payload_from_result(result: Any) -> dict:
        """从 PaddleOCR 结果对象中取出字典载荷。

        Args:
            result: 含 JSON 属性、JSON 方法或字典内容的结果对象。

        Returns:
            {"dt_polys": [], "dt_scores": []}  # 结果字段字典
        """
        data = getattr(result, "json", None)
        if callable(data):
            data = data()
        if data is None and isinstance(result, dict):
            data = result
        if data is None:
            try:
                data = dict(result)
            except Exception as exc:
                raise RuntimeError("无法解析 PaddleOCR Result 对象") from exc
        if "res" in data and isinstance(data["res"], dict):
            data = data["res"]
        if not isinstance(data, dict):
            raise RuntimeError("PaddleOCR Result 数据格式错误")
        return data

    @staticmethod
    def _ordered_polygon(polygon: Any) -> np.ndarray:
        """校验并转换四边形检测框。

        Args:
            polygon: PaddleOCR 返回的四边形顶点。

        Returns:
            np.ndarray  # 形状为 (4, 2) 的浮点坐标
        """
        array = np.asarray(polygon, dtype=np.float32)
        if array.shape != (4, 2) or not np.isfinite(array).all():
            raise RuntimeError("PaddleOCR 检测框格式错误")
        return array

    @staticmethod
    def _crop_polygon(image: np.ndarray, polygon: np.ndarray) -> np.ndarray | None:
        """按 PaddleX 3.7.2 的四边形裁剪逻辑生成文字区域。

        Args:
            image: 来源增强图片。
            polygon: 四边形文字框顶点。

        Returns:
            np.ndarray | None  # 有效文字裁剪图，无效区域返回 None
        """
        if polygon.shape != (4, 2):
            raise RuntimeError("PaddleOCR 检测框格式错误")

        # 先用整数点计算检测框的最小外接旋转矩形。
        bounding_box = cv2.minAreaRect(polygon.astype(np.int32))
        rectangle_points = sorted(list(cv2.boxPoints(bounding_box)), key=lambda point: point[0])
        if rectangle_points[1][1] > rectangle_points[0][1]:
            index_a, index_d = 0, 1
        else:
            index_a, index_d = 1, 0
        if rectangle_points[3][1] > rectangle_points[2][1]:
            index_b, index_c = 2, 3
        else:
            index_b, index_c = 3, 2
        ordered_points = np.array(
            [rectangle_points[index_a], rectangle_points[index_b],
             rectangle_points[index_c], rectangle_points[index_d]],
            dtype=np.float32,
        )

        # 按官方整数截断规则确定透视变换后的尺寸。
        target_width = int(max(np.linalg.norm(ordered_points[0] - ordered_points[1]),
                               np.linalg.norm(ordered_points[2] - ordered_points[3])))
        target_height = int(max(np.linalg.norm(ordered_points[0] - ordered_points[3]),
                                np.linalg.norm(ordered_points[1] - ordered_points[2])))
        if target_width < 1 or target_height < 1:
            return None

        # 使用官方目标坐标、边界复制和三次插值执行透视裁剪。
        target = np.float32([[0, 0], [target_width, 0], [target_width, target_height],
                             [0, target_height]])
        matrix = cv2.getPerspectiveTransform(ordered_points, target)
        warped = cv2.warpPerspective(image, matrix, (target_width, target_height),
                                     borderMode=cv2.BORDER_REPLICATE, flags=cv2.INTER_CUBIC)
        if warped.size == 0:
            return None
        # if warped.shape[0] / warped.shape[1] >= 1.5:
        #     warped = np.rot90(warped)
        return warped

    @staticmethod
    def _sort_polygons(polygons: list[np.ndarray]) -> list[np.ndarray]:
        """按 PaddleX 3.7.2 的四边形排序规则排列文字框。

        Args:
            polygons: 未排序的四边形文字框。

        Returns:
            list[np.ndarray]  # 按官方规则排列的文字框
        """
        sorted_polygons = sorted(polygons, key=lambda item: (item[0][1], item[0][0]))
        for index in range(len(sorted_polygons) - 1):
            for compare_index in range(index, -1, -1):
                current = sorted_polygons[compare_index]
                following = sorted_polygons[compare_index + 1]
                if abs(following[0][1] - current[0][1]) < 10 and following[0][0] < current[0][0]:
                    sorted_polygons[compare_index], sorted_polygons[compare_index + 1] = following, current
                else:
                    break
        return sorted_polygons

    def _detect_polygons(
        self,
        images: list[np.ndarray],
        *,
        diagnostic_callback: Callable[[dict], None] | None = None,
        detection_context: dict | None = None,
        timing: dict | None = None,
        scores_by_image: list[list[float] | None] | None = None,
    ) -> list[list[np.ndarray]]:
        """按现有补边和批大小检测图片，仅返回原始四边形。

        Args:
            images: 已完成 ROI、过滤和增强的图片。
            diagnostic_callback: 接收两阶段检测输入、结果和失败状态的回调。
            detection_context: 检测阶段、原图索引及裁剪区域编号。
            timing: 接收本批模型调用耗时和第一次结果返回时间。
            scores_by_image: 可选接收与原始框顺序对应的 DET 分数，无效时为 None。

        Returns:
            list[list[np.ndarray]]: 与输入图片一一对应的未排序四边形。
        """
        # 在右侧和底部补齐本批图片，裁剪仍使用未补齐的原始增强图。
        target_height = max(image.shape[0] for image in images)
        target_width = max(image.shape[1] for image in images)
        detection_images = [
            cv2.copyMakeBorder(
                image, 0, target_height - image.shape[0],
                0, target_width - image.shape[1], cv2.BORDER_CONSTANT,
            )
            if image.shape[:2] != (target_height, target_width) else image
            for image in images
        ]
        kwargs = {
            "input": detection_images,
            "batch_size": self._image_batch_size,
            **self._detection_kwargs,
        }
        # 在模型执行前交付图片来源及实际补边输入。
        if diagnostic_callback is not None:
            diagnostic_callback({
                **detection_context,
                "stage": "detection_pass_input",
                "images": detection_images,
            })
        started_at = (
            perf_counter() if diagnostic_callback or timing is not None else 0.0
        )
        try:
            detection_results = list(self._detection.predict(**kwargs))
            model_finished_at = perf_counter() if timing is not None else 0.0
            if len(detection_results) != len(images):
                raise RuntimeError(
                    f"PaddleOCR 检测返回图片数量不一致：输入 {len(images)} 张，"
                    f"输出 {len(detection_results)} 张"
                )

            # 校验模型返回的原始坐标，保留每张图片的全部检测框。
            polygons_by_image = []
            for result in detection_results:
                payload = self._payload_from_result(result)
                polygons = [
                    self._ordered_polygon(polygon)
                    for polygon in payload.get("dt_polys", [])
                ]
                polygons_by_image.append(polygons)

                # 仅在请求分数时读取原始数组，保留与检测框相同的顺序。
                if scores_by_image is not None:
                    scores = None
                    try:
                        raw_scores = np.asarray(payload.get("dt_scores"))
                        if (
                            raw_scores.shape == (len(polygons),)
                            and raw_scores.dtype.kind in "fiu"
                            and np.isfinite(raw_scores).all()
                            and ((raw_scores >= 0) & (raw_scores <= 1)).all()
                        ):
                            scores = raw_scores.astype(float).tolist()
                    except (TypeError, ValueError, OverflowError):
                        pass
                    scores_by_image.append(scores)
        except Exception as exception:
            if diagnostic_callback is not None:
                diagnostic_callback({
                    **detection_context,
                    "stage": "detection_pass",
                    "status": "failed",
                    "elapsed_ms": (perf_counter() - started_at) * 1000,
                    "error": str(exception),
                })
            raise

        # 记录模型调用耗时和第一次检测框解析完成的时刻。
        if timing is not None:
            pass_name = (detection_context or {}).get("pass_name", "first")
            elapsed_field = f"{pass_name}_detection_elapsed_ms"
            timing[elapsed_field] = timing.get(elapsed_field, 0.0) + (
                model_finished_at - started_at
            ) * 1000
            if pass_name == "first":
                timing["first_detection_returned_at"] = perf_counter()

        # 向诊断回调报告本次模型调用的完整结果。
        if diagnostic_callback is not None:
            diagnostic_callback({
                **detection_context,
                "stage": "detection_pass",
                "status": "success",
                "elapsed_ms": (
                    (model_finished_at - started_at) * 1000
                    if timing is not None else (perf_counter() - started_at) * 1000
                ),
                "polygons_by_image": polygons_by_image,
            })
        return polygons_by_image

    @staticmethod
    def _merge_horizontal_intervals(intervals: list[dict], maximum_gap: int) -> list[dict]:
        """按横向间距合并范围，并保留每组的检测框索引。

        Args:
            intervals: 各检测框或已有组的横向范围和 first_box_indices。
            maximum_gap: 允许合并的最大横向间距。

        Returns:
            按左边界排列的文字组。
        """
        groups = []
        for interval in sorted(intervals, key=lambda interval: interval["x_min"]):
            # 将横向相邻或重叠的范围合并到当前组。
            if groups and interval["x_min"] - groups[-1]["x_max"] <= maximum_gap:
                groups[-1]["x_max"] = max(groups[-1]["x_max"], interval["x_max"])
                groups[-1]["first_box_indices"].extend(interval["first_box_indices"])
                if "y_min" in interval:
                    groups[-1]["y_min"] = min(groups[-1]["y_min"], interval["y_min"])
                    groups[-1]["y_max"] = max(groups[-1]["y_max"], interval["y_max"])
            else:
                # 为新的横向范围建立独立组，复制其检测框索引。
                groups.append({
                    **interval,
                    "first_box_indices": list(interval["first_box_indices"]),
                })
        return groups

    def _plan_detection_crops(self, polygons: list[np.ndarray], width: int) -> dict:
        """按横向间距生成两层文字组和完整高度裁剪计划。

        Args:
            polygons: 第一次检测返回的全部四边形。
            width: 当前增强图宽度。

        Returns:
            dict: 两层分组、有效裁剪范围、原始框索引及完整图兜底原因。
        """
        # 按左边界排列全部原始框的横向范围。
        intervals = sorted(
            [
                {
                    "x_min": float(polygon[:, 0].min()),
                    "x_max": float(polygon[:, 0].max()),
                    "first_box_indices": [index],
                }
                for index, polygon in enumerate(polygons)
            ],
            key=lambda interval: interval["x_min"],
        )

        # 按横向间距生成初步文字组。
        initial_groups = self._merge_horizontal_intervals(
            intervals, self._det_initial_group_gap_px
        )

        # 按组内全部检测框的整体包围范围筛选宽高。
        retained_groups = []
        for group in initial_groups:
            group_points = np.concatenate([
                polygons[box_index] for box_index in group["first_box_indices"]
            ])
            group_width = group["x_max"] - group["x_min"]
            group["y_min"] = float(group_points[:, 1].min())
            group["y_max"] = float(group_points[:, 1].max())
            group_height = group["y_max"] - group["y_min"]
            if (
                group_width >= self._det_initial_group_min_width_px
                and group_height >= self._det_initial_group_min_height_px
            ):
                retained_groups.append(group)

        # 将保留的初步文字组合并为最终裁剪组。
        crop_groups = self._merge_horizontal_intervals(
            retained_groups, self._det_crop_group_gap_px
        )

        # 按边距扩充最终裁剪组，并截断到图片有效横向范围。
        crops = []
        for group in crop_groups:
            left = max(0, math.floor(group["x_min"]) - self._det_crop_margin_px)
            right = min(width, math.ceil(group["x_max"]) + self._det_crop_margin_px)
            if left >= right:
                raise RuntimeError("PaddleOCR 检测框无法生成有效横向裁剪区域")
            crops.append({
                "crop_x1": left,
                "crop_x2": right,
                "first_box_indices": list(group["first_box_indices"]),
            })

        # 首次零框时保留完整增强图进入第二次检测。
        fallback_reason = None
        if not polygons:
            fallback_reason = "第一次 DET 未返回文字框"
            crops.append({
                "crop_x1": 0,
                "crop_x2": width,
                "first_box_indices": [],
            })
        return {
            "initial_groups": retained_groups,
            "crop_groups": crop_groups,
            "crops": crops,
            "full_image_fallback": fallback_reason is not None,
            "fallback_reason": fallback_reason,
            "parameters": {
                "det_initial_group_gap_px": self._det_initial_group_gap_px,
                "det_initial_group_min_width_px": self._det_initial_group_min_width_px,
                "det_initial_group_min_height_px": (
                    self._det_initial_group_min_height_px
                ),
                "det_crop_group_gap_px": self._det_crop_group_gap_px,
                "det_crop_margin_px": self._det_crop_margin_px,
            },
        }

    def _collect_detection_crop_candidates(
        self,
        plans: list[dict],
        scores_by_image: list[list[float] | None],
        image_widths: list[int],
    ) -> list[dict]:
        """整理完整裁剪组的原始宽度、边界完整性和检测分数。

        Args:
            plans: 当前批次按原图顺序保存的两层裁剪计划。
            scores_by_image: 与各图原始框一一对应的有效分数或 None。
            image_widths: 各图未补边的实际宽度。

        Returns:
            list[dict]: 按图片和裁剪编号排列的候选，包含宽度组合和选优依据。
        """
        candidates = []
        for plan, scores, image_width in zip(plans, scores_by_image, image_widths):
            for crop in plan["crops"]:
                # 使用原始框索引找回当前裁剪内从左到右的第一层组。
                box_indices = set(crop["first_box_indices"])
                initial_groups = [
                    group for group in plan["initial_groups"]
                    if group["first_box_indices"][0] in box_indices
                ]
                group_widths = [
                    group["x_max"] - group["x_min"] for group in initial_groups
                ]

                # 按第一层组计算中位数，取其中最低值作为候选检测分数。
                group_scores = None
                if scores is not None and initial_groups:
                    group_scores = [
                        float(np.median([
                            scores[index] for index in group["first_box_indices"]
                        ]))
                        for group in initial_groups
                    ]

                # 记录第二层合并后的原始总宽度。
                raw_width = None
                full_margin = False
                if initial_groups:
                    left = initial_groups[0]["x_min"]
                    right = initial_groups[-1]["x_max"]
                    raw_width = right - left

                    # 检查两侧能否完整扩充配置边距。
                    full_margin = (
                        math.floor(left) - self._det_crop_margin_px >= 0
                        and math.ceil(right) + self._det_crop_margin_px <= image_width
                    )

                # 保留候选来源和逐层检测分数。
                candidates.append({
                    "image_index": crop["cycle_image_index"],
                    "crop_index": crop["crop_index"],
                    "raw_width": raw_width,
                    "initial_group_widths": group_widths,
                    "full_margin": full_margin,
                    "initial_group_scores": group_scores,
                    "detection_score": min(group_scores) if group_scores else None,
                    "full_image_fallback": plan["full_image_fallback"],
                })
        return candidates

    def _are_detection_crops_similar(self, candidate: dict, member: dict) -> bool:
        """比较不同图片候选的原始总宽度和从左到右的第一层宽度。"""
        # 同图、整图兜底和只有一个内部组的候选不参与归类。
        if (
            candidate["image_index"] == member["image_index"]
            or len(candidate["initial_group_widths"]) < 2
            or len(member["initial_group_widths"]) < 2
        ):
            return False

        # 比较第二层合并后的原始总宽度。
        maximum_width = max(candidate["raw_width"], member["raw_width"])
        if maximum_width <= 0 or (
            abs(candidate["raw_width"] - member["raw_width"]) / maximum_width
            > self._det_crop_dedup_width_ratio
        ):
            return False

        # 比较候选各自包含的第一层组数。
        if (
            len(candidate["initial_group_widths"])
            != len(member["initial_group_widths"])
        ):
            return False

        # 逐项比较对应宽度，零宽组保守保留。
        for candidate_width, member_width in zip(
            candidate["initial_group_widths"], member["initial_group_widths"]
        ):
            if min(candidate_width, member_width) <= 0 or (
                abs(candidate_width - member_width) / max(candidate_width, member_width)
                > self._det_crop_dedup_width_ratio
            ):
                return False
        return True

    def _select_detection_crops(
        self,
        candidates: list[dict],
        batch_number: int,
        diagnostic_callback: Callable[[dict], None] | None,
    ) -> set[tuple[int, int]]:
        """按全部成员相似归类，依次按完整性、检测分数和图片顺序选优。

        Args:
            candidates: 当前批次的完整第二层候选及其选优依据。
            batch_number: 当前 DET 图片批次编号。
            diagnostic_callback: 可选接收归类、保留结果及选择原因的回调。

        Returns:
            set[tuple[int, int]]: 保留候选的周期图片索引和原始裁剪编号。
        """
        # 新候选必须与类内全部成员相似，包括后续被淘汰的成员。
        similar_classes = []
        for candidate in candidates:
            for members in similar_classes:
                if all(
                    self._are_detection_crops_similar(candidate, member)
                    for member in members
                ):
                    members.append(candidate)
                    break
            else:
                similar_classes.append([candidate])

        # 任一成员分数无效时，全类跳过分数比较。
        retained = set()
        class_diagnostics = [] if diagnostic_callback is not None else None
        for members in similar_classes:
            compare_scores = all(
                member["detection_score"] is not None for member in members
            )

            # 完整性优先，同等完整性按有效分数和原图顺序排序。
            ranked = sorted(
                members,
                key=lambda member: (
                    not member["full_margin"],
                    -member["detection_score"] if compare_scores else 0,
                    member["image_index"],
                    member["crop_index"],
                ),
            )

            # 每类保留配置数量的完整裁剪区域。
            selected = ranked[:self._det_crop_dedup_keep_count]
            retained.update(
                (member["image_index"], member["crop_index"]) for member in selected
            )

            # 仅在诊断开启时整理每个保留候选相对淘汰候选的选择原因。
            if class_diagnostics is not None:
                discarded = ranked[self._det_crop_dedup_keep_count:]
                records = []
                for member in members:
                    kept = (member["image_index"], member["crop_index"]) in retained
                    if not kept:
                        reason = "相似类别内排序未进入保留名额"
                    elif member["full_image_fallback"]:
                        reason = "第一次 DET 零框，整图兜底保留"
                    elif len(member["initial_group_widths"]) < 2:
                        reason = "单个内部文字组，保守保留"
                    elif len(members) == 1:
                        reason = "没有明确相似的其他图片候选"
                    elif not discarded:
                        reason = "类别候选数量未超过保留数量"
                    elif member["full_margin"] != discarded[0]["full_margin"]:
                        reason = "裁剪左右边距完整"
                    elif compare_scores and (
                        member["detection_score"] != discarded[0]["detection_score"]
                    ):
                        reason = "最低第一层组 DET 分数中位数较高"
                    else:
                        reason = "原始图片顺序优先"
                    records.append({
                        **member,
                        "retained": kept,
                        "reason": reason,
                    })
                class_diagnostics.append({
                    "confidence_comparison_used": compare_scores,
                    "candidates": records,
                })

        # 向诊断回调交付批内裁剪数量和选择结果。
        if diagnostic_callback is not None:
            diagnostic_callback({
                "stage": "detection_crop_deduplication",
                "batch_number": batch_number,
                "candidate_count": len(candidates),
                "retained_count": len(retained),
                "discarded_count": len(candidates) - len(retained),
                "width_ratio": self._det_crop_dedup_width_ratio,
                "keep_count": self._det_crop_dedup_keep_count,
                "classes": class_diagnostics,
            })
        return retained

    def _prepare_detection_batch(
        self,
        images: list[np.ndarray],
        batch_start: int,
        diagnostic_callback: Callable[[dict], None] | None,
        timing: dict | None = None,
    ) -> dict:
        """执行一批第一次 DET，保存原始框、分数和裁剪计划。

        Args:
            images: 当前批次的原始增强图片。
            batch_start: 当前批次在周期内的起始图片索引。
            diagnostic_callback: 可选逐阶段诊断回调。
            timing: 接收本批首次结果返回及最终文字区域就绪时间。

        Returns:
            dict: 当前批次的原始框、检测分数及逐图裁剪计划。
        """
        # 第一次检测沿用现有批量补边，去重开启时同时读取检测分数。
        batch_number = batch_start // self._image_batch_size + 1
        scores_by_image = [] if self._det_crop_dedup_enabled else None
        polygons_by_image = self._detect_polygons(
            images,
            diagnostic_callback=diagnostic_callback,
            timing=timing,
            scores_by_image=scores_by_image,
            detection_context={
                "pass_name": "first",
                "batch_number": batch_number,
                "image_indices": list(range(batch_start, batch_start + len(images))),
            },
        )
        # 使用原始框生成每张图片的裁剪计划。
        plans = []
        for image_index, (image, polygons) in enumerate(zip(images, polygons_by_image)):
            cycle_image_index = batch_start + image_index
            plan = self._plan_detection_crops(polygons, image.shape[1])
            plans.append(plan)

            # 为每张裁剪图保留原图索引和实际宽高。
            for crop_index, crop in enumerate(plan["crops"]):
                crop.update({
                    "crop_index": crop_index,
                    "cycle_image_index": cycle_image_index,
                    "width": crop["crop_x2"] - crop["crop_x1"],
                    "height": image.shape[0],
                })
            if diagnostic_callback is not None:
                diagnostic_callback({
                    "stage": "detection_crop_plan",
                    "image_index": cycle_image_index,
                    "plan": plan,
                })

        return {
            "polygons_by_image": polygons_by_image,
            "scores_by_image": scores_by_image,
            "plans": plans,
        }

    def _detect_crop_regions(
        self,
        images: list[np.ndarray],
        batch_start: int,
        prepared_batch: dict,
        direction: int,
        diagnostic_callback: Callable[[dict], None] | None = None,
        timing: dict | None = None,
    ) -> list[TextRegion]:
        """准备去重后的第二次 DET 输入，提取文字行并还原坐标。

        Args:
            images: 当前批次的原始增强图片。
            batch_start: 当前批次在周期内的起始图片索引。
            prepared_batch: 第一次 DET 的框、分数和裁剪计划。
            direction: 已确定的周期方向，只能是 0 或 180。
            diagnostic_callback: 可选逐阶段诊断回调。
            timing: 保存第二次 DET 耗时和最终文字区域就绪时刻。

        Returns:
            正向文字行及其未旋转增强图坐标，按原图位置排列。
        """
        # 按原 DET 图片批次筛选完整第二层裁剪区域。
        plans = prepared_batch["plans"]
        scores_by_image = prepared_batch["scores_by_image"]
        batch_number = batch_start // self._image_batch_size + 1
        regions = []
        retained = None
        if self._det_crop_dedup_enabled:
            crop_candidates = self._collect_detection_crop_candidates(
                plans, scores_by_image, [image.shape[1] for image in images]
            )
            retained = self._select_detection_crops(
                crop_candidates, batch_number, diagnostic_callback
            )

        # 按原始图片和裁剪编号执行保留计划。
        for image_index, (image, plan) in enumerate(zip(images, plans)):
            cycle_image_index = batch_start + image_index

            # 按保留的横向裁剪组独立准备第二次 DET 输入。
            candidates = []
            raw_box_count = 0
            for crop in plan["crops"]:
                if retained is not None and (
                    cycle_image_index, crop["crop_index"]
                ) not in retained:
                    continue
                first_polygons = [
                    prepared_batch["polygons_by_image"][image_index][box_index]
                    for box_index in crop["first_box_indices"]
                ]
                detection_image, inverse_transform, preprocessing = prepare_second_detection_image(
                    image, first_polygons, crop["crop_x1"], crop["crop_x2"], direction
                )

                # 在方向校正、上下背景调整后的图片中重新检测。
                crop_polygons = self._detect_polygons(
                    [detection_image],
                    diagnostic_callback=diagnostic_callback,
                    timing=timing,
                    detection_context={
                        "pass_name": "second",
                        "batch_number": batch_number,
                        "image_indices": [cycle_image_index],
                        "crop_index": crop["crop_index"],
                        "direction": direction,
                        "preprocessing": preprocessing,
                    },
                )[0]

                # 只在当前第二次 DET 输入内合并左右碎框。
                raw_polygons = crop_polygons
                raw_box_count += len(raw_polygons)
                source_indices = []
                crop_polygons = merge_second_detection_boxes(raw_polygons, self._second_det_box_merge, source_indices)

                # 交付合并前后坐标及原框来源。
                if diagnostic_callback is not None:
                    diagnostic_callback({
                        "stage": "second_detection_box_merge",
                        "image_index": cycle_image_index,
                        "crop_index": crop["crop_index"],
                        "raw_polygons": raw_polygons,
                        "polygons": crop_polygons,
                        "source_box_indices": source_indices,
                    })

                # 将第二次四边形还原到当前原始增强图坐标。
                for box_index, polygon in enumerate(crop_polygons):
                    restored_polygon = cv2.transform(polygon[None], inverse_transform)[0]
                    if direction == 180:
                        restored_polygon = restored_polygon[[2, 3, 0, 1]]

                    # 从实际第二次 DET 输入提取正向文字行。
                    text_image = self._crop_polygon(detection_image, polygon)
                    candidates.append({
                        "crop_index": crop["crop_index"],
                        "box_index": box_index,
                        "source_box_indices": source_indices[box_index],
                        "original_polygon": polygon,
                        "text_image": text_image,
                        "polygon": restored_polygon,
                    })

            # 汇总所有裁剪区域的检测框，沿用原有文字框排序。
            sources = {id(candidate["polygon"]): candidate for candidate in candidates}
            ordered = self._sort_polygons(
                [candidate["polygon"] for candidate in candidates]
            )
            final_boxes = []
            for line_index, polygon in enumerate(ordered):
                candidate = sources[id(polygon)]
                text_image = candidate.pop("text_image")
                candidate["crop_valid"] = text_image is not None
                if text_image is not None:
                    # 保留原图位置和正向文字行，图片索引使用周期内编号。
                    regions.append(TextRegion(
                        cycle_image_index, line_index, polygon, text_image
                    ))
                    if diagnostic_callback is not None:
                        final_boxes.append({
                            "line_index": line_index,
                            "polygon": polygon.tolist(),
                            "crop_index": candidate["crop_index"],
                            "box_index": candidate["box_index"],
                            "source_box_indices": candidate["source_box_indices"],
                        })

            # 在本图最终文字裁剪完成后、诊断保存前记录边界。
            if timing is not None:
                timing["final_regions_ready_at"] = perf_counter()

            # 仅在启用诊断时整理可序列化的原始框及还原框。
            if diagnostic_callback is not None:
                diagnostic_callback({
                    "stage": "detection_final",
                    "image_index": cycle_image_index,
                    "summary": {
                        "status": "success",
                        "raw_box_count": raw_box_count,
                        "second_det_raw_box_count": raw_box_count,
                        "second_det_merged_box_count": len(candidates),
                        "box_count": len(final_boxes),
                        "deduplication_applied": False,
                        "deduplication_note": "第二次 DET 框按原规则汇总，不做框级去重",
                        "candidates": [
                            {
                                **candidate,
                                "original_polygon": (
                                    candidate["original_polygon"].tolist()
                                ),
                                "polygon": candidate["polygon"].tolist(),
                            }
                            for candidate in candidates
                        ],
                        "final_boxes": final_boxes,
                    },
                })
        return regions

    def _recognize_regions(
        self,
        regions: list[TextRegion],
        timing: dict | None = None,
    ) -> list[tuple[str, float]]:
        """把当前图片批次的全部文字区域交给官方识别模块分批推理。

        Args:
            regions: 当前图片批次收集的文字区域。
            timing: 接收首次 REC 开始时间和模型调用累计耗时。

        Returns:
            list[tuple[str, float]]  # 与 regions 顺序一致的文字和置信度
        """
        if not regions:
            return []

        # 直接识别第二次 DET 裁出的正向文字行。
        recognition_images = [region.image for region in regions]
        # 在实际模型调用前记录边界，保留异常调用的实际耗时。
        if timing is not None:
            model_started_at = perf_counter()
            timing.setdefault("first_recognition_started_at", model_started_at)
        try:
            results = list(self._recognition.predict(
                input=recognition_images, batch_size=self._recognition_batch_size
            ))
        finally:
            if timing is not None:
                timing["recognition_elapsed_ms"] += (
                    perf_counter() - model_started_at
                ) * 1000
        if len(results) != len(regions):
            raise RuntimeError(
                f"PaddleOCR 识别返回区域数量不一致：输入 {len(regions)} 个，"
                f"输出 {len(results)} 个"
            )

        # 按区域顺序提取识别文字和置信度。
        recognized: list[tuple[str, float]] = []
        for result in results:
            payload = self._payload_from_result(result)
            text = payload.get("rec_text")
            score = payload.get("rec_score")
            if text is None and "rec_texts" in payload:
                text = payload["rec_texts"][0]
            if score is None and "rec_scores" in payload:
                score = payload["rec_scores"][0]
            if text is None or score is None:
                raise RuntimeError("PaddleOCR 识别结果格式错误")
            recognized.append((str(text), float(score)))
        return recognized

    def predict_cycle(
        self,
        images: list[np.ndarray],
        *,
        diagnostic_callback: Callable[[dict], None] | None = None,
    ) -> tuple[list[list[OCRLine]], int | None]:
        """完成全周期首次检测、文字组判向、裁剪重检和分批识别。

        Args:
            images: 按原始帧顺序排列的本周期增强图片。
            diagnostic_callback: 接收 DET、判向、REC 和周期耗时的诊断回调。

        Returns:
            与输入图片一一对应的原图坐标文字行，以及本轮方向。空输入时方向为 None。
            有输入且方向未知时抛出 TextOrientationUnknownError，不执行第二次 DET 和 REC。
        """
        if not images:
            return (
                [],
                None,
            )

        # 本周期的检测计划、方向结果和计时仅保存在当前调用内。
        prepared_batches = []
        orientation_report = None
        failure_stage = "第一次 DET"
        cycle_failed = False
        cycle_timing = {"recognition_elapsed_ms": 0.0}
        output = [[] for image in images]
        try:
            # 先完成全部图片的第一次 DET，保存每批实际处理耗时。
            for batch_start in range(0, len(images), self._image_batch_size):
                batch_images = images[batch_start:batch_start + self._image_batch_size]
                batch_timing = {}
                started_at = perf_counter()
                prepared = self._prepare_detection_batch(
                    batch_images, batch_start, diagnostic_callback, batch_timing
                )
                first_elapsed_ms = (perf_counter() - started_at) * 1000
                prepared.update({
                    "batch_start": batch_start,
                    "timing": batch_timing,
                    "first_processing_elapsed_ms": first_elapsed_ms,
                    "planning_elapsed_ms": (
                        perf_counter() - batch_timing["first_detection_returned_at"]
                    ) * 1000,
                })
                prepared_batches.append(prepared)
                cycle_timing.setdefault(
                    "first_detection_returned_at",
                    batch_timing["first_detection_returned_at"],
                )

            # 使用同图内的文字组决定方向，不拼接其他图片的文字组。
            failure_stage = "文字组判向"
            started_at = perf_counter()
            orientation_report = determine_group_orientation(
                [plan for batch in prepared_batches for plan in batch["plans"]],
            )
            orientation_report["elapsed_ms"] = (perf_counter() - started_at) * 1000
            direction = orientation_report["direction"]
            logger.debug("文字组判向结果：%s", orientation_report)
            if diagnostic_callback is not None:
                diagnostic_callback({"stage": "orientation", **orientation_report})
            if direction is None:
                raise TextOrientationUnknownError("无法确定文字方向。")

            # 沿用原批次去重和裁剪计划，方向矫正后再执行第二次 DET。
            failure_stage = "第二次 DET"
            for prepared in prepared_batches:
                batch_start = prepared["batch_start"]
                batch_images = images[batch_start:batch_start + self._image_batch_size]
                batch_timing = prepared["timing"]
                started_at = perf_counter()
                regions = self._detect_crop_regions(
                    batch_images, batch_start, prepared, direction,
                    diagnostic_callback, batch_timing,
                )
                second_elapsed_ms = (perf_counter() - started_at) * 1000
                prepared["regions"] = regions
                batch_timing["intermediate_elapsed_ms"] = (
                    prepared["planning_elapsed_ms"] + second_elapsed_ms
                )
                cycle_timing["all_detection_ready_at"] = (
                    batch_timing["final_regions_ready_at"]
                )

                # 分别记录两段实际执行时间，不累计等待其他批次的间隔。
                if diagnostic_callback is not None:
                    diagnostic_callback({
                        "stage": "detection",
                        "batch_number": batch_start // self._image_batch_size + 1,
                        "start_index": batch_start,
                        "image_count": len(batch_images),
                        "elapsed_ms": (
                            prepared["first_processing_elapsed_ms"] + second_elapsed_ms
                        ),
                        "regions": regions,
                        "timing": {
                            name: value for name, value in batch_timing.items()
                            if name.endswith("_ms")
                        },
                    })

            # 按原 DET 图片批次执行 REC，文字行不再旋转。
            failure_stage = "REC"
            for prepared in prepared_batches:
                batch_start = prepared["batch_start"]
                regions = prepared["regions"]
                started_at = perf_counter()
                recognized = self._recognize_regions(regions, cycle_timing)
                for region, (text, score) in zip(regions, recognized):
                    output[region.image_index].append(OCRLine(
                        text=text,
                        bbox=[
                            int(np.min(region.polygon[:, 0])),
                            int(np.min(region.polygon[:, 1])),
                            int(np.max(region.polygon[:, 0])),
                            int(np.max(region.polygon[:, 1])),
                        ],
                        confidence=score,
                    ))

                # 交付实际执行 REC 的批次及逐图文字行。
                if diagnostic_callback is not None and regions:
                    batch_end = min(batch_start + self._image_batch_size, len(images))
                    diagnostic_callback({
                        "stage": "recognition",
                        "batch_number": batch_start // self._image_batch_size + 1,
                        "start_index": batch_start,
                        "image_count": batch_end - batch_start,
                        "region_count": len(regions),
                        "recognition_batch_size": self._recognition_batch_size,
                        "elapsed_ms": (perf_counter() - started_at) * 1000,
                        "raw_lines": output[batch_start:batch_end],
                    })
            return (
                output,
                direction,
            )
        except TextOrientationUnknownError:
            raise
        except Exception as exception:
            # 模型故障继续抛给原有故障流程，不转为方向未知。
            cycle_failed = True
            if diagnostic_callback is not None and orientation_report is None:
                diagnostic_callback({
                    "stage": "orientation",
                    "status": "failed",
                    "direction": None,
                    "reason": str(exception),
                    "elapsed_ms": 0.0,
                    "image_index": None,
                    "selected": None,
                    "candidates": [],
                })
            raise
        finally:
            # 仅累计已完成批次的实际中间处理时间，保留周期连续时间。
            if diagnostic_callback is not None:
                recognition_started_at = cycle_timing.get(
                    "first_recognition_started_at"
                )
                first_returned_at = cycle_timing.get("first_detection_returned_at")
                all_ready_at = cycle_timing.get("all_detection_ready_at")
                diagnostic_callback({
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
                })
