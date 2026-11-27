"""验证多机硬件区域隔离、局部坐标和模拟图片输入。"""

from dataclasses import replace
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
import numpy as np
import pytest

from scripts import generate_ocr_history_data as history_module
from scripts.simulate_cycle import load_camera_frames
from src.camera.hikrobot_sdk import CameraFrame, MvsError, PIXEL_TYPE_MONO8
from src.config_util import FREQUENCY_ROI_FIELDS, DisplacementFilterConfig
from src.enums import FrequencyMode
from src.exceptions import MachineServiceError
from src.ocr_pipeline.config import load_ocr_pipeline_config
from src.ocr_pipeline.ocr_engine import BeltOCREngine
from src.repo.machine_repo import MachineRepo
from src.runtime.system_runtime import SystemRuntime
from src.text_recognizer import FrameProcessingStats, TextRecognizer
from src import text_recognizer as recognizer_module
from test_camera_connection_audit import camera_environment, FakeOwnershipLock


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "top,bottom,height",
    [(435, 500, 192), (550, 629, 192), (550, 549, 192), (550, 581, 192), (465.5, 520, 192), (436, 460, 24)],
)
async def test_invalid_enabled_band_rejects_start_before_opening_devices(camera_environment, top, bottom, height):
    """启动前列出条带无效的全部启用机台。"""
    configuration, sdk = camera_environment
    with sqlite3.connect(configuration.database_path) as connection:
        connection.execute("UPDATE machine SET motion_roi_top = roi_y - 1 WHERE id = 1")
        connection.execute(
            "UPDATE machine SET motion_roi_top = ?, motion_roi_bottom = ?, roi_height = ? WHERE id = 3",
            (top, bottom, height),
        )

    # 校验失败时还没有分配任何机器的采集资源。
    runtime = SystemRuntime(configuration, FakeOwnershipLock())
    try:
        with pytest.raises(MachineServiceError, match="测试机器3（3）.*位移条带") as failure:
            await runtime.start()
        assert "测试机器1（1）的位移条带" in str(failure.value)
        assert "测试机器2" not in str(failure.value)
        assert not runtime.accepting_signals
        assert not runtime.machines
        assert sdk.opened_serials == []
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_disabled_machine_band_does_not_block_start(camera_environment):
    """未启用机器的条带不参与本次启动校验。"""
    configuration, sdk = camera_environment
    with sqlite3.connect(configuration.database_path) as connection:
        connection.execute("UPDATE machine SET motion_roi_bottom = motion_roi_top, enabled = 0 WHERE id = 3")
    runtime = SystemRuntime(configuration, FakeOwnershipLock())
    try:
        await runtime.start()
        assert runtime.accepting_signals
        assert set(runtime.machines) == {"1", "2", "4"}
        assert "CAM3" not in sdk.opened_serials
    finally:
        await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", list(FrequencyMode))
async def test_invalid_frequency_regions_report_all_enabled_machines(camera_environment, mode):
    """在打开设备前汇总所有启用机台的频率 ROI 越界。"""
    configuration, sdk = camera_environment
    configuration = replace(configuration, frequency_mode=mode)
    with sqlite3.connect(configuration.database_path) as connection:
        connection.execute("UPDATE machine SET frequency_roi_x = 1 WHERE id = 1")
        connection.execute("UPDATE machine SET frequency_roi_y = 1 WHERE id = 3")
        connection.execute("UPDATE machine SET frequency_roi_x = 1, enabled = 0 WHERE id = 4")

    runtime = SystemRuntime(configuration, FakeOwnershipLock())
    try:
        with pytest.raises(MachineServiceError) as failure:
            await runtime.start()
        assert str(failure.value).splitlines() == [
            "机器 测试机器1（1）：频率相机 ROI 超出画面宽度。",
            "机器 测试机器3（3）：频率相机 ROI 超出画面高度。",
        ]
        assert not runtime.machines and runtime.capture_executor is None
        assert sdk.opened_serials == []
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_invalid_hardware_roi_fails_only_its_machine(camera_environment, monkeypatch):
    configuration, sdk = camera_environment
    repository = MachineRepo(configuration.database_path)
    repository.update(2, "测试机器2", "CAM2", "FREQ2", True, None, camera_region=(0, 450, 1280, 228))
    open_camera = sdk.open_camera

    # 模拟单台设备拒绝不符合步进的偏移。
    def validate_region(serial, **parameters):
        if parameters["image_region"][1] == 450:
            raise MvsError("OffsetY=450 不符合设备要求，步进 4")
        return open_camera(serial, **parameters)

    monkeypatch.setattr(sdk, "open_camera", validate_region)
    runtime = SystemRuntime(configuration, FakeOwnershipLock())
    try:
        await runtime.start()
        assert runtime.machines["2"].camera.sdk_camera is None
        assert runtime.machines["1"].camera.sdk_camera is not None
        assert runtime.machines["3"].camera.sdk_camera is not None
        assert runtime.accepting_signals
    finally:
        await runtime.stop()


def test_different_sized_camera_frames_keep_local_origin_without_yaml_recrop(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text(
        "roi: {x: 0, y: 436, w: 1280, h: 192}\ncamera: {displacement_filter: {enabled: false}}\n",
        encoding="utf-8",
    )
    recognizer = TextRecognizer(tmp_path, ocr_pool=Mock())
    passed = SimpleNamespace(excluded=False)
    monkeypatch.setattr(recognizer_module, "analyze_no_text_frame", lambda image, **options: passed)
    monkeypatch.setattr(recognizer_module, "analyze_edge_text", lambda image, **options: passed)
    enhanced_frames = []

    # 两台机器输入尺寸均与 YAML 默认值不同。
    for machine_number, shape in enumerate(((32, 64), (48, 80)), start=1):
        pixels = np.full(shape, 100, dtype=np.uint8)
        camera_frame = CameraFrame(
            camera_serial=f"CAM{machine_number}",
            frame_number=1,
            device_timestamp=0,
            host_timestamp=0,
            received_monotonic=0,
            width=shape[1],
            height=shape[0],
            pixel_type=PIXEL_TYPE_MONO8,
            lost_packet_count=0,
            image_bytes=pixels.tobytes(),
        )
        frame = recognizer.create_cycle_frame(
            f"cycle-{machine_number}",
            "capture",
            camera_frame.camera_serial,
            camera_frame,
        )

        # 为当前相机登记这一轮的完整 ROI 条带。
        displacement_config = DisplacementFilterConfig(
            motion_roi_top=frame.sensor_roi_y,
            motion_roi_bottom=frame.sensor_roi_y + shape[0],
        )
        recognizer.reset_displacement_filter(
            frame.cycle_id,
            frame.camera_serial,
            displacement_config=displacement_config,
        )

        # 验证局部图像尺寸和增强结果。
        stats = FrameProcessingStats(raw_frame_count=1)
        prepared = recognizer._filter_frame_for_ocr(frame, 1, stats)
        assert (prepared.roi_width, prepared.roi_height) == (shape[1], shape[0])
        assert (prepared.off_x, prepared.off_y) == (0, 0)
        enhanced_frames.append(recognizer._enhance_frame_for_ocr(prepared, 1, stats))

    # 共用 OCR 引擎按逐图元数据处理，不调用全幅裁剪入口。
    backend = Mock()
    backend.predict_cycle.return_value = [[], []]
    engine = BeltOCREngine(load_ocr_pipeline_config(path), backend=backend)
    engine._prepare_image = Mock(side_effect=AssertionError("不能重复裁剪相机区域"))
    inputs = [(frame.enhanced_image, {
        "roi_width": frame.roi_width,
        "roi_height": frame.roi_height,
        "off_x": frame.off_x,
        "off_y": frame.off_y,
        "scale_x": frame.scale_x,
        "scale_y": frame.scale_y,
        "output_scale_x": frame.output_scale_x,
        "output_scale_y": frame.output_scale_y,
    }) for frame in enhanced_frames]
    assert len(engine.process_preprocessed_cycle(inputs)) == 2
    assert [image.shape[:2] for image in backend.predict_cycle.call_args.args[0]] == [(32, 64), (48, 80)]


@pytest.mark.parametrize("input_is_roi", [False, True])
def test_simulated_frames_crop_full_input_or_preserve_roi_input(tmp_path, input_is_roi):
    pixels = np.arange(80, dtype=np.uint8).reshape(8, 10)
    assert cv2.imwrite(str(tmp_path / "frame.bmp"), pixels)
    frames = load_camera_frames(tmp_path, "CAM1", (2, 1, 4, 3), input_is_roi=input_is_roi)
    expected = pixels if input_is_roi else pixels[1:4, 2:6]
    assert (frames[0].height, frames[0].width) == expected.shape
    assert frames[0].image_bytes == expected.tobytes()


def test_simulation_rejects_full_image_smaller_than_machine_roi(tmp_path):
    assert cv2.imwrite(str(tmp_path / "small.bmp"), np.zeros((4, 4), dtype=np.uint8))
    with pytest.raises(ValueError, match="不足以覆盖"):
        load_camera_frames(tmp_path, "CAM1", (0, 436, 1280, 192))


def test_generated_machine_roi_matches_generated_yaml_defaults(tmp_path, monkeypatch):
    # 独立项目配置使用与迁移常量不同的相机默认设置。
    project_directory = tmp_path / "project"
    (project_directory / "config").mkdir(parents=True)
    (project_directory / "config/config.yaml").write_text(
        "application:\n  database_path: ../data/source.sqlite3\n  evidence_directory: ../evidence\n"
        "roi: {x: 32, y: 64, w: 320, h: 160}\n"
        "camera: {displacement_filter: {motion_roi_top: 80, motion_roi_bottom: 156}}\n"
        "frequency: {default_roi: [8, 16, 240, 120], default_exposure: -7}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(history_module, "PROJECT_DIRECTORY", project_directory)
    result = history_module.generate_history_fixture(tmp_path / "fixture")
    rows = MachineRepo(history_module.Path(result["database_path"])).list_all()
    saved_regions = [(row["roi_x"], row["roi_y"], row["roi_width"], row["roi_height"]) for row in rows]
    assert saved_regions == [(32, 64, 320, 160)] * 4
    assert [(row["motion_roi_top"], row["motion_roi_bottom"]) for row in rows] == [(80, 156)] * 4
    assert [tuple(row[name] for name in FREQUENCY_ROI_FIELDS) for row in rows] == [(8, 16, 240, 120)] * 4
    assert [row["frequency_exposure"] for row in rows] == [-7] * 4
    configuration = load_ocr_pipeline_config(result["config_path"])
    assert configuration.roi.get_camera_region() == (32, 64, 320, 160)
