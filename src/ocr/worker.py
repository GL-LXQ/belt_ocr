"""提供 spawn 可导入的轻量 OCR 子进程入口。"""

import multiprocessing
from multiprocessing.connection import wait
import sys
import traceback


def wait_for_parent_release(connection):
    """在父进程建立所有权保护前等待放行或父进程退出。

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

        # 仅在受保护的子进程中加载模型与重型依赖。
        connection.send(("initializing", "导入推理依赖"))
        import numpy as np
        from .config import load_config
        from .engine import BeltOCREngine

        # 读取模型配置并报告实际模型初始化阶段。
        configuration = load_config(config_path)
        connection.send(("initializing", "初始化推理模型"))
        engine = BeltOCREngine(configuration)
        connection.send(("ready",))

        # 每轮按原顺序读取、推理和整理全部图片。
        while True:
            kind, request_id, session_id, image_count = connection.recv()
            if kind != "recognize":
                raise ValueError("未知 OCR 请求")
            for image_index in range(image_count):
                frame_id, width, height = connection.recv()
                pixels = connection.recv_bytes()
                image = np.frombuffer(pixels, dtype=np.uint8).reshape(height, width)
                result = engine.process_image(image)
                connection.send(("image", request_id, frame_id, result))

                # 释放已经完成推理的原始图像引用。
                del image, pixels, result
            connection.send(("complete", request_id, image_count))
    except (EOFError, BrokenPipeError):
        pass
    except Exception:
        # 保留原始异常类型和堆栈，不转为普通业务失败。
        try:
            connection.send(("error", request_id, traceback.format_exc()))
            connection.recv()
        except (OSError, EOFError):
            pass
    finally:
        connection.close()
