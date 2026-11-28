"""测试调试页怎样拍图，以及何时把相机还给正式监测。"""

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import cv2
import httpx
import numpy as np
import pytest
import pytest_asyncio
import yaml

from src.api import camera_debug_routes
from src.api.app import create_app
from src.camera import uvc
from src.camera.uvc import UvcDevice
from src.debug import frequency_camera as debug
from src.exceptions import ValidationError
from src.runtime.hardware_lock import HardwareOwnershipLock


def make_screen(width=60, height=40):
    """画一张黑底测试图，左上有黄块，下面有 40 个接近白色的像素。"""
    image = np.zeros((height, width, 3), np.uint8)
    image[2:12, 3:13] = (0, 255, 255)
    image[20:25, 10:18] = (245, 249, 251)
    return image


def test_region_bounds():
    # 未指定选框时直接返回原图，越界选框应被拒绝。
    image = make_screen()
    assert debug.crop_sample(image, None) is image
    assert debug.crop_sample(image, (3, 2, 10, 10)).shape == (10, 10, 3)

    # 检查起点、宽高和右下角越界的几种错误选框。
    for region in [(-1, 0, 1, 1), (0, 0, 0, 1), (59, 0, 2, 1), (0, 39, 1, 2)]:
        with pytest.raises(ValidationError):
            debug.crop_sample(image, region)


@pytest.mark.parametrize("new_frames, expected", [(True, 600), (False, 1)])
def test_real_burst_limits_with_virtual_clock(monkeypatch, tmp_path, new_frames, expected):
    """让测试时钟快进，检查连拍会在 600 张或 30 秒停止。"""
    # 为模拟相机准备第一张图。
    image = make_screen()
    preview = SimpleNamespace(lock=threading.Lock(), latest=(1, 100000, image))

    # 用测试时钟控制拍摄间隔。
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(debug, "time", SimpleNamespace(monotonic=lambda: clock.now))

    # 固定本批次要写进参数文件的设置。
    settings = {
        "binding": "usb:port",
        "resolution": [60, 40],
        "exposure": -6,
        "exposure_readback": -6,
        "roi": [3, 2, 10, 10],
    }
    burst = debug.SampleBurst(preview, (3, 2, 10, 10), tmp_path, settings)

    def advance(delay):
        # 把时间拨到下一次拍摄的位置。
        clock.now += delay + 0.000001
        if new_frames:
            preview.latest = (preview.latest[0] + 1, 100000 + round(clock.now * 1000), image)
        return False

    burst.stop_event.wait = advance
    burst.collect_samples()

    # 用磁盘上的实际张数核对连拍记录。
    files = sorted(tmp_path.glob("*.png"))
    parameters = json.loads((tmp_path / "parameters.json").read_text())
    assert parameters["frame_count"] == len(files) == expected
    assert 29.94 <= parameters["elapsed_seconds"] <= 30.01
    assert parameters == settings | {
        "frame_count": expected,
        "elapsed_seconds": parameters["elapsed_seconds"],
        "error": "",
    }
    assert np.array_equal(cv2.imread(str(files[0])), image[2:12, 3:13])

    # 有新图时，连续两张的文件名应相差 50 毫秒。
    if new_frames:
        stamps = [int(path.stem.split("_")[1]) for path in files]
        assert set(np.diff(stamps)) == {50}


@pytest_asyncio.fixture
async def camera_api(tmp_path, monkeypatch):
    """用模拟相机启动一个可直接发请求的测试后台。

    Args:
        tmp_path: 本次测试的临时目录。
        monkeypatch: 用来临时替换相机和设备锁的 pytest 工具。

    Returns:
        pytest 从 yield 处取得请求客户端、相机状态、预览地址和样本目录。
    """
    # 在临时配置中固定模拟相机的画面尺寸。
    configuration = tmp_path / "config"
    configuration.mkdir()
    source_path = Path(__file__).resolve().parents[1] / "config/config.yaml"
    document = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    document["frequency"].update(camera_width=1920, camera_height=1080)
    (configuration / "config.yaml").write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")

    # 用测试令牌启动本机 API。
    token = "t" * 32
    application = create_app(configuration, token)
    source = SimpleNamespace(opened=0, released=0, frame=make_screen(1920, 1080), gate=None)

    def open_camera(index, backend):
        # 需要测试同时打开相机的情况时，在这里等测试放行。
        if source.gate:
            source.gate.wait(3)
        source.opened += 1
        exposure = -6

        def read_frame():
            time.sleep(0.006)
            return True, source.frame

        # 模拟能设置的最暗档位为 -11 的相机。
        def set_property(key, value):
            nonlocal exposure
            if key == cv2.CAP_PROP_EXPOSURE:
                exposure = max(-11, value)
                return exposure == value
            return True

        def get_property(key):
            return cv2.VideoWriter_fourcc(*"MJPG") if key == cv2.CAP_PROP_FOURCC else exposure

        def release():
            source.released += 1

        return SimpleNamespace(
            isOpened=lambda: True,
            set=set_property,
            get=get_property,
            read=read_frame,
            release=release,
        )

    def create_lock():
        lock = HardwareOwnershipLock()
        lock.path = tmp_path / "camera.lock"
        return lock

    # 让调试和正式监测争用同一个临时锁文件。
    monkeypatch.setattr(debug, "HardwareOwnershipLock", create_lock)
    monkeypatch.setattr("src.runtime.runtime_host.HardwareOwnershipLock", create_lock)

    # 向两个查找相机的入口提供同一对同名相机。
    monkeypatch.setattr(cv2, "VideoCapture", open_camera)
    devices = [UvcDevice("LRCP", "usb:one", 1, cv2.CAP_DSHOW), UvcDevice("LRCP", "usb:two", 0, cv2.CAP_DSHOW)]
    monkeypatch.setattr(camera_debug_routes, "discover_uvc_devices", lambda: devices)
    monkeypatch.setattr(uvc, "discover_uvc_devices", lambda: devices)

    # 通过正式 API 接收测试请求。
    transport = httpx.ASGITransport(app=application, client=("127.0.0.1", 80))
    async with application.router.lifespan_context(application), httpx.AsyncClient(
        transport=transport,
        base_url="http://127.0.0.1/api/v1/",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        # 只绑定第一台相机，让设备列表同时出现已绑定和未绑定两种情况。
        host = application.state.runtime_host
        application.state.machine_service.machine_repo.insert("一号机", "belt", "usb:one")
        yield SimpleNamespace(
            host=host,
            client=client,
            source=source,
            path=f"camera-debug/sessions/{uuid4()}",
            settings={"binding": "usb:one", "size": [1920, 1080], "exposure": -6},
            directory=tmp_path / "camera_debug/frequency_samples",
        )

    # 后台退出后，检查所有打开过的相机都已关闭。
    assert source.opened == source.released
    assert host.camera_debug.preview is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("config_text", "field", "reason"), [
    (None, None, "无法读取频率相机默认配置"),
    ("frequency: [", None, "配置文件解析失败"),
    ("[]", None, "配置文件根节点必须是字典"),
    ("frequency: []", "frequency", "frequency 段必须是字典"),
    ("frequency: {camera_width: 0}", "camera_width", "camera_width 必须是有效的正整数"),
    (
        "frequency: {camera_width: 640, default_roi: [0, 0, 641, 480]}",
        "default_roi", "频率相机 ROI 超出画面宽度",
    ),
    (
        "frequency: {default_exposure: -6.5}",
        "default_exposure", "频率相机手动曝光必须是有效的整数步进值",
    ),
])
async def test_device_list_returns_configuration_errors(camera_api, monkeypatch, config_text, field, reason):
    # 模拟程序运行中外部改坏或移走配置，设备列表仍返回可读的业务错误。
    configuration_path = camera_api.host.configuration_directory / "config.yaml"
    if config_text is None:
        configuration_path.unlink()
    else:
        configuration_path.write_text(config_text, encoding="utf-8")
    discover = Mock()
    monkeypatch.setattr(camera_debug_routes, "discover_uvc_devices", discover)

    response = await camera_api.client.get("camera-debug/devices")

    assert response.status_code == 400
    data = response.json()
    assert not data["success"] and reason in data["message"]
    assert data["data"] == ({"field": field} if field else None)
    discover.assert_not_called()


@pytest.mark.asyncio
async def test_camera_api_preview_metrics_and_lossless_capture(camera_api):
    client, path = camera_api.client, camera_api.path

    # 读取页面首次打开时需要的相机列表和配置。
    catalog = (await client.get("camera-debug/devices")).json()["data"]
    assert [device["machine_name"] for device in catalog["devices"]] == ["一号机", None]
    assert catalog["configured_size"] == [1920, 1080]
    assert (await client.get("camera-debug/directory")).json()["data"]["directory"] == str(camera_api.directory)

    # 不支持的分辨率应在打开相机前报错。
    invalid = await client.put(path, json=camera_api.settings | {"size": [800, 600]})
    assert invalid.status_code == 400 and camera_api.source.opened == 0

    opened = await client.put(path, json=camera_api.settings)
    assert opened.json()["data"] == {"width": 1920, "height": 1080, "binding": "usb:one"}

    # 只在网址里放令牌不能读取图片。
    denied = await client.post(path + "/frame?token=" + "t" * 32, json={}, headers={"Authorization": ""})
    assert denied.status_code == 401

    # 获取预览帧并检查响应头里的曝光与回读状态。
    roi = [10, 20, 8, 5]
    response = await client.post(path + "/frame")
    state = json.loads(response.headers["X-Camera-State"])
    assert response.headers["content-type"] == "image/jpeg"
    assert "X-Camera-State" in response.headers["Access-Control-Expose-Headers"]
    assert state["exposure"] == state["readback"] == -6
    assert cv2.imdecode(np.frombuffer(response.content, np.uint8), cv2.IMREAD_COLOR).shape == (1080, 1920, 3)

    # 对照原图逐个像素检查选区截图和全图截图。
    for region, expected in [(roi, camera_api.source.frame[20:25, 10:18]), (None, camera_api.source.frame)]:
        saved = await client.post(path + "/snapshot", json={"roi": region})
        filename = Path(saved.json()["data"])
        assert filename.parent == camera_api.directory and filename.suffix == ".png"
        assert np.array_equal(cv2.imread(str(filename)), expected)

    # 提交越界或空的选框，检查截图和连拍入口都会拒绝。
    assert (await client.post(path + "/snapshot", json={"roi": [0, 0, 1921, 1]})).status_code == 400
    assert (await client.post(path + "/burst", json={"roi": [0, 0, 0, 1]})).status_code == 400

    # 只有整数曝光值可以传给相机。
    assert (await client.put(path + "/exposure", json={"exposure": -5.5})).status_code == 422
    await client.put(path + "/exposure", json={"exposure": -5})

    # 等预览图带回刚修改的曝光值。
    async with asyncio.timeout(2):
        while json.loads((await client.post(path + "/frame", json={})).headers["X-Camera-State"])["readback"] != -5:
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_preview_jpeg_with_equal_frame_timestamps(camera_api, monkeypatch):
    api = camera_api
    monkeypatch.setattr(debug, "time", SimpleNamespace(monotonic=lambda: 10.0, time_ns=time.time_ns))
    assert (await api.client.put(api.path, json=api.settings)).is_success
    preview = api.host.camera_debug.preview
    async with asyncio.timeout(2):
        while len(preview.frame_times) < 2:
            await asyncio.sleep(0.01)
    response = await api.client.post(api.path + "/frame")
    assert response.is_success and response.headers["content-type"] == "image/jpeg"
    assert json.loads(response.headers["X-Camera-State"])["fps"] == 0
    assert cv2.imdecode(np.frombuffer(response.content, np.uint8), cv2.IMREAD_COLOR).shape == (1080, 1920, 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("applying_intermediate", [False, True])
async def test_exposure_versions_gate_save_and_burst_after_aba(camera_api, monkeypatch, applying_intermediate):
    api = camera_api
    assert (await api.client.put(api.path, json=api.settings)).is_success
    reading = threading.Event()
    resume = threading.Event()
    original_read = uvc.UvcCapture.read

    def paused_read(capture):
        if not applying_intermediate or capture.exposure == -9:
            reading.set()
            assert resume.wait(3)
        return original_read(capture)

    monkeypatch.setattr(uvc.UvcCapture, "read", paused_read)
    set_exposure = Mock(wraps=uvc.UvcCapture.set_exposure)
    monkeypatch.setattr(uvc.UvcCapture, "set_exposure", lambda capture, value: set_exposure(capture, value))
    try:
        if not applying_intermediate:
            assert await asyncio.to_thread(reading.wait, 2)
        for target, version in [(-9, 1), (-6, 2)]:
            response = await api.client.put(api.path + "/exposure", json={"exposure": target})
            assert response.json()["data"] == version
            if applying_intermediate and version == 1:
                assert await asyncio.to_thread(reading.wait, 2)
            response = await api.client.put(api.path + "/machine-exposure", json={"exposure": target})
            assert response.status_code == 409 and "回读" in response.json()["message"]
            assert (await api.client.post(api.path + "/burst", json={})).status_code == 409
        state = json.loads((await api.client.post(api.path + "/frame")).headers["X-Camera-State"])
        assert (state["exposure"], state["exposure_version"], state["target_exposure_version"]) == (-6, 0, 2)
    finally:
        resume.set()
    await wait_exposure_version(api, 2)
    attempted = [call.args[1] for call in set_exposure.call_args_list]
    assert attempted == ([-9, -6] if applying_intermediate else [-6])
    for version, code in [(0, 409), (2, 200)]:
        body = {"exposure": -6, "exposure_version": version}
        response = await api.client.put(api.path + "/machine-exposure", json=body)
        assert response.status_code == code
    assert (await api.client.post(api.path + "/burst", json={})).is_success


async def wait_exposure_version(api, version):
    async with asyncio.timeout(2):
        while True:
            response = await api.client.post(api.path + "/frame")
            state = json.loads(response.headers["X-Camera-State"])
            if state["exposure_version"] == version:
                return state
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_debug_exposure_clamp_keeps_frames_on_adjustment_and_reopen(camera_api):
    client, path = camera_api.client, camera_api.path
    await client.put(path, json=camera_api.settings)
    assert (await client.put(path + "/exposure", json={"exposure": -14})).is_success

    # 从同一次预览等到请求曝光为 -14 的图。
    async with asyncio.timeout(2):
        while True:
            response = await client.post(path + "/frame", json={})
            assert response.is_success
            state = json.loads(response.headers["X-Camera-State"])
            if state["exposure"] == -14:
                break
            await asyncio.sleep(0.01)

    # 检查页面能看到相机实际使用的 -11。
    assert state["readback"] == -11 and "-11" in state["exposure_warning"]
    saved = await client.put(path + "/machine-exposure", json={"exposure": -14, "exposure_version": 1})
    assert saved.json()["data"]["exposure"] == -14
    assert camera_api.source.opened == 1 and camera_api.source.released == 0

    # 用超出范围的曝光重新打开相机，仍应读得到图。
    await client.delete(path)
    assert (await client.put(path, json=camera_api.settings | {"exposure": -14})).is_success
    response = await client.post(path + "/frame", json={})
    assert json.loads(response.headers["X-Camera-State"])["readback"] == -11

    # 把曝光改回支持的档位后，警告应消失。
    await client.put(path + "/exposure", json={"exposure": -8})
    async with asyncio.timeout(2):
        while True:
            state = json.loads((await client.post(path + "/frame", json={})).headers["X-Camera-State"])
            if state["readback"] == -8:
                break
            await asyncio.sleep(0.01)
    assert not state["exposure_warning"]


@pytest.mark.asyncio
async def test_debug_rejects_fallback_resolution_before_showing_preview(camera_api):
    """请求 720p 却只得到 1080p 时，页面应看到两个尺寸。"""
    client, path = camera_api.client, camera_api.path
    rejected = await client.put(path, json=camera_api.settings | {"size": [1280, 720]})
    assert rejected.status_code == 409 and "1280×720，首帧实际为 1920×1080" in rejected.json()["message"]
    assert camera_api.source.released == 1 and camera_api.host.camera_debug.preview is None
    assert (await client.put(path, json=camera_api.settings)).is_success


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["snapshot", "burst"])
async def test_capture_recreates_deleted_sample_directory(camera_api, action):
    # 在预览还开着时删掉原先的空目录。
    client, path = camera_api.client, camera_api.path
    await client.put(path, json=camera_api.settings)
    camera_api.directory.rmdir()
    camera_api.directory.parent.rmdir()

    # 截图和连拍都应自行重建保存目录。
    response = await client.post(f"{path}/{action}", json={"roi": [3, 2, 10, 10]})
    assert response.is_success
    saved = response.json()["data"]
    if action == "snapshot":
        image = Path(saved)
        assert image.parent == camera_api.directory
    else:
        directory = Path(saved["directory"])
        assert directory.parent == camera_api.directory

        # 等第一张 PNG 写好后停止连拍。
        async with asyncio.timeout(2):
            while not list(directory.glob("*.png")):
                await asyncio.sleep(0.01)
        await client.delete(path + "/burst")
        assert (directory / "parameters.json").is_file()
        image = next(directory.glob("*.png"))

    # 检查重新建好的目录里保存了正确的选区。
    assert np.array_equal(cv2.imread(str(image)), camera_api.source.frame[2:12, 3:13])


@pytest.mark.asyncio
@pytest.mark.parametrize("resource", ["machines/1", "configuration"])
async def test_mutation_finalizes_local_burst_and_releases_lock(camera_api, resource):
    # 保持连拍，让它在保存配置前先写出一张图。
    client, path = camera_api.client, camera_api.path
    await client.put(path, json=camera_api.settings)
    burst = (await client.post(path + "/burst", json={})).json()["data"]
    directory = Path(burst["directory"])
    async with asyncio.timeout(2):
        while not list(directory.glob("*.png")):
            await asyncio.sleep(0.01)

    # 为本轮测试准备机台或系统配置要保存的字段。
    if resource == "configuration":
        revision = (await client.get(resource)).json()["data"]["revision"]
        payload = {
            "revision": revision,
            "settings": {"default_exposure": -7},
        }
    else:
        payload = {
            "machine_name": "一号机",
            "camera_serial": "belt",
            "frequency_meter_serial": "usb:one",
            "frequency_exposure": -7,
        }

    # 从页面实际调用的接口保存配置。
    saved = await client.put(resource, json=payload)
    assert saved.is_success, saved.text

    # 重新读取刚保存的曝光值。
    if resource == "configuration":
        assert (await client.get(resource)).json()["data"]["settings"]["default_exposure"] == -7
    else:
        machines = (await client.get("machines")).json()["data"]["machines"]
        assert machines[0]["frequency_exposure"] == -7

    # 核对调试相机已经关闭。
    assert camera_api.source.released == 1 and camera_api.host.camera_debug.preview is None

    # 核对连拍的参数文件里有最后一张图的记录。
    parameters = json.loads((directory / "parameters.json").read_text())
    assert parameters["frame_count"] == len(list(directory.glob("*.png"))) > 0
    assert (await client.get(path + "/status")).status_code == 409


@pytest.mark.asyncio
async def test_monitoring_takes_over_active_burst_and_refuses_debug(camera_api, monkeypatch):
    # 启动一批全图连拍。
    host, client, path = camera_api.host, camera_api.client, camera_api.path
    await client.put(path, json=camera_api.settings)
    result = await client.post(path + "/burst", json={"roi": None})
    directory = Path(result.json()["data"]["directory"])

    # 连拍期间，从新页面也不能更换相机或分辨率。
    other = f"camera-debug/sessions/{uuid4()}"
    for change in [{"binding": "usb:two"}, {"size": [1280, 720]}]:
        rejected = await client.put(other, json=camera_api.settings | change)
        assert rejected.status_code == 409 and "连拍" in rejected.json()["message"]
    assert (await client.put(path + "/exposure", json={"exposure": -8})).status_code == 409

    # 关闭其他页面的编号不能打断正在拍摄的页面。
    await client.delete(other)
    assert camera_api.source.released == 0
    async with asyncio.timeout(2):
        while not list(directory.glob("*.png")):
            await asyncio.sleep(0.01)

    # 在正式监测刚开始时检查调试相机已经完成收尾。
    takeover = Mock()

    async def run_monitoring():
        parameters = json.loads((directory / "parameters.json").read_text())
        assert parameters["roi"] is None
        assert parameters["frame_count"] == len(list(directory.glob("*.png"))) >= 1
        assert camera_api.source.released == 1
        takeover()

    # 用页面的启动按钮所调用的接口开始监测。
    monkeypatch.setattr(host, "run_monitoring", run_monitoring)
    assert (await client.post("monitoring/start")).status_code == 200
    await host.task
    takeover.assert_called_once()

    # 监测从启动到停止的三个阶段都不应允许打开调试相机。
    for status in ("starting", "running", "stopping"):
        host.status = status
        rejected = await client.put(path, json=camera_api.settings)
        assert rejected.status_code == 409 and rejected.json()["message"] == "监测运行中，请先停止监测"
    host.status = "stopped"
    assert (await client.post(path + "/frame", json={})).status_code == 409


@pytest.mark.asyncio
async def test_lease_manual_stop_late_close_and_shutdown(camera_api, monkeypatch):
    # 手动停拍后应立即能读到这批图片的参数文件。
    client, path = camera_api.client, camera_api.path
    await client.put(path, json=camera_api.settings)
    await client.post(path + "/burst", json={})
    stopped = (await client.delete(path + "/burst")).json()["data"]
    assert not stopped["active"]
    assert (Path(stopped["directory"]) / "parameters.json").is_file()

    # 模拟窗口消失后一直没能发出关闭请求。
    monkeypatch.setattr(debug, "LEASE_SECONDS", 0.12)
    burst = (await client.post(path + "/burst", json={})).json()["data"]
    async with asyncio.timeout(2):
        while camera_api.source.released == 0:
            await asyncio.sleep(0.01)

    # 相机自动关闭后，检查已有图片的记录还在。
    metadata = json.loads((Path(burst["directory"]) / "parameters.json").read_text())
    assert metadata["frame_count"] > 0
    assert not (await client.post(path + "/frame", json={})).json()["success"]

    # 新预览打开后再送达旧页面的关闭请求。
    other = f"camera-debug/sessions/{uuid4()}"
    assert (await client.put(other, json=camera_api.settings)).status_code == 200
    assert (await client.delete(path)).status_code == 200

    # 在新预览连拍时退出后台，检查最后的参数文件。
    final = (await client.post(other + "/burst", json={})).json()["data"]
    await camera_api.host.shutdown()
    assert (Path(final["directory"]) / "parameters.json").is_file()
    assert camera_api.source.released == 2


@pytest.mark.asyncio
async def test_open_racing_monitoring_is_finished_then_released(camera_api, monkeypatch):
    """相机还在打开时，监测必须等调试页把相机还回来。"""
    client, host = camera_api.client, camera_api.host
    camera_api.source.gate = threading.Event()
    order = []

    async def run_monitoring():
        order.append((camera_api.source.opened, camera_api.source.released))

    monkeypatch.setattr(host, "run_monitoring", run_monitoring)

    # 让预览停在等待相机打开这一步。
    opening = asyncio.create_task(client.put(camera_api.path, json=camera_api.settings))
    async with asyncio.timeout(2):
        while host.camera_debug.preview is None:
            await asyncio.sleep(0.001)

    # 此时开始监测，请求应等待。
    monitoring = asyncio.create_task(client.post("monitoring/start"))
    await asyncio.sleep(0.01)
    assert not monitoring.done()

    # 放行后，核对监测开始前相机已经开过一次也关过一次。
    camera_api.source.gate.set()
    assert (await opening).status_code == 200
    assert (await monitoring).status_code == 200
    await host.task
    assert order == [(1, 1)]


@pytest.mark.asyncio
async def test_heartbeat_keeps_burst_running_without_preview_frames(camera_api, monkeypatch):
    """页面只问进度时，后台仍应持续连拍。"""
    client, path = camera_api.client, camera_api.path
    monkeypatch.setattr(debug, "LEASE_SECONDS", 0.18)
    await client.put(path, json=camera_api.settings)
    await client.post(path + "/burst", json={})

    # 只查状态，故意不发取图请求。
    for _ in range(5):
        await asyncio.sleep(0.06)
        status = (await client.get(path + "/status")).json()["data"]
        assert status["active"]

    # 检查这段时间里连拍确实写出了多张图。
    result = (await client.delete(path + "/burst")).json()["data"]
    assert result["frame_count"] >= 4
    assert camera_api.source.released == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata_fails", [False, True])
async def test_disconnected_burst_preserves_failure(camera_api, monkeypatch, caplog, metadata_fails):
    api = camera_api
    assert (await api.client.put(api.path, json=api.settings)).is_success
    batch = (await api.client.post(api.path + "/burst", json={"roi": [0, 0, 16, 16]})).json()["data"]
    directory = Path(batch["directory"])
    async with asyncio.timeout(2):
        while not list(directory.glob("*.png")):
            await asyncio.sleep(0.01)
    if metadata_fails:
        replace = Path.replace

        def reject_metadata(path, target):
            if target == directory / "parameters.json":
                raise OSError("模拟参数文件写盘失败")
            return replace(path, target)

        monkeypatch.setattr(Path, "replace", reject_metadata)
    monkeypatch.setattr(uvc.UvcCapture, "read", lambda self: (False, None))
    preview = api.host.camera_debug.preview
    await asyncio.to_thread(preview.worker.join, 2)
    assert not preview.worker.is_alive()
    status = preview.burst.get_status()
    assert not status["active"] and "摄像头已断开" in status["error"]
    if metadata_fails:
        assert "模拟参数文件写盘失败" in status["error"] and status["error"] in caplog.text
    else:
        parameters = json.loads((directory / "parameters.json").read_text())
        assert parameters["error"] == status["error"]
        assert parameters["frame_count"] == len(list(directory.glob("*.png"))) > 0


@pytest.mark.asyncio
async def test_disk_failure_keeps_completed_pngs_and_records_reason(camera_api, monkeypatch):
    """磁盘写满后仍应保留已经写好的图片。"""
    client, path = camera_api.client, camera_api.path
    original = debug.write_sample

    def save_first_only(filename, image):
        # 模拟从第二张图起磁盘就写不下了。
        if filename.name.startswith("0002_"):
            raise OSError("磁盘已满")
        original(filename, image)

    monkeypatch.setattr(debug, "write_sample", save_first_only)
    await client.put(path, json=camera_api.settings)
    result = (await client.post(path + "/burst", json={})).json()["data"]
    directory = Path(result["directory"])

    # 等连拍自行停止。
    async with asyncio.timeout(2):
        while (await client.get(path + "/status")).json()["data"]["active"]:
            await asyncio.sleep(0.01)

    # 在参数文件里核对失败原因和已保存的张数。
    parameters = json.loads((directory / "parameters.json").read_text())
    assert "磁盘已满" in parameters["error"]
    assert parameters["frame_count"] == len(list(directory.glob("*.png"))) == 1


@pytest.mark.asyncio
async def test_save_machine_roi_updates_only_bound_machine_and_keeps_preview_alive(camera_api):
    """一键写入只改已绑定机台的频率 ROI，保留曝光与默认配置，且不中断当前预览。"""
    client, path, host = camera_api.client, camera_api.path, camera_api.host

    # 按当前测试配置尺寸准备模拟帧，避免依赖仓库 config.yaml 的具体分辨率。
    before_machines = (await client.get("machines")).json()["data"]["machines"]
    assert len(before_machines) == 1
    before_exposure = before_machines[0]["frequency_exposure"]
    before_config = (await client.get("configuration")).json()["data"]["settings"]
    catalog = (await client.get("camera-debug/devices")).json()["data"]
    configured_size = catalog["configured_size"]
    assert catalog["devices"][0]["frequency_roi"] == [
        before_machines[0]["frequency_roi_x"],
        before_machines[0]["frequency_roi_y"],
        before_machines[0]["frequency_roi_width"],
        before_machines[0]["frequency_roi_height"],
    ]
    assert catalog["devices"][1]["frequency_roi"] is None

    camera_api.source.frame = make_screen(*configured_size)
    matching_settings = {**camera_api.settings, "size": configured_size}
    assert (await client.put(path, json=matching_settings)).status_code == 200
    response = await client.put(path + "/machine-roi", json={"roi": [40, 30, 220, 110]})
    assert response.status_code == 200
    assert response.json()["data"] == {
        "machine_id": before_machines[0]["id"],
        "machine_name": "一号机",
        "roi": [40, 30, 220, 110],
    }

    # 预览仍保持打开，可继续正常取图。
    assert host.camera_debug.preview is not None
    assert camera_api.source.released == 0
    assert (await client.post(path + "/frame", json={"roi": [40, 30, 220, 110]})).status_code == 200

    # 核对机台仅更新了频率 ROI 四项，曝光和系统默认 ROI 保持原样。
    after_machine = (await client.get("machines")).json()["data"]["machines"][0]
    assert [
        after_machine["frequency_roi_x"],
        after_machine["frequency_roi_y"],
        after_machine["frequency_roi_width"],
        after_machine["frequency_roi_height"],
    ] == [40, 30, 220, 110]
    assert after_machine["frequency_exposure"] == before_exposure
    after_config = (await client.get("configuration")).json()["data"]["settings"]
    assert after_config["default_roi"] == before_config["default_roi"]

    # 设备列表回读同步反映最新机台 ROI。
    refreshed = (await client.get("camera-debug/devices")).json()["data"]
    assert refreshed["devices"][0]["frequency_roi"] == [40, 30, 220, 110]


@pytest.mark.asyncio
async def test_save_machine_roi_rejects_unbound_mismatch_bounds_and_burst(camera_api):
    """未绑定机台、分辨率不一致、越界/空 ROI 及连拍期间均应拒绝写入。"""
    client, path = camera_api.client, camera_api.path
    catalog = (await client.get("camera-debug/devices")).json()["data"]
    configured_size = catalog["configured_size"]
    other_size = [640, 480] if configured_size != [640, 480] else [1280, 720]

    # 已绑定机台但预览分辨率与系统配置不一致时拒绝写入。
    camera_api.source.frame = make_screen(*other_size)
    assert (await client.put(path, json={**camera_api.settings, "size": other_size})).status_code == 200
    mismatch = await client.put(path + "/machine-roi", json={"roi": [10, 10, 100, 80]})
    assert mismatch.status_code == 400
    assert "不一致" in mismatch.json()["message"]

    # 切回系统配置分辨率后，拒绝空值和越界坐标。
    camera_api.source.frame = make_screen(*configured_size)
    matching_settings = {**camera_api.settings, "size": configured_size}
    assert (await client.put(path, json=matching_settings)).status_code == 200
    assert (await client.put(path + "/machine-roi", json={"roi": None})).status_code == 422
    out_of_bounds = await client.put(
        path + "/machine-roi",
        json={"roi": [configured_size[0] - 20, 0, 100, 80]},
    )
    assert out_of_bounds.status_code == 400

    # 连拍期间禁止修改机台配置。
    assert (await client.post(path + "/burst", json={"roi": [10, 10, 100, 80]})).status_code == 200
    during_burst = await client.put(path + "/machine-roi", json={"roi": [10, 10, 100, 80]})
    assert during_burst.status_code == 409
    assert "连拍期间" in during_burst.json()["message"]
    await client.delete(path + "/burst")

    # 切到未绑定摄像头时，写入返回 404 且不修改任何机台。
    assert (await client.put(path, json={**matching_settings, "binding": "usb:two"})).status_code == 200
    unbound = await client.put(path + "/machine-roi", json={"roi": [10, 10, 100, 80]})
    assert unbound.status_code == 404
    assert "未绑定" in unbound.json()["message"]


@pytest.mark.asyncio
async def test_save_machine_exposure_updates_only_bound_machine_and_keeps_preview_alive(camera_api):
    """一键写入曝光只改已绑定机台的频率手动曝光，保留 ROI 与默认配置，且不中断预览。"""
    client, path, host = camera_api.client, camera_api.path, camera_api.host

    before_machine = (await client.get("machines")).json()["data"]["machines"][0]
    before_roi = [
        before_machine["frequency_roi_x"],
        before_machine["frequency_roi_y"],
        before_machine["frequency_roi_width"],
        before_machine["frequency_roi_height"],
    ]
    before_config = (await client.get("configuration")).json()["data"]["settings"]
    catalog = (await client.get("camera-debug/devices")).json()["data"]
    assert catalog["devices"][0]["frequency_exposure"] == int(before_machine["frequency_exposure"])
    assert catalog["devices"][1]["frequency_exposure"] is None

    assert (await client.put(path, json=camera_api.settings)).status_code == 200
    assert (await client.put(path + "/machine-exposure", json={"exposure": -9})).status_code == 409
    version = (await client.put(path + "/exposure", json={"exposure": -9})).json()["data"]
    await wait_exposure_version(camera_api, version)
    response = await client.put(path + "/machine-exposure", json={"exposure": -9, "exposure_version": version})
    assert response.status_code == 200
    assert response.json()["data"] == {
        "machine_id": before_machine["id"],
        "machine_name": "一号机",
        "exposure": -9,
    }

    # 预览仍保持打开，可继续正常取图。
    assert host.camera_debug.preview is not None
    assert camera_api.source.released == 0
    assert (await client.post(path + "/frame")).status_code == 200

    # 核对仅更新了 frequency_exposure，ROI 与系统默认曝光保持原样。
    after_machine = (await client.get("machines")).json()["data"]["machines"][0]
    assert after_machine["frequency_exposure"] == -9
    assert [
        after_machine["frequency_roi_x"],
        after_machine["frequency_roi_y"],
        after_machine["frequency_roi_width"],
        after_machine["frequency_roi_height"],
    ] == before_roi
    after_config = (await client.get("configuration")).json()["data"]["settings"]
    assert after_config["default_exposure"] == before_config["default_exposure"]

    refreshed = (await client.get("camera-debug/devices")).json()["data"]
    assert refreshed["devices"][0]["frequency_exposure"] == -9

    # 拒绝小数曝光、连拍期间写入与未绑定摄像头写入。
    assert (await client.put(path + "/machine-exposure", json={"exposure": -6.5})).status_code == 422
    assert (await client.post(path + "/burst", json={})).status_code == 200
    during_burst = await client.put(path + "/machine-exposure", json={"exposure": -8})
    assert during_burst.status_code == 409
    assert "连拍期间" in during_burst.json()["message"]
    await client.delete(path + "/burst")

    assert (await client.put(path, json={**camera_api.settings, "binding": "usb:two"})).status_code == 200
    unbound = await client.put(path + "/machine-exposure", json={"exposure": camera_api.settings["exposure"]})
    assert unbound.status_code == 404
    assert "未绑定" in unbound.json()["message"]
