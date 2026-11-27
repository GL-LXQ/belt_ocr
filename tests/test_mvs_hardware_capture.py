"""在工控机上按已启用机器的现场参数验证海康采集。"""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from src.camera.camera import CaptureTask
from src.camera.hikrobot_sdk import MvsCamera, load_mvs_sdk
from src.config_util import AppConfig, load_config
from src.repo.machine_repo import MachineRepo
from src.runtime.hardware_lock import HardwareOwnershipLock
from src.service.machine_service import MachineService


def verify_capture_round(camera: MvsCamera, config: AppConfig, target_fps: float, frame_size: tuple[int, int]) -> None:
    """采集一轮并验证实际 SDK 的图像交接和证据编码。

    Args:
        camera: 已按现场配置打开的海康相机。
        config: 单帧和整轮等待时间配置。
        target_fps: 本机固定帧率。
        frame_size: 本机 ROI 的宽、高。

    Returns:
        None，取帧、帧号或图像编码异常时测试失败。
    """
    # 用生产采集任务连续交接 32 张有效图像。
    task = CaptureTask(
        camera,
        time.monotonic(),
        config.camera_timeout_ms,
        capture_timeout_ms=config.capture_timeout_ms,
        capture_fps=target_fps,
    )

    def accept_frame(frame, frame_index):
        assert (frame.width, frame.height) == frame_size
        if frame_index == 32:
            task.qualified_frame_limit_reached.set()

    task.on_frame_received = accept_frame
    with camera.capture_lock:
        result = task.run_capture()

    # 打印本轮各类帧率、编号缺口和异常帧数。
    stats = result.statistics
    print(
        f"{camera.serial} 目标 {target_fps}，读回 {stats['accepted_capture_fps']}，设备预计 {stats['resulting_frame_rate_fps']}，"
        f"主机有效 {stats['actual_frame_rate_fps']:.2f} FPS，帧率设置 {stats['fps_prepare_ms']:.2f} ms，"
        f"丢包 {stats['lost_packet_count']} 个，"
        f"异常 {stats['abnormal_image_count']} 张，编号缺口 {stats['possible_missing_frame_count']} 张"
    )
    assert stats["stop_reason"] == "qualified_frame_count"
    assert len(result.frames) == stats["received_frame_count"] == 32
    assert stats["abnormal_image_count"] == stats["possible_missing_frame_count"] == 0
    assert stats["nonincreasing_frame_number_count"] == 0

    # 停流后用正式 SDK 编码首帧，并逐点核对无损图片。
    frame = result.frames[0]
    for image_format in ("jpg", "bmp"):
        with Image.open(BytesIO(camera.encode_image(frame, image_format))) as decoded:
            decoded.load()
            assert decoded.size == frame_size
            if image_format == "bmp":
                assert decoded.convert("L").tobytes() == frame.image_bytes


@pytest.mark.skipif(os.getenv("BELT_OCR_MVS_TEST") != "1", reason="现场设置 BELT_OCR_MVS_TEST=1 后连接真实设备")
def test_enabled_cameras_capture_concurrently_on_hardware():
    """独占已配置的现场设备，验证首次启动和下一轮重新取流。"""
    config = load_config(Path("config"))
    with (
        HardwareOwnershipLock(),
        closing(load_mvs_sdk(config.mvs_development_directory, config.mvs_dll_directory)) as sdk,
    ):
        # 读取业务库已启用的机器。
        assert config.database_path.is_file(), "请先在机器管理中配置启用的机器"
        machines = MachineRepo(config.database_path).list_enabled()
        assert machines, "请先启用需要验收的机器"

        # 按生产设置打开设备，保留每台相机的区域和固定帧率。
        cameras = []
        for machine in machines:
            region = (machine["roi_x"], machine["roi_y"], machine["roi_width"], machine["roi_height"])
            target_fps = MachineService.get_machine_capture_fps(machine)
            camera = sdk.open_camera(
                machine["camera_serial"],
                pixel_format=config.camera_pixel_format,
                exposure_time_us=config.camera_exposure_time_us,
                gain=config.camera_gain,
                line_selector=config.camera_line_selector,
                line_mode=config.camera_line_mode,
                line_source=config.camera_line_source,
                strobe_enabled=config.camera_strobe_enabled,
                image_region=region,
            )
            cameras.append((camera, target_fps, region[2:]))

        # 各机并发采集两轮，每轮等待全部设备停流。
        with ThreadPoolExecutor(max_workers=len(cameras)) as pool:
            for _ in range(2):
                futures = [
                    pool.submit(verify_capture_round, camera, config, fps, size) for camera, fps, size in cameras
                ]
                for future in futures:
                    future.result()
