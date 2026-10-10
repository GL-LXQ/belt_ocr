from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import cv2
import numpy as np

from ..config import OCRConfig
from ..types import OCRLine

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

    def __init__(self, cfg: OCRConfig):
        """按配置加载并复用独立文字检测、识别模型。

        Args:
            cfg: OCR 模型、设备、批大小及检测参数配置。

        Returns:
            None  # 两个模型已加载并可重复执行推理
        """
        try:
            from paddleocr import TextDetection, TextRecognition
        except ImportError as exc:
            raise RuntimeError("未安装 PaddleOCR/PaddlePaddle。请在项目根目录运行 uv sync。") from exc
        detection_kwargs: dict[str, Any] = {
            "model_name": cfg.detection_model, "device": cfg.device,
            "enable_hpi": cfg.enable_hpi, "enable_mkldnn": cfg.enable_mkldnn,
        }
        recognition_kwargs: dict[str, Any] = {
            "model_name": cfg.recognition_model, "device": cfg.device,
            "enable_hpi": cfg.enable_hpi, "enable_mkldnn": cfg.enable_mkldnn,
        }
        if cfg.detection_model_dir:
            detection_kwargs["model_dir"] = cfg.detection_model_dir
        if cfg.recognition_model_dir:
            recognition_kwargs["model_dir"] = cfg.recognition_model_dir
        if cfg.engine:
            detection_kwargs["engine"] = cfg.engine
            recognition_kwargs["engine"] = cfg.engine
        self._detection_kwargs = {
            name: value for name, value in (
                ("limit_side_len", cfg.text_det_limit_side_len),
                ("limit_type", cfg.text_det_limit_type),
                ("thresh", cfg.text_det_thresh),
                ("box_thresh", cfg.text_det_box_thresh),
                ("unclip_ratio", cfg.text_det_unclip_ratio),
            ) if value is not None
        }
        self._detection = TextDetection(**detection_kwargs, **self._detection_kwargs)
        self._recognition = TextRecognition(**recognition_kwargs)
        self._image_batch_size = cfg.image_batch_size
        self._recognition_batch_size = cfg.recognition_batch_size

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
        if warped.shape[0] / warped.shape[1] >= 1.5:
            warped = np.rot90(warped)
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

    def _detect_regions(self, images: list[np.ndarray]) -> list[TextRegion]:
        """检测当前图片批次并收集所有图片的文字区域。

        Args:
            images: 已完成 ROI、过滤和增强的图片。

        Returns:
            list[TextRegion]  # 当前图片批次内按图片和行顺序排列的区域
        """
        kwargs = {"input": images, "batch_size": self._image_batch_size, **self._detection_kwargs}
        detection_results = list(self._detection.predict(**kwargs))
        if len(detection_results) != len(images):
            raise RuntimeError(f"PaddleOCR 检测返回图片数量不一致：输入 {len(images)} 张，输出 {len(detection_results)} 张")
        regions: list[TextRegion] = []
        for image_index, result in enumerate(detection_results):
            payload = self._payload_from_result(result)
            polygons = [self._ordered_polygon(item) for item in payload.get("dt_polys", [])]
            for line_index, polygon in enumerate(self._sort_polygons(polygons)):
                crop = self._crop_polygon(images[image_index], polygon)
                if crop is not None:
                    regions.append(TextRegion(image_index, line_index, polygon, crop))
        return regions

    def _recognize_regions(self, regions: list[TextRegion]) -> list[tuple[str, float]]:
        """把当前图片批次的全部文字区域交给官方识别模块分批推理。

        Args:
            regions: 当前图片批次收集的文字区域。

        Returns:
            list[tuple[str, float]]  # 与 regions 顺序一致的文字和置信度
        """
        if not regions:
            return []
        results = list(self._recognition.predict(input=[region.image for region in regions],
                                                 batch_size=self._recognition_batch_size))
        if len(results) != len(regions):
            raise RuntimeError(f"PaddleOCR 识别返回区域数量不一致：输入 {len(regions)} 个，输出 {len(results)} 个")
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

    def predict_batch(self, images: list[np.ndarray]) -> list[list[OCRLine]]:
        """跨图片收集文字区域并返回每张图片的 OCR 文字行。

        Args:
            images: 已完成 ROI 裁剪和预处理的图片列表。

        Returns:
            list[list[OCRLine]]  # 每个内层列表对应一张输入图片
        """
        if not images:
            return []
        regions = self._detect_regions(images)
        recognized = self._recognize_regions(regions)
        output: list[list[OCRLine]] = [[] for _ in images]
        for region, (text, score) in zip(regions, recognized):
            output[region.image_index].append(OCRLine(
                text=text,
                bbox=[int(np.min(region.polygon[:, 0])), int(np.min(region.polygon[:, 1])),
                      int(np.max(region.polygon[:, 0])), int(np.max(region.polygon[:, 1]))],
                confidence=score,
            ))
        logger.debug("OCR跨图片批量识别完成 image_count=%s region_count=%s recognition_batch_size=%s",
                     len(images), len(regions), self._recognition_batch_size)
        return output

    def predict(self, image: np.ndarray) -> list[OCRLine]:
        """识别单张图片并返回文字行。

        Args:
            image: 已完成 ROI 裁剪和预处理的图片数组。

        Returns:
            list[OCRLine]  # 当前图片检测到的文字行
        """
        results = self.predict_batch([image])
        return results[0] if results else []
