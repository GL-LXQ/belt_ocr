from __future__ import annotations

from pathlib import Path
from typing import Annotated, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

from src.yaml_document import load_yaml_document


class SecondDetectionBoxSplitConfig(BaseModel):
    """配置第二次 DET 的上下粘连框拆分。"""

    model_config = ConfigDict(strict=True, allow_inf_nan=False, extra="forbid", frozen=True)

    enabled: bool = True
    min_split_box_height: int = Field(default=24, ge=0)
    max_skew_angle: float = Field(default=6.0, ge=0, lt=45)
    valley_ratio: float = Field(default=0.25, ge=0, le=1)
    min_gap_height: int = Field(default=3, ge=0)
    min_line_height: int = Field(default=11, gt=0)
    min_height_ratio: float = Field(default=0.68, ge=0, le=1)

    # 宽框常规搜角，窄框仅在水平拆分失败后补搜。
    deskew_min_width: int = Field(default=45, gt=0)
    narrow_deskew_min_width: int = Field(default=20, gt=0)
    # 搜角取四位小数，搜索跨度小于 90 度。
    coarse_angle_step: float = Field(default=2.0, ge=0.0001, le=90)
    fine_angle_step: float = Field(default=0.5, ge=0.0001, le=90)

    # 灰度百分位用于截断反光，亮度差以 8 位灰度值为单位。
    glare_clip_percentile: float = Field(default=95.0, ge=0, le=100)
    min_contrast: float = Field(default=15.0, ge=0, le=255)
    min_band_height: int = Field(default=6, gt=0)
    pad_px: int = Field(default=3, ge=0)


class SecondDetectionBoxMergeConfig(BaseModel):
    """配置第二次 DET 碎框的三个几何门槛。"""

    enabled: StrictBool = True
    min_vertical_overlap_ratio: float = Field(default=0.45, ge=0, le=1, strict=True, allow_inf_nan=False)
    max_horizontal_gap_ratio: float = Field(default=1.5, ge=0, strict=True, allow_inf_nan=False)
    max_horizontal_overlap_ratio: float = Field(default=0.35, ge=0, le=1, strict=True, allow_inf_nan=False)


class OCRConfig(BaseModel):
    worker_count: int = Field(default=1, ge=1)
    device: str = "cpu"
    detection_model: str = "PP-OCRv6_medium_det"
    recognition_model: str = "PP-OCRv6_medium_rec"
    detection_model_dir: Optional[str] = None
    recognition_model_dir: Optional[str] = None
    engine: Optional[str] = None
    enable_hpi: bool = False
    enable_mkldnn: bool = False
    image_batch_size: int = Field(default=8, ge=1)
    recognition_batch_size: int = Field(default=8, ge=1)
    # 四类文字终选共用的最低置信度。
    final_text_min_confidence: float = Field(default=0.9, ge=0, le=1, strict=True, allow_inf_nan=False)
    # 第一次 DET 的横向分组、整组尺寸门槛和裁剪边距。
    det_initial_group_gap_px: int = Field(default=25, ge=0)
    det_initial_group_min_width_px: int = Field(default=10, ge=0)
    det_initial_group_min_height_px: int = Field(default=30, ge=0)
    det_crop_group_gap_px: int = Field(default=300, ge=0)
    det_crop_margin_px: int = Field(default=40, ge=0)
    # 第二次 DET 先拆上下粘连，再合并互为唯一候选的左右碎框。
    second_det_box_split: SecondDetectionBoxSplitConfig = Field(default_factory=SecondDetectionBoxSplitConfig)
    second_det_box_merge: SecondDetectionBoxMergeConfig = Field(default_factory=SecondDetectionBoxMergeConfig)
    second_det_max_height_width_ratio: float = Field(default=1.5, gt=0, strict=True, allow_inf_nan=False)
    text_det_limit_side_len: Optional[int] = 2560
    text_det_limit_type: Optional[str] = "max"
    text_det_thresh: Optional[float] = 0.25
    text_det_box_thresh: Optional[float] = 0.45
    text_det_unclip_ratio: Optional[float] = 1.5


class ROIConfig(BaseModel):
    x: int = Field(ge=0, strict=True)
    y: int = Field(ge=0, strict=True)
    w: int = Field(gt=0, strict=True)
    h: int = Field(gt=0, strict=True)
    reference_width: Optional[int] = None
    reference_height: Optional[int] = None
    resize_to_reference: bool = False
    scale_if_size_changes: bool = False

    def get_camera_region(self) -> tuple[int, int, int, int]:
        """将识别区域转换为相机输出区域。

        Args:
            无外部参数。

        Returns:
            返回相机区域的 x、y、宽、高。
        """
        # 相机坐标直接使用像素值，不执行软件缩放。
        if self.resize_to_reference or self.scale_if_size_changes:
            raise ValueError("相机 ROI 不支持参考尺寸缩放，请关闭 resize_to_reference 和 scale_if_size_changes")

        return (
            self.x,
            self.y,
            self.w,
            self.h,
        )

    @model_validator(mode="after")
    def validate_roi(self):
        if self.resize_to_reference and (
            not self.reference_width
            or not self.reference_height
            or self.reference_width <= 0
            or self.reference_height <= 0
        ):
            raise ValueError(
                "resize_to_reference=true 时 reference_width/reference_height 必须大于 0"
            )
        return self


class StepBase(BaseModel):
    enabled: bool = True


class GrayscaleStep(StepBase):
    type: Literal["grayscale"] = "grayscale"


class ResizeStep(StepBase):
    type: Literal["resize"] = "resize"
    scale: float = 2.0
    interpolation: Literal["nearest", "linear", "cubic", "area", "lanczos4"] = "cubic"

    @field_validator("scale")
    @classmethod
    def validate_scale(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("resize.scale 必须大于 0")
        return value


class GammaStep(StepBase):
    type: Literal["gamma"] = "gamma"
    gamma: float = 1.0

    @field_validator("gamma")
    @classmethod
    def validate_gamma(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("gamma.gamma 必须大于 0")
        return value


class GaussianBlurStep(StepBase):
    type: Literal["gaussian_blur"] = "gaussian_blur"
    kernel_size: int = 3
    sigma: float = 0.0

    @field_validator("kernel_size")
    @classmethod
    def validate_kernel_size(cls, value: int) -> int:
        if value < 3 or value % 2 == 0:
            raise ValueError("gaussian_blur.kernel_size 必须是 >=3 的奇数")
        return value

    @field_validator("sigma")
    @classmethod
    def validate_sigma(cls, value: float) -> float:
        if value < 0:
            raise ValueError("gaussian_blur.sigma 不能小于 0")
        return value


class MedianBlurStep(StepBase):
    type: Literal["median_blur"] = "median_blur"
    kernel_size: int = 3

    @field_validator("kernel_size")
    @classmethod
    def validate_kernel_size(cls, value: int) -> int:
        if value < 3 or value % 2 == 0:
            raise ValueError("median_blur.kernel_size 必须是 >=3 的奇数")
        return value


class BilateralFilterStep(StepBase):
    type: Literal["bilateral_filter"] = "bilateral_filter"
    diameter: int = 5
    sigma_color: float = 25.0
    sigma_space: float = 25.0

    @field_validator("diameter")
    @classmethod
    def validate_diameter(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("bilateral_filter.diameter 必须大于 0")
        return value

    @field_validator("sigma_color", "sigma_space")
    @classmethod
    def validate_sigmas(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("bilateral_filter sigma 必须大于 0")
        return value


class ContrastStretchStep(StepBase):
    type: Literal["contrast_stretch"] = "contrast_stretch"
    low_percentile: float = 1.0
    high_percentile: float = 99.0

    @model_validator(mode="after")
    def validate_percentiles(self):
        if not 0 <= self.low_percentile < self.high_percentile <= 100:
            raise ValueError("contrast_stretch 需要 0 <= low_percentile < high_percentile <= 100")
        return self


class CLAHEStep(StepBase):
    type: Literal["clahe"] = "clahe"
    clip_limit: float = 2.0
    tile_grid_size: int = 8

    @field_validator("clip_limit")
    @classmethod
    def validate_clip_limit(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("clahe.clip_limit 必须大于 0")
        return value

    @field_validator("tile_grid_size")
    @classmethod
    def validate_tile_grid_size(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("clahe.tile_grid_size 必须大于 0")
        return value


class SharpenStep(StepBase):
    type: Literal["sharpen"] = "sharpen"
    strength: float = 0.4
    sigma: float = 1.0

    @field_validator("strength")
    @classmethod
    def validate_strength(cls, value: float) -> float:
        if value < 0:
            raise ValueError("sharpen.strength 不能小于 0")
        return value

    @field_validator("sigma")
    @classmethod
    def validate_sigma(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("sharpen.sigma 必须大于 0")
        return value


class ThresholdStep(StepBase):
    type: Literal["threshold"] = "threshold"
    method: Literal["fixed", "otsu", "adaptive"] = "otsu"
    value: int = 150
    invert: bool = False
    adaptive_block_size: int = 31
    adaptive_c: float = 5.0

    @field_validator("value")
    @classmethod
    def validate_value(cls, value: int) -> int:
        if not 0 <= value <= 255:
            raise ValueError("threshold.value 必须在 0~255")
        return value

    @field_validator("adaptive_block_size")
    @classmethod
    def validate_adaptive_block_size(cls, value: int) -> int:
        if value < 3 or value % 2 == 0:
            raise ValueError("threshold.adaptive_block_size 必须是 >=3 的奇数")
        return value

class TophatStep(StepBase):
    type: Literal["tophat"] = "tophat"
    kernel_size: int = 15
    shape: Literal["rect", "ellipse", "cross"] = "rect"

    @field_validator("kernel_size")
    @classmethod
    def validate_kernel_size(cls, value: int) -> int:
        if value <= 0 or value % 2 == 0:
            raise ValueError("tophat.kernel_size 必须是正奇数")
        return value

class RemoveHorizontalLinesStep(StepBase):
    type: Literal["remove_horizontal_lines"] = "remove_horizontal_lines"
    line_length: int = 61
    line_height: int = 1
    vertical_dilate: int = 3
    strength: float = 2.0

    @field_validator("line_length", "line_height", "vertical_dilate")
    @classmethod
    def validate_positive_int(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("remove_horizontal_lines 的尺寸参数必须大于 0")
        return value

    @field_validator("strength")
    @classmethod
    def validate_strength(cls, value: float) -> float:
        if value < 0:
            raise ValueError("remove_horizontal_lines.strength 不能小于 0")
        return value

class MorphologyStep(StepBase):
    type: Literal["morphology"] = "morphology"
    operation: Literal["open", "close"] = "close"
    kernel_size: int = 3
    iterations: int = 1

    @field_validator("kernel_size")
    @classmethod
    def validate_kernel_size(cls, value: int) -> int:
        if value <= 0 or value % 2 == 0:
            raise ValueError("morphology.kernel_size 必须是正奇数")
        return value

    @field_validator("iterations")
    @classmethod
    def validate_iterations(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("morphology.iterations 必须大于 0")
        return value


class InvertStep(StepBase):
    type: Literal["invert"] = "invert"


PreprocessStep = Annotated[
    Union[
        GrayscaleStep,
        ResizeStep,
        GammaStep,
        GaussianBlurStep,
        MedianBlurStep,
        BilateralFilterStep,
        ContrastStretchStep,
        CLAHEStep,
        TophatStep,
        SharpenStep,
        ThresholdStep,
        MorphologyStep,
        InvertStep,
        RemoveHorizontalLinesStep,
    ],
    Field(discriminator="type"),
]


class DebugConfig(BaseModel):
    save_images: bool = False
    output_dir: str = "./debug"


class PreprocessConfig(BaseModel):
    enabled: bool = True
    steps: List[PreprocessStep] = Field(default_factory=lambda: [GrayscaleStep(enabled=True)])
    debug: DebugConfig = Field(default_factory=DebugConfig)


class DiagnosticsConfig(BaseModel):
    enabled: StrictBool = False
    output_dir: str = "../debug_cycles"
    max_cycles: int = Field(default=20, ge=1, strict=True)


class GroupingConfig(BaseModel):
    horizontal_overlap_ratio: float = 0.30
    center_x_tolerance_ratio: float = 0.45
    max_vertical_gap_ratio: float = 1.8
    min_lines_per_block: int = 1


class FilterConfig(BaseModel):
    min_confidence: float = 0.0
    discard_edge_lines: bool = True
    edge_margin_px: int = 3
    edge_sides: List[str] = Field(default_factory=lambda: ["left", "right", "top", "bottom"])
    strip_text: bool = True


class OcrPipelineConfig(BaseModel):
    """定义 OCR 流程的识别、区域、预处理和调试配置。"""

    ocr: OCRConfig = Field(default_factory=OCRConfig)
    roi: ROIConfig
    preprocess: PreprocessConfig = Field(default_factory=PreprocessConfig)
    diagnostics: DiagnosticsConfig = Field(default_factory=DiagnosticsConfig)
    grouping: GroupingConfig = Field(default_factory=GroupingConfig)
    filters: FilterConfig = Field(default_factory=FilterConfig)


def load_ocr_pipeline_config(path: str | Path) -> OcrPipelineConfig:
    """从 YAML 文件读取并校验 OCR 流程配置。

    Args:
        path: OCR 配置文件路径。

    Returns:
        校验后的 OCR 流程配置。
    """
    document = load_yaml_document(Path(path))
    return OcrPipelineConfig.model_validate(document)
