import numpy as np

from src.ocr_pipeline.config import DebugConfig, GrayscaleStep, InvertStep, PreprocessConfig, ResizeStep
from src.ocr_pipeline.image_preprocess import ImagePreprocessor, PreprocessResult


def make_preprocessor() -> ImagePreprocessor:
    """创建包含两个顺序增强步骤的预处理器。

    Args:
        None.

    Returns:
        ImagePreprocessor(...): 配置了灰度和反色步骤的预处理器。
    """
    config = PreprocessConfig(
        steps=[
            GrayscaleStep(),
            InvertStep(),
        ]
    )
    return ImagePreprocessor(config)


def test_process_does_not_collect_stages_by_default():
    """验证默认处理只返回最终图像，不保留阶段图像。

    Args:
        None.

    Returns:
        None: 断言默认结果不包含阶段图像。
    """
    image = np.arange(12, dtype=np.uint8).reshape(3, 4)
    processed = make_preprocessor().process(image)

    assert processed.stages == []
    assert processed.image.shape == (3, 4, 3)
    assert processed.image.dtype == np.uint8


def test_process_preserves_resize_shape_and_scale_without_debug_stages():
    """验证关闭阶段收集不会改变尺寸、像素类型和缩放比例。

    Args:
        None.

    Returns:
        None: 断言缩放步骤的输出元数据保持不变。
    """
    config = PreprocessConfig(steps=[ResizeStep(scale=2.0, interpolation="nearest")])
    image = np.arange(12, dtype=np.uint8).reshape(3, 4)
    processed = ImagePreprocessor(config).process(image)

    assert processed.stages == []
    assert processed.image.shape == (6, 8, 3)
    assert processed.image.dtype == np.uint8
    assert processed.scale_x == 2.0
    assert processed.scale_y == 2.0


def test_process_collects_independent_stages_when_debug_enabled():
    """验证调试模式按顺序保留独立阶段图像。

    Args:
        None.

    Returns:
        None: 断言阶段图像和最终图像互不共享可变数据。
    """
    image = np.arange(12, dtype=np.uint8).reshape(3, 4)
    processed = make_preprocessor().process(image, enable_debug=True)

    assert [name for name, _ in processed.stages] == ["grayscale", "invert"]
    np.testing.assert_array_equal(processed.stages[0][1], image)
    np.testing.assert_array_equal(processed.stages[1][1], 255 - image)

    processed.stages[0][1][:] = 0
    assert np.any(processed.stages[1][1] != 0)
    assert np.any(processed.image[:, :, 0] != 0)


def test_stage_callback_receives_independent_images_without_collecting_stages():
    """验证仅提供回调时不收集阶段列表且回调图像可独立修改。

    Args:
        None.

    Returns:
        None: 断言回调次数、步骤顺序和最终图像内容。
    """
    image = np.arange(12, dtype=np.uint8).reshape(3, 4)
    callbacks = []

    def collect_stage(step_index, step, stage_image, elapsed_ms):
        callbacks.append((step_index, step.type, stage_image, elapsed_ms))
        stage_image[:] = 0

    processed = make_preprocessor().process(image, stage_callback=collect_stage)

    assert processed.stages == []
    assert [(index, name) for index, name, _, _ in callbacks] == [
        (0, "grayscale"),
        (1, "invert"),
    ]
    assert all(elapsed_ms >= 0 for _, _, _, elapsed_ms in callbacks)
    np.testing.assert_array_equal(processed.image[:, :, 0], 255 - image)


def test_debug_stages_and_callback_are_independent():
    """验证阶段列表和回调同时启用时各自持有独立快照。

    Args:
        None.

    Returns:
        None: 断言回调修改不会影响阶段图像和最终图像。
    """
    image = np.arange(12, dtype=np.uint8).reshape(3, 4)
    callbacks = []

    def collect_stage(step_index, step, stage_image, elapsed_ms):
        callbacks.append(stage_image)
        stage_image[:] = 0

    processed = make_preprocessor().process(
        image,
        stage_callback=collect_stage,
        enable_debug=True,
    )

    assert len(callbacks) == len(processed.stages) == 2
    np.testing.assert_array_equal(processed.stages[0][1], image)
    np.testing.assert_array_equal(processed.stages[1][1], 255 - image)
    np.testing.assert_array_equal(processed.image[:, :, 0], 255 - image)


def test_save_images_path_enables_stage_collection(monkeypatch, tmp_path):
    """验证引擎的保存图片配置会启用阶段图像收集。

    Args:
        monkeypatch: pytest 提供的临时替换工具。
        tmp_path: pytest 提供的临时目录路径。

    Returns:
        None: 断言引擎传入了正确的调试参数。
    """
    from src.ocr_pipeline.config import OcrPipelineConfig, ROIConfig
    from src.ocr_pipeline.ocr_engine import BeltOCREngine

    config = OcrPipelineConfig(
        roi=ROIConfig(x=0, y=0, w=4, h=3),
        preprocess=PreprocessConfig(
            steps=[GrayscaleStep()],
            debug=DebugConfig(save_images=True, output_dir=str(tmp_path)),
        )
    )
    engine = BeltOCREngine(config, backend=object())
    calls = []

    def process(image, *, stage_callback=None, enable_debug=False):
        calls.append((stage_callback, enable_debug))
        return PreprocessResult(
            image=image.copy(),
            stages=[("grayscale", image.copy())] if enable_debug else [],
            scale_x=1.0,
            scale_y=1.0,
        )

    monkeypatch.setattr(engine.preprocessor, "process", process)
    monkeypatch.setattr(engine, "_save_debug_images", lambda *args: None)
    engine._prepare_image(np.zeros((3, 4), dtype=np.uint8))

    assert calls == [(None, True)]

    callback = lambda *args: None
    engine._prepare_image(np.zeros((3, 4), dtype=np.uint8), stage_callback=callback)
    assert calls[-1][0] is callback
    assert calls[-1][1] is False
