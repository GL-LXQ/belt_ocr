"""组织多机测量的初始化、信号入口、结果等待和资源释放。"""

import asyncio
import logging
import time
import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from runtime.hardware_lock import HardwareOwnershipLock
from datetime import datetime, timezone

from logging_config import summarize_log_reason
from camera.camera import Camera
from camera.hikrobot_sdk import MvsError, load_mvs_sdk
from config_util import AppConfig, MachineConfig, validate_io_configuration
from repo.machine_repo import MachineRepo
from frequency_adapter import FrequencyAdapter
from runtime.machine_runtime import MachineRuntime
from enums import EventType, ProgressStage, ProgressStatus, OCRState, SessionState
from models import MeasurementSession, RuntimeEvent
from async_utils import run_blocking_operation
from text_recognizer import TextRecognizer
from ocr.process import OcrAbortedError, OcrProcessError
from database import Database
from modbus_client import ModbusClient


logger = logging.getLogger(__name__)
timing_logger = logging.getLogger("measurement.timing")


class SystemRuntime:
    def __init__(
        self,
        config: AppConfig,
        hardware_lock: HardwareOwnershipLock | None = None,
        ocr_config_path: Path | None = None,
    ) -> None:
        """保存运行配置，创建数据库和运行状态。

        Args:
            config: 数据库路径、采集期限和退出参数。
            hardware_lock: 启动准备阶段已经持有的设备锁。
            ocr_config_path: 可选的独立 OCR 配置文件路径。

        Returns:
            返回示例：
                None  # 共享依赖已登记，尚未读取机器和连接相机
        """
        # 校验并保存运行配置。
        config.validate()
        self.config = config
        self.hardware_lock = hardware_lock or HardwareOwnershipLock()

        # 创建周期状态变化通知。
        self.state_changed = asyncio.Event()

        # 创建数据库和共享 OCR 处理器。
        self.database = Database(config)
        self.text_recognizer = TextRecognizer(ocr_config_path) if ocr_config_path is not None else TextRecognizer()

        # 登记机器运行对象与后台任务列表。
        self.machines: dict[str, MachineRuntime] = {}
        self.worker_tasks: list[asyncio.Task[None]] = []

        # 按机器保存事件入队锁。
        self.event_enqueue_locks: dict[str, asyncio.Lock] = {}

        # 登记启动、停止与资源释放标志。
        self.accepting_signals = False
        self.has_started = False
        self.start_requested = False
        self.stopping = False
        self.releasing_resources = False
        self.cleanup_failed = False
        self.camera_sdk = None

        # 登记故障记录、故障通知与退出任务引用。
        self.failure: Exception | None = None
        self.notify_system_failure: Callable[[], None] | None = None
        self.failure_event = asyncio.Event()
        self.shutdown_task: asyncio.Task[None] | None = None

        # 保存跨线程停止意图和 OCR 首次故障身份。
        self.stop_requested = threading.Event()
        self.application_exit_requested = threading.Event()
        self.runtime_loop = None
        self.ocr_failure = None
        self.ocr_failure_settled = False
        self.ocr_failure_cycle = None
        self.ocr_failure_task = None
        self.cleanup_diagnostics: list[str] = []

        # 登记 Modbus 客户端空位，客户端在启动校验通过后创建。
        self.modbus_client: ModbusClient | None = None

        # 初始化 DI 上次状态空位。
        self.io_previous_states: dict[int, bool] = {}

    def request_stop(self, application_exit: bool = False) -> None:
        """跨线程登记停止意图，初始化或应用退出时立即中止 OCR。

        Args:
            application_exit: 是否退出整个应用并跳过 OCR 排空。

        Returns:
            None  # 意图已登记，不直接操作其他线程的 asyncio 对象
        """
        self.stop_requested.set()
        if application_exit:
            self.application_exit_requested.set()
        if application_exit or not self.has_started:
            self.text_recognizer.request_abort()

        # 唤醒所属事件循环中的排空等待。
        loop = self.runtime_loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self.state_changed.set)
            except RuntimeError:
                # 已结束的运行循环只保留线程安全停止意图。
                pass

    def post_ocr_failure(self, error: OcrProcessError) -> None:
        """将进程监督故障投递到 Runtime 所属事件循环。

        Args:
            error: 包含源周期身份的进程故障。

        Returns:
            None  # 故障已排入所属事件循环
        """
        loop = self.runtime_loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self.handle_system_failure, error)
            except RuntimeError:
                # 运行循环已结束时不再交付迟到故障。
                logger.error("运行循环已结束，收到OCR故障，原因：%s", summarize_log_reason(error))

    async def settle_ocr_failure(self) -> None:
        """使用原始 OCR 故障结算源周期或补记系统异常。

        Args:
            无外部参数。

        Returns:
            None  # 源周期已结算或异常事件已保存
        """
        error = self.ocr_failure
        if error is None or self.ocr_failure_settled:
            return
        self.ocr_failure_settled = True
        machine = self.machines.get(error.machine_id)
        cycle = self.ocr_failure_cycle

        # 已绑定源周期的故障只使用一次周期审计，包括已经结算的周期。
        if cycle is not None:
            await machine.handle_session_failure(cycle.session, str(error))
            return

        # 已失效周期、初始化和空闲故障追加关联异常，不重开周期。
        await run_blocking_operation(
            self.database.save_abnormal_event,
            str(error),
            machine_id=error.machine_id or "",
            session_id=error.session_id,
            payload={"phase": error.phase},
            traceback_text=error.traceback_text,
        )

    def initialize_machines(
        self,
        notify_measurement_progress: Callable[[str, str, ProgressStage, ProgressStatus], None] | None = None,
        notify_camera_state: Callable[[str, str, str], None] | None = None,
        notify_ocr_result: Callable[[str, str, tuple[str, ...]], None] | None = None,
        notify_cycle_closed: Callable[[str, str], None] | None = None,
        notify_machine_status: Callable[[str, str], None] | None = None,
        notify_machine_warning: Callable[[str, str], None] | None = None,
        notify_session_finished: Callable[[MeasurementSession], None] | None = None,
    ) -> None:
        """在双库初始化之后读取启用机器，并逐台建立相机、频率适配器和机器运行对象。

        Args:
            notify_measurement_progress: 可选进度通知函数，接收机器编号、周期编号、处理阶段和阶段状态。
            notify_ocr_result: 可选文字通知函数，接收机器编号、周期编号、正式识别文字。
            notify_camera_state: 可选相机状态通知函数，接收机器编号、状态和原因。
            notify_cycle_closed: 可选周期关闭通知函数，接收机器编号和周期编号。
            notify_machine_warning: 可选机器积压提示，接收机器编号和说明。
            notify_session_finished: 可选周期终态通知，接收已经完整回收的业务周期。
            notify_machine_status: 可选机器整体状态通知函数，接收机器编号和
                online、offline 或 fault。

        Returns:
            返回示例：
                None  # 每台启用机器已按机器编号登记运行对象，没有启用机器时抛出 ValueError
        """
        # 读取业务库中启用的机器。
        enabled_machines = MachineRepo(self.config.database_path).list_enabled()

        # 没有启用机器时拒绝启动。
        if not enabled_machines:
            raise ValueError("没有启用的机器，请先在机器管理页添加并启用机器。")

        # 遍历启用机器，逐台建立运行对象并登记。
        for machine_row in enabled_machines:
            # 组装机器身份与公共相机运行参数。
            machine_config = MachineConfig(
                machine_id=str(machine_row["id"]),
                machine_name=machine_row["machine_name"],
                camera_serial=machine_row["camera_serial"],
                frequency_meter_serial=machine_row["frequency_meter_serial"],
                camera_pixel_format=self.config.camera_pixel_format,
                camera_exposure_time_us=self.config.camera_exposure_time_us,
                camera_gain=self.config.camera_gain,
                camera_line_selector=self.config.camera_line_selector,
                camera_line_mode=self.config.camera_line_mode,
                camera_line_source=self.config.camera_line_source,
                camera_strobe_enabled=self.config.camera_strobe_enabled,
                camera_frame_rate_enabled=self.config.camera_frame_rate_enabled,
            )

            # 建立本机采集器，接入事件入口与系统故障回调。
            camera = Camera(
                machine_config.machine_id,
                machine_config.machine_name,
                self.config.capture_window_ms,
                self.config.camera_timeout_ms,
                self.publish_event,
                self.handle_system_failure,
            )

            # 建立本机频率接收适配器。
            frequency_adapter = FrequencyAdapter(machine_config, self.config, self.publish_event)

            # 建立本机运行对象并按机器编号登记。
            self.machines[machine_config.machine_id] = MachineRuntime(
                machine_config,
                self.config,
                camera,
                frequency_adapter,
                self.text_recognizer,
                self.database,
                self.publish_event,
                notify_measurement_progress,
                self.handle_system_failure,
                self.state_changed,
                notify_camera_state,
                notify_ocr_result,
                notify_cycle_closed,
                notify_machine_status,
                notify_machine_warning,
                notify_session_finished,
            )

    async def start(
        self,
        notify_camera_state: Callable[[str, str, str], None] | None = None,
        notify_measurement_progress: Callable[[str, str, ProgressStage, ProgressStatus], None] | None = None,
        notify_ocr_result: Callable[[str, str, tuple[str, ...]], None] | None = None,
        notify_cycle_closed: Callable[[str, str], None] | None = None,
        notify_machine_status: Callable[[str, str], None] | None = None,
        notify_machine_warning: Callable[[str, str], None] | None = None,
        notify_session_finished: Callable[[MeasurementSession], None] | None = None,
        notify_system_failure: Callable[[], None] | None = None,
    ) -> None:
        """初始化本次运行的机器状态和存储，启动监听与处理任务。

        Args:
            notify_camera_state: 可选连接通知函数，接收机器编号、连接状态和失败原因；
                API 宿主将通知转换为状态快照，无界面时传 None。
            notify_measurement_progress: 可选进度通知函数，接收机器编号、周期编号、处理阶段和阶段状态。
            notify_ocr_result: 可选文字通知函数，接收机器编号、周期编号、正式识别文字。
            notify_cycle_closed: 可选周期关闭通知函数，接收机器编号和周期编号。
            notify_machine_warning: 可选机器积压提示，接收机器编号和说明。
            notify_session_finished: 可选周期终态通知，接收已经完整回收的业务周期。
            notify_system_failure: 可选系统故障通知，在首因或清理诊断更新后调用。
            notify_machine_status: 可选机器整体状态通知函数，接收机器编号和
                online、offline 或 fault。

        Returns:
            None: 完成启动并开放信号入口，无返回数据。
            返回示例：
                None  # 无返回数据
        """
        # 拒绝重复启动同一个应用实例。
        if self.has_started or self.start_requested or self.shutdown_task is not None:
            raise RuntimeError("请为新一次运行创建新的测量应用实例。")
        self.notify_system_failure = notify_system_failure
        self.start_requested = True
        self.runtime_loop = asyncio.get_running_loop()
        self.text_recognizer.set_failure_handler(self.post_ocr_failure)

        # 在任何数据库或设备初始化前独占现场设备。
        self.hardware_lock.acquire()

        # 记录监测系统开始启动。
        logger.info("监测系统开始启动")
        try:
            # 创建证据图片目录，此处按同步方式执行。
            self.config.evidence_directory.mkdir(parents=True, exist_ok=True)

            # 初始化本地运行库与最终结果库，此处按同步方式执行。
            self.database.initialize()

            # 读取启用机器并逐台建立机器运行对象。
            self.initialize_machines(
                notify_measurement_progress,
                notify_camera_state,
                notify_ocr_result,
                notify_cycle_closed,
                notify_machine_status,
                notify_machine_warning,
                notify_session_finished,
            )

            # 记录本次运行加载的启用机器。
            logger.debug(
                "已加载启用机器，共 %s 台：%s",
                len(self.machines),
                ",".join(
                    f"{machine.machine_config.machine_name}(machine_id={machine.machine_config.machine_id})"
                    for machine in self.machines.values()
                ),
            )

            # 校验当前启用机器的串口和 DI 通道绑定。
            self.validate_io_configuration()

            # 串口名称缺失时拒绝启动。
            serial_port = self.config.modbus_serial_port
            if serial_port is None:
                raise ValueError("未配置 Modbus RTU 串口。")

            # 创建 Modbus 客户端，连接由 IO 监听轮询时建立。
            self.modbus_client = ModbusClient(
                serial_port=serial_port,
                baudrate=self.config.modbus_baudrate,
                parity=self.config.modbus_parity,
                stopbits=self.config.modbus_stopbits,
                bytesize=self.config.modbus_bytesize,
                unit_id=self.config.modbus_unit_id,
                timeout=self.config.modbus_timeout_seconds,
            )

            # 加载相机驱动，此处按同步方式执行。
            self.camera_sdk = load_mvs_sdk(self.config.mvs_development_directory, self.config.mvs_dll_directory)

            # 逐台机器打开相机并绑定到本机采集器。
            for machine in self.machines.values():
                machine_config = machine.machine_config

                # 通知界面本机正在连接。
                if notify_camera_state is not None:
                    notify_camera_state(machine_config.machine_id, "连接中", "")

                # 按本机序列号和相机参数打开相机。
                try:
                    machine.camera.sdk_camera = self.camera_sdk.open_camera(
                        machine_config.camera_serial,
                        pixel_format=machine_config.camera_pixel_format,
                        exposure_time_us=machine_config.camera_exposure_time_us,
                        gain=machine_config.camera_gain,
                        line_selector=machine_config.camera_line_selector,
                        line_mode=machine_config.camera_line_mode,
                        line_source=machine_config.camera_line_source,
                        strobe_enabled=machine_config.camera_strobe_enabled,
                        frame_rate_enabled=machine_config.camera_frame_rate_enabled,
                    )
                # 记录单台相机设备连接失败。
                except MvsError as error:
                    logger.error(
                        "相机连接失败 machine_id=%s，相机序列号：%s，原因：%s",
                        machine_config.machine_id,
                        machine_config.camera_serial,
                        summarize_log_reason(error),
                    )
                    if notify_camera_state is not None:
                        notify_camera_state(machine_config.machine_id, "连接失败", str(error))

                    # 继续初始化其他相机。
                    continue

                # 未知错误仍交给系统启动失败流程。
                except Exception as error:
                    if notify_camera_state is not None:
                        notify_camera_state(machine_config.machine_id, "连接失败", str(error))
                    raise

                # 记录本机相机连接成功。
                logger.info(
                    "相机连接成功 machine_id=%s，相机序列号：%s",
                    machine_config.machine_id,
                    machine_config.camera_serial,
                )

                # 记录相机的采集参数。
                logger.debug(
                    "相机参数 machine_id=%s，相机序列号：%s，像素格式：%s，曝光 %s μs，增益 %s，输出线：%s，模式：%s，信号源：%s，闪光灯启用：%s",
                    machine_config.machine_id,
                    machine_config.camera_serial,
                    machine_config.camera_pixel_format,
                    machine_config.camera_exposure_time_us,
                    machine_config.camera_gain,
                    machine_config.camera_line_selector,
                    machine_config.camera_line_mode,
                    machine_config.camera_line_source,
                    machine_config.camera_strobe_enabled,
                )

                # 打开成功时通知界面相机已连接。
                if notify_camera_state is not None:
                    notify_camera_state(machine_config.machine_id, "相机已连接", "IO、频率仪尚未接入")

            # 所有相机连接失败时结束本次启动。
            if all(machine.camera.sdk_camera is None for machine in self.machines.values()):
                raise MvsError("所有启用机器的相机均连接失败")

            # 记录共享 OCR 子进程初始化开始。
            logger.info("开始加载共享OCR模型")

            # 在线程中等待 OCR 子进程完成模型初始化。
            await self.text_recognizer.initialize_async()
            logger.info("共享OCR模型已准备完成")
            if self.stop_requested.is_set():
                raise OcrAbortedError("监测启动已取消")

            # 首份有效 DI 到来前，将各机器设为等待现场复位。
            for machine in self.machines.values():
                machine.waiting_cycle_reset = True

                # 标记本机启动准备完成。
                machine.initialized = True

            # 逐台机器启动事件处理与频率监听后台任务。
            for machine in self.machines.values():
                machine_config = machine.machine_config

                # 启动本机事件处理任务。
                self.worker_tasks.append(asyncio.create_task(self.run_worker(
                    f"{machine_config.machine_name} 事件处理",
                    machine.listen_events,
                )))

                # 启动本机频率监听任务。
                self.worker_tasks.append(asyncio.create_task(self.run_worker(
                    f"{machine_config.machine_name} 频率监听",
                    machine.frequency_adapter.listen_measurements,
                )))

            # 标记启动完成。
            self.has_started = True

            # 开放机器信号入口。
            self.accepting_signals = True

            # 启动 Modbus DI 监听任务。
            self.worker_tasks.append(asyncio.create_task(self.run_worker("Modbus IO监听", self.listen_io)))

            # 完成启动后逐台发布机器整体状态。
            for machine in self.machines.values():
                machine.notify_overall_status()

            # 记录 Runtime 已正式启动并开放现场信号入口。
            logger.info("监测系统启动完成，启用 %s 台机器，IO端口：%s", len(self.machines), serial_port)
        except OcrAbortedError:
            # 主动停止初始化不登记模型故障。
            await self.stop()
        except BaseException as error:
            # 记录启动失败异常。
            logger.error("监测系统初始化失败，原因：%s", summarize_log_reason(error))

            # 保存启动故障，供主流程读取。
            if isinstance(error, Exception):
                self.handle_system_failure(error)

            # 等待资源清理完成，清理任务被取消时继续等待。
            while True:
                try:
                    await self.stop()
                    break
                except asyncio.CancelledError:
                    if self.shutdown_task.cancelled():
                        raise
            raise

    def validate_io_configuration(self) -> None:
        """校验启用机器对应的 Modbus 串口和 DI 通道配置。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 当前启用机器均已配置唯一的非负 DI 通道
        """
        # 保存与启动使用同一组串口和启用机器绑定校验。
        validate_io_configuration(self.config, set(self.machines))

    async def listen_io(self) -> None:
        """持续读取 DI 状态并交给机器状态处理流程。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 停止流程开始后结束监听，串口由退出流程关闭
        """
        if self.modbus_client is None:
            raise RuntimeError("Modbus RTU 客户端未初始化。")

        # 根据启用机器的最大通道确定连续读取数量。
        input_count = max(
            self.config.io_machine_channels[machine_id] for machine_id in self.machines
        ) + 1
        io_failure_reported = False
        while not self.stopping:
            # 读取全部启用机器覆盖范围内的 DI 状态。
            states = await self.modbus_client.read_discrete_inputs(
                address=self.config.modbus_input_address,
                count=input_count,
            )

            # 停止流程开始或信号入口关闭时结束监听。
            if self.stopping or not self.accepting_signals:
                break

            # 每次通信中断只提示一次。
            if states is None:
                if not io_failure_reported:
                    logger.warning(
                        "IO通信中断，等待自动重连，未结束测量将中断，端口：%s",
                        self.config.modbus_serial_port,
                    )
                    io_failure_reported = True

                # 清空旧 DI 状态。
                self.io_previous_states.clear()

                # 中断仍未收到 CLOSE 的机器周期。
                for machine_id, machine in self.machines.items():
                    session = machine.active_session
                    # 中断会写入关闭时间，此判断同时保证一次断线只通知一次。
                    if session is not None and session.capture_stop_time is None:
                        await self.send_signal(EventType.IO_INTERRUPTED, machine_id)

                # 按重连间隔等待下一轮读取。
                await asyncio.sleep(self.config.modbus_reconnect_interval_ms / 1000)
                continue

            # 收到完整 DI 数据时提示通信恢复。
            if io_failure_reported and len(states) >= input_count:
                logger.info("IO通信已恢复，端口：%s", self.config.modbus_serial_port)
                io_failure_reported = False

            # 处理有效状态后按正常轮询间隔等待。
            await self.handle_io_states(states)
            await asyncio.sleep(self.config.modbus_poll_interval_ms / 1000)

    async def handle_io_states(self, states: list[bool]) -> None:
        """把当前 DI 状态保存为基线或转换为启动和关闭信号。

        Args:
            states: 从 Modbus 起始地址返回的零基 DI 状态列表。

        Returns:
            返回示例：
                None  # 当前状态已保存或状态变化已交给机器入口
        """
        input_count = max(self.config.io_machine_channels[machine_id] for machine_id in self.machines) + 1

        # 状态数量不足时放弃整次读取结果。
        if len(states) < input_count:
            logger.debug("IO响应数量不足，已忽略本次读取，需要 %s 个，实际 %s 个", input_count, len(states))
            return

        # 按机器绑定通道逐一处理初始状态或状态变化。
        for machine_id, machine in self.machines.items():
            channel = self.config.io_machine_channels[machine_id]
            current_state = bool(states[channel])
            previous_state = self.io_previous_states.get(channel)

            # 首次有效状态只更新机器复位标志。
            if previous_state is None:
                machine.waiting_cycle_reset = current_state
                # OPEN 基线保留尚在停流的现场周期归属。
                if not current_state or machine.active_session is None:
                    machine.pending_reset_session_id = None

                # 记录本机 DI 初始状态。
                logger.debug(
                    "已建立DI初始状态，本次不触发启动或关闭 machine_id=%s channel=%s state=%s",
                    machine_id,
                    channel,
                    current_state,
                )

            # 后续状态变化进入现有启动或关闭入口。
            elif previous_state != current_state:
                # 记录本次 DI 电平变化及即将发送的机器信号。
                signal_name = "机器启动信号" if current_state else "机器关闭信号"
                signal_log_step = (
                    "IO_START_RECEIVED" if current_state else "IO_CLOSE_RECEIVED"
                )
                timing_logger.debug(
                    "DI状态变化，将发送%s machine_id=%s channel=%s previous=%s current=%s trace=%s observed_at=%s",
                    signal_name,
                    machine_id,
                    channel,
                    previous_state,
                    current_state,
                    signal_log_step,
                    datetime.now(timezone.utc).isoformat(),
                )

                if current_state:
                    await self.handle_start(machine_id)
                else:
                    await self.handle_close(machine_id)

            # 登记本次有效状态。
            self.io_previous_states[channel] = current_state

    async def handle_start(self, machine_id: str) -> None:
        """处理某台皮带机启动，不依赖信号来源。

        Args:
            machine_id: 接收启动信号的机器编号。

        Returns:
            返回示例：
                None  # 启动事件已处理完成，不等待采集与识别结果
        """
        await self.send_signal(EventType.MACHINE_STARTED, machine_id)

    async def handle_close(self, machine_id: str) -> None:
        """处理某台皮带机正常关闭，不等待后台识别和保存。

        Args:
            machine_id: 接收关闭信号的机器编号。

        Returns:
            返回示例：
                None  # 关闭事件已处理完成，不等待后台识别和保存
        """
        await self.send_signal(EventType.MACHINE_CLOSED, machine_id)

    async def send_signal(self, event_type: EventType, machine_id: str, payload=None) -> None:
        """把入口信号送入对应机器队列，并等待本次事件处理回执。

        Args:
            event_type: 事件类型，例如 MachineStarted 或 MachineClosed。
            machine_id: 接收信号的机器编号，例如 "1"。
            payload: 随事件传递的业务数据，默认值为 None。

        Returns:
            None: 本次事件处理完成，无返回数据，不等待后台 OCR 和结果保存。
            返回示例：
                None  # 无返回数据
        """
        # 信号入口未开放时拒绝本次信号。
        if not self.accepting_signals:
            raise RuntimeError("测量系统当前未接收信号。")

        # 机器未登记时拒绝本次信号。
        if machine_id not in self.machines:
            raise ValueError(f"未配置机器：{machine_id}")

        # 创建本次事件的处理回执。
        acknowledgement = asyncio.get_running_loop().create_future()

        # 将信号和回执送入机器队列，关闭事件携带当前活动 Session 编号。
        await self.publish_event(
            RuntimeEvent(
                event_type,
                machine_id,
                session_id=(
                    self.machines[machine_id].active_session_id
                    if event_type in {
                        EventType.MACHINE_CLOSED,
                        EventType.IO_INTERRUPTED,
                    } else None
                ),
                payload=payload,
                acknowledgement=acknowledgement,
            )
        )

        # 等待对应机器确认本次事件处理完成。
        await acknowledgement

    async def publish_event(self, event: RuntimeEvent) -> None:
        """记录事件接收时间，并按接收顺序送入对应机器的有界队列。

        Args:
            event: 待分发的测量事件，包含事件类型、机器编号及相关业务数据。

        Returns:
            None: 事件入队或提前结束分发，无返回数据，不等待对应机器处理。
            返回示例：
                None  # 无返回数据
        """
        # 释放资源期间取消事件回执，结束本次分发。
        if self.releasing_resources:
            machine = self.machines.get(event.machine_id)
            if machine is not None:
                machine.discard_event_payload(event)
            if event.acknowledgement is not None:
                event.acknowledgement.cancel()
            return

        # 按事件里的机器编号查找对应机器。
        machine = self.machines.get(event.machine_id)

        # 未知机器的事件写入审计并记录日志后结束分发。
        if machine is None:
            await run_blocking_operation(
                self.database.save_abnormal_event,
                "未知机器",
                event,
                traceback_text=event.traceback_text,
            )
            logger.warning("隔离未知机器事件 machine_id=%s", event.machine_id)
            return

        # 更新本次路由接收时间。
        event = replace(
            event,
            received_at=datetime.now(timezone.utc).isoformat(),
            received_monotonic=time.monotonic(),
        )

        # 同一机器按接收顺序入队，不同机器独立等待。
        enqueue_lock = self.event_enqueue_locks.setdefault(event.machine_id, asyncio.Lock())
        async with enqueue_lock:
            # 等待入队锁期间已开始释放资源时，取消回执并结束分发。
            if self.releasing_resources:
                machine.discard_event_payload(event)
                if event.acknowledgement is not None:
                    event.acknowledgement.cancel()
                return

            # 将事件放入对应机器队列，队列满时等待空位。
            await machine.queue.put(event)

            # 退出期间释放此前阻塞入队的事件和回执。
            if self.releasing_resources:
                machine.discard_pending_events()

    def handle_system_failure(self, error: Exception) -> None:
        """保存故障、关闭信号入口并安排整个应用退出。

        Args:
            error: 相机或后台任务抛出的异常。

        Returns:
            返回示例：
                None  # 故障已记录，资源清理任务已安排
        """
        # 重复上报同一个首因不误报清理失败。
        if error is self.failure:
            return

        # 同步固定全局首因并关闭新任务入口。
        self.accepting_signals = False
        if self.failure is None:
            self.failure = error
            # OCR 故障保留执行阶段和源测量身份。
            if isinstance(error, OcrProcessError):
                operation_name = "OCR识别"
                if error.phase == "initialization":
                    operation_name = "OCR初始化"
                elif error.phase == "idle":
                    operation_name = "OCR进程"
                logger.error(
                    "%s%s machine_id=%s session_id=%s error_type=%s，原因：%s",
                    operation_name,
                    "超时" if error.timed_out else "失败",
                    error.machine_id,
                    error.session_id,
                    type(error).__name__,
                    summarize_log_reason(error),
                )
            else:
                logger.error("系统发生故障，开始停止 error_type=%s，原因：%s", type(error).__name__, summarize_log_reason(error))
        else:
            self.cleanup_diagnostics.append(str(error))

        # 资源释放期间的新异常保留清理失败状态。
        if self.releasing_resources:
            self.cleanup_failed = True

        # 在审计和资源释放前通知已有首因及清理状态。
        if self.notify_system_failure is not None:
            try:
                self.notify_system_failure()
            except Exception:
                logger.exception("发布系统故障状态失败")

        if isinstance(error, OcrProcessError) and self.ocr_failure is None:
            self.ocr_failure = error
            machine = self.machines.get(error.machine_id)
            cycle = machine.cycles.get(error.session_id) if machine is not None else None

            # 在任何异步清理之前绑定源周期故障与 OCR 终态。
            if cycle is not None and cycle.session.state == SessionState.RUNNING:
                self.ocr_failure_cycle = cycle
                cycle.ocr_failure = error
                cycle.session.ocr_state = OCRState.TIMED_OUT if error.timed_out else OCRState.FAILED
                if machine.notify_measurement_progress is not None:
                    machine.notify_measurement_progress(
                        error.machine_id, error.session_id,
                        ProgressStage.CHARACTER_RECOGNITION, ProgressStatus.FAILED,
                    )

            # 审计由运行时持有，设备停止不等待数据库写入。
            self.ocr_failure_task = asyncio.create_task(self.settle_ocr_failure())

        # 关闭信号入口并通知故障与状态等待方。
        self.text_recognizer.request_abort()
        self.failure_event.set()
        self.state_changed.set()

        # 未创建退出任务时启动一次资源清理。
        if self.shutdown_task is None:
            self.shutdown_task = asyncio.create_task(self._shutdown_system_and_release_resources())

    async def run_worker(self, component: str, run_worker) -> None:
        """运行后台任务，异常或意外结束时通知应用退出。

        Args:
            component: 任务名称及机器身份。
            run_worker: 持续运行的异步任务入口。

        Returns:
            返回示例：
                None  # 任务正常结束，或故障已交给主流程
        """
        try:
            # 持续执行任务入口。
            await run_worker()

            # 非停止流程中任务自行结束时按故障抛出。
            if not self.stopping:
                raise RuntimeError(f"后台任务意外结束：{component}")
        except asyncio.CancelledError:
            # 非停止流程中的取消按故障登记。
            if not self.stopping:
                logger.exception("后台任务意外取消，任务：%s", component)
                self.handle_system_failure(RuntimeError(f"后台任务意外取消：{component}"))
            raise
        except Exception as error:
            # 记录后台运行异常并交给系统故障入口。
            logger.error("后台任务失败，任务：%s，原因：%s", component, summarize_log_reason(error))
            self.handle_system_failure(error)

    async def wait_for_failure(self) -> None:
        """等待首次故障并向主流程抛出原始异常。

        Args:
            无外部参数。

        Returns:
            无正常返回值。
            返回示例：
                None  # 等待到故障后抛出该异常，不返回数据
        """
        # 等待后台故障通知。
        await self.failure_event.wait()

        # 抛出首次故障。
        raise self.failure

    async def wait_until_idle(self, timeout_seconds: float = 30) -> None:
        """等待测量结算，收到程序故障时立即抛出异常。

        Args:
            timeout_seconds: 等待测量完成的最长秒数。

        Returns:
            返回示例：
                None  # 全部测量已结算；超时或程序故障时抛出异常
        """
        # 记录本次等待的到期时间。
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while True:
            # 取出本轮开始前的状态通知。
            self.state_changed.clear()

            # 出现程序故障时立即抛出。
            if self.failure is not None:
                raise self.failure

            # 全部周期、交付和拒收审计已回收时结束等待。
            if not any(
                machine.cycles or machine.rejected_start_audit_task is not None
                or machine.camera.unfinished_delivery_tasks
                for machine in self.machines.values()
            ):
                return

            # 整个应用退出时结束正常 OCR 排空等待。
            if self.application_exit_requested.is_set():
                raise asyncio.TimeoutError("应用退出已中止 OCR 排空")

            # 剩余期限不足时按超时抛出。
            remaining_seconds = deadline - asyncio.get_running_loop().time()
            if remaining_seconds <= 0:
                raise asyncio.TimeoutError("测量任务或现场周期尚未全部结束。")

            # 等待下一次状态变化通知。
            await asyncio.wait_for(self.state_changed.wait(), remaining_seconds)

    async def stop(self) -> None:
        """停止应用并等待同一个资源清理任务完成。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 相机、后台任务和本地记录库已释放
        """
        # 未创建退出任务时启动一次资源清理。
        if self.shutdown_task is None:
            self.shutdown_task = asyncio.create_task(self._shutdown_system_and_release_resources())

        # 等待清理任务完成，不受本次调用取消的影响。
        await asyncio.shield(self.shutdown_task)

    async def _drain_pending_work(self) -> None:
        """中断活动周期并等待现有业务队列排空。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 现有测量和队列已结算
        """
        # 向每台机器发送中断事件并等待处理回执。
        for machine in self.machines.values():
            acknowledgement = asyncio.get_running_loop().create_future()
            await self.publish_event(RuntimeEvent(
                EventType.SHUTDOWN,
                machine.machine_config.machine_id,
                acknowledgement=acknowledgement,
            ))
            await acknowledgement

        # 等待各机器周期结算完成。
        await self.wait_until_idle(self.config.shutdown_timeout_ms / 1000)

        # 等待各机器事件队列排空。
        for machine in self.machines.values():
            await machine.wait_until_event_queue_drained()

    async def _shutdown_system_and_release_resources(self) -> None:
        """停止全部测量，释放后台任务、相机和数据库资源。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 测量、任务和相机资源已清理，清理故障保存在 failure 中
        """
        # 记录监测系统开始停止。
        logger.info("监测系统开始停止")

        # 关闭信号入口并标记进入停止流程。
        self.accepting_signals = False
        self.stopping = True

        # 无故障且已启动后台任务时，在退出期限内完成测量收尾。
        try:
            if self.failure is None and self.worker_tasks and not self.application_exit_requested.is_set():
                await asyncio.wait_for(self._drain_pending_work(), self.config.shutdown_timeout_ms / 1000)
        # 收尾超时只记录日志，继续释放资源。
        except asyncio.TimeoutError:
            logger.warning("退出等待到期，未完成测量将标记失败并释放资源。")
        # 收尾失败时记录异常并登记故障。
        except Exception as error:
            if error is not self.failure:
                logger.exception("退出测量失败")
            self.handle_system_failure(error)

        # 停止事件交付并释放排队的帧载荷。
        self.releasing_resources = True
        for machine in self.machines.values():
            machine.discard_pending_events()

        # 先终止 OCR 并解除通信等待，再等待机器级任务收尾。
        try:
            await self.text_recognizer.close_async()
        except Exception as error:
            logger.exception("OCR 资源回收失败")
            self.cleanup_failed = True
            self.text_recognizer.detach_failed_operation(error)
            self.handle_system_failure(error)

        # 取消事件、频率及 IO 监听，停止继续读取和交付设备事件。
        for task in self.worker_tasks:
            task.cancel()

        # 独立串口资源先断开，不等待周期保存或异常审计。
        if self.modbus_client is not None:
            try:
                await self.modbus_client.disconnect()
            except Exception as error:
                logger.exception("关闭 Modbus 客户端失败")
                self.handle_system_failure(error)

        # 未完成周期区分系统故障、主动应用退出和排空到期。
        if self.failure is not None:
            shutdown_reason = "程序运行失败"
        elif self.application_exit_requested.is_set():
            shutdown_reason = "应用退出，OCR 已中止"
        else:
            shutdown_reason = "程序退出超时"

        # 逐台机器并行停止采集、取消本机任务并结算未完成周期。
        release_results = await asyncio.gather(*(
            machine.release_resources(shutdown_reason) for machine in self.machines.values()
        ), return_exceptions=True)

        # 逐条登记机器资源释放过程中的异常。
        for result in release_results:
            if isinstance(result, Exception):
                self.cleanup_failed = True
                self.handle_system_failure(result)

        # 独立设备停止后等待 worker 内已开始的审计完成。
        await asyncio.gather(*self.worker_tasks, return_exceptions=True)
        self.worker_tasks.clear()

        # 全部已开始的系统审计结束后才允许关闭数据库。
        if self.ocr_failure_task is not None:
            try:
                await self.ocr_failure_task
            except Exception as error:
                logger.exception("OCR 故障审计或源周期清理失败")
                self.handle_system_failure(error)

        # 清空不再处理的事件，释放事件携带的图片引用。
        for machine in self.machines.values():
            machine.discard_pending_events()

        # 关闭相机驱动与共享 SDK。
        try:
            if self.camera_sdk is not None:
                await run_blocking_operation(self.camera_sdk.close)
        except Exception as error:
            # 记录关闭相机驱动失败并登记故障。
            logger.exception("关闭相机驱动失败")
            self.cleanup_failed = True
            self.handle_system_failure(error)
        finally:
            # 关闭本地记录库并释放实例锁。
            try:
                self.database.close()
            except Exception as error:
                # 记录关闭记录库失败并登记故障。
                logger.exception("关闭本地记录库失败")
                self.handle_system_failure(error)

            # 全部硬件与存储清理完成后释放跨进程设备锁。
            if not self.cleanup_failed:
                self.hardware_lock.release()

            # 通知全部状态等待方本次退出已结束。
            self.state_changed.set()

            # 记录资源释放后的停止结果。
            if self.cleanup_failed:
                logger.error("监测系统停止未完成，资源清理失败")
            else:
                logger.info("监测系统已停止")
