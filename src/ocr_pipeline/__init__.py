from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import OcrPipelineConfig, load_ocr_pipeline_config

__all__ = ["OcrPipelineConfig", "load_ocr_pipeline_config"]
__version__ = "0.3.0"


def __getattr__(name):
    """按需导出配置，允许 spawn 子进程先进入 worker 准备标准流。"""
    if name in __all__:
        from . import config

        return getattr(config, name)
    raise AttributeError(name)
