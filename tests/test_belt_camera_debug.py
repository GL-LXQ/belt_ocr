"""通过真实 HTTP、预览线程和 SQLite 验证皮带相机调试。"""

import asyncio
import json
from pathlib import Path
from dataclasses import replace
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import cv2
import httpx
import numpy as np
import pytest
import pytest_asyncio

from src.api.app import create_app
from src.camera.hikrobot_sdk import CameraFrame, PIXEL_TYPE_MONO8
from src.debug import belt_camera, frequency_camera
from src.exceptions import CameraParameterError, HardwareOwnershipError, MvsError
from src.repo.machine_repo import MachineRepo
from src.runtime import runtime_host
from src.runtime.hardware_lock import HardwareOwnershipLock
from src.service.machine_service import MachineService


CATALOG_PATH = "/api/v1/camera-debug/belt/devices"
SESSION_PATH = "/api/v1/camera-debug/belt/sessions/"
FULL_SIZE = (160, 120)
SAVED_ROI = (0, 16, 112, 64)
SAVED_BAND = (20, 56)
TESTED_ROI = (16, 20, 96, 64)
TESTED_BAND = (24, 64)


class FakeCamera:
    """模拟能切换传感器区域、限制帧率和读回数据的工业相机。"""

    def __init__(self, source):
        self.source = source
        width, height = FULL_SIZE
        self.sensor_geometry = {
            "width": width,
            "height": height,
            "nodes": {
                "x": {"min": 0, "max": width - 16, "inc": 8},
                "y": {"min": 0, "max": height - 16, "inc": 4},
                "width": {"min": 16, "max": width, "inc": 8},
                "height": {"min": 16, "max": height, "inc": 4},
            },
        }
        self.region = (0, 0, *FULL_SIZE)
        self.faulted = self.grabbing = False
        self.lost_packet_count = self.abnormal_image_count = 0
        self.packet_loss_frame_count = self.invalid_payload_frame_count = 0
        self.target_fps = None
        self.resulting_frame_rate = 90.0
        self.exposure = 35.0
        self.gain = 0.0
        self.strobe = False
        self.frames = 0

    def start_grabbing(self):
        self.grabbing = True
        self.source.events.append("start grab")

    def stop_grabbing(self):
        if self.grabbing:
            self.grabbing = False
            self.source.events.append("stop grab")

    def read_frame(self, stopped, timeout_ms):
        time.sleep(0.004)
        if stopped.is_set():
            return None
        if self.source.fail_read:
            raise MvsError("模拟取帧中断")
        assert self.grabbing
        self.frames += 1
        width, height = self.region[2:]
        return CameraFrame(
            camera_serial="CAM1", frame_number=self.frames, device_timestamp=self.frames, host_timestamp=self.frames,
            received_monotonic=time.monotonic(), width=width, height=height, pixel_type=PIXEL_TYPE_MONO8,
            lost_packet_count=0, image_bytes=b"\x85" * (width * height),
        )

    def configure_image_region(self, region):
        assert not self.grabbing
        self.region = region

    def set_frame_rate_control(self, enabled):
        if not enabled:
            self.target_fps = None

    def prepare_capture_fps(self, target):
        if target > self.read_float_parameter("AcquisitionFrameRate")["max"]:
            raise CameraParameterError("目标超过设备上限", "test", "AcquisitionFrameRate", target, 0x80000102)
        self.target_fps = self.resulting_frame_rate = target
        return target

    def read_float_parameter(self, parameter):
        if parameter == "AcquisitionFrameRate":
            maximum = 120.0 if self.region[2:] == FULL_SIZE else 250.0
            return {"value": self.target_fps or maximum, "min": 10.0, "max": maximum}
        if parameter == "ExposureTime":
            return {"value": self.exposure, "min": 10.0, "max": 1000.0}
        assert parameter == "Gain"
        return {"value": self.gain, "min": 0.0, "max": 12.0}

    def read_resulting_frame_rate(self, target):
        return self.target_fps or 90.0

    def set_manual_exposure(self, value):
        self.exposure = value

    def set_manual_gain(self, value):
        self.gain = value

    def set_strobe_line(self, selector, mode, source):
        if self.source.reject_line:
            raise CameraParameterError("Line1 未配置为 Strobe", "test", "LineMode", "Strobe", 0x80000106)

    def read_strobe(self):
        return self.strobe

    def set_strobe(self, value):
        if self.grabbing:
            raise CameraParameterError("取流时不可写", "test", "StrobeEnable", value, 0x80000106)
        self.strobe = value


class FakeSdk:
    """记录进程级生命周期，可暂停或拒绝反初始化。"""

    def __init__(self, source):
        self.source = source
        self.source.events.append("initialize")
        self.camera = None

    def enumerate_devices(self):
        self.source.events.append("enumerate")
        return None, [
            {"serial": "CAM1", "model": "Belt GigE", "transport": "GigE"},
            {"serial": "CAM2", "model": "Belt USB3", "transport": "USB3"},
        ]

    def open_camera(self, serial, *, pixel_format, image_region):
        assert serial in {"CAM1", "CAM2"} and pixel_format == "Mono8" and image_region is None
        self.camera = self.source.camera = FakeCamera(self.source)
        self.source.events.append("open")
        return self.camera

    def close(self):
        if self.camera is not None:
            self.camera.stop_grabbing()
        self.source.finalize_entered.set()
        if self.source.finalize_gate is not None:
            assert self.source.finalize_gate.wait(3)
        self.source.events.append("finalize")
        if self.source.fail_finalize:
            raise MvsError("模拟 SDK Finalize 失败")


@pytest_asyncio.fixture
async def debug_api(tmp_path, monkeypatch):
    """使用可注入 SDK 和真实跨实例文件锁创建本机 API。"""
    configuration = tmp_path / "config"
    configuration.mkdir()
    database = tmp_path / "database" / "beltvision.sqlite3"
    (configuration / "config.yaml").write_text(
        "application:\n  database_path: ../database/beltvision.sqlite3\n  evidence_directory: ../evidence\n"
        "camera:\n  mvs_development_directory: ./mvs\n  camera_exposure_time_us: 80\n  camera_gain: 2\n"
        "  camera_line_selector: Line1\n  camera_line_source: ExposureStart\n  camera_strobe_enabled: true\n",
        encoding="utf-8",
    )
    machines = MachineService(MachineRepo(database), configuration)
    source = SimpleNamespace(
        camera=None, events=[], reject_line=False, fail_finalize=False, fail_read=False,
        finalize_entered=threading.Event(), finalize_gate=None,
    )

    def create_lock():
        lock = HardwareOwnershipLock()
        lock.path = tmp_path / "hardware.lock"
        return lock

    monkeypatch.setattr(belt_camera, "HardwareOwnershipLock", create_lock)
    monkeypatch.setattr(frequency_camera, "HardwareOwnershipLock", create_lock)
    monkeypatch.setattr(runtime_host, "HardwareOwnershipLock", create_lock)
    debug = belt_camera.BeltCameraDebug(
        configuration,
        sdk_factory=lambda *_: FakeSdk(source),
    )
    host = runtime_host.RuntimeHost(configuration, machines.list_machines, belt_camera_debug=debug)
    token = "t" * 32
    application = create_app(configuration, token, runtime_host=host, machine_service=machines)
    transport = httpx.ASGITransport(app=application, client=("127.0.0.1", 80))
    try:
        async with application.router.lifespan_context(application), httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1", headers={"Authorization": f"Bearer {token}"},
        ) as client:
            machines.machine_repo.insert(
                "一号机", "CAM1", "UVC1", camera_region=SAVED_ROI, motion_band=SAVED_BAND, capture_fps=160,
            )
            yield SimpleNamespace(
                client=client, host=host, debug=debug, source=source,
                session=SESSION_PATH + str(uuid4()), create_lock=create_lock, machines=machines,
            )
    finally:
        if debug.retained_ownership is not None:
            debug.retained_ownership.release()


def read_data(response):
    assert response.is_success, response.text
    return response.json()["data"]


async def wait_until(condition):
    async with asyncio.timeout(2):
        while not condition():
            await asyncio.sleep(0.003)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["starting", "running", "stopping", "cleanup_failed"])
async def test_belt_catalog_and_open_block_monitoring_before_sdk_initialize(debug_api, status):
    api = debug_api
    api.host.status = "failed" if status == "cleanup_failed" else status
    api.host.cleanup_failed = status == "cleanup_failed"
    assert (await api.client.get(CATALOG_PATH)).status_code == 409
    assert (await api.client.put(api.session, json={"serial": "CAM1"})).status_code == 409
    assert api.source.events == []


@pytest.mark.asyncio
async def test_belt_catalog_respects_file_lock_and_reuses_active_sdk(debug_api):
    api = debug_api
    with api.create_lock():
        occupied = await api.client.get(CATALOG_PATH)
        assert occupied.status_code == 409 and "其他监测实例" in occupied.json()["message"]
        assert (await api.client.put(api.session, json={"serial": "CAM1"})).status_code == 409
    assert api.source.events == []

    devices = read_data(await api.client.get(CATALOG_PATH))["devices"]
    assert devices == [
        {"serial": "CAM1", "transport": "GigE", "model": "Belt GigE", "machine_name": "一号机",
         "roi": list(SAVED_ROI), "motion_band": list(SAVED_BAND), "capture_fps": 160},
        {"serial": "CAM2", "transport": "USB3", "model": "Belt USB3", "machine_name": None,
         "roi": None, "motion_band": None, "capture_fps": None},
    ]
    assert api.source.events == ["initialize", "enumerate", "finalize"]
    read_data(await api.client.put(api.session, json={"serial": "CAM1"}))
    before = api.source.events.copy()
    assert read_data(await api.client.get(CATALOG_PATH))["devices"] == devices
    assert api.source.events == [*before, "enumerate"]


@pytest.mark.asyncio
async def test_monitoring_waits_for_catalog_finalize(debug_api, monkeypatch):
    api = debug_api
    api.source.finalize_gate = threading.Event()
    monitored = asyncio.Event()

    async def run_monitoring():
        with api.create_lock():
            api.source.events.append("monitoring")
            monitored.set()

    monkeypatch.setattr(api.host, "run_monitoring", run_monitoring)
    catalog = asyncio.create_task(api.client.get(CATALOG_PATH))
    await wait_until(api.source.finalize_entered.is_set)
    start = asyncio.create_task(api.client.post("/api/v1/monitoring/start"))
    try:
        await asyncio.sleep(0.01)
        assert not start.done()
        assert api.source.events == ["initialize", "enumerate"]
    finally:
        api.source.finalize_gate.set()
        await asyncio.gather(catalog, start)
    assert catalog.result().is_success and start.result().is_success
    await wait_until(monitored.is_set)
    assert api.source.events == ["initialize", "enumerate", "finalize", "monitoring"]


@pytest.mark.asyncio
async def test_belt_modes_optics_and_source_pixel_samples(debug_api):
    api = debug_api
    api.source.reject_line = True
    opened = read_data(await api.client.put(api.session, json={"serial": "CAM1"}))
    assert opened["mode"] == "full" and opened["target_fps"] is None and opened["roi_target_fps"] == 160
    assert [opened["width"], opened["height"]] == list(FULL_SIZE)
    assert opened["roi"] == list(SAVED_ROI) and opened["motion_band"] == list(SAVED_BAND)
    assert opened["fps_range"]["max"] == 120
    assert opened["optics"]["exposure_us"]["value"] == 80
    assert opened["optics"]["gain_db"]["value"] == 2
    assert any("正式监测" in warning and "Line1" in warning for warning in opened["warnings"])

    frame = await api.client.post(api.session + "/frame")
    assert frame.headers["content-type"] == "image/jpeg"
    assert json.loads(frame.headers["X-Camera-State"])["mean_brightness"] == 133
    full_png = read_data(await api.client.post(api.session + "/snapshot"))
    assert Path(full_png).parent == api.debug.directory
    assert cv2.imread(full_png, cv2.IMREAD_UNCHANGED).shape == (120, 160)

    assert read_data(await api.client.put(api.session + "/fps", json={"target_fps": 60}))["readback_fps"] == 60
    assert read_data(await api.client.put(api.session + "/fps", json={"target_fps": None}))["target_fps"] is None
    misaligned = {"mode": "roi", "roi": [17, *TESTED_ROI[1:]], "motion_band": TESTED_BAND}
    assert (await api.client.put(api.session + "/mode", json=misaligned)).status_code == 400
    roi = read_data(await api.client.put(api.session + "/mode", json={
        "mode": "roi", "roi": TESTED_ROI, "motion_band": TESTED_BAND,
    }))
    assert roi["mode"] == "roi" and roi["readback_fps"] == 160 and roi["fps_range"]["max"] == 250
    assert (roi["width"], roi["height"]) == TESTED_ROI[2:]
    roi_png = read_data(await api.client.post(api.session + "/snapshot"))
    image = cv2.imread(roi_png, cv2.IMREAD_UNCHANGED)
    assert image.shape == (64, 96) and (image == 133).all()

    api.source.reject_line = False
    before = api.source.events.copy()
    trial = read_data(await api.client.put(api.session + "/optics", json={"strobe_enabled": True, "gain_db": 3.5}))
    assert trial["optics"]["strobe_enabled"] is True and trial["optics"]["gain_db"]["value"] == 3.5
    assert api.source.events == [*before, "stop grab", "start grab"]
    restored = read_data(await api.client.put(api.session + "/optics", json={"restore": True}))
    assert restored["optics"]["gain_db"]["value"] == 2
    full = read_data(await api.client.put(api.session + "/mode", json={"mode": "full"}))
    assert full["target_fps"] is None and full["roi"] == list(TESTED_ROI) and full["motion_band"] == list(TESTED_BAND)

    # 全幅录制时清除画布选区，参数文件也应反映页面上的空选区。
    burst = read_data(await api.client.post(api.session + "/burst", json={"roi": None, "motion_band": None}))
    metadata_path = Path(burst["directory"]) / "parameters.json"
    read_data(await api.client.delete(api.session + "/burst"))
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    assert metadata["roi"] is None and metadata["motion_band"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("previously_unconfirmed", [False, True])
async def test_belt_recovers_original_roi_when_old_frame_rate_cannot_be_restored(
    debug_api, monkeypatch, previously_unconfirmed,
):
    api = debug_api
    read_data(await api.client.put(api.session, json={"serial": "CAM1"}))
    active_mode = {"mode": "roi", "roi": TESTED_ROI, "motion_band": TESTED_BAND, "target_fps": 160}
    assert read_data(await api.client.put(api.session + "/mode", json=active_mode))["readback_fps"] == 160

    camera = api.source.camera
    read_parameter = camera.read_float_parameter
    prepare_rate = camera.prepare_capture_fps
    attempted_rates = []

    def read_with_new_limit(name):
        result = read_parameter(name)
        if name == "AcquisitionFrameRate":
            result["max"] = 120.0
        return result

    def record_rate_attempt(target):
        attempted_rates.append(target)
        return prepare_rate(target)

    monkeypatch.setattr(camera, "read_float_parameter", read_with_new_limit)
    monkeypatch.setattr(camera, "prepare_capture_fps", record_rate_attempt)
    if previously_unconfirmed:
        optics = read_data(await api.client.put(api.session + "/optics", json={"exposure_us": 500}))
        assert optics["readback_fps"] is None
        attempted_rates.clear()

    rejected_mode = {"mode": "roi", "roi": SAVED_ROI, "motion_band": SAVED_BAND, "target_fps": 400}
    rejected = await api.client.put(api.session + "/mode", json=rejected_mode)
    assert rejected.status_code == 409 and "目标：400" in rejected.json()["message"]
    assert attempted_rates == ([400] if previously_unconfirmed else [400, 160])

    frame = await api.client.post(api.session + "/frame")
    assert frame.is_success and camera.grabbing and camera.region == TESTED_ROI
    restored = json.loads(frame.headers["X-Camera-State"])
    assert restored["mode"] == "roi" and restored["roi"] == list(TESTED_ROI)
    assert (restored["width"], restored["height"]) == TESTED_ROI[2:]
    assert restored["target_fps"] == 160
    assert restored["readback_fps"] is None and restored["resulting_frame_rate"] is None
    assert restored["fps_range"]["max"] == 120
    assert any("原" in warning and "帧率" in warning for warning in restored["warnings"])

    corrected = read_data(await api.client.put(api.session + "/fps", json={"target_fps": 100}))
    assert corrected["readback_fps"] == 100 and corrected["warnings"] == []


@pytest.mark.asyncio
async def test_belt_keeps_initial_sdk_error_when_original_region_cannot_be_restored(debug_api, monkeypatch, caplog):
    api = debug_api
    read_data(await api.client.put(api.session, json={"serial": "CAM1"}))
    active_mode = {"mode": "roi", "roi": TESTED_ROI, "motion_band": TESTED_BAND, "target_fps": 160}
    read_data(await api.client.put(api.session + "/mode", json=active_mode))

    camera = api.source.camera
    configure_region = camera.configure_image_region

    def reject_old_region(region):
        if region == TESTED_ROI:
            raise MvsError("设备拒绝恢复原有区域")
        configure_region(region)

    monkeypatch.setattr(camera, "configure_image_region", reject_old_region)
    rejected_mode = {"mode": "roi", "roi": SAVED_ROI, "motion_band": SAVED_BAND, "target_fps": 400}
    rejected = await api.client.put(api.session + "/mode", json=rejected_mode)
    assert rejected.status_code == 409 and "目标：400" in rejected.json()["message"]
    assert "设备拒绝恢复原有区域" not in rejected.json()["message"]
    assert "设备拒绝恢复原有区域" in caplog.text
    assert (await api.client.get(api.session + "/status")).status_code == 409
    await wait_until(lambda: not api.debug.preview.worker.is_alive())
    with api.create_lock():
        assert "finalize" in api.source.events


@pytest.mark.asyncio
@pytest.mark.parametrize("saved_roi", [(0, 16, 1280, 64), (2, 16, 112, 64)])
async def test_invalid_saved_roi_is_reported_without_db_edit(debug_api, saved_roi):
    api = debug_api
    api.machines.machine_repo.insert("二号机", "CAM2", "UVC2", camera_region=saved_roi, motion_band=SAVED_BAND)
    original = api.machines.list_machines()
    opened = read_data(await api.client.put(api.session, json={"serial": "CAM2"}))
    assert (opened["width"], opened["height"]) == FULL_SIZE
    assert opened["roi"] is None and opened["motion_band"] is None
    assert "重新框选" in opened["saved_roi_warning"]
    assert opened["roi_target_fps"] == 80
    assert api.machines.list_machines() == original


@pytest.mark.asyncio
async def test_switching_camera_kind_releases_old_preview_and_rejects_during_burst(debug_api, monkeypatch):
    api = debug_api
    uvc_frame = np.zeros((480, 640, 3), dtype=np.uint8)

    def read_uvc():
        time.sleep(0.005)
        return True, uvc_frame

    def open_uvc(*_, **__):
        api.source.events.append("open uvc")
        return SimpleNamespace(
            exposure=-6, readback=-6, exposure_warning="", read=read_uvc,
            release=lambda: api.source.events.append("close uvc"),
        )

    monkeypatch.setattr(frequency_camera, "open_bound_camera", open_uvc)
    uvc_session = "/api/v1/camera-debug/sessions/" + str(uuid4())
    uvc_body = {"binding": "UVC1", "size": [640, 480], "exposure": -6}
    read_data(await api.client.put(uvc_session, json=uvc_body))
    read_data(await api.client.post(uvc_session + "/burst", json={}))
    occupied = await api.client.get(CATALOG_PATH)
    assert occupied.status_code == 409 and "频率相机调试预览" in occupied.json()["message"]
    assert (await api.client.get(uvc_session + "/status")).json()["data"]["active"]
    assert (await api.client.put(api.session, json={"serial": "CAM1"})).status_code == 409
    assert api.source.events == ["open uvc"]
    read_data(await api.client.delete(uvc_session + "/burst"))

    read_data(await api.client.put(api.session, json={"serial": "CAM1"}))
    assert api.source.events == ["open uvc", "close uvc", "initialize", "open", "start grab"]
    read_data(await api.client.post(api.session + "/burst", json={}))
    assert (await api.client.put(uvc_session, json=uvc_body)).status_code == 409
    read_data(await api.client.delete(api.session + "/burst"))
    read_data(await api.client.put(uvc_session, json=uvc_body))
    assert api.source.events[-3:] == ["stop grab", "finalize", "open uvc"]
    read_data(await api.client.delete(api.session))
    assert (await api.client.get(uvc_session + "/status")).is_success


@pytest.mark.asyncio
async def test_catalog_joins_stopped_frequency_preview_before_enumerating(debug_api, monkeypatch):
    api = debug_api
    release = threading.Event()
    closing = threading.Event()
    frame = np.zeros((480, 640, 3), dtype=np.uint8)
    ended = threading.Event()

    def release_uvc():
        assert release.wait(3)
        api.source.events.append("released uvc")

    def read_uvc():
        return not ended.wait(0.005), frame

    camera = SimpleNamespace(readback=-6, exposure_warning="", read=read_uvc, release=release_uvc)
    monkeypatch.setattr(frequency_camera, "open_bound_camera", lambda *args, **kwargs: camera)
    session = "/api/v1/camera-debug/sessions/" + str(uuid4())
    read_data(await api.client.put(session, json={"binding": "UVC1", "size": [640, 480], "exposure": -6}))
    preview = api.host.camera_debug.preview
    close_preview = api.host.camera_debug.close_preview

    def wait_release(*args):
        closing.set()
        return close_preview(*args)

    monkeypatch.setattr(api.host.camera_debug, "close_preview", wait_release)
    ended.set()
    try:
        await wait_until(preview.stopped.is_set)
        catalog = asyncio.create_task(api.client.get(CATALOG_PATH))
        await wait_until(closing.is_set)
        assert not catalog.done() and api.source.events == []
    finally:
        release.set()
    read_data(await catalog)
    assert api.host.camera_debug.preview is None
    assert api.source.events == ["released uvc", "initialize", "enumerate", "finalize"]


@pytest.mark.asyncio
async def test_machine_writes_keep_stream_and_require_roi_sync_confirmation(debug_api, monkeypatch):
    api = debug_api
    read_data(await api.client.put(api.session, json={"serial": "CAM1"}))
    body = {"roi": TESTED_ROI, "motion_band": TESTED_BAND}
    fps_body = {**body, "sync_roi": False}
    assert (await api.client.put(api.session + "/machine-fps", json=fps_body)).status_code == 409
    read_data(await api.client.put(api.session + "/mode", json={"mode": "roi", "target_fps": 190, **body}))
    assert (await api.client.put(api.session + "/machine-fps", json=fps_body)).status_code == 409
    previous_events = api.source.events.copy()

    original = api.machines.update_belt_capture_by_serial
    write_entered = threading.Event()
    write_release = threading.Event()

    def delayed_write(*args, **kwargs):
        write_entered.set()
        assert write_release.wait(3)
        return original(*args, **kwargs)

    monkeypatch.setattr(api.machines, "update_belt_capture_by_serial", delayed_write)
    saving = asyncio.create_task(api.client.put(api.session + "/machine-fps", json={**fps_body, "sync_roi": True}))
    try:
        await wait_until(write_entered.is_set)
        previous_frames = api.source.camera.frames
        await wait_until(lambda: api.source.camera.frames >= previous_frames + 2)
        with pytest.raises(HardwareOwnershipError):
            api.create_lock().acquire()
    finally:
        write_release.set()
        saved = read_data(await saving)
    assert saved["capture_fps"] == 190 and saved["roi"] == list(TESTED_ROI)
    assert saved["motion_band"] == list(TESTED_BAND)
    assert api.host.machine_states[0]["motion_roi_top"] == TESTED_BAND[0]
    assert api.source.events == previous_events
    assert (await api.client.post(api.session + "/frame")).is_success

    read_data(await api.client.put(api.session + "/mode", json={"mode": "full"}))
    regions = read_data(await api.client.put(api.session + "/machine-roi", json={
        "roi": SAVED_ROI, "motion_band": SAVED_BAND,
    }))
    assert regions["roi"] == list(SAVED_ROI) and regions["capture_fps"] == 190


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_band", [SAVED_BAND, (20, 36)])
async def test_saving_only_belt_fps_preserves_preview_band_and_saved_geometry_warning(debug_api, stored_band):
    api = debug_api
    api.machines.machine_repo.insert("二号机", "CAM2", "UVC2", camera_region=SAVED_ROI, motion_band=stored_band)
    opened = read_data(await api.client.put(api.session, json={"serial": "CAM2"}))
    warning = opened["saved_roi_warning"]
    assert bool(warning) == (stored_band != SAVED_BAND)
    geometry = {"roi": SAVED_ROI, "motion_band": TESTED_BAND}
    read_data(await api.client.put(api.session + "/mode", json={"mode": "roi", "target_fps": 190, **geometry}))

    saved = read_data(await api.client.put(api.session + "/machine-fps", json={**geometry, "sync_roi": False}))
    assert saved["capture_fps"] == 190 and saved["motion_band"] == list(stored_band)
    machine = api.machines.list_machines()["machines"][1]
    assert (machine["motion_roi_top"], machine["motion_roi_bottom"]) == stored_band
    assert machine["capture_fps"] == 190
    status = read_data(await api.client.get(api.session + "/status"))
    assert status["roi"] == list(SAVED_ROI) and status["motion_band"] == list(TESTED_BAND)
    assert status["saved_roi_warning"] == warning

    read_data(await api.client.put(api.session + "/machine-roi", json=geometry))
    status = read_data(await api.client.get(api.session + "/status"))
    assert status["motion_band"] == list(TESTED_BAND) and status["saved_roi_warning"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_frames", [False, True], ids=["no-data", "bad-frames"])
async def test_missing_valid_frames_end_preview_and_burst(debug_api, monkeypatch, bad_frames):
    api = debug_api
    monkeypatch.setattr(belt_camera, "MIN_FRAME_WAIT", 0.15)
    read_data(await api.client.put(api.session, json={"serial": "CAM1"}))
    burst = read_data(await api.client.post(api.session + "/burst", json={}))
    directory = Path(burst["directory"])
    await wait_until(lambda: bool(list(directory.glob("*.png"))))
    camera = api.source.camera

    def drop_frame(stopped, timeout_ms):
        stopped.wait(0.005)
        if bad_frames:
            camera.abnormal_image_count += 1
        return None

    monkeypatch.setattr(camera, "read_frame", drop_frame)
    await wait_until(lambda: not api.debug.preview.worker.is_alive())
    parameters = json.loads((directory / "parameters.json").read_text())
    assert "未输出有效帧" in parameters["error"]
    assert parameters["frame_count"] > 0
    for endpoint in ["/frame", "/snapshot"]:
        response = await api.client.post(api.session + endpoint, json={})
        assert response.status_code == 409 and "未输出有效帧" in response.json()["message"]
    assert not list(api.debug.directory.glob("*.png"))
    with api.create_lock():
        assert api.source.events[-1] == "finalize"


@pytest.mark.asyncio
async def test_roi_restart_without_first_frame_restores_previous_stream(debug_api, monkeypatch):
    api = debug_api
    monkeypatch.setattr(belt_camera, "MIN_FRAME_WAIT", 0.12)
    read_data(await api.client.put(api.session, json={"serial": "CAM1"}))
    camera = api.source.camera
    original_read = camera.read_frame

    def read_full_frame(stopped, timeout_ms):
        if camera.region[2:] == FULL_SIZE:
            return original_read(stopped, timeout_ms)
        stopped.wait(0.005)
        return None

    monkeypatch.setattr(camera, "read_frame", read_full_frame)
    body = {"mode": "roi", "roi": TESTED_ROI, "motion_band": TESTED_BAND, "target_fps": 160}
    response = await api.client.put(api.session + "/mode", json=body)
    assert response.status_code == 409 and "首帧" in response.json()["message"]
    frame = await api.client.post(api.session + "/frame")
    assert frame.is_success and json.loads(frame.headers["X-Camera-State"])["mode"] == "full"
    assert camera.region[2:] == FULL_SIZE and camera.grabbing


@pytest.mark.asyncio
async def test_optics_restart_without_first_frame_ends_preview(debug_api, monkeypatch):
    api = debug_api
    monkeypatch.setattr(belt_camera, "MIN_FRAME_WAIT", 0.12)
    read_data(await api.client.put(api.session, json={"serial": "CAM1"}))
    camera = api.source.camera
    original_read = camera.read_frame

    def read_until_restart(stopped, timeout_ms):
        if camera.strobe:
            return original_read(stopped, timeout_ms)
        stopped.wait(0.005)
        return None

    monkeypatch.setattr(camera, "read_frame", read_until_restart)
    response = await api.client.put(api.session + "/optics", json={"strobe_enabled": False, "gain_db": 4})
    assert response.status_code == 409 and "首帧" in response.json()["message"]
    await wait_until(lambda: not api.debug.preview.worker.is_alive())
    assert camera.gain == 4 and (await api.client.get(api.session + "/status")).status_code == 409
    with api.create_lock():
        assert api.source.events[-1] == "finalize"


@pytest.mark.parametrize(("exposure", "target", "resulting", "expected"), [
    (80, 0.2, 10, 15), (80, 10, 0.2, 15), (4_000_000, None, None, 12),
    (80, None, None, 3), (80, 0, float("nan"), 3),
])
def test_frame_wait_uses_slowest_valid_period(exposure, target, resulting, expected):
    assert belt_camera.frame_wait_seconds(exposure, target, resulting) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", ["fps", "optics", "unreadable_exposure"])
async def test_slow_valid_frames_survive_restart_and_streaming(debug_api, monkeypatch, setting):
    api = debug_api
    origin = time.monotonic()
    clock = SimpleNamespace(monotonic=lambda: (time.monotonic() - origin) * 25)
    monkeypatch.setattr(belt_camera, "time", clock)
    read_frame = FakeCamera.read_frame

    def clocked_frame(camera, stopped, timeout_ms):
        frame = read_frame(camera, stopped, timeout_ms)
        if frame is not None:
            return replace(frame, received_monotonic=clock.monotonic())
        return None

    monkeypatch.setattr(FakeCamera, "read_frame", clocked_frame)
    read_data(await api.client.put(api.session, json={"serial": "CAM1"}))
    camera = api.source.camera
    original_read = camera.read_frame
    start_grabbing = camera.start_grabbing
    next_frame = 0

    def slow_start():
        nonlocal next_frame
        start_grabbing()
        next_frame = clock.monotonic() + 5

    def slow_read(stopped, timeout_ms):
        nonlocal next_frame
        if clock.monotonic() < next_frame:
            stopped.wait(0.002)
            return None
        frame = original_read(stopped, timeout_ms)
        if frame is not None:
            next_frame = clock.monotonic() + 5
        return frame

    monkeypatch.setattr(camera, "start_grabbing", slow_start)
    monkeypatch.setattr(camera, "read_frame", slow_read)
    if setting == "fps":
        read_data(await api.client.put(api.session + "/fps", json={"target_fps": 0.2}))
    else:
        if setting == "unreadable_exposure":
            read_parameter = camera.read_float_parameter

            def unreadable_exposure(parameter):
                if parameter == "ExposureTime":
                    raise CameraParameterError("节点不可读", "读取参数", parameter, "当前值", 0x80000106)
                return read_parameter(parameter)

            monkeypatch.setattr(camera, "read_float_parameter", unreadable_exposure)
        optics = {"exposure_us": 5_000_000, "strobe_enabled": False}
        read_data(await api.client.put(api.session + "/optics", json=optics))
    first = camera.frames
    await wait_until(lambda: camera.frames > first)
    assert (await api.client.get(api.session + "/status")).is_success


@pytest.mark.asyncio
async def test_sdk_enumeration_time_is_excluded_from_frame_timeout(debug_api, monkeypatch):
    api = debug_api
    elapsed = 0
    monkeypatch.setattr(belt_camera, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + elapsed))
    monkeypatch.setattr(belt_camera, "MIN_FRAME_WAIT", 0.2)
    read_data(await api.client.put(api.session, json={"serial": "CAM1"}))
    preview = api.debug.preview
    enumerate_devices = preview.sdk.enumerate_devices
    polled = threading.Event()

    def long_enumeration():
        nonlocal elapsed
        elapsed += 20
        return enumerate_devices()

    def missing_frame(stopped, timeout_ms):
        stopped.wait(0.005)
        if elapsed:
            polled.set()
        return None

    monkeypatch.setattr(preview.camera, "read_frame", missing_frame)
    monkeypatch.setattr(preview.sdk, "enumerate_devices", long_enumeration)
    read_data(await api.client.get(CATALOG_PATH))
    await wait_until(polled.is_set)
    assert (await api.client.get(api.session + "/status")).is_success
    await wait_until(lambda: not preview.worker.is_alive())
    assert "未输出有效帧" in preview.error


@pytest.mark.asyncio
async def test_belt_stream_failure_cannot_release_ownership_mid_transaction(debug_api, monkeypatch):
    api = debug_api
    read_data(await api.client.put(api.session, json={"serial": "CAM1"}))
    write_entered = threading.Event()
    write_release = threading.Event()
    update = api.machines.update_belt_capture_by_serial

    def delayed_write(*args, **kwargs):
        write_entered.set()
        assert write_release.wait(3)
        return update(*args, **kwargs)

    monkeypatch.setattr(api.machines, "update_belt_capture_by_serial", delayed_write)
    saving = asyncio.create_task(api.client.put(api.session + "/machine-roi", json={
        "roi": TESTED_ROI, "motion_band": TESTED_BAND,
    }))
    try:
        await wait_until(write_entered.is_set)
        api.source.fail_read = True
        await wait_until(api.debug.preview.stopped.is_set)
        assert "finalize" not in api.source.events
        with pytest.raises(HardwareOwnershipError):
            api.create_lock().acquire()
    finally:
        write_release.set()
        assert read_data(await saving)["roi"] == list(TESTED_ROI)

    await wait_until(lambda: not api.debug.preview.worker.is_alive())
    with api.create_lock():
        assert api.source.events[-1] == "finalize"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["monitoring", "mutation", "exit", "lease"])
async def test_belt_preview_releases_lease_and_finishes_active_burst(debug_api, monkeypatch, action):
    api = debug_api
    read_data(await api.client.put(api.session, json={"serial": "CAM1"}))
    burst = read_data(await api.client.post(api.session + "/burst", json={"roi": SAVED_ROI, "motion_band": SAVED_BAND}))
    directory = Path(burst["directory"])
    await wait_until(lambda: bool(list(directory.glob("*.png"))))
    assert (await api.client.put(api.session + "/machine-roi", json={
        "roi": TESTED_ROI, "motion_band": TESTED_BAND,
    })).status_code == 409

    if action == "monitoring":
        async def run_monitoring():
            with api.create_lock():
                api.source.events.append("monitoring")

        monkeypatch.setattr(api.host, "run_monitoring", run_monitoring)
        read_data(await api.client.post("/api/v1/monitoring/start"))
        await wait_until(lambda: api.source.events[-1] == "monitoring")
        assert api.source.events[-2:] == ["finalize", "monitoring"]
    elif action == "mutation":
        read_data(await api.client.put("/api/v1/machines/1", json={
            "machine_name": "已更新", "camera_serial": "CAM1", "frequency_meter_serial": "UVC1", "enabled": False,
        }))
        assert api.machines.list_machines()["machines"][0]["machine_name"] == "已更新"
    elif action == "exit":
        await api.host.shutdown()
    else:
        monkeypatch.setattr(belt_camera, "LEASE_SECONDS", 0.05)
        await wait_until(lambda: api.debug.preview.stopped.is_set() and not api.debug.preview.worker.is_alive())

    assert api.source.events.count("finalize") == 1
    assert (await api.client.get(api.session + "/status")).status_code == 409
    with api.create_lock():
        parameters = json.loads((directory / "parameters.json").read_text())
        images = list(directory.glob("*.png"))
        assert len(images) == parameters["frame_count"] > 0
        assert cv2.imread(str(images[0]), cv2.IMREAD_UNCHANGED).shape == (120, 160)


@pytest.mark.asyncio
async def test_belt_cleanup_failure_retains_hardware_and_blocks_next_sdk(debug_api):
    api = debug_api
    api.source.fail_finalize = True
    assert (await api.client.get(CATALOG_PATH)).status_code == 409
    assert api.source.events == ["initialize", "enumerate", "finalize"]
    assert (await api.client.get(CATALOG_PATH)).status_code == 409
    assert (await api.client.post("/api/v1/monitoring/start")).status_code == 409
    assert api.source.events == ["initialize", "enumerate", "finalize"]
    with pytest.raises(HardwareOwnershipError):
        api.create_lock().acquire()
