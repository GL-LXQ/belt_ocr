"""提供 spawn 可导入的轻量 OCR 子进程入口。"""

import multiprocessing
from multiprocessing.connection import wait
import logging
import sys
import traceback


class WorkerLogHandler(logging.Handler):
    """通过当前 Worker 管道转发 OCR 调试日志。"""

    def __init__(self, connection):
        super().__init__(logging.DEBUG)
        self.connection = connection
        self.request_id = None

    def emit(self, record):
        """发送当前日志的来源、级别和完整消息。"""
        self.connection.send(
            (
                "log",
                self.request_id,
                record.name,
                record.levelno,
                record.getMessage(),
            )
        )


def wait_for_parent_release(connection):
    """等待父进程允许加载模型，父进程退出时结束等待。

    Args:
        connection: 私有子端通信连接。

    Returns:
        True  # 父进程已建立保护并允许加载模型
        False  # 父进程已退出或取消启动
    """
    parent = multiprocessing.parent_process()
    ready = wait([connection, parent.sentinel])
    if parent.sentinel in ready:
        return False
    try:
        return connection.recv() == ("start",)
    except EOFError:
        return False


def run_ocr_worker(connection, config_path):
    """完成模型初始化、逐轮推理及子端关闭。

    Args:
        connection: 私有子端通信连接。
        config_path: OCR 配置文件路径。

    Returns:
        None  # 子进程已结束，结果仅通过私有 IPC 返回
    """
    request_id = None
    log_handler = None
    pipeline_logger = logging.getLogger("src.ocr_pipeline")
    sys.stdout = sys.stderr
    try:
        if not wait_for_parent_release(connection):
            return

        # 收到父进程启动通知后导入推理依赖。
        connection.send(("initializing", "导入推理依赖"))
        import numpy as np
        from .config import load_config
        from .ocr_engine import BeltOCREngine

        # 将 OCR 调试日志交给父进程现有日志处理器。
        log_handler = WorkerLogHandler(connection)
        pipeline_logger.setLevel(logging.DEBUG)
        pipeline_logger.addHandler(log_handler)
        pipeline_logger.propagate = False

        # 读取配置并初始化 OCR 模型。
        configuration = load_config(config_path)
        connection.send(("initializing", "初始化推理模型"))
        engine = BeltOCREngine(configuration)
        connection.send(("ready",))

        # 持续接收整轮识别请求。
        while True:
            kind, request_id, cycle_id, image_count = connection.recv()
            if kind != "recognize":
                raise ValueError("未知 OCR 请求")
            log_handler.request_id = request_id

            # 保存当前周期全部图片、原始帧编号和坐标元数据。
            cycle_frames = []
            cycle_images = []
            cycle_mode = None
            image_batch_size = configuration.ocr.image_batch_size
            for batch_start in range(0, image_count, image_batch_size):
                batch_end = min(batch_start + image_batch_size, image_count)
                for _ in range(batch_start, batch_end):
                    header = connection.recv()
                    pixels = connection.recv_bytes()
                    if len(header) == 3:
                        if cycle_mode is True:
                            raise ValueError("OCR 周期混用了原始图片和增强图片")
                        cycle_mode = False
                        frame_id, width, height = header
                        image_shape = (height, width)
                        channel_count = 1
                    elif len(header) == 6 and header[0] == "preprocessed":
                        if cycle_mode is False:
                            raise ValueError("OCR 周期混用了原始图片和增强图片")
                        cycle_mode = True
                        (
                            input_kind,
                            frame_id,
                            width,
                            height,
                            channel_count,
                            metadata,
                        ) = header
                        image_shape = (height, width, channel_count)
                    else:
                        raise ValueError("OCR 图片头信息格式错误")

                    # 核对外部图片载荷并按通信头还原像素。
                    expected_size = height * width * channel_count
                    if len(pixels) != expected_size:
                        raise ValueError("OCR 图片字节长度与尺寸不匹配")
                    image = np.frombuffer(pixels, dtype=np.uint8).reshape(image_shape)

                    # 原始图片在进入周期推理前完成 ROI 裁剪和增强。
                    if not cycle_mode:
                        image, metadata = engine._prepare_image(image)
                    cycle_frames.append(frame_id)
                    cycle_images.append((image, metadata))
                    del image, metadata, pixels

                # 确认本批已收齐，再继续接收后续图片。
                connection.send(("received", request_id, batch_end))

            # 收齐当前周期图片后统一判断方向并执行批量识别。
            cycle_results = engine.process_preprocessed_cycle(cycle_images)
            if len(cycle_results) != len(cycle_frames):
                raise RuntimeError("OCR 周期结果数量与图片数量不一致")
            for frame_id, result in zip(cycle_frames, cycle_results):
                connection.send(("image", request_id, frame_id, result))

            # 通知父进程本轮全部图片已识别完成。
            connection.send(("complete", request_id, image_count))

            # 清除已完成周期的图片、元数据和结果引用。
            del cycle_frames, cycle_images, cycle_results
    except (EOFError, BrokenPipeError):
        pass
    except Exception:
        # 向父进程发送原始异常堆栈。
        try:
            connection.send(("error", request_id, traceback.format_exc()))

            # 等待父进程结束通信。
            connection.recv()
        except (OSError, EOFError):
            pass
    finally:
        # 移除当前 Worker 的日志转发处理器。
        if log_handler is not None:
            pipeline_logger.removeHandler(log_handler)
            log_handler.close()

        # 关闭子进程的通信连接。
        connection.close()
