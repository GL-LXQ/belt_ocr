"""验证开发模拟器按配置生成和展示证据图片。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import cv2
import numpy as np
import pytest

from scripts import simulate_cycle as simulation_module
from src.camera.camera import Camera
from src.camera.hikrobot_sdk import PIXEL_TYPE_MONO8, CameraFrame
from src.config_util import AppConfig
from src.enums import EventType, FrequencyMode


@pytest.fixture
def camera_frame():
    """准备包含不同灰度值和奇数宽度的原始相机帧。"""
    return CameraFrame(
        camera_serial="camera-1",
        frame_number=1,
        device_timestamp=0,
        host_timestamp=0,
        received_monotonic=0.0,
        width=5,
        height=3,
        pixel_type=PIXEL_TYPE_MONO8,
        lost_packet_count=0,
        image_bytes=bytes((0, 2, 67, 129, 255, 33, 44, 55, 66, 77, 8, 9, 10, 11, 12)),
    )


@pytest.mark.parametrize("image_format", [None, "jpg", "bmp"])
def test_simulated_encoder_accepts_camera_format_and_preserves_bmp_pixels(
    camera_frame, monkeypatch, image_format
):
    # 使用真实 Camera 转发格式参数，并记录模拟编码器调用。
    camera = Camera.__new__(Camera)
    camera.sdk_camera = simulation_module.SimulatedCameraSdk(
        "camera-1", (camera_frame,)
    )
    encode_operation = Mock(wraps=cv2.imencode)
    monkeypatch.setattr(simulation_module.cv2, "imencode", encode_operation)
    format_options = {"image_format": image_format} if image_format is not None else {}

    # 按省略参数或显式格式编码同一张原始帧。
    image_data = camera.encode_image(camera_frame, **format_options)
    expected_format = image_format or "jpg"
    encode_operation.assert_called_once()
    assert encode_operation.call_args.args[0] == f".{expected_format}"
    expected_pixels = np.frombuffer(camera_frame.image_bytes, dtype=np.uint8)
    expected_pixels = expected_pixels.reshape(3, 5)
    np.testing.assert_array_equal(encode_operation.call_args.args[1], expected_pixels)

    # 校验真实文件标识和解码尺寸，BMP 像素逐点保持一致。
    decoded_pixels = cv2.imdecode(
        np.frombuffer(image_data, dtype=np.uint8), cv2.IMREAD_GRAYSCALE
    )
    assert decoded_pixels.shape == expected_pixels.shape
    if expected_format == "bmp":
        assert image_data.startswith(b"BM")
        np.testing.assert_array_equal(decoded_pixels, expected_pixels)
    else:
        assert image_data.startswith(b"\xff\xd8")
    assert camera_frame.image_bytes == expected_pixels.tobytes()


def test_simulated_bmp_encoding_failure_does_not_retry_as_jpg(
    camera_frame, monkeypatch
):
    # 模拟 BMP 编码返回失败状态。
    camera = simulation_module.SimulatedCameraSdk("camera-1", (camera_frame,))
    encode_operation = Mock(return_value=(False, None))
    monkeypatch.setattr(simulation_module.cv2, "imencode", encode_operation)

    # 编码失败直接上报，当前调用不尝试其他格式。
    with pytest.raises(RuntimeError, match="模拟证据图片编码失败"):
        camera.encode_image(camera_frame, image_format="bmp")
    encode_operation.assert_called_once()
    assert encode_operation.call_args.args[0] == ".bmp"


@pytest.mark.asyncio
@pytest.mark.parametrize("image_format", ["jpg", "bmp"])
@pytest.mark.parametrize("scenario", ["normal", "review"])
@pytest.mark.parametrize("frequency_mode", list(FrequencyMode))
async def test_simulation_preserves_evidence_format_and_injects_frequency(
    tmp_path, monkeypatch, camera_frame, image_format, scenario, frequency_mode
):
    # 准备场景配置和同时包含两种后缀的证据目录。
    configuration = AppConfig(
        database_path=tmp_path / "runtime.db",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        evidence_image_format=image_format,
        frequency_mode=frequency_mode,
    )
    evidence_directory = configuration.evidence_directory / "cycle-1"
    evidence_directory.mkdir(parents=True)
    camera = simulation_module.SimulatedCameraSdk("camera-1", (camera_frame,))
    for saved_format in ("jpg", "bmp"):
        image_data = camera.encode_image(camera_frame, image_format=saved_format)
        (evidence_directory / f"frame-1.{saved_format}").write_bytes(image_data)

    # 只模拟事件确认和 OCR 完成状态，不连接相机或业务库。
    review_reason = "缺少 >8位" if scenario == "review" else None
    cycle = SimpleNamespace(
        cycle_id="cycle-1",
        ocr_result=SimpleNamespace(review_reason=review_reason),
        measurement_frequencies=[],
    )

    async def accept_event(event):
        if event.event_type == EventType.FREQUENCY_MEASURED:
            cycle.measurement_frequencies.append(event.payload.measurement)
        event.acknowledgement.set_result(None)

    async def wait_for_ocr(tasks, **wait_options):
        return (
            {tasks[0]},
            set(tasks[1:]),
        )

    machine = SimpleNamespace(
        active_cycle=cycle,
        cycle_contexts={},
        queue=SimpleNamespace(put=AsyncMock(side_effect=accept_event)),
        listen_events=AsyncMock(side_effect=asyncio.Event().wait),
        text_recognizer=SimpleNamespace(initialize=Mock(), close=Mock()),
        release_resources=AsyncMock(),
        discard_pending_events=Mock(),
    )
    machine_factory = Mock(return_value=machine)
    monkeypatch.setattr(simulation_module, "MachineRuntime", machine_factory)
    monkeypatch.setattr(simulation_module.asyncio, "wait", wait_for_ocr)

    # 让主流程读取固定配置、机器身份和本轮数据库记录。
    load_configuration = Mock(return_value=configuration)
    monkeypatch.setattr(simulation_module, "load_config", load_configuration)
    monkeypatch.setattr(
        simulation_module, "load_camera_frames", Mock(return_value=(camera_frame,))
    )
    monkeypatch.setattr(simulation_module, "Database", Mock(return_value=Mock()))
    monkeypatch.setattr(
        simulation_module, "Camera", Mock(return_value=SimpleNamespace())
    )
    monkeypatch.setattr(simulation_module, "TextRecognizer", Mock())
    machine_repository = Mock()
    machine_repository.list_enabled.return_value = [{
        "id": 1,
        "machine_name": "机器1",
        "camera_serial": "camera-1",
        "frequency_meter_serial": "frequency-1",
        "roi_x": 0,
        "roi_y": 436,
        "roi_width": 1280,
        "roi_height": 192,
        "motion_roi_top": 480,
        "motion_roi_bottom": 528,
        "capture_fps": 20.0,
        "di_channel": None,
        "cold_start_duration_ms": 1500,
        "cold_start_interval_ms": 50,
        "frequency_roi_x": 20,
        "frequency_roi_y": 40,
        "frequency_roi_width": 320,
        "frequency_roi_height": 240,
        "frequency_exposure": -7,
    }]
    monkeypatch.setattr(
        simulation_module, "MachineRepo", Mock(return_value=machine_repository)
    )
    record = {
        "machine_id": "1",
        "recognized_lines": ("1234567A",) if review_reason else ("BELT20260414A", "1234567A"),
        "backup_lines": ("7654321B",),
        "needs_review": scenario == "review",
        "review_reason": review_reason,
        "final_frequency_hz": 50.0,
        "evidence_directory": str(evidence_directory),
    }
    record_service = Mock()
    record_service.get_record.return_value = {"record": record}
    monkeypatch.setattr(
        simulation_module, "CycleRecordService", Mock(return_value=record_service)
    )

    # 主流程只统计当前场景配置的后缀，并向运行对象传递同一格式。
    result = await simulation_module.run_cycle_simulation(scenario)
    assert result["evidence_image_format"] == image_format
    assert result["evidence_count"] == 1
    assert result["review_reason"] == review_reason
    assert result["backup_lines"] == ("7654321B",)
    assert result["final_frequency_hz"] == 50.0
    assert machine_factory.call_args.args[1].evidence_image_format == image_format
    assert machine_factory.call_args.args[1].frequency_mode == FrequencyMode.ENABLED
    assert machine_factory.call_args.args[0].displacement_filter.motion_band == (480, 528)
    assert machine_factory.call_args.args[0].capture_fps == 20
    assert machine_factory.call_args.args[0].di_channel is None
    assert machine_factory.call_args.args[0].cold_start_duration_ms == 0
    assert machine_factory.call_args.args[0].frequency_region == (20, 40, 320, 240)
    assert machine_factory.call_args.args[0].frequency_exposure == -7
    assert isinstance(machine_factory.call_args.args[3], simulation_module.InjectedFrequencySource)
    load_configuration.assert_called_once()


@pytest.mark.parametrize("image_format", ["jpg", "bmp"])
def test_simulation_cli_displays_saved_format_and_evidence_count(
    monkeypatch, capsys, image_format
):
    # 返回一轮已经完成的模拟结果，跳过相机和 OCR 初始化。
    run_simulation = AsyncMock(
        return_value={
            "cycle_id": "cycle-1",
            "machine_id": "1",
            "recognized_lines": ("BELT20260414A", "1234567A"),
            "backup_lines": ("7654321B",),
            "needs_review": False,
            "final_frequency_hz": 50.0,
            "review_reason": None,
            "evidence_directory": "evidence/cycle-1",
            "evidence_image_format": image_format,
            "evidence_count": 2,
        }
    )
    monkeypatch.setattr(simulation_module, "run_cycle_simulation", run_simulation)
    monkeypatch.setattr(simulation_module.sys, "argv", ["simulate_cycle.py", "normal"])

    # 命令行显示本轮实际保存格式和统一的证据数量。
    simulation_module.run_simulation_cli()
    output = capsys.readouterr().out
    assert f"证据格式：{image_format.upper()}" in output
    assert "证据数量：2" in output
    assert "备用检索文字：" in output and "7654321B" in output
    run_simulation.assert_awaited_once_with("normal", input_is_roi=False)
