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
        from .engine import BeltOCREngine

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
                batch_prepared = False
                batch_end = min(batch_start + configuration.ocr.image_batch_size, image_count)
                for _ in range(batch_start, batch_end):
                    header = connection.recv()
                    pixels = connection.recv_bytes()
                    if len(header) == 3:
                        frame_id, width, height = header
                        metadata = {
                            "off_x": 0,
                            "off_y": 0,
                            "output_scale_x": 1.0,
                            "output_scale_y": 1.0,
                        }
                    elif len(header) == 7:
                        batch_prepared = True
                        (
                            frame_id,
                            width,
                            height,
                            off_x,
                            off_y,
                            output_scale_x,
                            output_scale_y,
                        ) = header
                        metadata = {
                            "off_x": off_x,
                            "off_y": off_y,
                            "output_scale_x": output_scale_x,
                            "output_scale_y": output_scale_y,
                        }
                    else:
                        raise ValueError("OCR 图片头信息格式错误")
                    image = np.frombuffer(pixels, dtype=np.uint8).reshape(height, width)
                    batch_frames.append(frame_id)
                    batch_images.append(image)
                    batch_metadata.append(metadata)

                # 已准备 ROI 的请求只执行增强和推理，旧请求继续走完整图片入口。
                if batch_prepared:
                    batch_results = engine.process_prepared_images(
                        list(zip(batch_images, batch_metadata))
                    )
                else:
                    batch_results = engine.process_images(batch_images)
                if len(batch_results) != len(batch_frames):
                    raise RuntimeError("OCR 批次结果数量与图片数量不一致")
                for frame_id, result in zip(batch_frames, batch_results):
                    connection.send(("image", request_id, frame_id, result))

                # 释放当前批次已经完成推理的图片引用。
                del batch_frames, batch_images, batch_results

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
