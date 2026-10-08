"""验证单台相机连接失败时其他机器继续初始化。"""

import asyncio
import logging
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.camera.hikrobot_sdk import MvsError
from src.config_util import AppConfig, MachineConfig
from src.runtime.system_runtime import SystemRuntime


@pytest.mark.asyncio
async def test_camera_connection_failure_preserves_other_machine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """确认一台相机连接失败后另一台相机仍可完成启动。

    Args:
        tmp_path: pytest 提供的临时目录。
        monkeypatch: pytest 提供的属性替换工具。
        caplog: pytest 日志捕获工具。

    Returns:
        返回示例：
            None  # 故障机器不可用，正常机器已连接且运行时继续接收信号
    """
    caplog.set_level(logging.INFO)

    # 建立本次启动使用的相机和 IO 配置。
    config = AppConfig(
        database_path=tmp_path / "measurements.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        modbus_serial_port="COM1",
        io_machine_channels={"1": 0, "2": 1},
    )
    runtime = SystemRuntime(config)

    async def wait_for_worker() -> None:
        """让测试后台任务保持运行直至取消。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 任务收到取消后结束
        """
        await asyncio.Event().wait()

    async def wait_for_input(address: int, count: int) -> list[bool]:
        """返回首份 DI 基线，后续读取保持等待直至取消。

        Args:
            address: DI 起始地址。
            count: 本次读取的 DI 数量。

        Returns:
            返回示例：
                [True, True]  # 首份 DI 基线，后续读取等待测试取消
        """
        # 首次读取 DI 时，信号入口和机器初始化状态仍未开放。
        if not runtime.io_previous_states:
            assert not runtime.has_started
            assert not runtime.accepting_signals
            for machine in runtime.machines.values():
                assert not machine.initialized
            return [True, True]

        # 后续轮询时，各机器已完成初始化并等待现场复位。
        assert runtime.accepting_signals
        for machine in runtime.machines.values():
            assert machine.initialized
            assert machine.waiting_cycle_reset

        # 保持后续 DI 读取未返回，直到测试取消任务。
        await asyncio.Event().wait()

    # 建立两台机器和相机连接结果。
    runtime.machines = {
        machine_id: SimpleNamespace(
            machine_config=MachineConfig(
                machine_id=machine_id,
                machine_name=f"{machine_id}号皮带机",
                camera_serial=f"camera-{machine_id}",
                frequency_meter_serial=f"meter-{machine_id}",
                camera_pixel_format="Mono8",
                camera_exposure_time_us=80.0,
                camera_gain=0.0,
                camera_line_selector="Line2",
                camera_line_mode="Strobe",
                camera_line_source="ExposureStartActive",
                camera_strobe_enabled=True,
                camera_frame_rate_enabled=True,
            ),
            camera=SimpleNamespace(sdk_camera=None),
            frequency_adapter=SimpleNamespace(listen_measurements=wait_for_worker),
            listen_events=wait_for_worker,
            waiting_cycle_reset=False,
            initialized=False,
            apply_io_baseline=Mock(),
            notify_overall_status=Mock(),
        )
        for machine_id in ("1", "2")
    }
    runtime.initialize_machines = Mock()
    healthy_camera = SimpleNamespace(closed=False, faulted=False)
    camera_sdk = SimpleNamespace(open_camera=Mock(
        side_effect=[MvsError("相机未连接"), healthy_camera]
    ))
    modbus_client = SimpleNamespace(
        read_discrete_inputs=wait_for_input,
        disconnect=AsyncMock(),
    )
    monkeypatch.setattr("src.runtime.system_runtime.load_mvs_sdk", Mock(return_value=camera_sdk))
    monkeypatch.setattr("src.runtime.system_runtime.ModbusClient", Mock(return_value=modbus_client))

    # 为七个状态通知分别创建回调。
    camera_state_notification = Mock()
    measurement_progress_notification = Mock()
    ocr_notification = Mock()
    onsite_phase_closed_notification = Mock()
    machine_status_notification = Mock()
    machine_warning_notification = Mock()
    cycle_finished_notification = Mock()

    # 准备 OCR 初始化同步状态。
    initialization_started = threading.Event()
    initialization_finished = threading.Event()
    initialization_thread_ids: list[int] = []

    def initialize_ocr() -> None:
        """等待测试放行并记录 OCR 初始化时的启动状态。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 相机连接和信号入口状态已核对
        """
        # 核对相机连接结果及尚未开放的信号入口。
        assert camera_sdk.open_camera.call_count == 2
        assert runtime.machines["2"].camera.sdk_camera is healthy_camera
        assert not runtime.accepting_signals
        initialization_thread_ids.append(threading.get_ident())

        # 通知测试初始化已经开始并等待放行。
        initialization_started.set()
        if not initialization_finished.wait(timeout=5):
            raise TimeoutError("测试未放行 OCR 初始化")

    for worker in runtime.text_recognizer.ocr_pool.workers:
        worker.initialize = Mock(side_effect=initialize_ocr)

    # 启动运行时并核对故障机器与正常机器的连接状态。
    startup_task = asyncio.create_task(runtime.start(
        notify_camera_state=camera_state_notification,
        notify_cycle_progress=measurement_progress_notification,
        notify_ocr_result=ocr_notification,
        notify_onsite_phase_closed=onsite_phase_closed_notification,
        notify_machine_status=machine_status_notification,
        notify_machine_warning=machine_warning_notification,
        notify_cycle_finished=cycle_finished_notification,
    ))
    try:
        # OCR 初始化未完成时，信号入口和机器任务保持关闭。
        assert await asyncio.to_thread(initialization_started.wait, 5)
        assert not runtime.accepting_signals
        assert not runtime.worker_tasks
        for machine in runtime.machines.values():
            machine.notify_overall_status.assert_not_called()

        # 放行 OCR 初始化并核对后续启动结果。
        initialization_finished.set()
        await startup_task
        assert runtime.machines["1"].camera.sdk_camera is None
        assert runtime.machines["2"].camera.sdk_camera is healthy_camera
        camera_sdk.open_camera.assert_any_call(
            "camera-2",
            pixel_format="Mono8",
            exposure_time_us=80.0,
            gain=0.0,
            line_selector="Line2",
            line_mode="Strobe",
            line_source="ExposureStartActive",
            strobe_enabled=True,
            frame_rate_enabled=True,
        )
        camera_state_notification.assert_any_call("1", "连接失败", "相机未连接")

        # 已连接相机的正式日志包含本次关键配置值。
        assert caplog.text.count("相机配置值 machine_id=2") == 1
        assert "曝光 80.0 μs，增益 0.0" in caplog.text
        assert "输出线：Line2，模式：Strobe，信号源：ExposureStartActive" in caplog.text
        assert "闪光灯启用：True，帧率控制启用：True" in caplog.text
        assert f"采集窗口 {config.capture_window_ms} ms" in caplog.text

        # 核对七个通知按名称传给机器初始化入口。
        runtime.initialize_machines.assert_called_once_with(
            notify_cycle_progress=measurement_progress_notification,
            notify_camera_state=camera_state_notification,
            notify_ocr_result=ocr_notification,
            notify_onsite_phase_closed=onsite_phase_closed_notification,
            notify_machine_status=machine_status_notification,
            notify_machine_warning=machine_warning_notification,
            notify_cycle_finished=cycle_finished_notification,
        )

        # 核对初始化后的信号入口与机器状态。
        assert runtime.accepting_signals
        for machine in runtime.machines.values():
            assert machine.initialized
            assert machine.waiting_cycle_reset
            machine.notify_overall_status.assert_called_once_with()
        assert runtime.failure is None
        runtime.text_recognizer.ocr_pool.workers[0].initialize.assert_called_once_with()
        assert len(initialization_thread_ids) == 3
        assert initialization_thread_ids[0] != threading.get_ident()
    finally:
        # 停止测试后台任务并关闭本地运行库。
        initialization_finished.set()
        await asyncio.gather(startup_task, return_exceptions=True)
        runtime.stopping = True
        for worker_task in runtime.worker_tasks:
            worker_task.cancel()
        await asyncio.gather(*runtime.worker_tasks, return_exceptions=True)
        runtime.database.close()

        # 手动测试清理同时归还新增的设备所有权。
        runtime.hardware_lock.release()


def test_initialize_machines_passes_runtime_notifications(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """确认运行时把七个状态通知回调分别保存到机器对应属性。

    Args:
        tmp_path: pytest 提供的临时目录。
        monkeypatch: pytest 提供的属性替换工具。

    Returns:
        返回示例：
            None  # 已建立的机器保存相同的状态通知回调
    """
    config = AppConfig(
        database_path=tmp_path / "measurements.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
    )
    runtime = SystemRuntime(config)
    enabled_machine = {
        "id": 1,
        "machine_name": "1号皮带机",
        "camera_serial": "camera-1",
        "frequency_meter_serial": "meter-1",
    }
    monkeypatch.setattr("src.runtime.system_runtime.MachineRepo.list_enabled", Mock(return_value=[enabled_machine]))

    # 为七个状态通知分别创建回调。
    camera_state_notification = Mock()
    measurement_progress_notification = Mock()
    ocr_notification = Mock()
    onsite_phase_closed_notification = Mock()
    machine_status_notification = Mock()
    machine_warning_notification = Mock()
    cycle_finished_notification = Mock()

    # 使用全部状态通知建立机器。
    runtime.initialize_machines(
        notify_camera_state=camera_state_notification,
        notify_cycle_progress=measurement_progress_notification,
        notify_ocr_result=ocr_notification,
        notify_onsite_phase_closed=onsite_phase_closed_notification,
        notify_machine_status=machine_status_notification,
        notify_machine_warning=machine_warning_notification,
        notify_cycle_finished=cycle_finished_notification,
    )

    # 逐项核对机器保存的回调对象。
    assert runtime.machines["1"].notify_cycle_progress is measurement_progress_notification
    assert runtime.machines["1"].notify_ocr_result is ocr_notification
    assert runtime.machines["1"].notify_camera_state is camera_state_notification
    assert runtime.machines["1"].notify_onsite_phase_closed is onsite_phase_closed_notification
    assert runtime.machines["1"].notify_machine_status is machine_status_notification
    assert runtime.machines["1"].notify_machine_warning is machine_warning_notification
    assert runtime.machines["1"].notify_cycle_finished is cycle_finished_notification

    # 核对系统故障入口与状态事件仍由运行时提供。
    assert runtime.machines["1"].on_system_failure == runtime.handle_system_failure
    assert runtime.machines["1"].state_changed is runtime.state_changed
    assert runtime.machines["1"].config.max_inflight_cycles == 2


def test_initialize_machines_copies_common_camera_parameters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """确认公共相机参数写入每台机器的配置。

    Args:
        tmp_path: pytest 提供的临时目录。
        monkeypatch: pytest 提供的属性替换工具。

    Returns:
        返回示例：
            None  # 机器配置包含全部公共相机参数
    """
    # 建立带有完整相机参数的运行配置。
    config = AppConfig(
        database_path=tmp_path / "measurements.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        camera_pixel_format="Mono8",
        camera_exposure_time_us=80.0,
        camera_gain=0.0,
        camera_line_selector="Line2",
        camera_line_mode="Strobe",
        camera_line_source="ExposureStartActive",
        camera_strobe_enabled=True,
        camera_frame_rate_enabled=True,
    )
    runtime = SystemRuntime(config)
    machine_rows = [
        {
            "id": 1,
            "machine_name": "1号皮带机",
            "camera_serial": "camera-1",
            "frequency_meter_serial": "meter-1",
        },
        {
            "id": 2,
            "machine_name": "2号皮带机",
            "camera_serial": "camera-2",
            "frequency_meter_serial": "meter-2",
        },
    ]
    monkeypatch.setattr(
        "src.runtime.system_runtime.MachineRepo.list_enabled", Mock(return_value=machine_rows)
    )

    # 初始化机器并核对每台机器保存的参数。
    runtime.initialize_machines()
    for machine in runtime.machines.values():
        machine_config = machine.machine_config
        assert machine_config.machine_name == f"{machine_config.machine_id}号皮带机"
        assert machine.camera.machine_name == machine_config.machine_name
        assert machine_config.camera_pixel_format == "Mono8"
        assert machine_config.camera_exposure_time_us == 80.0
        assert machine_config.camera_gain == 0.0
        assert machine_config.camera_line_selector == "Line2"
        assert machine_config.camera_line_mode == "Strobe"
        assert machine_config.camera_line_source == "ExposureStartActive"
        assert machine_config.camera_strobe_enabled is True
        assert machine_config.camera_frame_rate_enabled is True

        # 未提供的可选通知保持为空。
        assert machine.notify_cycle_progress is None
        assert machine.notify_camera_state is None
        assert machine.notify_ocr_result is None
        assert machine.notify_onsite_phase_closed is None
        assert machine.notify_machine_status is None
        assert machine.notify_machine_warning is None
        assert machine.notify_cycle_finished is None

    # 确认两台机器复用 Runtime 持有的同一个 OCR 处理器。
    assert runtime.machines["1"].text_recognizer is runtime.text_recognizer
    assert runtime.machines["2"].text_recognizer is runtime.text_recognizer
    assert (
        runtime.machines["1"].text_recognizer
        is runtime.machines["2"].text_recognizer
    )


@pytest.mark.asyncio
async def test_all_camera_connections_failed_stops_startup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """确认所有相机连接失败时结束启动并释放已初始化资源。

    Args:
        tmp_path: pytest 提供的临时目录。
        monkeypatch: pytest 提供的属性替换工具。

    Returns:
        返回示例：
            None  # 启动失败，运行时没有开放信号入口
    """
    config = AppConfig(
        database_path=tmp_path / "measurements.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        modbus_serial_port="COM1",
        io_machine_channels={"1": 0},
    )
    runtime = SystemRuntime(config)
    machine = SimpleNamespace(
        machine_config=MachineConfig("1", "1号皮带机", "camera-1", "meter-1"),
        camera=SimpleNamespace(sdk_camera=None),
        cycle_contexts={},
        audited_system_error=None,
        discard_pending_events=Mock(),
        release_resources=AsyncMock(),
    )
    runtime.machines = {"1": machine}
    runtime.initialize_machines = Mock()
    camera_sdk = SimpleNamespace(
        open_camera=Mock(side_effect=MvsError("相机未连接")),
        close=Mock(),
    )
    modbus_client = SimpleNamespace(disconnect=AsyncMock())
    monkeypatch.setattr("src.runtime.system_runtime.load_mvs_sdk", Mock(return_value=camera_sdk))
    monkeypatch.setattr("src.runtime.system_runtime.ModbusClient", Mock(return_value=modbus_client))
    runtime.text_recognizer.ocr_pool.workers[0].initialize = Mock()

    # 启动全部相机不可用的运行时并核对失败收尾。
    with pytest.raises(MvsError, match="所有启用机器的相机均连接失败"):
        await runtime.start()
    assert not runtime.accepting_signals
    assert not runtime.worker_tasks
    assert machine.camera.sdk_camera is None
    runtime.text_recognizer.ocr_pool.workers[0].initialize.assert_not_called()
    camera_sdk.close.assert_called_once()
    assert runtime.modbus_client is None
    modbus_client.disconnect.assert_not_awaited()


@pytest.mark.asyncio
async def test_ocr_initialization_failure_stops_startup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """确认 OCR 初始化失败沿用启动失败清理流程。

    Args:
        tmp_path: pytest 提供的临时目录。
        monkeypatch: pytest 提供的属性替换工具。

    Returns:
        返回示例：
            None  # 信号入口未开放，相机和数据库资源已释放
    """
    # 建立单台机器与连接成功的相机。
    config = AppConfig(
        database_path=tmp_path / "measurements.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        modbus_serial_port="COM1",
        io_machine_channels={"1": 0},
    )
    runtime = SystemRuntime(config)
    machine = SimpleNamespace(
        machine_config=MachineConfig("1", "1号皮带机", "camera-1", "meter-1"),
        camera=SimpleNamespace(sdk_camera=None),
        cycle_contexts={},
        audited_system_error=None,
        discard_pending_events=Mock(),
        release_resources=AsyncMock(),
    )
    runtime.machines = {"1": machine}
    runtime.initialize_machines = Mock()
    camera_sdk = SimpleNamespace(open_camera=Mock(return_value=Mock()), close=Mock())
    modbus_client = SimpleNamespace(disconnect=AsyncMock())
    monkeypatch.setattr("src.runtime.system_runtime.load_mvs_sdk", Mock(return_value=camera_sdk))
    monkeypatch.setattr("src.runtime.system_runtime.ModbusClient", Mock(return_value=modbus_client))

    # 在相机连接后令 OCR 初始化抛错。
    initialization_error = RuntimeError("OCR 模型加载失败")
    runtime.text_recognizer.ocr_pool.workers[0].initialize = Mock(side_effect=initialization_error)
    with pytest.raises(RuntimeError, match="OCR 模型加载失败"):
        await runtime.start()

    # 核对初始化顺序和启动失败清理结果。
    runtime.text_recognizer.ocr_pool.workers[0].initialize.assert_called_once_with()
    camera_sdk.open_camera.assert_called_once()
    assert not runtime.accepting_signals
    assert not runtime.worker_tasks
    assert runtime.failure is initialization_error
    machine.release_resources.assert_awaited_once()
    camera_sdk.close.assert_called_once()
    assert runtime.modbus_client is None
    modbus_client.disconnect.assert_not_awaited()
    assert runtime.database.anchor_connection is None


@pytest.mark.asyncio
async def test_cancelled_startup_waits_for_ocr_before_releasing_resources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """确认反复取消启动仍等待 OCR 初始化结束，再且仅一次释放资源。

    Args:
        tmp_path: pytest 提供的临时目录。
        monkeypatch: pytest 提供的属性替换工具。

    Returns:
        返回示例：
            None  # 启动已取消，现场入口未开放，相机和数据库已关闭
    """
    # 建立已连接相机但尚未完成 OCR 初始化的运行时。
    config = AppConfig(
        database_path=tmp_path / "measurements.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        modbus_serial_port="COM1",
        io_machine_channels={"1": 0},
    )
    runtime = SystemRuntime(config)
    machine = SimpleNamespace(
        machine_config=MachineConfig("1", "1号皮带机", "camera-1", "meter-1"),
        camera=SimpleNamespace(sdk_camera=None),
        cycle_contexts={},
        audited_system_error=None,
        discard_pending_events=Mock(),
        release_resources=AsyncMock(),
    )
    runtime.machines = {"1": machine}
    runtime.initialize_machines = Mock()
    camera_sdk = SimpleNamespace(open_camera=Mock(return_value=Mock()), close=Mock())
    modbus_client = SimpleNamespace(disconnect=AsyncMock())
    monkeypatch.setattr("src.runtime.system_runtime.load_mvs_sdk", Mock(return_value=camera_sdk))
    monkeypatch.setattr("src.runtime.system_runtime.ModbusClient", Mock(return_value=modbus_client))

    # 让 OCR 初始化在线程内等待测试放行。
    initialization_started = threading.Event()
    initialization_finished = threading.Event()

    def initialize_ocr() -> None:
        """等待测试放行后完成 OCR 初始化。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 初始化线程已经结束
        """
        initialization_started.set()
        if not initialization_finished.wait(timeout=5):
            raise TimeoutError("测试未放行 OCR 初始化")

    for worker in runtime.text_recognizer.ocr_pool.workers:
        worker.initialize = Mock(side_effect=initialize_ocr)
    startup_task = asyncio.create_task(runtime.start())
    try:
        # 反复取消启动不能提前结束底层初始化或关闭资源。
        assert await asyncio.to_thread(initialization_started.wait, 5)
        for _ in range(2):
            startup_task.cancel()
            await asyncio.sleep(0)
        assert not startup_task.done()
        assert not runtime.accepting_signals
        assert not runtime.worker_tasks
        camera_sdk.close.assert_not_called()
        modbus_client.disconnect.assert_not_awaited()
        assert runtime.database.anchor_connection is not None

        # 线程结束后传播取消，并核对全部资源已经释放。
        initialization_finished.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(startup_task, 5)
        machine.release_resources.assert_awaited_once()
        assert not runtime.accepting_signals
        assert not runtime.worker_tasks
        assert runtime.failure is None
        assert runtime.database.anchor_connection is None

        # 后续停止调用复用已经完成的清理，不重复关闭设备。
        await runtime.stop()
        camera_sdk.close.assert_called_once_with()
        assert runtime.modbus_client is None
        modbus_client.disconnect.assert_not_awaited()
    finally:
        initialization_finished.set()
        await asyncio.gather(startup_task, return_exceptions=True)
        await runtime.stop()
