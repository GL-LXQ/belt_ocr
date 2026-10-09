from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from pathlib import Path
from time import perf_counter
import cv2
import numpy as np

from .config import AppConfig
from .grouping import group_lines_into_blocks
from .preprocess import ImagePreprocessor
from .roi import PreparedROI, prepare_roi
from .types import OCRLine


logger = logging.getLogger(__name__)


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
            backend = PaddleOCRBackend(config.ocr)
        self.backend = backend

        # 创建预处理器和串行推理锁。
        self.preprocessor = ImagePreprocessor(config.preprocess)
        self._lock = threading.Lock()

    def _validate_input_path(self, image_path: str) -> Path:
        """检查输入图片存在且位于允许访问的目录中。

        Args:
            image_path: 输入图片路径。

        Returns:
            返回示例：
                Path("/images/sample.png")  # 检查通过的绝对路径
        """
        path = Path(image_path).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"图片不存在: {path}")

        # 配置了允许目录时，检查图片是否位于其中。
        roots = self.config.security.allowed_roots
        if roots:
            resolved_roots = [Path(r).expanduser().resolve() for r in roots]
            if not any(path == root or root in path.parents for root in resolved_roots):
                raise PermissionError(f"图片路径不在 allowed_roots 中: {path}")
        return path

    def _resolve_roi(self, image: np.ndarray) -> tuple[np.ndarray, int, int]:
        """按配置裁剪识别区域并返回其在输入图片中的偏移。

        Args:
            image: 待裁剪的图片数组。

        Returns:
            返回示例：
                (
                    image,  # 裁剪后的图片数组
                    10,  # 区域左上角的横坐标
                    20,  # 区域左上角的纵坐标
                )
        """
        # 未启用 ROI 时使用整张图片。
        roi = self.config.roi
        h_img, w_img = image.shape[:2]
        if not roi.enabled:
            return image, 0, 0

        # 图片尺寸变化时按参考尺寸缩放 ROI，未允许缩放则报错。
        x, y, w, h = roi.x, roi.y, roi.w, roi.h
        if roi.reference_width and roi.reference_height:
            if (w_img, h_img) != (roi.reference_width, roi.reference_height):
                if not roi.scale_if_size_changes:
                    raise ValueError(
                        f"图像尺寸 {w_img}x{h_img} 与 ROI 参考尺寸 "
                        f"{roi.reference_width}x{roi.reference_height} 不一致"
                    )
                sx = w_img / roi.reference_width
                sy = h_img / roi.reference_height
                x, y = round(x * sx), round(y * sy)
                w, h = round(w * sx), round(h * sy)

        # 将 ROI 限制在图片内，并拒绝空区域。
        x = max(0, x)
        y = max(0, y)
        x2 = min(w_img, x + w)
        y2 = min(h_img, y + h)
        if x2 <= x or y2 <= y:
            raise ValueError("ROI 超出图像范围或面积为 0")
        return image[y:y2, x:x2], x, y

    def _resize_to_reference(
        self, image: np.ndarray
    ) -> tuple[np.ndarray, float, float]:
        """按配置缩放到参考尺寸，并返回还原原图坐标的比例。

        Args:
            image: 输入图片数组。

        Returns:
            返回示例：
                (
                    image,  # 调整尺寸后的图片
                    1.0,  # 横坐标还原到原图的比例
                    1.0,  # 纵坐标还原到原图的比例
                )
        """
        # 未启用参考尺寸缩放时保留原图。
        roi = self.config.roi
        if not roi.enabled or not roi.resize_to_reference:
            return image, 1.0, 1.0

        # 检查参考尺寸，并跳过尺寸相同的图片。
        reference_width = roi.reference_width
        reference_height = roi.reference_height
        if reference_width is None or reference_height is None:
            raise ValueError("自动缩放需要配置 ROI 参考尺寸")

        image_height, image_width = image.shape[:2]
        if (image_width, image_height) == (reference_width, reference_height):
            return image, 1.0, 1.0

        # 缩放图片并计算坐标还原比例。
        resized = cv2.resize(
            image,
            (reference_width, reference_height),
            interpolation=cv2.INTER_LINEAR,
        )
        return (
            resized,
            image_width / reference_width,
            image_height / reference_height,
        )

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
        processed = self.preprocessor.process(roi_img, stage_callback=stage_callback)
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

    def process_prepared_images(
        self,
        prepared_images: list[tuple[np.ndarray, dict]],
    ) -> list[dict]:
        """对已经完成 ROI 裁剪的图片执行批量增强、推理和结果整理。

        Args:
            prepared_images: 每项包含 ROI 图像和原图坐标还原元数据。

        Returns:
            [{"image_path": None, "blocks": []}]  # 按输入顺序返回识别结果
        """
        if not prepared_images:
            return []

        # 只执行增强，不再调用 ROI 准备逻辑。
        processed_images = []
        metadata_list = []
        for roi_image, roi_metadata in prepared_images:
            processed = self.preprocessor.process(roi_image)
            processed_images.append(processed.image)
            metadata = {
                "roi_width": int(roi_image.shape[1]),
                "roi_height": int(roi_image.shape[0]),
                "off_x": int(roi_metadata["off_x"]),
                "off_y": int(roi_metadata["off_y"]),
                "scale_x": processed.scale_x,
                "scale_y": processed.scale_y,
                "output_scale_x": float(roi_metadata["output_scale_x"]),
                "output_scale_y": float(roi_metadata["output_scale_y"]),
                "source_path": None,
            }
            metadata_list.append(metadata)

        # 按现有批大小调用同一后端批量推理接口。
        results = []
        for start_index in range(0, len(processed_images), self.config.ocr.image_batch_size):
            batch_images = processed_images[start_index:start_index + self.config.ocr.image_batch_size]
            batch_metadata = metadata_list[start_index:start_index + self.config.ocr.image_batch_size]
            batch_images = self._pad_batch_images(batch_images)
            with self._lock:
                raw_lines_list = self.backend.predict_batch(batch_images)
            if len(raw_lines_list) != len(batch_metadata):
                raise RuntimeError(
                    f"OCR 返回图片数量不一致：输入 {len(batch_metadata)} 张，输出 {len(raw_lines_list)} 张"
                )
            results.extend(
                self._build_result(raw_lines, metadata)
                for raw_lines, metadata in zip(raw_lines_list, batch_metadata)
            )
        return results

    @staticmethod
    def _pad_batch_images(images: list[np.ndarray]) -> list[np.ndarray]:
        """将尺寸不同的预处理图片补齐为可堆叠的批次。

        Args:
            images: 已完成预处理的 BGR 图片列表。

        Returns:
            返回示例：
                [np.zeros((224, 1280, 3), dtype=np.uint8)]  # 可批量输入的图片
        """
        if not images:
            return []
        target_height = max(image.shape[0] for image in images)
        target_width = max(image.shape[1] for image in images)
        if all(image.shape[:2] == (target_height, target_width) for image in images):
            return images

        # 只在右侧和底部补零，保持每张原始 ROI 的左上角坐标不变。
        logger.debug(
            "OCR 批次图片尺寸不一致，补齐到 target_width=%s target_height=%s",
            target_width,
            target_height,
        )
        padded_images = []
        for image in images:
            padded = np.zeros(
                (target_height, target_width, image.shape[2]),
                dtype=image.dtype,
            )
            padded[: image.shape[0], : image.shape[1]] = image
            padded_images.append(padded)
        return padded_images

    def _build_result(
        self, raw_lines: list[OCRLine], metadata: dict
    ) -> dict:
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

    def process_images(self, images: list[np.ndarray]) -> list[dict]:
        """按配置的图片批大小完成整轮多图 OCR 并保持输入顺序。

        Args:
            images: 按原始采集顺序排列的图片数组。

        Returns:
            返回示例：
                [{"image_path": None, "blocks": []}]  # 每张输入图片对应一个结果
        """
        image_batch_size = self.config.ocr.image_batch_size
        results = []
        for start_index in range(0, len(images), image_batch_size):
            batch = images[start_index:start_index + image_batch_size]
            results.extend(self._process_image_batch(batch))
        return results

    def _process_image_batch(self, images: list[np.ndarray]) -> list[dict]:
        """按批次完成多张图片的完整 OCR 流程并保持输入顺序。

        Args:
            images: 按原始采集顺序排列的图片数组。

        Returns:
            返回示例：
                [{"image_path": None, "blocks": []}]  # 每张输入图片对应一个结果
        """
        if not images:
            return []

        # 先完成本批所有图片的独立预处理，再统一调用完整 OCR 流水线。
        prepared_images = []
        metadata_list = []
        for image in images:
            prepared_image, metadata = self._prepare_image(image)
            prepared_images.append(prepared_image)
            metadata_list.append(metadata)
        batch_images = self._pad_batch_images(prepared_images)

        # 后端一次接收整个图片列表，检测和识别结果仍按图片顺序返回。
        with self._lock:
            raw_lines_list = self.backend.predict_batch(batch_images)
        if len(raw_lines_list) != len(images):
            raise RuntimeError(
                f"OCR 返回图片数量不一致：输入 {len(images)} 张，输出 {len(raw_lines_list)} 张"
            )
        return [
            self._build_result(raw_lines, metadata)
            for raw_lines, metadata in zip(raw_lines_list, metadata_list)
        ]

    def process(self, image_path: str) -> dict:
        """读取图片路径并运行 OCR 处理。

        Args:
            image_path: 待读取的图片路径。

        Returns:
            返回示例：
                {
                    "image_path": "/images/sample.png",  # 输入图片路径
                    "blocks": [  # 识别出的文字块
                        {
                            "bbox": [10, 20, 30, 40],  # 文字块坐标
                            "lines": [  # 文字块中的文字行
                                {
                                    "text": "示例",  # 文字内容
                                    "bbox": [10, 20, 30, 40],  # 文字行坐标
                                    "confidence": 0.9,  # 文字置信度
                                }
                            ],
                        }
                    ],
                }
        """
        # 检查路径并读取图片。
        path = self._validate_input_path(image_path)
        image = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
        if image is None:
            raise ValueError(f"OpenCV 无法读取图片: {path}")

        return self._process_image(image, source_path=path)

    def process_image(self, image: np.ndarray) -> dict:
        """对内存中的图片运行 OCR 处理。

        Args:
            image: 已加载到内存中的图片数组。

        Returns:
            返回示例：
                {
                    "image_path": None,  # 内存图片没有路径
                    "blocks": [  # 识别出的文字块
                        {
                            "bbox": [10, 20, 30, 40],  # 文字块坐标
                            "lines": [  # 文字块中的文字行
                                {
                                    "text": "示例",  # 文字内容
                                    "bbox": [10, 20, 30, 40],  # 文字行坐标
                                    "confidence": 0.9,  # 文字置信度
                                }
                            ],
                        }
                    ],
                }
        """
        return self._process_image(image)

    def _process_image(
        self, image: np.ndarray, source_path: Path | None = None
    ) -> dict:
        """执行路径入口与内存入口共用的 OCR 处理流程。

        Args:
            image: 已加载到内存中的图片数组。
            source_path: 路径入口传入的图片路径；内存入口无需提供。

        Returns:
            返回示例：
                {
                    "image_path": None,  # 内存图片没有路径
                    "blocks": [  # 识别出的文字块
                        {
                            "bbox": [10, 20, 30, 40],  # 文字块坐标
                            "lines": [  # 文字块中的文字行
                                {
                                    "text": "示例",  # 文字内容
                                    "bbox": [10, 20, 30, 40],  # 文字行坐标
                                    "confidence": 0.9,  # 文字置信度
                                }
                            ],
                        }
                    ],
                }
        """
        # 完成图片准备、单张推理和现有结果整理。
        ocr_img, metadata = self._prepare_image(image, source_path=source_path)
        with self._lock:
            raw_lines = self.backend.predict(ocr_img)
        result = self._build_result(raw_lines, metadata)

        # 路径入口按配置保存 OCR 结果。
        if self.config.output.save_json and source_path is not None:
            out_dir = Path(self.config.output.output_dir).expanduser()
            out_dir.mkdir(parents=True, exist_ok=True)
            out_path = out_dir / f"{source_path.stem}.json"
            out_path.write_text(
                json.dumps(
                    result,
                    ensure_ascii=self.config.output.ensure_ascii,
                    indent=self.config.output.indent,
                ),
                encoding="utf-8",
            )
        return result
