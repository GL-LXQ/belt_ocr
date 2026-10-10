"""提供可被真实 spawn 导入的无模型 OCR 测试入口。"""

import json
import os
from pathlib import Path
import sys
import threading
import time
import traceback

from src.ocr.worker import wait_for_parent_release


def fake_ocr_worker(connection, config_path):
    """根据临时配置模拟初始化、推理和异常。

    Args:
        connection: 真实私有 Pipe 子端。
        config_path: 包含测试模式及同步文件路径的 JSON 文件。

    Returns:
        None  # 由父进程回收，未加载模型或硬件
    """
    if not wait_for_parent_release(connection):
        return
    options = json.loads(Path(config_path).read_text(encoding="utf-8"))
    mode = options.get("mode", "echo")
    directory = Path(config_path).parent
    (directory / "initialized").write_text(str(os.getpid()), encoding="utf-8")

    # 使用管道阻塞模拟无法完成的模型初始化。
    if mode == "init_hang":
        connection.recv()
        return
    if mode == "init_error":
        try:
            raise RuntimeError("模型初始化失败")
        except RuntimeError:
            connection.send(("error", None, traceback.format_exc()))
        connection.recv()
        return

    # 模拟真实 worker 的依赖导入和模型初始化进度。
    if options.get("initialization_progress"):
        connection.send(("initializing", "导入推理依赖"))
        connection.send(("initializing", "初始化推理模型"))
    connection.send(("ready",))

    # 不读取图像，迫使大图发送进入操作系统等待。
    if mode == "no_read":
        while True:
            time.sleep(1)
    while True:
        try:
            kind, request_id, cycle_id, count = connection.recv()
            for frame_index in range(count):
                header = connection.recv()
                if len(header) == 3:
                    frame_id, width, height = header
                    channel_count = None
                    metadata = None
                elif len(header) == 6 and header[0] == "preprocessed":
                    _, frame_id, width, height, channel_count, metadata = header
                else:
                    raise ValueError("OCR 图片头信息格式错误")
                pixels = connection.recv_bytes()
                result = {
                    "blocks": [],
                    "frame_id": frame_id,
                    "width": width,
                    "height": height,
                    "pixel_count": len(pixels),
                    "pid": os.getpid(),
                }
                if channel_count is not None:
                    result["channel_count"] = channel_count
                    result["metadata"] = metadata
                (directory / "entered").touch()

                # 模拟原生崩溃、通信中断和明确的模型异常。
                if mode == "crash":
                    os._exit(17)
                if mode == "disconnect":
                    connection.close()
                    while True:
                        time.sleep(1)
                if mode in {"engine_error", "wrong_error_request"}:
                    returned_request_id = request_id + 1 if mode == "wrong_error_request" else request_id
                    try:
                        raise RuntimeError("推理失败")
                    except RuntimeError:
                        connection.send(("error", returned_request_id, traceback.format_exc()))
                    connection.recv()
                    return

                # 延长线程切换间隔并持续运行，模拟持有 GIL 的推理。
                if mode == "busy":
                    sys.setswitchinterval(60)
                    deadline = time.monotonic() + options.get("busy_seconds", 60)
                    accumulator = 0
                    while time.monotonic() < deadline:
                        accumulator += 1
                if mode == "gate":
                    while not (directory / "release").exists():
                        time.sleep(0.005)
                if mode == "wrong_request":
                    request_id += 1
                connection.send(("image", request_id, frame_id, result))

            # 在整轮完成响应处返回真实异常堆栈。
            if mode == "complete_error":
                try:
                    raise RuntimeError("推理失败")
                except RuntimeError:
                    connection.send(("error", request_id, traceback.format_exc()))
                connection.recv()
                return
            if mode == "incomplete":
                connection.recv()
                return
            connection.send(("complete", request_id, count))
        except (EOFError, OSError):
            return


def run_owned_test_parent(config_path, ready_path):
    """启动真实受保护 OCR 供外层测试强制结束父进程。

    Args:
        config_path: 假 worker 配置路径。
        ready_path: 写入 OCR 子进程编号的同步路径。

    Returns:
        None  # 外层测试强制结束本进程
    """
    from src.ocr import process as process_module
    from src.ocr.process import OcrProcess

    manager = OcrProcess(Path(config_path), worker=fake_ocr_worker)
    mode = json.loads(Path(config_path).read_text(encoding="utf-8")).get("mode")

    # 在归属 Job 前暂停父进程，验证启动门控的父进程死亡路径。
    if mode == "before_job":
        def hold_before_job(process_handle):
            """发布刚创建的子进程编号并等待外层测试终止父进程。

            Args:
                process_handle: 尚未纳入 Job 的进程句柄。

            Returns:
                None  # 本测试路径由外部终止
            """
            pending = Path(ready_path).with_suffix(".pending")
            pending.write_text(str(manager.process_id), encoding="utf-8")
            pending.replace(ready_path)
            threading.Event().wait()

        process_module.create_windows_job = hold_before_job
        manager.initialize()
        return

    # 初始化阻塞时由独立调用线程保留真实管理器生命周期。
    if mode == "init_hang":
        threading.Thread(target=manager.initialize).start()
        while not (Path(config_path).parent / "initialized").exists():
            time.sleep(0.005)
    else:
        manager.initialize()
    pending_path = Path(ready_path).with_suffix(".pending")
    pending_path.write_text(str(manager.process_id), encoding="utf-8")
    pending_path.replace(ready_path)
    if mode == "busy":
        with manager.request("1", "orphan-test", 120):
            manager.recognize_images([("frame", 1, 1, b"a")])
    while True:
        time.sleep(1)


def create_test_recognizer(manager=None):
    """为串行生命周期测试创建显式单 Worker 的识别器。

    Args:
        manager: 可注入真实假 Worker 管理器或受控替身。

    Returns:
        TextRecognizer(...)  # 使用单 Worker 池的测试识别器
    """
    from unittest.mock import patch

    from src.ocr.worker_pool import OcrWorkerPool
    from src.text_recognizer import TextRecognizer

    # 保留真实分配流程，仅在指定管理器时替换进程构造。
    config_path = Path(__file__).resolve().parents[1] / "src" / "ocr" / "config.yaml"
    if manager is None:
        pool = OcrWorkerPool(config_path, worker_count=1)
    else:
        with patch("src.ocr.worker_pool.OcrProcess", return_value=manager):
            pool = OcrWorkerPool(config_path, worker_count=1)
    return TextRecognizer(ocr_pool=pool)
