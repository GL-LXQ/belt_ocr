from __future__ import annotations

import logging
import math
import os
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from time import perf_counter
from typing import Any

import cv2
import numpy as np

from ..config import OCRConfig
from ..types import OCRLine, TextOrientationUnknownError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TextRegion:
    """保存文字区域及其来源图片和原始检测框。"""

    image_index: int
    line_index: int
    polygon: np.ndarray
    image: np.ndarray
    initial_group_index: int | None = None


class PaddleOCRBackend:
    """使用 PaddleOCR 独立检测和识别模块执行跨图片文字区域批量识别。"""

    def __init__(self, configuration: OCRConfig, *, edge_margin_px: int = 3):
        """按配置加载并复用文字检测、方向分类和识别模型。

        Args:
            configuration: OCR 模型、设备、批大小及检测参数配置。
            edge_margin_px: 候选排序复用的边缘像素范围，按增强图尺寸比较。

        Returns:
            None  # 三个模型已加载并可重复执行推理
        """
        # 在导入 PaddleOCR 前设置项目模型缓存目录。
        model_cache_directory = (
            Path(__file__).resolve().parents[3] / ".cache" / "paddlex"
        )
        os.environ.setdefault("PADDLE_PDX_CACHE_HOME", str(model_cache_directory))

        try:
            from paddleocr import (
                TextDetection,
                TextLineOrientationClassification,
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

        # 按现有设备和推理引擎配置加载方向分类模型。
        orientation_kwargs: dict[str, Any] = {
            "model_name": configuration.orientation_model,
            "device": configuration.device,
            "enable_hpi": configuration.enable_hpi,
            "enable_mkldnn": configuration.enable_mkldnn,
            "topk": 1,
        }

        # 应用自定义模型目录和统一推理引擎。
        if configuration.detection_model_dir:
            detection_kwargs["model_dir"] = configuration.detection_model_dir
        if configuration.recognition_model_dir:
            recognition_kwargs["model_dir"] = configuration.recognition_model_dir
        if configuration.engine:
            detection_kwargs["engine"] = configuration.engine
            recognition_kwargs["engine"] = configuration.engine
            orientation_kwargs["engine"] = configuration.engine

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

        # 加载三个长期复用的模型并保存批量和置信度设置。
        self._detection = TextDetection(**detection_kwargs, **self._detection_kwargs)
        self._orientation = TextLineOrientationClassification(**orientation_kwargs)
        self._recognition = TextRecognition(**recognition_kwargs)
        self._image_batch_size = configuration.image_batch_size
        self._recognition_batch_size = configuration.recognition_batch_size
        # 保存两阶段检测的横向聚合配置。
        self._two_stage_det_enabled = configuration.two_stage_det_enabled
        self._det_initial_group_gap_px = configuration.det_initial_group_gap_px
        self._det_crop_group_gap_px = configuration.det_crop_group_gap_px
        self._det_crop_margin_px = configuration.det_crop_margin_px

        # 保存当前图片批次内的裁剪去重配置。
        self._det_crop_dedup_enabled = configuration.det_crop_dedup_enabled
        self._det_crop_dedup_width_ratio = configuration.det_crop_dedup_width_ratio
        self._det_crop_dedup_keep_count = configuration.det_crop_dedup_keep_count

        self._edge_margin_px = edge_margin_px
        self._orientation_confidence_threshold = (
            configuration.orientation_confidence_threshold
        )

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

    def _detect_regions(
        self, images: list[np.ndarray], timing: dict | None = None
    ) -> list[TextRegion]:
        """执行原有单次检测并按官方顺序裁剪文字区域。"""
        polygons_by_image = self._detect_polygons(images, timing=timing)
        regions: list[TextRegion] = []
        for image_index, polygons in enumerate(polygons_by_image):
            for line_index, polygon in enumerate(self._sort_polygons(polygons)):
                crop = self._crop_polygon(images[image_index], polygon)
                if crop is not None:
                    regions.append(TextRegion(image_index, line_index, polygon, crop))
        return regions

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

        # 依次完成初步文字组和最终裁剪组的连续聚合。
        grouping_layers = []
        for gap in (self._det_initial_group_gap_px, self._det_crop_group_gap_px):
            intervals = self._merge_horizontal_intervals(intervals, gap)
            grouping_layers.append(intervals)

        # 按边距扩充最终裁剪组，并截断到图片有效横向范围。
        crops = []
        for group in grouping_layers[1]:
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
            "initial_groups": grouping_layers[0],
            "crop_groups": grouping_layers[1],
            "crops": crops,
            "full_image_fallback": fallback_reason is not None,
            "fallback_reason": fallback_reason,
            "parameters": {
                "det_initial_group_gap_px": self._det_initial_group_gap_px,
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

    def _detect_two_stage_regions(
        self,
        images: list[np.ndarray],
        batch_start: int,
        diagnostic_callback: Callable[[dict], None] | None,
        timing: dict | None = None,
    ) -> list[TextRegion]:
        """按批收集和筛选裁剪计划，再逐张重检并汇总最终文字区域。

        Args:
            images: 当前批次的原始增强图片。
            batch_start: 当前批次在周期内的起始图片索引。
            diagnostic_callback: 可选逐阶段诊断回调。
            timing: 接收本批首次结果返回及最终文字区域就绪时间。

        Returns:
            list[TextRegion]: 第二次检测还原并排序后的有效文字区域。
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
        # 标记后续横向聚合和裁剪检测所属阶段。
        regions = []
        plans = []
        if timing is not None:
            timing["failure_stage"] = "第二次 DET"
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

        # 收齐当前图片批次的计划，再筛选完整第二层裁剪区域。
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

            # 各裁剪图独立调用同一模型，保持完整高度和原始像素。
            candidates = []
            for crop in plan["crops"]:
                if retained is not None and (
                    cycle_image_index, crop["crop_index"]
                ) not in retained:
                    continue
                cropped_image = image[:, crop["crop_x1"]:crop["crop_x2"]]
                crop_polygons = self._detect_polygons(
                    [cropped_image],
                    diagnostic_callback=diagnostic_callback,
                    timing=timing,
                    detection_context={
                        "pass_name": "second",
                        "batch_number": batch_number,
                        "image_indices": [cycle_image_index],
                        "crop_index": crop["crop_index"],
                    },
                )[0]

                # 将第二次四边形还原到当前原始增强图坐标。
                for box_index, polygon in enumerate(crop_polygons):
                    restored_polygon = polygon.copy()
                    restored_polygon[:, 0] += crop["crop_x1"]
                    candidates.append({
                        "crop_index": crop["crop_index"],
                        "box_index": box_index,
                        "original_polygon": polygon,
                        "polygon": restored_polygon,
                    })

            # 汇总所有裁剪区域的检测框，沿用原有文字框排序。
            sources = {id(candidate["polygon"]): candidate for candidate in candidates}
            ordered = self._sort_polygons(
                [candidate["polygon"] for candidate in candidates]
            )
            final_boxes = []
            for line_index, polygon in enumerate(ordered):
                text_image = self._crop_polygon(image, polygon)
                candidate = sources[id(polygon)]
                candidate["crop_valid"] = text_image is not None
                if text_image is not None:
                    # 按还原后的 X 重叠长度关联初步组，并列时保留靠左组。
                    left = float(np.min(polygon[:, 0]))
                    right = float(np.max(polygon[:, 0]))
                    overlaps = [
                        max(0.0, min(right, group["x_max"]) - max(left, group["x_min"]))
                        for group in plan["initial_groups"]
                    ]
                    initial_group_index = None
                    if overlaps and max(overlaps) > 0:
                        initial_group_index = max(range(len(overlaps)), key=overlaps.__getitem__)

                    # 保留有效最终框及其归组结果，未匹配框交给 CLS 兜底分组。
                    regions.append(
                        TextRegion(image_index, line_index, polygon, text_image, initial_group_index)
                    )
                    if diagnostic_callback is not None:
                        final_boxes.append({
                            "line_index": line_index,
                            "polygon": polygon.tolist(),
                            "crop_index": candidate["crop_index"],
                            "box_index": candidate["box_index"],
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
                        "raw_box_count": len(candidates),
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
        direction: int = 0,
        timing: dict | None = None,
    ) -> list[tuple[str, float]]:
        """把当前图片批次的全部文字区域交给官方识别模块分批推理。

        Args:
            regions: 当前图片批次收集的文字区域。
            direction: 本周期已确认的文字方向，180 时只旋转文字裁剪图。
            timing: 接收首次 REC 开始时间和模型调用累计耗时。

        Returns:
            list[tuple[str, float]]  # 与 regions 顺序一致的文字和置信度
        """
        if not regions:
            return []

        # 按周期方向处理全部文字裁剪图，保持检测框和区域顺序不变。
        recognition_images = [
            cv2.rotate(region.image, cv2.ROTATE_180)
            if direction == 180 else region.image
            for region in regions
        ]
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

    @staticmethod
    def _order_group_orientation_regions(regions: list[TextRegion]) -> list[TextRegion]:
        """按上下位置选出首选行，再从中间向两侧安排剩余行。

        Args:
            regions: 同一张图、同一文字组中的最终有效检测框。

        Returns:
            首选行在前、所有其他行不重复排列的候选列表。
        """
        # 按检测框的纵向中心排序，保留真实上下位置。
        ordered_regions = sorted(regions, key=lambda region: float(
            np.min(region.polygon[:, 1]) + np.max(region.polygon[:, 1])
        ))
        row_count = len(ordered_regions)
        middle_position = (row_count - 1) / 2
        row_indices = sorted(
            range(row_count), key=lambda index: (abs(index - middle_position), index)
        )

        # 两行时优先较高行，其他偶数行优先中间两行中较矮的一行。
        if row_count % 2 == 0:
            first_region = ordered_regions[row_indices[0]]
            second_region = ordered_regions[row_indices[1]]
            first_height = float(np.ptp(first_region.polygon[:, 1]))
            second_height = float(np.ptp(second_region.polygon[:, 1]))
            choose_second = (
                second_height > first_height if row_count == 2
                else second_height < first_height
            )
            if choose_second:
                row_indices[0], row_indices[1] = row_indices[1], row_indices[0]
        return [ordered_regions[index] for index in row_indices]

    def _select_orientation_regions(self, regions: list[TextRegion]) -> list[TextRegion]:
        """按文字组宽度、行数和组内位置安排整个周期的 CLS 候选。

        Args:
            regions: 最终 DET 裁剪出的有效区域及其初步文字组编号。

        Returns:
            各组首选行在前、剩余行在后的候选列表，不重复使用文本框。
        """
        # 将不同图片的检测框分别归组，不合并重复拍摄的文字行数。
        regions_by_image = {}
        for region in regions:
            regions_by_image.setdefault(region.image_index, []).append(region)
        text_groups = []
        for image_regions in regions_by_image.values():
            matched_groups = {}
            unmatched_regions = []
            for region in image_regions:
                if region.initial_group_index is None:
                    unmatched_regions.append(region)
                else:
                    matched_groups.setdefault(region.initial_group_index, []).append(region)
            text_groups.extend(matched_groups.values())

            # 单次 DET 或未匹配初步组的最终框，复用横向间距合并逻辑。
            intervals = [{
                "x_min": float(np.min(region.polygon[:, 0])),
                "x_max": float(np.max(region.polygon[:, 0])),
                "first_box_indices": [index],
            } for index, region in enumerate(unmatched_regions)]
            fallback_groups = self._merge_horizontal_intervals(intervals, self._det_initial_group_gap_px)
            text_groups.extend([
                [unmatched_regions[index] for index in group["first_box_indices"]]
                for group in fallback_groups
            ])

        # 用最终框宽度的中位数排序，避免单个异常宽框主导组顺序。
        text_groups.sort(key=lambda group: -float(np.median([
            np.ptp(region.polygon[:, 0]) for region in group
        ])))
        ordered_groups = [self._order_group_orientation_regions(group) for group in text_groups]
        preferred_indices = [
            index for index, group in enumerate(ordered_groups) if len(group) >= 2
        ][:2]

        # 优先两个多行长文字组，再按宽度补齐其他组的首选行。
        first_choice_indices = preferred_indices + [
            index for index in range(len(ordered_groups)) if index not in preferred_indices
        ]
        candidates = [ordered_groups[index][0] for index in first_choice_indices]

        # 各组首选行全部用完后，按组宽从中间向两侧使用剩余行。
        for group in ordered_groups:
            candidates.extend(group[1:])
        return candidates

    def _classify_orientation(
        self,
        regions: list[TextRegion],
        diagnostic_results: list[dict] | None = None,
    ) -> list[int]:
        """批量分类文字方向，仅返回达到置信度阈值的方向。

        Args:
            regions: 本轮选择的一到两个新文字区域。
            diagnostic_results: 调试时接收本轮已经取得的分类结果。

        Returns:
            list[int]: 可靠判断的角度，每项为 0 或 180。
        """
        results = list(self._orientation.predict(
            input=[region.image for region in regions], batch_size=len(regions)
        ))
        if len(results) != len(regions):
            raise RuntimeError("PaddleOCR 方向分类返回区域数量不一致")

        # 按官方标签读取每个样本的方向和置信度。
        direction_labels = {
            "0_degree": 0,
            "180_degree": 180,
        }
        reliable_directions = []
        for region, result in zip(regions, results):
            payload = self._payload_from_result(result)
            label = payload["label_names"][0]
            score = float(payload["scores"][0])
            if label not in direction_labels or not 0 <= score <= 1:
                raise RuntimeError("PaddleOCR 方向分类结果格式错误")
            if score >= self._orientation_confidence_threshold:
                reliable_directions.append(direction_labels[label])

            # 仅为诊断请求保存候选来源、方向和可靠性。
            if diagnostic_results is not None:
                diagnostic_results.append({
                    "image_index": region.image_index,
                    "line_index": region.line_index,
                    "direction": direction_labels[label],
                    "confidence": score,
                    "reliable": score >= self._orientation_confidence_threshold,
                })
        return reliable_directions

    def predict_cycle(
        self,
        images: list[np.ndarray],
        *,
        diagnostic_callback: Callable[[dict], None] | None = None,
        classification_callback: Callable[[dict], None] | None = None,
    ) -> list[list[OCRLine]]:
        """检测本周期全部图片，确认统一方向后按原批次执行识别。

        Args:
            images: 本周期按帧顺序排列的增强图片。
            diagnostic_callback: 接收输入区域、批次结果、方向统计和周期耗时的回调。
            classification_callback: 仅接收 CLS 输入、结果和方向统计的生产回调。

        Returns:
            list[list[OCRLine]]: 与输入图片一一对应的文字行。
            方向无法确定时抛出 TextOrientationUnknownError。
        """
        # 为本次调用建立独立的方向判断和耗时统计。
        direction = None
        classification_call_count = 0
        classification_elapsed_ms = 0.0
        detected_batches = []
        all_regions = []
        candidates = []
        orientation_status = "unknown"
        orientation_reason = None
        orientation_reported = False
        orientation_callback = classification_callback or diagnostic_callback

        # 仅为诊断请求保留周期边界，不在后端实例上共享计时状态。
        cycle_timing = {
            "recognition_elapsed_ms": 0.0,
            "failure_stage": "DET",
        } if diagnostic_callback is not None else None
        batch_timing = None
        intermediate_elapsed_ms = 0.0
        cycle_failed = False
        try:
            if not images:
                orientation_reason = "没有输入图片。"
                return []

            # 按现有图片批大小检测，保存最终裁剪图和全周期图片索引。
            for batch_start in range(0, len(images), self._image_batch_size):
                batch = images[batch_start:batch_start + self._image_batch_size]
                batch_timing = {} if diagnostic_callback is not None else None
                if cycle_timing is not None:
                    cycle_timing["failure_stage"] = "DET"
                    batch_timing["failure_stage"] = (
                        "第一次 DET" if self._two_stage_det_enabled else "DET"
                    )
                detection_started_at = (
                    perf_counter() if diagnostic_callback is not None else 0.0
                )
                if self._two_stage_det_enabled:
                    detected_regions = self._detect_two_stage_regions(
                        batch, batch_start, diagnostic_callback, batch_timing
                    )
                else:
                    detected_regions = self._detect_regions(batch, batch_timing)
                    if batch_timing is not None:
                        batch_timing["final_regions_ready_at"] = perf_counter()
                regions = [
                    replace(region, image_index=region.image_index + batch_start)
                    for region in detected_regions
                ]
                detected_batches.append(regions)
                all_regions.extend(regions)

                # 记录周期首个返回时刻和当前批次就绪时刻。
                if diagnostic_callback is not None:
                    cycle_timing.setdefault(
                        "first_detection_returned_at",
                        batch_timing["first_detection_returned_at"],
                    )
                    cycle_timing["all_detection_ready_at"] = (
                        batch_timing["final_regions_ready_at"]
                    )

                    # 累加已完成批次的中间处理时间。
                    if self._two_stage_det_enabled:
                        batch_timing["intermediate_elapsed_ms"] = (
                            batch_timing["final_regions_ready_at"]
                            - batch_timing["first_detection_returned_at"]
                        ) * 1000
                        intermediate_elapsed_ms += batch_timing[
                            "intermediate_elapsed_ms"
                        ]

                    # 交付本批检测区域和耗时。
                    diagnostic_callback({
                        "stage": "detection",
                        "batch_number": batch_start // self._image_batch_size + 1,
                        "start_index": batch_start,
                        "image_count": len(batch),
                        "elapsed_ms": (perf_counter() - detection_started_at) * 1000,
                        "regions": regions,
                        "two_stage_det_enabled": self._two_stage_det_enabled,
                        "timing": {
                            name: value for name, value in batch_timing.items()
                            if name.endswith("_ms")
                        },
                    })

            # 按统一候选顺序补足可靠结果，最多调用三轮 CLS。
            if cycle_timing is not None:
                cycle_timing["failure_stage"] = "CLS"
            candidates = self._select_orientation_regions(all_regions)
            reliable_directions = []
            used_candidate_count = 0
            for round_number in range(1, 4):
                required_count = 2 - len(reliable_directions)
                selected_regions = candidates[
                    used_candidate_count:used_candidate_count + required_count
                ]
                if len(selected_regions) < required_count:
                    orientation_reason = (
                        "有效文字框不足两个，未执行 CLS。"
                        if round_number == 1
                        else "可靠判断不足两个，补充文字框不足。"
                    )
                    raise TextOrientationUnknownError("无法确定文字方向。")
                used_candidate_count += required_count

                # 记录本轮补判原因及实际输入，不重新裁剪文字框。
                supplemental_reason = None
                if round_number > 1:
                    supplemental_reason = (
                        "仅有一个可靠判断，补充一个文字框。"
                        if required_count == 1
                        else "尚无可靠判断，补充两个文字框。"
                    )
                classification_diagnostics = [] if orientation_callback else None
                if orientation_callback is not None:
                    orientation_callback({
                        "stage": "classification_input",
                        "call_number": round_number,
                        "regions": selected_regions,
                    })

                # 执行本轮分类并累计可靠方向。
                classification_started_at = perf_counter()
                classification_call_count += 1
                try:
                    reliable_directions.extend(self._classify_orientation(
                        selected_regions, classification_diagnostics
                    ))
                finally:
                    # 累计本轮模型调用的实际耗时。
                    classification_round_elapsed_ms = (
                        perf_counter() - classification_started_at
                    ) * 1000
                    classification_elapsed_ms += classification_round_elapsed_ms

                # 交付全部真实置信度，包括未达到阈值的结果。
                if orientation_callback is not None:
                    orientation_callback({
                        "stage": "classification",
                        "call_number": round_number,
                        "supplemental": round_number > 1,
                        "reason": supplemental_reason,
                        "candidate_count": len(selected_regions),
                        "confidence_threshold": self._orientation_confidence_threshold,
                        "elapsed_ms": classification_round_elapsed_ms,
                        "candidates": classification_diagnostics,
                    })

                # 可靠方向冲突时立即复核，两个可靠同向结果到齐后停止。
                if len(set(reliable_directions)) > 1:
                    orientation_reason = (
                        "可靠方向发生冲突。" if round_number == 1
                        else "补判后可靠方向发生冲突。"
                    )
                    raise TextOrientationUnknownError("无法确定文字方向。")
                if len(reliable_directions) == 2:
                    direction = reliable_directions[0]
                    break
            else:
                orientation_reason = "三轮 CLS 后仍不足两个可靠一致判断。"
                raise TextOrientationUnknownError("无法确定文字方向。")

            # 确定周期方向后立即报告，再执行文字识别。
            if orientation_callback is not None:
                orientation_reported = True
                orientation_callback({
                    "stage": "orientation",
                    "status": "reliable",
                    "direction": direction,
                    "cls_calls": classification_call_count,
                    "elapsed_ms": classification_elapsed_ms,
                    "candidate_count": len(candidates),
                    "reason": None,
                })

            # 统一裁剪图方向后按原检测批次识别，保留原始框坐标。
            output: list[list[OCRLine]] = [[] for _ in images]
            if cycle_timing is not None:
                cycle_timing["failure_stage"] = "REC"
            for batch_index, regions in enumerate(detected_batches):
                recognition_started_at = (
                    perf_counter() if diagnostic_callback is not None else 0.0
                )
                recognized = self._recognize_regions(regions, direction, cycle_timing)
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

                # 向调试调用方提供实际调用 REC 的批次及原始文字行。
                if diagnostic_callback is not None and regions:
                    batch_start = batch_index * self._image_batch_size
                    batch_end = min(batch_start + self._image_batch_size, len(images))
                    diagnostic_callback({
                        "stage": "recognition",
                        "batch_number": batch_index + 1,
                        "start_index": batch_start,
                        "image_count": batch_end - batch_start,
                        "region_count": len(regions),
                        "recognition_batch_size": self._recognition_batch_size,
                        "elapsed_ms": (perf_counter() - recognition_started_at) * 1000,
                        "raw_lines": output[batch_start:batch_end],
                    })
            return output
        except TextOrientationUnknownError:
            raise
        except Exception as exception:
            # 模型执行异常单独记录为失败并继续向调用方抛出。
            cycle_failed = True
            orientation_status = "failed"
            orientation_reason = str(exception)
            raise
        finally:
            # 汇总本周期的最终方向、分类调用次数和耗时合计。
            logger.debug(
                "OCR文字方向判断，方向：%s，分类调用：%s次，耗时：%.1fms",
                f"{direction}°" if direction is not None else "无法确定",
                classification_call_count,
                classification_elapsed_ms,
            )

            # 在方向未知或模型异常时也交付已完成的方向统计。
            if orientation_callback is not None and not orientation_reported:
                orientation_callback({
                    "stage": "orientation",
                    "status": orientation_status,
                    "direction": direction,
                    "cls_calls": classification_call_count,
                    "elapsed_ms": classification_elapsed_ms,
                    "candidate_count": len(candidates),
                    "reason": orientation_reason,
                })

            # 交付周期真实边界的差值，未进入 REC 时保留空值。
            if cycle_timing is not None:
                recognition_started_at = cycle_timing.get(
                    "first_recognition_started_at"
                )
                timing_summary = {
                    "detection_to_recognition_elapsed_ms": None,
                    "recognition_elapsed_ms": cycle_timing["recognition_elapsed_ms"],
                    "recognition_started": recognition_started_at is not None,
                    "failure_stage": None,
                    "elapsed_scope": "调试实际经过时间，含区间内诊断回调及写盘",
                    "detection_model_scope": "模型调用含包装器及内部概率图导出，非纯推理",
                }

                # 保留失败位置，并在真实进入 REC 后计算周期区间。
                if cycle_failed:
                    timing_summary["failure_stage"] = (
                        batch_timing["failure_stage"]
                        if cycle_timing["failure_stage"] == "DET" and batch_timing
                        else cycle_timing["failure_stage"]
                    )
                if recognition_started_at is not None:
                    timing_summary["detection_to_recognition_elapsed_ms"] = (
                        recognition_started_at - cycle_timing["all_detection_ready_at"]
                    ) * 1000

                # 从首批检测框解析完成时刻计算周期连续时间。
                if self._two_stage_det_enabled:
                    timing_summary["intermediate_elapsed_ms"] = intermediate_elapsed_ms
                    first_detection_elapsed_ms = None
                    if recognition_started_at is not None:
                        first_detection_elapsed_ms = (
                            recognition_started_at
                            - cycle_timing["first_detection_returned_at"]
                        ) * 1000
                    timing_summary["first_detection_to_recognition_elapsed_ms"] = (
                        first_detection_elapsed_ms
                    )
                diagnostic_callback({
                    "stage": "cycle_timing",
                    **timing_summary,
                })
