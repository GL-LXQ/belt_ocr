from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from time import perf_counter
import cv2
import numpy as np

from .config import AppConfig
from .image_preprocess import ImagePreprocessor, prepare_roi
from .text_block_grouper import group_lines_into_blocks
from .types import OCRLine, TextOrientationUnknownError


class BeltOCREngine:
    def __init__(self, config: AppConfig, backend=None):
        """创建识别后端、图片预处理器和推理锁。

        Args:
            config: OCR 处理配置。
            backend: 可选识别后端，未指定时创建 PaddleOCR 后端。

        Returns:
            返回示例：
                None  # 识别引擎已初始化
        """
        # 使用传入的后端或创建默认 PaddleOCR 后端。
        self.config = config
        if backend is None:
            from .backends import PaddleOCRBackend
            backend = PaddleOCRBackend(
                config.ocr, edge_margin_px=config.filters.edge_margin_px
            )
        self.backend = backend

        # 创建预处理器和串行推理锁。
        self.preprocessor = ImagePreprocessor(config.preprocess)
        self._lock = threading.Lock()

    def _touches_edge(self, bbox: list[int], roi_width: int, roi_height: int) -> bool:
        f = self.config.filters
        m = max(0, f.edge_margin_px)
        sides = set(f.edge_sides)
        x1, y1, x2, y2 = bbox
        return (
            ("left" in sides and x1 <= m)
            or ("right" in sides and x2 >= roi_width - 1 - m)
            or ("top" in sides and y1 <= m)
            or ("bottom" in sides and y2 >= roi_height - 1 - m)
        )

    @staticmethod
    def _restore_bbox_scale(
        bbox: list[int],
        scale_x: float,
        scale_y: float,
        roi_width: int,
        roi_height: int,
    ) -> list[int]:
        """撤销预处理缩放，并将文字框限制在 ROI 范围内。

        Args:
            bbox: 预处理图片中的文字框坐标。
            scale_x: 预处理横向缩放比例。
            scale_y: 预处理纵向缩放比例。
            roi_width: ROI 宽度。
            roi_height: ROI 高度。

        Returns:
            返回示例：
                [10, 20, 30, 40]  # 还原后的左、上、右、下坐标
        """
        # 按预处理比例还原文字框坐标。
        if scale_x <= 0 or scale_y <= 0:
            raise ValueError("预处理缩放比例必须大于 0")
        x1, y1, x2, y2 = bbox
        restored = [
            round(x1 / scale_x),
            round(y1 / scale_y),
            round(x2 / scale_x),
            round(y2 / scale_y),
        ]
        # 将文字框四条边限制在 ROI 内。
        restored[0] = min(max(restored[0], 0), roi_width)
        restored[1] = min(max(restored[1], 0), roi_height)
        restored[2] = min(max(restored[2], 0), roi_width)
        restored[3] = min(max(restored[3], 0), roi_height)
        return restored

    def _postprocess_lines(
        self,
        raw: list[OCRLine],
        roi_width: int,
        roi_height: int,
        off_x: int,
        off_y: int,
        scale_x: float = 1.0,
        scale_y: float = 1.0,
        output_scale_x: float = 1.0,
        output_scale_y: float = 1.0,
    ) -> list[OCRLine]:
        """过滤无效文字行，并将保留行的坐标还原到原图。

        Args:
            raw: 后端返回的文字行。
            roi_width: ROI 宽度。
            roi_height: ROI 高度。
            off_x: ROI 在参考图片中的横向偏移。
            off_y: ROI 在参考图片中的纵向偏移。
            scale_x: 预处理横向缩放比例。
            scale_y: 预处理纵向缩放比例。
            output_scale_x: 参考图片横坐标还原到原图的比例。
            output_scale_y: 参考图片纵坐标还原到原图的比例。

        Returns:
            返回示例：
                [
                    OCRLine(
                        text="ABC",  # 识别文字
                        bbox=[10, 20, 30, 40],  # 原图中的文字框
                        confidence=0.9,  # 识别置信度
                        detection_confidence=None,  # 可选文字检测置信度
                    ),
                ]
        """
        # 过滤空文字和低置信度结果。
        f = self.config.filters
        out: list[OCRLine] = []
        for line in raw:
            text = line.text.strip() if f.strip_text else line.text
            if not text:
                continue
            if line.confidence < f.min_confidence:
                continue

            # 还原 ROI 内的文字框，并按配置过滤贴边文字。
            bbox = self._restore_bbox_scale(
                line.bbox,
                scale_x=scale_x,
                scale_y=scale_y,
                roi_width=roi_width,
                roi_height=roi_height,
            )
            if f.discard_edge_lines and self._touches_edge(bbox, roi_width, roi_height):
                continue

            # 将 ROI 坐标转换为原图坐标。
            x1, y1, x2, y2 = bbox
            out.append(
                OCRLine(
                    text=text,
                    bbox=[
                        round((x1 + off_x) * output_scale_x),
                        round((y1 + off_y) * output_scale_y),
                        round((x2 + off_x) * output_scale_x),
                        round((y2 + off_y) * output_scale_y),
                    ],
                    confidence=float(line.confidence),
                    detection_confidence=line.detection_confidence,
                )
            )
        return out

    def _save_debug_images(
        self, path: Path, roi_img: np.ndarray, stages: list[tuple[str, np.ndarray]]
    ) -> None:
        """保存原始 ROI 和各预处理阶段的调试图片。

        Args:
            path: 用于生成调试文件名前缀的图片路径。
            roi_img: 未预处理的 ROI 图片。
            stages: 各预处理阶段的名称和图片数组。

        Returns:
            返回示例：
                None  # 调试图片已写入配置目录
        """
        # 创建调试目录并保存原始 ROI。
        debug_dir = Path(self.config.preprocess.debug.output_dir).expanduser()
        debug_dir.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(debug_dir / f"{path.stem}_00_roi_original.png"), roi_img)

        # 按处理顺序保存各阶段图片。
        for index, (name, stage_image) in enumerate(stages, start=1):
            image_path = debug_dir / f"{path.stem}_{index:02d}_{name}.png"
            cv2.imwrite(str(image_path), stage_image)

    def _prepare_image(
        self,
        image: np.ndarray,
        source_path: Path | None = None,
        *,
        roi_callback: Callable[[np.ndarray, int, int, float, float, float], None] | None = None,
        stage_callback: Callable[[int, object, np.ndarray, float], None] | None = None,
    ) -> tuple[np.ndarray, dict]:
        """完成单张图片的格式转换、ROI 裁剪和预处理。

        Args:
            image: 已加载到内存中的图片数组。
            source_path: 可选的源图片路径，用于生成调试文件名。
            roi_callback: 裁剪完成后调用的调试回调。
            stage_callback: 每个启用预处理步骤完成后调用的调试回调。

        Returns:
            返回示例：
                (
                    np.zeros((224, 1280, 3), dtype=np.uint8),  # 交给 OCR 的图片
                    {
                        "roi_width": 1280,  # ROI 宽度
                        "roi_height": 224,  # ROI 高度
                        "off_x": 0,  # ROI 横向偏移
                        "off_y": 380,  # ROI 纵向偏移
                        "scale_x": 1.0,  # 预处理横向缩放比例
                        "scale_y": 1.0,  # 预处理纵向缩放比例
                        "output_scale_x": 1.0,  # 参考图横向还原比例
                        "output_scale_y": 1.0,  # 参考图纵向还原比例
                        "source_path": None,  # 输出结果中的源路径
                    },
                )
        """
        # 将灰度图或带透明通道的图片转成 BGR。
        if image.ndim == 2:
            image = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
        elif image.ndim == 3 and image.shape[2] == 4:
            image = cv2.cvtColor(image, cv2.COLOR_BGRA2BGR)

        # 按统一规则准备并裁剪 ROI。
        roi_started_at = perf_counter() if roi_callback is not None else 0.0
        prepared_roi = prepare_roi(image, self.config.roi)
        roi_img = prepared_roi.image
        off_x = prepared_roi.off_x
        off_y = prepared_roi.off_y
        output_scale_x = prepared_roi.output_scale_x
        output_scale_y = prepared_roi.output_scale_y
        if roi_callback is not None:
            roi_callback(
                roi_img,
                off_x,
                off_y,
                output_scale_x,
                output_scale_y,
                (perf_counter() - roi_started_at) * 1000,
            )

        # 预处理裁剪后的图片。
        processed = self.preprocessor.process(
            roi_img,
            stage_callback=stage_callback,
            enable_debug=self.config.preprocess.debug.save_images and stage_callback is None,
        )
        if self.config.preprocess.debug.save_images and stage_callback is None:
            debug_path = source_path or Path("memory_image")
            self._save_debug_images(debug_path, roi_img, processed.stages)

        metadata = {
            "roi_width": roi_img.shape[1],
            "roi_height": roi_img.shape[0],
            "off_x": off_x,
            "off_y": off_y,
            "scale_x": processed.scale_x,
            "scale_y": processed.scale_y,
            "output_scale_x": output_scale_x,
            "output_scale_y": output_scale_y,
            "source_path": source_path,
        }
        return processed.image, metadata

    def process_preprocessed_cycle(
        self,
        preprocessed_images: list[tuple[np.ndarray, dict]],
        *,
        diagnostic_callback: Callable[[dict], None] | None = None,
        classification_callback: Callable[[dict], None] | None = None,
    ) -> list[dict]:
        """统一判断当前周期文字方向，再完成识别、坐标还原和分组。

        Args:
            preprocessed_images: 当前周期按帧顺序排列的增强图片和坐标元数据。
            diagnostic_callback: 可选只读回调，接收已完成批次及周期方向统计。
            classification_callback: 可选生产回调，仅接收 CLS 诊断事件。

        Returns:
            每张图片对应一个含 blocks 的结果；方向未知时附带 review_reason。
        """
        if not preprocessed_images:
            return []

        # 将整轮增强图片交给后端执行周期方向判断和分批识别。
        images = [image for image, metadata in preprocessed_images]
        try:
            with self._lock:
                if classification_callback is not None:
                    raw_lines_list = self.backend.predict_cycle(
                        images,
                        diagnostic_callback=diagnostic_callback,
                        classification_callback=classification_callback,
                    )
                elif diagnostic_callback is None:
                    raw_lines_list = self.backend.predict_cycle(images)
                else:
                    raw_lines_list = self.backend.predict_cycle(
                        images, diagnostic_callback=diagnostic_callback
                    )
        except TextOrientationUnknownError:
            return [
                {
                    "image_path": None,
                    "blocks": [],
                    "review_reason": "无法确定文字方向。",
                }
                for image, metadata in preprocessed_images
            ]

        # 核对逐图结果数量，保持图片和坐标元数据一一对应。
        if len(raw_lines_list) != len(preprocessed_images):
            raise RuntimeError(
                f"OCR 返回图片数量不一致：输入 {len(preprocessed_images)} 张，"
                f"输出 {len(raw_lines_list)} 张"
            )
        return [
            self._build_result(raw_lines, {**metadata, "source_path": None})
            for raw_lines, (image, metadata) in zip(raw_lines_list, preprocessed_images)
        ]

    def _build_result(self, raw_lines: list[OCRLine], metadata: dict) -> dict:
        """完成单张图片的文字后处理、分组和结果整理。

        Args:
            raw_lines: OCR 后端返回的文字行。
            metadata: `_prepare_image` 返回的坐标还原信息。

        Returns:
            返回示例：
                {
                    "image_path": None,  # 输入图片路径
                    "blocks": [],  # 识别出的文字块
                }
        """
        # 将文字行坐标还原到原图并执行过滤。
        lines = self._postprocess_lines(
            raw_lines,
            metadata["roi_width"],
            metadata["roi_height"],
            metadata["off_x"],
            metadata["off_y"],
            scale_x=metadata["scale_x"],
            scale_y=metadata["scale_y"],
            output_scale_x=metadata["output_scale_x"],
            output_scale_y=metadata["output_scale_y"],
        )

        # 按现有配置将文字行分组。
        grouping = self.config.grouping
        blocks = group_lines_into_blocks(
            lines,
            horizontal_overlap_ratio=grouping.horizontal_overlap_ratio,
            center_x_tolerance_ratio=grouping.center_x_tolerance_ratio,
            max_vertical_gap_ratio=grouping.max_vertical_gap_ratio,
            min_lines_per_block=grouping.min_lines_per_block,
        )
        return {
            "image_path": (
                str(metadata["source_path"])
                if metadata["source_path"] is not None
                else None
            ),
            "blocks": [
                {
                    "bbox": block.bbox,
                    "lines": [
                        {
                            "text": line.text,
                            "bbox": line.bbox,
                            "confidence": float(line.confidence),
                        }
                        for line in block.lines
                    ],
                }
                for block in blocks
            ],
        }
