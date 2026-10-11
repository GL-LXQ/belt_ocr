"""提供 spawn 可导入的轻量 OCR 子进程入口。"""

import multiprocessing
from multiprocessing.connection import wait
import sys
import traceback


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
    sys.stdout = sys.stderr
    try:
        if not wait_for_parent_release(connection):
            return

        # 收到父进程启动通知后导入推理依赖。
        connection.send(("initializing", "导入推理依赖"))
        import numpy as np
        from .config import load_config
        from .ocr_engine import BeltOCREngine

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

            # 按配置收齐一个批次的图片，保留帧顺序和身份。
            for batch_start in range(0, image_count, configuration.ocr.image_batch_size):
                batch_frames = []
                batch_images = []
                batch_metadata = []
                batch_preprocessed = False
                batch_mode = None
                batch_end = min(batch_start + configuration.ocr.image_batch_size, image_count)
                for _ in range(batch_start, batch_end):
                    header = connection.recv()
                    pixels = connection.recv_bytes()
                    if len(header) == 3:
                        if batch_mode is True:
                            raise ValueError("OCR 批次混用了原始图片和增强图片")
                        batch_mode = False
                        frame_id, width, height = header
                        image_shape = (height, width)
                    elif len(header) == 6 and header[0] == "preprocessed":
                        if batch_mode is False:
                            raise ValueError("OCR 批次混用了原始图片和增强图片")
                        batch_mode = True
                        batch_preprocessed = True
                        (
                            input_kind,
                            frame_id,
                            width,
                            height,
                            channel_count,
                            metadata,
                        ) = header
                        image_shape = (height, width, channel_count)
                        batch_metadata.append(metadata)
                    else:
                        raise ValueError("OCR 图片头信息格式错误")

                    expected_size = height * width * (channel_count if batch_preprocessed else 1)
                    if len(pixels) != expected_size:
                        raise ValueError("OCR 图片字节长度与尺寸不匹配")

                    # 按通信头中的尺寸还原像素，不执行 ROI 或图像增强。
                    image = np.frombuffer(pixels, dtype=np.uint8).reshape(image_shape)
                    batch_frames.append(frame_id)
                    batch_images.append(image)

                # 已完成预处理的请求直接推理，旧请求继续走完整图片入口。
                if batch_preprocessed:
                    batch_results = engine.process_preprocessed_images(
                        list(zip(batch_images, batch_metadata))
                    )
                else:
                    batch_results = engine.process_images(batch_images)
                if len(batch_results) != len(batch_frames):
                    raise RuntimeError("OCR 批次结果数量与图片数量不一致")
                for frame_id, result in zip(batch_frames, batch_results):
                    connection.send(("image", request_id, frame_id, result))

                # 释放当前批次已经完成推理的图片引用。
                del batch_frames, batch_images, batch_metadata, batch_results

            # 通知父进程本轮全部图片已识别完成。
            connection.send(("complete", request_id, image_count))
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
        # 关闭子进程的通信连接。
        connection.close()
