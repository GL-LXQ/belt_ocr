from __future__ import annotations

import logging
from typing import Any

import numpy as np

from ..config import OCRConfig
from ..types import OCRLine


logger = logging.getLogger(__name__)


class PaddleOCRBackend:
    """加载并复用 PaddleOCR 模型，将推理结果转换为文字行。"""

    def __init__(self, cfg: OCRConfig):
        """按配置加载文字检测和识别模型。

        Args:
            cfg: OCR 模型、设备及检测参数。

        Returns:
            返回示例：
                None  # OCR 模型已加载，可重复执行推理
        """
        # 导入推理依赖，缺少依赖时提示安装方法。
        try:
            from paddleocr import PaddleOCR
            from paddlex.inference import load_pipeline_config
        except ImportError as exc:
            raise RuntimeError(
                "未安装 PaddleOCR/PaddlePaddle。请在项目根目录运行 uv sync。"
            ) from exc

        # 加载完整的 OCR 产线配置，并覆盖两层批大小。
        pipeline_config = load_pipeline_config("OCR")
        pipeline_config["batch_size"] = cfg.image_batch_size
        pipeline_config["SubModules"]["TextDetection"]["batch_size"] = (
            cfg.image_batch_size
        )

        # 准备模型、设备和批量识别参数。
        kwargs: dict[str, Any] = {
            "text_detection_model_name": cfg.detection_model,
            "text_recognition_model_name": cfg.recognition_model,
            "text_recognition_batch_size": cfg.recognition_batch_size,
            "paddlex_config": pipeline_config,
            "use_doc_orientation_classify": False,
            "use_doc_unwarping": False,
            "use_textline_orientation": False,
            "device": cfg.device,
            "enable_hpi": cfg.enable_hpi,
            "enable_mkldnn": cfg.enable_mkldnn,
        }
        # 补充已指定的模型目录、推理引擎和检测参数。
        if cfg.detection_model_dir:
            kwargs["text_detection_model_dir"] = cfg.detection_model_dir
        if cfg.recognition_model_dir:
            kwargs["text_recognition_model_dir"] = cfg.recognition_model_dir
        if cfg.engine:
            kwargs["engine"] = cfg.engine
        if cfg.text_det_limit_side_len is not None:
            kwargs["text_det_limit_side_len"] = cfg.text_det_limit_side_len
        if cfg.text_det_limit_type is not None:
            kwargs["text_det_limit_type"] = cfg.text_det_limit_type
        if cfg.text_det_thresh is not None:
            kwargs["text_det_thresh"] = cfg.text_det_thresh
        if cfg.text_det_box_thresh is not None:
            kwargs["text_det_box_thresh"] = cfg.text_det_box_thresh
        if cfg.text_det_unclip_ratio is not None:
            kwargs["text_det_unclip_ratio"] = cfg.text_det_unclip_ratio

        # 创建供后续图片共用的推理实例。
        self._ocr = PaddleOCR(**kwargs)

    @staticmethod
    def _payload_from_result(result: Any) -> dict:
        """从 PaddleOCR 结果对象中取出识别字段。

        Args:
            result: 含 JSON 属性、JSON 方法或字典内容的结果对象。

        Returns:
            返回示例：
                {
                    "rec_texts": ["ABC"],  # 识别文字
                    "rec_scores": [0.98],  # 对应的置信度
                    "rec_boxes": [[0, 0, 100, 20]],  # 对应的矩形框
                }
        """
        # 兼容 JSON 属性、JSON 方法以及可转换为字典的结果对象。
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
        # 取出包在 res 字段中的识别内容。
        if "res" in data and isinstance(data["res"], dict):
            data = data["res"]
        return data

    @staticmethod
    def _box_from_poly(poly) -> list[int]:
        arr = np.asarray(poly)
        return [
            int(np.min(arr[:, 0])),
            int(np.min(arr[:, 1])),
            int(np.max(arr[:, 0])),
            int(np.max(arr[:, 1])),
        ]

    def _lines_from_result(self, result: Any) -> list[OCRLine]:
        """将一张 PaddleOCR 结果转换为文字行。

        Args:
            result: 一张图片的 PaddleOCR 结果对象。

        Returns:
            返回示例：
                [
                    OCRLine(
                        text="ABC",  # 识别文字
                        bbox=[0, 0, 100, 20],  # 左、上、右、下坐标
                        confidence=0.98,  # 识别置信度
                        detection_confidence=None,  # 当前未提供检测置信度
                    ),
                ]
        """
        # 读取文字、置信度和两种格式的检测框。
        payload = self._payload_from_result(result)
        texts = list(payload.get("rec_texts", []))
        scores = list(payload.get("rec_scores", []))
        boxes = payload.get("rec_boxes")
        polys = payload.get("rec_polys")

        # 优先使用矩形框，缺少时由多边形计算；没有框的文字不返回。
        lines: list[OCRLine] = []
        for i, text in enumerate(texts):
            score = float(scores[i]) if i < len(scores) else 0.0
            if boxes is not None and i < len(boxes):
                bbox = [int(v) for v in np.asarray(boxes[i]).tolist()]
            elif polys is not None and i < len(polys):
                bbox = self._box_from_poly(polys[i])
            else:
                continue
            lines.append(OCRLine(text=str(text), bbox=bbox, confidence=score))
        return lines

    def predict(self, image: np.ndarray) -> list[OCRLine]:
        """识别单张图片并返回带矩形框和置信度的文字行。

        Args:
            image: 交给 PaddleOCR 的图像数组。

        Returns:
            返回示例：
                [
                    OCRLine(
                        text="ABC",  # 识别文字
                        bbox=[0, 0, 100, 20],  # 左、上、右、下坐标
                        confidence=0.98,  # 识别置信度
                        detection_confidence=None,  # 当前未提供检测置信度
                    ),
                ]
        """
        result_list = list(self._ocr.predict(image))
        return self._lines_from_result(result_list[0]) if result_list else []

    def predict_batch(self, images: list[np.ndarray]) -> list[list[OCRLine]]:
        """使用完整 PaddleOCR 流水线一次识别多张图片。

        Args:
            images: 已完成 ROI 裁剪和预处理的图片列表。

        Returns:
            返回示例：
                [
                    [
                        OCRLine(
                            text="ABC",  # 识别文字
                            bbox=[0, 0, 100, 20],  # 左、上、右、下坐标
                            confidence=0.98,  # 识别置信度
                            detection_confidence=None,  # 当前未提供检测置信度
                        ),
                    ],
                ]  # 每个内层列表对应一张输入图片
        """
        if not images:
            return []

        # 传入图片列表，使 PaddleX 的检测模型按 pipeline batch_size 取批。
        logger.debug("PaddleOCR 执行多图批量推理 image_count=%s", len(images))
        result_list = list(self._ocr.predict(input=images))
        if len(result_list) != len(images):
            raise RuntimeError(
                f"PaddleOCR 返回图片数量不一致：输入 {len(images)} 张，输出 {len(result_list)} 张"
            )
        return [self._lines_from_result(result) for result in result_list]
