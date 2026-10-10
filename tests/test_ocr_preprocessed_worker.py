"""验证真实 OCR worker 的原始图片和预处理图片通信入口。"""

import json
from pathlib import Path

import numpy as np
import pytest

from src.ocr.process import OcrProcess, OcrProcessError
from src.ocr.types import OCRLine


class FakeBackend:
    """返回可核对像素、尺寸和固定坐标的测试后端。"""

    def __init__(self, mode="normal"):
        """保存测试后端行为。

        Args:
            mode: `normal`、`wrong_count` 或 `error`。

        Returns:
            None  # 测试后端已创建
        """
        self.mode = mode

    def predict_batch(self, images):
        """根据输入图片返回固定 OCR 行或模拟后端故障。

        Args:
            images: 已由 OCR 引擎补齐尺寸的 BGR 图片列表。

        Returns:
            [[OCRLine(...)]]  # 每张图片对应的 OCR 行
        """
        if self.mode == "wrong_count":
            return []
        if self.mode == "error":
            raise RuntimeError("FakeBackend 推理失败")

        results = []
        for image in images:
            first_pixel = "-".join(str(int(value)) for value in image[0, 0])
            bottom_pixel = str(int(image[-1, 0, 0]))
            text = f"{first_pixel}|{image.shape[1]}x{image.shape[0]}|{bottom_pixel}"
            results.append([
                OCRLine(
                    text=text,
                    bbox=[20, 10, 40, 30],
                    confidence=0.95,
                )
            ])
        return results


def run_real_worker_with_fake_backend(connection, config_path):
    """在 spawn 子进程中调用真实 worker，并注入无 GPU 测试后端。

    Args:
        connection: OcrProcess 创建的子进程通信连接。
        config_path: 测试用 OCR 配置路径。

    Returns:
        None  # 真实 worker 已完成其通信生命周期
    """
    from src.ocr import engine as engine_module
    from src.ocr import worker as worker_module

    configuration_data = json.loads(Path(config_path).read_text(encoding="utf-8"))
    backend_mode = configuration_data.get("test_backend_mode", "normal")
    real_engine = engine_module.BeltOCREngine

    def create_engine(configuration):
        """使用 FakeBackend 创建真实 OCR 引擎。

        Args:
            configuration: 已解析的 AppConfig。

        Returns:
            BeltOCREngine(...)  # 使用测试后端的真实引擎
        """
        return real_engine(configuration, backend=FakeBackend(backend_mode))

    # 替换 run_ocr_worker 动态导入的引擎构造，保持真实通信入口不变。
    engine_module.BeltOCREngine = create_engine
    worker_module.run_ocr_worker(connection, config_path)


def create_real_manager(tmp_path, backend_mode="normal", image_batch_size=2):
    """创建使用真实 run_ocr_worker 和 FakeBackend 的进程管理器。

    Args:
        tmp_path: pytest 临时目录。
        backend_mode: 测试后端行为。
        image_batch_size: 发送给 worker 的图片批大小。

    Returns:
        OcrProcess(...)  # 尚未初始化的真实 OCR 进程管理器
    """
    config_path = tmp_path / "worker.json"
    config_path.write_text(
        json.dumps(
            {
                "test_backend_mode": backend_mode,
                "ocr": {"device": "cpu", "image_batch_size": image_batch_size},
                "preprocess": {"enabled": False},
                "filters": {"discard_edge_lines": False},
            }
        ),
        encoding="utf-8",
    )
    return OcrProcess(
        config_path,
        worker=run_real_worker_with_fake_backend,
        image_batch_size=image_batch_size,
    )


def build_metadata(off_x, off_y, scale_x=1.0, scale_y=1.0):
    """构造预处理图片所需的坐标还原元数据。

    Args:
        off_x: ROI 横向偏移。
        off_y: ROI 纵向偏移。
        scale_x: 预处理横向缩放比例。
        scale_y: 预处理纵向缩放比例。

    Returns:
        dict  # 预处理图片的完整坐标元数据
    """
    return {
        "roi_width": 100,
        "roi_height": 100,
        "off_x": off_x,
        "off_y": off_y,
        "scale_x": scale_x,
        "scale_y": scale_y,
        "output_scale_x": 1.0,
        "output_scale_y": 1.0,
    }


def get_first_line(result):
    """读取单张 OCR 结果中的第一行文字。

    Args:
        result: BeltOCREngine 整理后的单张图片结果。

    Returns:
        str  # 第一行 OCR 文字
    """
    return result["blocks"][0]["lines"][0]["text"]


def test_real_worker_preprocessed_batch_preserves_pixels_and_metadata(tmp_path):
    """验证预处理图片批量传输、尺寸补齐、帧顺序和坐标还原。

    Args:
        tmp_path: pytest 临时目录。

    Returns:
        None  # 三张图片均按输入顺序返回并保留预处理坐标
    """
    manager = create_real_manager(tmp_path, image_batch_size=2)
    first_image = np.array(
        [[[1, 2, 3], [4, 5, 6], [7, 8, 9]], [[10, 11, 12], [13, 14, 15], [16, 17, 18]]],
        dtype=np.uint8,
    )
    second_image = np.array(
        [[[21, 22, 23], [24, 25, 26]], [[27, 28, 29], [30, 31, 32]], [[40, 41, 42], [43, 44, 45]]],
        dtype=np.uint8,
    )
    third_image = np.array([[[51, 52, 53], [54, 55, 56], [57, 58, 59], [60, 61, 62]]], dtype=np.uint8)
    images = [
        ("frame-a", 3, 2, 3, first_image.tobytes(), build_metadata(10, 20, 2.0, 2.0)),
        ("frame-b", 2, 3, 3, second_image.tobytes(), build_metadata(2, 3)),
        ("frame-c", 4, 1, 3, third_image.tobytes(), build_metadata(0, 0)),
    ]

    try:
        manager.initialize()
        with manager.request("machine-1", "cycle-1", 5):
            results = manager.recognize_prepared_images(images)
    finally:
        manager.close()

    assert [get_first_line(result) for result in results] == [
        "1-2-3|3x3|0",
        "21-22-23|3x3|40",
        "51-52-53|4x1|51",
    ]
    assert results[0]["blocks"][0]["lines"][0]["bbox"] == [20, 25, 30, 35]
    assert results[1]["blocks"][0]["lines"][0]["bbox"] == [22, 13, 42, 33]


def test_real_worker_raw_image_entry_remains_available(tmp_path):
    """验证原始三元图片头仍通过完整图片入口处理。

    Args:
        tmp_path: pytest 临时目录。

    Returns:
        None  # 原始图片请求仍返回一张 OCR 结果
    """
    manager = create_real_manager(tmp_path)
    raw_image = np.array([[9, 8], [3, 1]], dtype=np.uint8)
    try:
        manager.initialize()
        with manager.request("machine-1", "cycle-raw", 5):
            results = manager.recognize_images([("raw-frame", 2, 2, raw_image.tobytes())])
    finally:
        manager.close()

    assert len(results) == 1
    assert get_first_line(results[0]) == "9-9-9|2x2|3"


@pytest.mark.parametrize("backend_mode", ["wrong_count", "error"])
def test_real_worker_reports_backend_errors_through_error_channel(tmp_path, backend_mode):
    """验证后端返回数量错误和抛出异常均通过 worker 错误通道返回。

    Args:
        tmp_path: pytest 临时目录。
        backend_mode: `wrong_count` 或 `error`。

    Returns:
        None  # 父进程收到带远端堆栈的 OcrProcessError
    """
    manager = create_real_manager(tmp_path, backend_mode=backend_mode)
    image = np.zeros((2, 2, 3), dtype=np.uint8)
    prepared_image = [("frame", 2, 2, 3, image.tobytes(), build_metadata(0, 0))]
    try:
        manager.initialize()
        with manager.request("machine-1", "cycle-error", 5):
            with pytest.raises(OcrProcessError):
                manager.recognize_prepared_images(prepared_image)
        assert manager.failure is not None
        if backend_mode == "wrong_count":
            assert "OCR 返回图片数量不一致" in manager.failure.traceback_text
        else:
            assert "FakeBackend 推理失败" in manager.failure.traceback_text
    finally:
        manager.close()

