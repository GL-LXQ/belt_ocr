"""提供 spawn 可导入的轻量 OCR 子进程入口。"""

import multiprocessing
from multiprocessing.connection import wait
import logging
import os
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
    # 无控制台的 spawn 子进程也需要可写流，再导入推理库。
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    sys.stdout = sys.stderr
    try:
        if not wait_for_parent_release(connection):
            return

        # 收到父进程启动通知后导入推理依赖。
        connection.send(("initializing", "导入推理依赖"))
        import numpy as np
        from .config import load_ocr_pipeline_config
        from .ocr_engine import BeltOCREngine

        # 将 OCR 调试日志交给父进程现有日志处理器。
        log_handler = WorkerLogHandler(connection)
        pipeline_logger.setLevel(logging.DEBUG)
        pipeline_logger.addHandler(log_handler)
        pipeline_logger.propagate = False

        # 读取配置并初始化 OCR 模型。
        configuration = load_ocr_pipeline_config(config_path)
        connection.send(("initializing", "初始化推理模型"))
        engine = BeltOCREngine(configuration)
        connection.send(("ready",))

        # 持续接收整轮识别请求。
        while True:
            request_message = connection.recv()
            if not isinstance(request_message, tuple) or len(request_message) not in (4, 5):
                raise ValueError("未知 OCR 请求")
            kind, request_id, cycle_id, image_count = request_message[:4]
            collect_diagnostics = bool(request_message[4]) if len(request_message) == 5 else False
            log_handler.request_id = request_id
            if kind == "rescan":
                from .rescan import run_rescan_request

                run_rescan_request(connection, request_id, image_count, engine)
                continue
            if kind != "recognize":
                raise ValueError("未知 OCR 请求")

            # 保存当前周期全部图片、原始帧编号和坐标元数据。
            cycle_frames = []
            cycle_images = []
            image_batch_size = configuration.ocr.image_batch_size
            for batch_start in range(0, image_count, image_batch_size):
                batch_end = min(batch_start + image_batch_size, image_count)
                for _ in range(batch_start, batch_end):
                    # 接收增强图片消息头和对应的像素字节。
                    header = connection.recv()
                    pixels = connection.recv_bytes()
                    if (
                        not isinstance(header, tuple)
                        or len(header) != 6
                        or header[0] != "preprocessed"
                    ):
                        raise ValueError("OCR 图片头信息格式错误")
                    (
                        input_kind,
                        frame_id,
                        width,
                        height,
                        channel_count,
                        metadata,
                    ) = header

                    # 核对增强图尺寸、通道数和像素载荷长度。
                    if width <= 0 or height <= 0 or channel_count not in (1, 3, 4):
                        raise ValueError("OCR 增强图片尺寸或通道数无效")
                    expected_size = height * width * channel_count
                    if len(pixels) != expected_size:
                        raise ValueError("OCR 图片字节长度与尺寸不匹配")

                    # 按增强图消息头重建图片像素。
                    image_shape = (height, width, channel_count)
                    image = np.frombuffer(pixels, dtype=np.uint8).reshape(image_shape)

                    # 按接收顺序保存增强图、帧编号和坐标元数据。
                    cycle_frames.append(frame_id)
                    cycle_images.append((image, metadata))
                    del image, metadata, pixels

                # 确认本批已收齐，再继续接收后续图片。
                connection.send(("received", request_id, batch_end))

            # 收齐当前周期图片后统一判断方向并执行批量识别。
            if collect_diagnostics:
                diagnostic_events = []
                cycle_results = engine.process_preprocessed_cycle(
                    cycle_images,
                    diagnostic_callback=diagnostic_events.append,
                )
            else:
                diagnostic_events = None
                cycle_results = engine.process_preprocessed_cycle(cycle_images)
            if len(cycle_results) != len(cycle_frames):
                raise RuntimeError("OCR 周期结果数量与图片数量不一致")
            for frame_id, result in zip(cycle_frames, cycle_results):
                connection.send(("image", request_id, frame_id, result))

            # 开启周期调试时按需组装并回传轻量检测、判向和耗时诊断。
            if diagnostic_events is not None:
                from src.debug.cycle_debug_collectors import build_worker_cycle_diagnostics

                worker_diagnostics = build_worker_cycle_diagnostics(
                    cycle_frames,
                    cycle_images,
                    diagnostic_events,
                )
                connection.send(("diagnostics", request_id, worker_diagnostics))

            # 通知父进程本轮全部图片已识别完成。
            connection.send(("complete", request_id, image_count))

            # 清除已完成周期的图片、元数据和结果引用。
            del cycle_frames, cycle_images, cycle_results, diagnostic_events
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
