"""组织多机周期的初始化、信号入口、结果等待和资源释放。"""

import asyncio
import logging
import time
import threading
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import partial
from pathlib import Path
from src.runtime.hardware_lock import HardwareOwnershipLock
from datetime import datetime, timezone

from src.logging_config import format_exception_traceback, summarize_log_reason
from src.camera.camera import Camera
from src.camera.hikrobot_sdk import load_mvs_sdk
from src.debug.cycle_debug_report import CycleDebugReportWriter
from src.exceptions import MachineServiceError, MvsError, OcrAbortedError, OcrProcessError
from src.config_util import AppConfig, MAX_DI_CHANNEL, validate_modbus_port
from src.repo.machine_repo import MachineRepo
from src.service.machine_service import MachineService
from src.frequency_adapter import FrequencyAdapter
from src.frequency_vision import FrequencyVision
from src.frame_screening import FrameMemoryBudget, FrameScreeningWorker
from src.runtime.machine_runtime import MachineRuntime
from src.enums import EventType, FrequencyMode, ProgressStage, ProgressStatus
from src.models import Cycle, RuntimeEvent
from src.async_utils import run_blocking_operation
from src.text_recognizer import TextRecognizer
from src.database import Database
from src.modbus_client import ModbusClient


logger = logging.getLogger(__name__)
timing_logger = logging.getLogger("cycle.timing")


class SystemRuntime:
    def __init__(
        self,
        config: AppConfig,
        hardware_lock: HardwareOwnershipLock | None = None,
        configuration_directory: Path | None = None,
    ) -> None:
        """保存运行配置，创建数据库和运行状态。

        Args:
            config: 数据库路径、采集期限和退出参数。
            hardware_lock: 启动准备阶段已经持有的设备锁。
            configuration_directory: 当前运行使用的配置目录。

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

        # 创建周期数据库。
        self.database = Database(config)

        # 创建机器配置服务。
        configuration_directory = (configuration_directory or Path(__file__).resolve().parents[2] / "config").resolve()
        self.machine_service = MachineService(MachineRepo(config.database_path), configuration_directory)

        # 从同一配置目录读取公共 OCR 参数，开启调试模式时创建后台报告写入器。
        self.text_recognizer = TextRecognizer(configuration_directory)
        self.cycle_debug_writer = (
            CycleDebugReportWriter(
                self.text_recognizer.cycle_debug_output_dir,
                max_cycles=self.text_recognizer.cycle_debug_max_cycles,
            )
            if getattr(self.text_recognizer, "cycle_debug_enabled", False) else None
        )

        # 为所有机器和未回收周期共用相机图片内存预算。
        self.frame_screening_memory_budget = FrameMemoryBudget(
            config.frame_screening_memory_limit_mib * 1024 * 1024
        )

        # 登记机器运行对象与后台任务列表。
        self.machines: dict[str, MachineRuntime] = {}
        self.worker_tasks: list[asyncio.Task[None]] = []
        self.frequency_tasks: list[asyncio.Task[None]] = []

        # 登记本次监测共用的采集线程池空位。
        self.capture_executor: ThreadPoolExecutor | None = None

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
        self.shutdown_task: asyncio.Task[None] | None = None

        # 登记普通系统首因的后台异常保存任务。
        self.system_failure_audit_task: asyncio.Task[None] | None = None

        # 保存跨线程停止标志。
        self.stop_requested = threading.Event()
        self.application_exit_requested = threading.Event()
        self.runtime_loop = None

        # 保存首次 OCR 故障及其处理任务。
        self.ocr_failure = None
        self.ocr_failure_settled = False
        self.ocr_failure_cycle: Cycle | None = None
        self.ocr_failure_task = None
        self.cleanup_diagnostics: list[str] = []

        # 登记 Modbus 客户端空位，客户端在启动校验通过后创建。
        self.modbus_client: ModbusClient | None = None

        # 初始化各 DI 通道的已确认状态和候选计时。
        self.io_previous_states: dict[int, bool] = {}
        self.io_candidates: dict[int, tuple[bool, int]] = {}

        # 保存尚未重建基线的通道，以及中断前电平和本次机台回执。
        self.io_recovery_channels: dict[int, tuple[bool | None, asyncio.Future[str | None]]] = {}

        # 保存当前 IO 状态及其通知入口。
        self.io_status: str | None = None
        self.notify_io_status: Callable[[str], None] | None = None

        # 登记 IO 中断和单机恢复异常的后台保存任务。
        self.io_audit_tasks: set[asyncio.Task[None]] = set()

    def request_stop(self, application_exit: bool = False) -> None:
        """跨线程请求停止监测，初始化或应用退出时立即中止 OCR。

        Args:
            application_exit: 是否退出整个应用并跳过 OCR 排空。

        Returns:
            None  # 已设置停止标志，异步通知由运行线程处理
        """
        self.stop_requested.set()
        if application_exit:
            self.application_exit_requested.set()
        if application_exit or not self.has_started:
            self.text_recognizer.request_abort()

        # 唤醒运行线程中等待周期结束的任务。
        loop = self.runtime_loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self.state_changed.set)
            except RuntimeError:
                # 运行线程已退出时保留停止标志。
                pass

    def post_ocr_failure(self, error: OcrProcessError) -> None:
        """将 OCR 子进程故障发送到运行线程处理。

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
                # 运行线程已退出时记录迟到的 OCR 故障。
                logger.error("运行循环已结束，收到OCR故障，原因：%s", summarize_log_reason(error))

    async def settle_ocr_failure(self) -> None:
        """为发生 OCR 故障的周期保存失败记录，没有对应周期时单独保存异常。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 对应周期已按失败处理，或已单独保存异常事件
        """
        # 只处理尚未保存的 OCR 故障。
        error = self.ocr_failure
        if error is None or self.ocr_failure_settled:
            return
        self.ocr_failure_settled = True

        # 读取发生故障的机器和原周期。
        machine = self.machines.get(error.machine_id)
        cycle = self.ocr_failure_cycle

        # 使用原周期保存 OCR 异常。
        if cycle is not None:
            await machine.handle_cycle_failure(cycle, str(error))
            return

        # 没有原周期时单独保存异常事件。
        create_time = time.time()
        await run_blocking_operation(
            self.database.save_abnormal_event,
            str(error),
            create_time=create_time,
            machine_id=error.machine_id or "",
            cycle_id=error.cycle_id,
            detail=f"OCR 阶段：{error.phase}",
            traceback_text=error.traceback_text,
        )

    def initialize_machines(
        self,
        notify_cycle_progress: Callable[[str, str, ProgressStage, ProgressStatus], None] | None = None,
        notify_camera_state: Callable[[str, str, str], None] | None = None,
        notify_ocr_result: Callable[[str, str, tuple[str, ...]], None] | None = None,
        notify_onsite_phase_closed: Callable[[str, str], None] | None = None,
        notify_machine_status: Callable[[str, str], None] | None = None,
        notify_machine_warning: Callable[[str, str], None] | None = None,
        notify_cycle_finished: Callable[[Cycle], None] | None = None,
    ) -> None:
        """为启用的机器创建周期运行对象。

        Args:
            notify_cycle_progress: 可选进度通知函数，接收机器编号、周期编号、处理阶段和阶段状态。
            notify_ocr_result: 可选文字通知函数，接收机器编号、周期编号、正式识别文字。
            notify_camera_state: 可选相机状态通知函数，接收机器编号、状态和原因。
            notify_onsite_phase_closed: 可选进入现场关闭处理的通知函数，接收机器编号和周期编号。
            notify_machine_warning: 可选机器运行告警，接收机器编号和说明。
            notify_cycle_finished: 可选周期结束通知，接收资源已释放的 Cycle 业务对象。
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

        # 逐台校验本次要启用的机器设置。
        machine_configs = []
        machine_errors = []
        for machine in enabled_machines:
            try:
                machine_configs.append(self.machine_service.build_machine_config(machine, self.config))
            except MachineServiceError as error:
                machine_errors.append(str(error))

        # 在分配采集资源前报告所有需要修改的机台。
        if machine_errors:
            raise MachineServiceError("\n".join(machine_errors))

        # 按启用机器数量创建本次监测共用的采集线程池。
        self.capture_executor = ThreadPoolExecutor(
            max_workers=len(machine_configs),
            thread_name_prefix="camera-capture",
        )

        # 为已经校验的单机快照建立采集和事件处理对象。
        for machine_config in machine_configs:
            # 建立本机采集器，接入事件入口与系统故障回调。
            camera = Camera(
                machine_config.machine_id,
                machine_config.machine_name,
                self.config.camera_timeout_ms,
                self.publish_event,
                self.handle_system_failure,
                self.capture_executor,
                capture_timeout_ms=self.config.capture_timeout_ms,
                qualified_frame_count=self.config.capture_qualified_frame_count,
            )

            # 建立本机频率接收适配器。
            frequency_adapter = FrequencyAdapter(machine_config, self.config, self.publish_event)

            # 建立本机运行对象并按机器编号登记。
            self.machines[machine_config.machine_id] = MachineRuntime(
                machine_config=machine_config,
                config=self.config,
                camera=camera,
                frequency_adapter=frequency_adapter,
                text_recognizer=self.text_recognizer,
                database=self.database,
                publish_event=self.publish_event,
                notify_cycle_progress=notify_cycle_progress,
                on_system_failure=self.handle_system_failure,
                state_changed=self.state_changed,
                stop_all_starts=self.stop_all_starts,
                is_system_stopping=lambda: (
                    self.stop_requested.is_set()
                    or self.failure is not None
                    or self.shutdown_task is not None
                ),
                notify_camera_state=notify_camera_state,
                notify_ocr_result=notify_ocr_result,
                notify_onsite_phase_closed=notify_onsite_phase_closed,
                notify_machine_status=notify_machine_status,
                notify_machine_warning=notify_machine_warning,
                notify_cycle_finished=notify_cycle_finished,
                frame_screening_worker=FrameScreeningWorker(
                    self.text_recognizer,
                    machine_config.machine_id,
                    self.config.frame_screening_worker_count,
                    self.config.frame_screening_queue_capacity,
                    self.frame_screening_memory_budget,
                ),
                cycle_debug_writer=self.cycle_debug_writer,
            )

    async def start(
        self,
        notify_camera_state: Callable[[str, str, str], None] | None = None,
        notify_cycle_progress: Callable[[str, str, ProgressStage, ProgressStatus], None] | None = None,
        notify_ocr_result: Callable[[str, str, tuple[str, ...]], None] | None = None,
        notify_onsite_phase_closed: Callable[[str, str], None] | None = None,
        notify_machine_status: Callable[[str, str], None] | None = None,
        notify_machine_warning: Callable[[str, str], None] | None = None,
        notify_cycle_finished: Callable[[Cycle], None] | None = None,
        notify_system_failure: Callable[[], None] | None = None,
        notify_io_status: Callable[[str], None] | None = None,
        notify_runtime_ready: Callable[["SystemRuntime"], None] | None = None,
        is_host_stopping: Callable[[], bool] | None = None,
    ) -> None:
        """初始化本次运行的机器状态和存储，启动监听与处理任务。

        Args:
            notify_camera_state: 可选连接通知函数，接收机器编号、连接状态和失败原因；
                API 宿主将通知转换为状态快照，无界面时传 None。
            notify_cycle_progress: 可选进度通知函数，接收机器编号、周期编号、处理阶段和阶段状态。
            notify_ocr_result: 可选文字通知函数，接收机器编号、周期编号、正式识别文字。
            notify_onsite_phase_closed: 可选进入现场关闭处理的通知函数，接收机器编号和周期编号。
            notify_machine_warning: 可选机器运行告警，接收机器编号和说明。
            notify_cycle_finished: 可选周期结束通知，接收资源已释放的 Cycle 业务对象。
            notify_system_failure: 可选系统故障通知，在首次故障或资源清理错误更新后调用。
            notify_io_status: 可选 IO 通信状态通知，接收 connected 或 disconnected。
            notify_runtime_ready: 可选运行对象就绪通知，接收已完成数据库初始化的 SystemRuntime。
            is_host_stopping: 可选宿主停止状态，数据库就绪并发布运行对象前也可读取。
            notify_machine_status: 可选机器整体状态通知函数，接收机器编号和
                online、offline 或 fault。

        Returns:
            None: 完成启动并开放信号入口，无返回数据。
            返回示例：
                None  # 无返回数据
        """
        # 拒绝重复启动同一个应用实例。
        if self.has_started or self.start_requested or self.shutdown_task is not None:
            raise RuntimeError("请为新一次运行创建新的周期应用实例。")

        def is_stop_requested() -> bool:
            return self.stop_requested.is_set() or (is_host_stopping is not None and is_host_stopping())

        def check_startup_stop() -> None:
            # 初始化步骤之间优先抛出已登记的系统首因。
            if self.failure is not None:
                raise self.failure
            if is_stop_requested() or self.shutdown_task is not None:
                raise OcrAbortedError("监测启动已取消")

        # 保存本次运行的事件循环和故障回调。
        self.notify_system_failure = notify_system_failure
        self.notify_io_status = notify_io_status
        self.start_requested = True
        self.runtime_loop = asyncio.get_running_loop()
        self.text_recognizer.set_failure_handler(self.post_ocr_failure)

        # 获取设备锁，禁止其他进程同时连接现场设备。
        self.hardware_lock.acquire()

        # 记录监测系统开始启动。
        logger.info("监测系统开始启动")
        try:
            check_startup_stop()

            # 创建证据图片目录。
            self.config.evidence_directory.mkdir(parents=True, exist_ok=True)

            # 初始化运行数据库和周期结果数据库。
            check_startup_stop()
            self.database.initialize(check_current_month=True)

            # 数据库初始化完成后再通知宿主发布运行对象。
            if notify_runtime_ready is not None:
                notify_runtime_ready(self)

            # 读取启用机器并逐台建立机器运行对象。
            check_startup_stop()
            self.initialize_machines(
                notify_cycle_progress=notify_cycle_progress,
                notify_camera_state=notify_camera_state,
                notify_ocr_result=notify_ocr_result,
                notify_onsite_phase_closed=notify_onsite_phase_closed,
                notify_machine_status=notify_machine_status,
                notify_machine_warning=notify_machine_warning,
                notify_cycle_finished=notify_cycle_finished,
            )
            check_startup_stop()

            # 记录本次运行加载的启用机器。
            logger.debug(
                "启用机器%s台：%s",
                len(self.machines),
                "、".join(
                    machine.machine_config.machine_name
                    for machine in self.machines.values()
                ),
            )

            # 整理本次监测共用的相机图像参数。
            camera_configuration_details = [
                self.config.camera_pixel_format or "像素格式沿用设备设置",
                "曝光沿用设备设置"
                if self.config.camera_exposure_time_us is None
                else f"曝光{self.config.camera_exposure_time_us:g}μs",
                "增益沿用设备设置"
                if self.config.camera_gain is None
                else f"增益{self.config.camera_gain:g}",
            ]

            # 标记本次监测使用各机器的固定帧率。
            camera_configuration_details.append("帧率按机器固定配置")

            # 记录本次采集的合格帧目标。
            camera_configuration_details.append(f"满{self.config.capture_qualified_frame_count}张合格帧停止")

            # 补充采集超时和单次取帧超时。
            camera_configuration_details.extend([
                f"采集超时{self.config.capture_timeout_ms}ms",
                f"取帧超时{self.config.camera_timeout_ms}ms",
            ])

            # 补充已配置的相机输出线路和频闪参数。
            for parameter_name, parameter_value in (
                ("输出线", self.config.camera_line_selector),
                ("线路模式", self.config.camera_line_mode),
                ("信号源", self.config.camera_line_source),
                ("频闪启用", self.config.camera_strobe_enabled),
            ):
                if parameter_value is not None:
                    camera_configuration_details.append(
                        f"{parameter_name}{parameter_value}"
                    )

            # 统一输出本次生效的公共相机配置。
            logger.debug("相机配置：%s", "，".join(camera_configuration_details))

            # 校验当前启用机器的串口和 DI 通道绑定。
            serial_port = self.validate_io_configuration()

            # 正式识别先校验数字模板，只拍模式直接打开频率摄像头。
            frequency_mode = self.config.frequency_mode
            capture_frequency = frequency_mode != FrequencyMode.DISABLED
            vision = None
            if frequency_mode == FrequencyMode.ENABLED:
                check_startup_stop()
                vision = await run_blocking_operation(
                    FrequencyVision,
                    self.config.template_directory,
                    self.config.minimum_frequency_hz,
                    self.config.maximum_frequency_hz,
                )
            if capture_frequency:
                for machine in self.machines.values():
                    check_startup_stop()
                    await machine.frequency_adapter.open(vision)

            # 标记本次监测进入相机连接阶段。
            check_startup_stop()
            logger.debug("──────── 相机连接 ────────")

            # 加载相机驱动。
            self.camera_sdk = load_mvs_sdk(self.config.mvs_development_directory, self.config.mvs_dll_directory)

            # 收集本次启动中相机连接失败的信息。
            camera_connection_failures = []

            # 逐台机器打开相机并绑定到本机采集器。
            for machine in self.machines.values():
                check_startup_stop()
                machine_config = machine.machine_config

                # 通知界面本机正在连接。
                if notify_camera_state is not None:
                    notify_camera_state(machine_config.machine_id, "连接中", "")

                # 相机完成 ROI、曝光和频闪配置后，预检本机固定帧率。
                sdk_camera = None
                try:
                    sdk_camera = self.camera_sdk.open_camera(
                        machine_config.camera_serial,
                        pixel_format=machine_config.camera_pixel_format,
                        exposure_time_us=machine_config.camera_exposure_time_us,
                        gain=machine_config.camera_gain,
                        line_selector=machine_config.camera_line_selector,
                        line_mode=machine_config.camera_line_mode,
                        line_source=machine_config.camera_line_source,
                        strobe_enabled=machine_config.camera_strobe_enabled,
                        image_region=machine_config.camera_region,
                    )
                    check_startup_stop()
                    sdk_camera.prepare_capture_fps(machine_config.capture_fps)
                except OcrAbortedError:
                    raise
                # 记录单台相机设备连接失败。
                except MvsError as error:
                    # 取消后的连接异常交给启动收尾，已打开的句柄由 SDK 统一关闭。
                    if is_stop_requested():
                        raise
                    # 帧率预检未通过时先释放刚打开的设备。
                    if sdk_camera is not None:
                        try:
                            sdk_camera.close()
                        except MvsError as cleanup_error:
                            logger.exception("帧率预检失败后关闭相机失败，相机序列号：%s", machine_config.camera_serial)
                            if is_stop_requested():
                                self.handle_system_failure(cleanup_error, cleanup_failure=True)
                                raise

                    failure_reason = str(error)
                    logger.error(
                        "相机连接失败 machine_id=%s，相机序列号：%s，原因：%s",
                        machine_config.machine_id,
                        machine_config.camera_serial,
                        summarize_log_reason(error),
                    )
                    if notify_camera_state is not None:
                        notify_camera_state(machine_config.machine_id, "连接失败", failure_reason)

                    # 缓存失败相机的机器身份、序列号、原因和确认时间。
                    camera_connection_failures.append((
                        machine,
                        machine_config.machine_id,
                        machine_config.camera_serial,
                        failure_reason,
                        time.time(),
                    ))

                    # 继续初始化其他相机。
                    continue

                # 未知错误仍交给系统启动失败流程。
                except Exception as error:
                    if not is_stop_requested() and notify_camera_state is not None:
                        notify_camera_state(machine_config.machine_id, "连接失败", str(error))
                    raise

                # 仅将已通过预检的相机交给本机采集器。
                machine.camera.sdk_camera = sdk_camera
                logger.info(
                    "相机连接成功 machine_id=%s，相机序列号：%s",
                    machine_config.machine_id,
                    machine_config.camera_serial,
                )

                # 成功连接时清除上次失败原因。
                if notify_camera_state is not None:
                    notify_camera_state(machine_config.machine_id, "相机已连接", "")

            # 所有相机连接失败时结束本次启动。
            check_startup_stop()
            if all(machine.camera.sdk_camera is None for machine in self.machines.values()):
                error = MvsError("所有启用机器的相机均连接失败")
                for _, machine_id, serial, reason, _ in camera_connection_failures:
                    error.add_note(f"机台号：{machine_id}；相机序列号：{serial}；失败原因：{reason}")
                raise error

            # 部分相机连接成功时，异步保存每台失败相机的机器级异常。
            for machine, machine_id, camera_serial, failure_reason, create_time in camera_connection_failures:
                audit_task = asyncio.create_task(
                    run_blocking_operation(
                        self.database.save_abnormal_event,
                        "相机连接失败",
                        create_time=create_time,
                        machine_id=machine_id,
                        cycle_id=None,
                        detail=f"机台号：{machine_id}；相机序列号：{camera_serial}；失败原因：{failure_reason}",
                    )
                )

                # 登记到本机后台审计，停止时等待保存完成。
                machine.background_audit_tasks.add(audit_task)
                audit_task.add_done_callback(machine.handle_background_audit_finished)

            # 等待全部 OCR Worker 完成模型初始化。
            check_startup_stop()
            logger.debug("──────── OCR 模型初始化 ────────", extra={"log_scope": "OCR"})
            logger.debug("开始初始化OCR Worker进程池", extra={"log_scope": "OCR"})
            await self.text_recognizer.initialize_async()

            # 收到停止请求或已安排资源清理时结束启动。
            check_startup_stop()

            # 标记本次监测进入 IO 初始化阶段。
            logger.debug("──────── IO 初始化与监测就绪 ────────", extra={"log_scope": "IO"})

            # 创建本次监测使用的 Modbus 客户端。
            self.modbus_client = ModbusClient(
                serial_port=serial_port,
                baudrate=self.config.modbus_baudrate,
                parity=self.config.modbus_parity,
                stopbits=self.config.modbus_stopbits,
                bytesize=self.config.modbus_bytesize,
                unit_id=self.config.modbus_unit_id,
                timeout=self.config.modbus_timeout_seconds,
            )

            # 读取覆盖全部启用机器通道的首份 DI 状态。
            input_count = max(machine.machine_config.di_channel for machine in self.machines.values()) + 1
            initial_states = await self.read_initial_inputs(input_count, check_startup_stop)

            # 将已初始化的机器设为等待现场复位。
            for machine in self.machines.values():
                machine.waiting_cycle_reset = True
                machine.initialized = True

            # 将首份 DI 保存为基线，不发送 START 或 CLOSE。
            await self.handle_io_states(initial_states)
            check_startup_stop()

            # 完整启动基线建立后通知 IO 已连接。
            self.io_status = "connected"
            if self.notify_io_status is not None:
                self.notify_io_status(self.io_status)

            # 启动 Modbus DI 监听任务。
            self.worker_tasks.append(asyncio.create_task(
                self.run_worker("Modbus IO监听", self.listen_io)
            ))

            for machine in self.machines.values():
                machine_config = machine.machine_config

                # 启动本机事件处理任务。
                self.worker_tasks.append(asyncio.create_task(self.run_worker(
                    f"{machine_config.machine_name} 事件处理",
                    machine.listen_events,
                )))

                # 启动已打开的频率摄像头的后台取流。
                if capture_frequency:
                    self.frequency_tasks.append(asyncio.create_task(self.run_worker(
                        f"{machine_config.machine_name} 频率监听",
                        machine.frequency_adapter.listen_measurements,
                        allow_completion=True,
                    )))

            # 完成启动并开始接收机器信号。
            self.has_started = True
            self.accepting_signals = True

            # 完成启动后逐台发布机器整体状态。
            for machine in self.machines.values():
                machine.notify_overall_status()

            # 记录本次监测的频率数据来源。
            if capture_frequency:
                logger.info("频率来源：Gates 508C 表屏和 USB 摄像头")

            # 记录 Runtime 已正式启动并开放现场信号入口。
            logger.info("监测系统启动完成，启用%s台机器，IO端口：%s", len(self.machines), serial_port)
        except OcrAbortedError:
            # 主动停止初始化不登记模型故障。
            logger.info("监测启动已取消")
            await self.stop()
        except BaseException as error:
            # 取消后才返回的初始化异常不覆盖已有的系统首因。
            if (
                isinstance(error, Exception) and not self.has_started
                and self.failure is None and is_stop_requested()
            ):
                logger.info("监测启动已取消，初始化步骤结束：%s", summarize_log_reason(error))
                await self.stop()
                return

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

    def validate_io_configuration(self) -> str:
        """在连接设备前验证串口与启用机台的连续 DI 读取范围。

        Args:
            无外部参数。

        Returns:
            本次监测使用的串口名称，通道错误按机台汇总。
        """
        serial_port = validate_modbus_port(self.config.modbus_serial_port)
        channel_owners = {}
        errors = []
        for machine in self.machines.values():
            settings = machine.machine_config
            label = f"机器 {settings.machine_name}（{settings.machine_id}）"
            channel = settings.di_channel
            if channel is None:
                errors.append(f"{label} 未配置 DI 通道，请在机器管理中填写。")
            elif type(channel) is not int or not 0 <= channel <= MAX_DI_CHANNEL:
                errors.append(f"{label} 的 DI 通道必须是 0～{MAX_DI_CHANNEL} 的整数。")
            elif self.config.modbus_input_address + channel > 65535:
                errors.append(f"{label} 的 DI 通道 {channel} 加上起始地址 {self.config.modbus_input_address} 超出 65535。")
            elif channel in channel_owners:
                errors.append(f"{label} 与{channel_owners[channel]} 的 DI 通道 {channel} 重复。")
            else:
                channel_owners[channel] = label
        if errors:
            raise MachineServiceError("\n".join(errors))
        return serial_port

    async def read_initial_inputs(self, input_count: int, check_startup_stop: Callable[[], None]) -> list[bool]:
        """在启动期限内重试，直到读到覆盖所有启用通道的 DI。

        Args:
            input_count: 从起始地址连续读取的通道数。
            check_startup_stop: 检查停止请求或已登记的系统首因。

        Returns:
            首份完整 DI，可直接建立启动基线。
        """
        check_startup_stop()
        deadline_ns = time.monotonic_ns() + round(self.config.io_failure_confirm_ms * 1_000_000)
        poll_seconds = self.config.modbus_poll_interval_ms / 1000
        while True:
            try:
                states = await self.modbus_client.read_discrete_inputs(
                    address=self.config.modbus_input_address, count=input_count,
                )
            except Exception as error:
                # 保留底层堆栈，并优先交还启动期间已登记的首因。
                if self.failure is None:
                    check_startup_stop()
                logger.exception("启动时读取 IO/DI 状态失败")
                if self.failure is not None:
                    raise self.failure
                if isinstance(error, ConnectionError):
                    raise RuntimeError("监测启动失败：无法读取 IO/DI 状态，请检查 Modbus 连接。") from error
                raise

            # 期限只限制发起重试，已发出的完整响应仍可建立基线。
            check_startup_stop()
            if states is not None and len(states) >= input_count:
                return states
            remaining_ns = deadline_ns - time.monotonic_ns()
            if remaining_ns <= 0:
                break

            await asyncio.sleep(min(poll_seconds, remaining_ns / 1_000_000_000))
            check_startup_stop()
            if time.monotonic_ns() >= deadline_ns:
                break

        raise RuntimeError("监测启动失败：无法读取完整 IO/DI 状态，请检查 Modbus 连接。")

    async def listen_io(self) -> None:
        """轮询 DI，确认通信中断并等待串口和各通道分别稳定恢复。

        Returns:
            停止接收信号后退出，串口交给退出流程关闭。
        """
        if self.modbus_client is None:
            raise RuntimeError("Modbus RTU 客户端未初始化。")
        input_count = max(machine.machine_config.di_channel for machine in self.machines.values()) + 1
        confirm_ns = round(self.config.io_failure_confirm_ms * 1_000_000)
        debounce_ns = round(self.config.di_debounce_ms * 1_000_000)
        failure_started_ns = None
        recovery_started_ns = None

        while not self.stopping:
            read_started_ns = time.monotonic_ns()
            states = await self.modbus_client.read_discrete_inputs(
                address=self.config.modbus_input_address, count=input_count,
            )
            if self.stopping or not self.accepting_signals:
                break
            observed_ns = time.monotonic_ns()

            # 无响应与短响应都打断候选和恢复计时，保留最早失败请求的发起时间。
            if states is not None and len(states) < input_count:
                states = None
            if states is None:
                self.io_candidates.clear()
                recovery_started_ns = None
                if failure_started_ns is None:
                    failure_started_ns = read_started_ns

            # 失败及其后首份成功都检查期限，已开始的一段连续成功允许跨线。
            confirm_now = (
                failure_started_ns is not None and recovery_started_ns is None
                and self.io_status != "disconnected" and observed_ns - failure_started_ns >= confirm_ns
            )
            if states is None and (confirm_now or self.io_status == "disconnected"):
                await self.modbus_client.disconnect()
            if confirm_now:
                await self.confirm_io_interruption()

            if states is None:
                interval_ms = (
                    self.config.modbus_reconnect_interval_ms if self.io_status == "disconnected"
                    else self.config.modbus_poll_interval_ms
                )
                await asyncio.sleep(interval_ms / 1000)
                continue

            # 每个通道独立处理本份有效电平，串口恢复不提前放行抖动通道。
            await self.handle_io_states(states, observed_ns=observed_ns)
            if failure_started_ns is not None:
                if recovery_started_ns is None:
                    recovery_started_ns = observed_ns
                if observed_ns - recovery_started_ns >= debounce_ns:
                    failure_started_ns = recovery_started_ns = None
                    if self.io_status == "disconnected":
                        self.io_status = "connected"
                        if self.notify_io_status is not None:
                            self.notify_io_status(self.io_status)
                        logger.info("IO通信已恢复，端口：%s", self.config.modbus_serial_port, extra={"log_scope": "IO"})

            await asyncio.sleep(self.config.modbus_poll_interval_ms / 1000)

    async def confirm_io_interruption(self) -> None:
        """投递本次中断，保留各通道的恢复依据，并在后台汇总实际中止的周期。

        Returns:
            各机中断事件已入队，断线前确认电平和本次回执已保存。
        """
        create_time = time.time()
        logger.warning("IO通信中断，等待稳定恢复，端口：%s", self.config.modbus_serial_port, extra={"log_scope": "IO"})
        self.io_status = "disconnected"
        if self.notify_io_status is not None:
            self.notify_io_status(self.io_status)

        # 先保留旧电平，并把中断排在每台机器的恢复基线之前。
        cycle_receipts = {}
        loop = asyncio.get_running_loop()
        for machine_id, machine in self.machines.items():
            channel = machine.machine_config.di_channel
            receipt = loop.create_future()
            self.io_recovery_channels[channel] = (self.io_previous_states.get(channel), receipt)
            cycle_receipts[machine_id] = receipt
            await self.publish_event(RuntimeEvent(EventType.IO_INTERRUPTED, machine_id, acknowledgement=receipt))
        self.io_previous_states.clear()
        self.io_candidates.clear()
        self.schedule_io_audit(partial(self.save_io_interruption, create_time, cycle_receipts))

    def schedule_io_audit(self, operation: Callable[[], Awaitable[None]]) -> None:
        """通过后台任务保存 IO 异常，写库失败交给系统故障入口。

        Args:
            operation: 等待中止回执并写入异常的任务入口。

        Returns:
            已登记后台任务，关闭数据库前会等待任务结束。
        """
        task = asyncio.create_task(self.run_worker("IO 异常保存", operation, allow_completion=True))
        self.io_audit_tasks.add(task)
        task.add_done_callback(self.io_audit_tasks.discard)

    async def save_io_interruption(
        self,
        create_time: float,
        cycle_id_futures: dict[str, asyncio.Future[str | None]],
    ) -> None:
        """后台保存不关联机器或周期的 IO 通信中断异常。

        Args:
            create_time: 本次通信中断的确认时间，Unix 秒数。
            cycle_id_futures: 各机台的处理回执，结果是实际中止的周期编号。

        Returns:
            返回示例：
                None  # 独立异常已保存，保存失败已交给系统故障入口
        """
        # 收集实际进入中断处理的机台和周期。
        cycle_results = await asyncio.gather(*cycle_id_futures.values(), return_exceptions=True)
        affected_cycle_labels = []
        unconfirmed_machines = []
        for machine_id, result in zip(cycle_id_futures, cycle_results):
            if isinstance(result, BaseException):
                unconfirmed_machines.append(machine_id)
            elif result is not None:
                affected_cycle_labels.append(f"机台 {machine_id}，周期 {result}")

        detail = f"Modbus 串口：{self.config.modbus_serial_port}"
        detail += "；已确认中止周期：" + ("；".join(affected_cycle_labels) if affected_cycle_labels else "无")
        if unconfirmed_machines:
            detail += "；中断回执未确认的机台：" + "、".join(unconfirmed_machines)

        await run_blocking_operation(
            self.database.save_abnormal_event, "IO 通信中断",
            create_time=create_time, event_type=EventType.IO_INTERRUPTED, detail=detail,
        )

    async def save_recovery_warning(
        self, baseline: RuntimeEvent, create_time: float, cycle_receipt: asyncio.Future[str | None],
    ) -> None:
        """确认本次中断未中止该机周期后，单独登记恢复时可能漏采的机台。

        Args:
            baseline: 断线前为低、恢复后稳定为高的单机基线事件。
            create_time: 稳定高电平的确认时间，Unix 秒数。
            cycle_receipt: 本次中断在该机 FIFO 中的实际处理回执。

        Returns:
            仅在回执确认该机没有中止周期时写入一条可能漏采异常。
        """
        # 取消或失败的回执无法证明本机没有中止周期。
        cycle_id, = await asyncio.gather(cycle_receipt, return_exceptions=True)
        if cycle_id is None:
            await run_blocking_operation(
                self.database.save_abnormal_event, "IO 恢复时机台已运行，可能漏采，请核对",
                create_time=create_time, machine_id=baseline.machine_id,
                event_type=baseline.event_type, event_id=baseline.event_id,
            )

    async def handle_io_states(
        self, states: list[bool], *, observed_ns: int | None = None,
    ) -> None:
        """建立 DI 基线，并将稳定达到去抖期限的变化转为启停信号。

        Args:
            states: 覆盖所有启用通道的完整 DI。
            observed_ns: 本份 DI 的单调时钟观察时刻，单位纳秒。

        Returns:
            已确认的现场变化已进入相应机台的 FIFO。
        """
        if observed_ns is None:
            observed_ns = time.monotonic_ns()
        debounce_ns = round(self.config.di_debounce_ms * 1_000_000)
        changed_signals = []
        for machine_id, machine in self.machines.items():
            channel = machine.machine_config.di_channel
            current_state = bool(states[channel])
            confirmed_state = self.io_previous_states.get(channel)

            # 启动基线即时生效，之后只有确认中断才会清除已知电平。
            if confirmed_state is None and channel not in self.io_recovery_channels:
                self.io_previous_states[channel] = current_state
                machine.apply_io_baseline(current_state)
                if current_state:
                    logger.info("等待现场停止复位", extra={"machine_id": machine_id})
                else:
                    logger.debug("IO初始状态正常，通道%s，已关闭", channel, extra={"machine_id": machine_id})
                continue

            # 普通边沿和恢复基线使用同一套按通道去抖。
            if current_state == confirmed_state:
                self.io_candidates.pop(channel, None)
                continue
            candidate = self.io_candidates.get(channel)
            if candidate is None or candidate[0] != current_state:
                self.io_candidates[channel] = (current_state, observed_ns)
                continue
            if observed_ns - candidate[1] < debounce_ns:
                continue

            self.io_previous_states[channel] = current_state
            del self.io_candidates[channel]
            if confirmed_state is None:
                previous_state, receipt = self.io_recovery_channels.pop(channel)
                baseline = RuntimeEvent(EventType.IO_BASELINE_RECEIVED, machine_id, payload=current_state)
                await self.publish_event(baseline)
                if current_state:
                    logger.info("IO通信恢复，等待现场停止复位", extra={"machine_id": machine_id})
                    if previous_state is False:
                        self.schedule_io_audit(partial(self.save_recovery_warning, baseline, time.time(), receipt))
                else:
                    logger.debug("IO通信恢复，通道%s，已关闭", channel, extra={"machine_id": machine_id})
                continue

            # 记录确认后的 DI 变化及待投递信号。
            signal_name = "机器启动信号" if current_state else "机器关闭信号"
            signal_log_step = (
                "IO_START_RECEIVED" if current_state else "IO_CLOSE_RECEIVED"
            )
            timing_logger.debug(
                "DI状态变化，将发送%s machine_id=%s channel=%s "
                "previous=%s current=%s trace=%s observed_at=%s",
                signal_name,
                machine_id,
                channel,
                confirmed_state,
                current_state,
                signal_log_step,
                datetime.now(timezone.utc).isoformat(),
            )
            changed_signals.append((machine_id, channel, current_state))

        # 逐个投递机器信号，单机队列满时隔离该机器并继续处理本批其它机器。
        for machine_id, channel, current_state in changed_signals:
            event_type = EventType.MACHINE_STARTED
            if not current_state:
                event_type = EventType.MACHINE_CLOSED
            await self.enqueue_machine_signal(event_type, machine_id)

    async def enqueue_machine_signal(
        self,
        event_type: EventType,
        machine_id: str,
    ) -> None:
        """将现场启停信号送入机器队列，入队后立即返回。

        Args:
            event_type: 现场 START 或 CLOSE 对应的事件类型。
            machine_id: 接收信号的机器编号。

        Returns:
            返回示例：
                None  # 信号已入队或已隔离，业务由本机 worker 按 FIFO 执行
        """
        # 信号入口关闭时拒绝新的现场信号。
        if not self.accepting_signals:
            raise RuntimeError("监测系统当前未接收信号。")

        # 机器未登记时拒绝本次信号。
        if machine_id not in self.machines:
            raise ValueError(f"未配置机器：{machine_id}")

        # 投递无回执的机器级信号，由 worker 按队列顺序处理当前周期。
        await self.publish_event(RuntimeEvent(event_type, machine_id))

    async def handle_start(self, machine_id: str) -> None:
        """处理某台皮带机启动，不依赖信号来源。

        Args:
            machine_id: 接收启动信号的机器编号。

        Returns:
            返回示例：
                None  # 启动事件已处理完成，不等待采集与识别结果
        """
        await self.send_signal(EventType.MACHINE_STARTED, machine_id)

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
            raise RuntimeError("监测系统当前未接收信号。")

        # 机器未登记时拒绝本次信号。
        if machine_id not in self.machines:
            raise ValueError(f"未配置机器：{machine_id}")

        # 创建本次事件的处理回执。
        acknowledgement = asyncio.get_running_loop().create_future()

        # 将信号和回执送入机器队列，关闭事件携带当前活动周期编号。
        await self.publish_event(
            RuntimeEvent(
                event_type,
                machine_id,
                cycle_id=(
                    self.machines[machine_id].active_cycle_id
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
        """记录事件接收时间，并立即送入对应机器的 FIFO 队列。

        Args:
            event: 待分发的周期事件，包含事件类型、机器编号及相关业务数据。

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

        # 将未知机器的事件保存为异常记录。
        if machine is None:
            create_time = time.time()
            await run_blocking_operation(
                self.database.save_abnormal_event,
                "未知机器",
                create_time=create_time,
                machine_id=event.machine_id,
                cycle_id=event.cycle_id,
                event_type=(
                    event.event_type
                    if isinstance(event.event_type, EventType)
                    else None
                ),
                event_id=event.event_id,
                detail=(
                    f"未知事件类型：{event.event_type}"
                    if not isinstance(event.event_type, EventType)
                    else None
                ),
                traceback_text=event.traceback_text,
            )
            logger.warning("隔离未知机器事件 machine_id=%s", event.machine_id)
            return

        # 队列故障后的事件不再入队，释放载荷并取消处理回执。
        if machine.event_queue_failed:
            machine.discard_event_payload(event)
            if event.acknowledgement is not None:
                event.acknowledgement.cancel()
            return

        # 正式识别保留各结算时刻的画面，只拍模式只保留 CLOSE 画面。
        payload = event.payload
        frequency_mode = self.config.frequency_mode
        if (
            frequency_mode == FrequencyMode.ENABLED and event.event_type in {
                EventType.MACHINE_STARTED,
                EventType.MACHINE_CLOSED,
                EventType.FREQUENCY_BASELINE,
                EventType.FREQUENCY_TAIL_TIMEOUT,
                EventType.IO_INTERRUPTED,
                EventType.SHUTDOWN,
            }
        ) or (frequency_mode == FrequencyMode.CAPTURE_ONLY and event.event_type == EventType.MACHINE_CLOSED):
            payload = machine.frequency_adapter.snapshot()

        # 更新本次路由接收时间。
        event = replace(
            event,
            received_at=datetime.now(timezone.utc).isoformat(),
            received_monotonic=time.monotonic(),
            payload=payload,
        )

        # 立即追加到本机 FIFO 队列，不等待空位或业务执行。
        try:
            machine.enqueue_event(event)
        except asyncio.QueueFull:
            # 取消未入队事件的处理回执。
            if event.acknowledgement is not None:
                event.acknowledgement.cancel()

            # 释放未入队事件的载荷。
            machine.discard_event_payload(event)

            # 立即标记本机队列故障，周期和积压事件由原 worker 收尾。
            machine.event_queue_failed = True
            queue_failure_reason = f"机器事件队列已满 machine_id={event.machine_id}"
            if machine.machine_failure_reason is None:
                machine.machine_failure_reason = queue_failure_reason

            # 通知本机故障状态。
            machine.notify_overall_status()

            # 记录本次队列故障日志。
            logger.error(queue_failure_reason)

            # 通知状态等待方重新检查机器状态。
            self.state_changed.set()

            # 固定本次队列故障的审计时间。
            create_time = time.time()

            # 后台保存本次 QueueFull 及触发事件身份。
            audit_task = asyncio.create_task(
                run_blocking_operation(
                    self.database.save_abnormal_event,
                    "机器事件队列已满",
                    create_time=create_time,
                    machine_id=event.machine_id,
                    cycle_id=event.cycle_id,
                    event_type=(
                        event.event_type
                        if isinstance(event.event_type, EventType)
                        else None
                    ),
                    event_id=event.event_id,
                    detail=f"事件队列容量：{machine.queue.maxsize}",
                    capacity=machine.queue.maxsize,
                    occupied=machine.queue.qsize(),
                    traceback_text=event.traceback_text,
                )
            )

            # 登记后台审计，保存结果由机器现有完成回调处理。
            machine.background_audit_tasks.add(audit_task)
            audit_task.add_done_callback(machine.handle_background_audit_finished)

    async def save_system_failure(self, error: Exception, create_time: float) -> None:
        """后台保存普通系统首因，保存失败时保留原始系统故障。

        Args:
            error: 首次导致监测失败或停止的普通系统异常。
            create_time: 系统确认首次故障时固定的 Unix 时间戳。

        Returns:
            返回示例：
                None  # 首因已保存，或保存错误已登记为附加诊断
        """
        # 将系统首因写入现有异常事件表。
        try:
            await run_blocking_operation(
                self.database.save_abnormal_event,
                str(error),
                create_time=create_time,
                machine_id="",
                cycle_id=None,
                detail="\n".join([f"系统故障；error_type={type(error).__name__}", *getattr(error, "__notes__", [])]),
                traceback_text=format_exception_traceback(error),
            )
        except Exception as audit_error:
            # 将保存失败登记为附加诊断。
            self.cleanup_diagnostics.append(str(audit_error))

            # 审计失败只记录简短原因，避免重复进入系统故障处理并阻塞硬件锁释放。
            logger.error(
                "系统故障异常记录保存失败 error_type=%s，原因：%s",
                type(audit_error).__name__,
                summarize_log_reason(audit_error),
            )

    def stop_all_starts(self) -> None:
        """同步禁止所有机台开新周期，现场 CLOSE 仍可入队。"""
        for machine in self.machines.values():
            machine.stop_accepting_starts()

    def handle_system_failure(self, error: Exception, *, cleanup_failure: bool = False) -> None:
        """登记系统首因和缺失的异常记录，关闭信号入口并安排资源释放。

        Args:
            error: 相机或后台任务抛出的异常。
            cleanup_failure: 异常是否由资源回收步骤直接报告。

        Returns:
            返回示例：
                None  # 首因和审计任务已登记，资源清理任务已安排
        """
        # 首因重复上报时，仅在清理状态首次变化时继续通知。
        if error is self.failure and (not cleanup_failure or self.cleanup_failed):
            return

        if cleanup_failure:
            self.cleanup_failed = True

        # 关闭信号入口，并立即禁止已经排队的 START 开新周期。
        self.accepting_signals = False
        self.stop_all_starts()

        # 保存首次故障，后续错误追加到资源清理记录。
        if self.failure is None:
            self.failure = error

            # 固定首次系统故障的确认时间。
            create_time = time.time()

            # 检查当前故障是否已由机器周期保存。
            cycle_failure_audited = any(
                machine.audited_system_error is error
                for machine in self.machines.values()
            )

            # 普通系统首因在后台保存，OCR 沿用专门审计。
            if not isinstance(error, OcrProcessError) and not cycle_failure_audited:
                self.system_failure_audit_task = asyncio.create_task(
                    self.save_system_failure(error, create_time)
                )

            # 在 OCR 故障日志中记录执行阶段和对应周期。
            if isinstance(error, OcrProcessError):
                operation_name = "OCR识别"
                if error.phase == "initialization":
                    operation_name = "OCR初始化"
                elif error.phase == "idle":
                    operation_name = "OCR进程"
                logger.error(
                    "%s%s machine_id=%s cycle_id=%s error_type=%s，原因：%s",
                    operation_name,
                    "超时" if error.timed_out else "失败",
                    error.machine_id,
                    error.cycle_id,
                    type(error).__name__,
                    summarize_log_reason(error),
                )
            else:
                logger.error("系统发生故障，开始停止 error_type=%s，原因：%s", type(error).__name__, summarize_log_reason(error))
        elif error is not self.failure:
            self.cleanup_diagnostics.append(str(error))

        # 通知界面当前系统故障。
        if self.notify_system_failure is not None:
            try:
                self.notify_system_failure()
            except Exception:
                logger.exception("发布系统故障状态失败")

        # 记录首次 OCR 故障及其对应机器。
        if isinstance(error, OcrProcessError) and self.ocr_failure is None:
            self.ocr_failure = error
            machine = self.machines.get(error.machine_id)

            # 保存发生故障的原周期，后续仍使用该周期记录异常。
            self.ocr_failure_cycle = machine.bind_ocr_failure(error) if machine is not None else None

            # 后台保存 OCR 异常，让设备停止流程继续执行。
            self.ocr_failure_task = asyncio.create_task(self.settle_ocr_failure())

        # 请求停止 OCR。
        self.text_recognizer.request_abort()

        # 唤醒等待状态变化的任务。
        self.state_changed.set()

        # 未创建退出任务时启动一次资源清理。
        if self.shutdown_task is None:
            self.shutdown_task = asyncio.create_task(self._shutdown_system_and_release_resources())

    async def run_worker(self, component: str, run_worker, *, allow_completion: bool = False) -> None:
        """运行后台任务，异常或意外结束时通知应用退出。

        Args:
            component: 任务名称及机器身份。
            run_worker: 持续运行的异步任务入口。
            allow_completion: 是否允许任务自行完成，例如单次审计或设备故障后结束监听。

        Returns:
            返回示例：
                None  # 任务正常结束，或故障已交给主流程
        """
        try:
            # 持续执行任务入口。
            await run_worker()

            # 未停止且没有系统故障时，将后台任务自行结束记为故障。
            if not allow_completion and not self.stopping and self.failure is None:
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

    async def wait_until_idle(self, timeout_seconds: float = 30) -> None:
        """等待全部周期处理结束，收到程序故障时立即抛出异常。

        Args:
            timeout_seconds: 等待周期完成的最长秒数。

        Returns:
            返回示例：
                None  # 全部周期已处理结束；超时或程序故障时抛出异常
        """
        # 记录本次等待的到期时间。
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while True:
            # 清除上一次状态变化通知。
            self.state_changed.clear()

            # 出现程序故障时立即抛出。
            if self.failure is not None:
                raise self.failure

            # 全部周期和后台记录任务结束后停止等待。
            if not any(machine.has_pending_work() for machine in self.machines.values()):
                return

            # 应用退出时停止等待剩余 OCR 任务。
            if self.application_exit_requested.is_set():
                raise asyncio.TimeoutError("应用退出已中止 OCR 排空")

            # 剩余期限不足时按超时抛出。
            remaining_seconds = deadline - asyncio.get_running_loop().time()
            if remaining_seconds <= 0:
                raise asyncio.TimeoutError("周期任务或现场周期尚未全部结束。")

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
                None  # 现有周期处理结束，事件队列已清空
        """
        # 向每台机器发送中断事件并等待处理回执。
        for machine in self.machines.values():
            acknowledgement = asyncio.get_running_loop().create_future()
            await self.publish_event(RuntimeEvent(
                EventType.SHUTDOWN,
                machine.machine_config.machine_id,
                acknowledgement=acknowledgement,
            ))

            # 队列故障取消本机回执时继续收尾，停止任务自身的取消仍向上传递。
            try:
                await acknowledgement
            except asyncio.CancelledError:
                if (
                    asyncio.current_task().cancelling() or not machine.event_queue_failed
                ):
                    raise

        # 等待各机器完成剩余周期。
        await self.wait_until_idle(self.config.shutdown_timeout_ms / 1000)

        # 等待各机器事件队列排空。
        for machine in self.machines.values():
            await machine.wait_until_event_queue_drained()

    async def _shutdown_system_and_release_resources(self) -> None:
        """停止全部周期，释放后台任务、相机和数据库资源。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 周期、任务和相机资源已清理，清理故障保存在 failure 中
        """
        # 确定本次停止原因。
        if self.failure is not None:
            stop_reason = "系统故障"
        elif self.application_exit_requested.is_set():
            stop_reason = "应用退出"
        else:
            stop_reason = "正常停止"

        # 汇总尚未释放的周期数量。
        remaining_cycles = sum(
            len(machine.cycle_contexts) for machine in self.machines.values()
        )

        # 记录停止时是否等待后台周期处理完成。
        wait_for_pending_work = (
            self.failure is None and bool(self.worker_tasks)
            and not self.application_exit_requested.is_set()
        )
        logger.info(
            "监测系统开始停止，停止原因：%s，剩余周期 %s 个，等待后台周期完成：%s",
            stop_reason,
            remaining_cycles,
            wait_for_pending_work,
        )

        # 关闭信号入口并标记进入停止流程。
        self.accepting_signals = False
        self.stopping = True

        # 停止受理每台机器尚未处理的启动事件。
        self.stop_all_starts()

        # 立即通知尚未执行或正在进行的采集停止。
        for machine in self.machines.values():
            capture_task = machine.camera.current_capture
            if capture_task is not None:
                capture_task.stop_requested.set()

        # 无故障且已启动后台任务时，在退出期限内完成周期收尾。
        try:
            if self.failure is None and self.worker_tasks and not self.application_exit_requested.is_set():
                await asyncio.wait_for(self._drain_pending_work(), self.config.shutdown_timeout_ms / 1000)
        # 收尾超时只记录日志，继续释放资源。
        except asyncio.TimeoutError:
            logger.warning("退出等待到期，未完成周期将标记失败并释放资源。")
        # 收尾失败时记录异常并登记故障。
        except Exception as error:
            if error is not self.failure:
                logger.exception("退出周期失败")
            self.handle_system_failure(error)

        # 排空结束后先中止 OCR，避免执行期限与停机期限同时触发。
        self.text_recognizer.request_abort()

        # 停止接收事件并清除队列中的图片引用。
        self.releasing_resources = True
        for machine in self.machines.values():
            # 取消剩余周期的排队初筛，当前单帧处理继续收尾。
            for cycle_context in machine.cycle_contexts.values():
                if cycle_context.frame_screening is not None:
                    cycle_context.frame_screening.cancel()
            machine.discard_pending_events()

        # 先终止 OCR 并解除通信等待，再等待机器级任务收尾。
        try:
            await self.text_recognizer.close_async()
        except Exception as error:
            logger.exception("OCR 资源回收失败")
            self.text_recognizer.detach_failed_operation(error)
            self.handle_system_failure(error, cleanup_failure=True)

        # 取消事件处理、频率读取和 IO 监听任务。
        for task in (*self.worker_tasks, *self.frequency_tasks):
            task.cancel()

        # 等待读帧任务退出，保留已有的收尾截图。
        await asyncio.gather(*self.frequency_tasks, return_exceptions=True)
        self.frequency_tasks.clear()

        # 断开 Modbus 串口，不等待周期和异常记录写入。
        if self.modbus_client is not None:
            try:
                await self.modbus_client.disconnect()
            except Exception as error:
                logger.exception("关闭 Modbus 客户端失败")
                self.handle_system_failure(error, cleanup_failure=True)

        # 根据停止原因设置未完成周期的失败提示。
        if self.failure is not None:
            shutdown_reason = "程序运行失败"
        elif self.application_exit_requested.is_set():
            shutdown_reason = "应用退出，OCR 已中止"
        else:
            shutdown_reason = "程序退出超时"

        # 并行执行各机器的资源清理流程。
        release_results = await asyncio.gather(*(
            machine.release_resources(shutdown_reason) for machine in self.machines.values()
        ), return_exceptions=True)

        # 逐条登记机器资源释放过程中的异常。
        for result in release_results:
            if isinstance(result, Exception):
                self.handle_system_failure(result, cleanup_failure=True)

        # 关闭各台频率摄像头并回收采集线程。
        if self.config.frequency_mode != FrequencyMode.DISABLED:
            frequency_results = await asyncio.gather(
                *(machine.frequency_adapter.close() for machine in self.machines.values()),
                return_exceptions=True,
            )
            for result in frequency_results:
                if isinstance(result, Exception):
                    self.handle_system_failure(result, cleanup_failure=True)

        # 等待采集线程全部退出并关闭专用线程池。
        if self.capture_executor is not None:
            try:
                await run_blocking_operation(self.capture_executor.shutdown, wait=True)
            except Exception as error:
                logger.exception("关闭采集线程池失败")
                self.handle_system_failure(error, cleanup_failure=True)
            else:
                self.capture_executor = None

        # 关闭周期调试报告写入器，收尾异常不标记清理失败。
        if self.cycle_debug_writer is not None:
            try:
                await run_blocking_operation(self.cycle_debug_writer.close)
            except Exception as error:
                logger.warning("关闭周期调试报告写入器失败：%s", error)
            self.cycle_debug_writer = None

        # 等待监听任务退出，包括其中尚未完成的异常记录写入。
        await asyncio.gather(*self.worker_tasks, return_exceptions=True)
        self.worker_tasks.clear()

        # 等待 IO 中断及单机恢复异常保存完成后再关闭数据库。
        await asyncio.gather(*self.io_audit_tasks)
        self.io_recovery_channels.clear()

        # 等待 OCR 异常保存完成，避免提前关闭数据库。
        if self.ocr_failure_task is not None:
            try:
                await self.ocr_failure_task
            except Exception as error:
                logger.exception("OCR 故障审计或源周期清理失败")
                self.handle_system_failure(error)

        # 清空不再处理的事件，释放事件携带的图片引用。
        for machine in self.machines.values():
            machine.discard_pending_events()

        # 等待普通系统首因保存完成后再关闭共享 SDK。
        if self.system_failure_audit_task is not None:
            await self.system_failure_audit_task

        # 关闭相机驱动与共享 SDK。
        try:
            if self.camera_sdk is not None:
                await run_blocking_operation(self.camera_sdk.close)
        except Exception as error:
            # 记录关闭相机驱动失败并登记故障。
            logger.exception("关闭相机驱动失败")
            self.handle_system_failure(error, cleanup_failure=True)
        finally:
            # 等待 SDK 关闭阶段的首次故障完成审计。
            if self.system_failure_audit_task is not None:
                await self.system_failure_audit_task

            # 关闭本地记录库。
            try:
                self.database.close()
            except Exception as error:
                # 记录关闭记录库失败并登记故障。
                logger.exception("关闭本地记录库失败")
                self.handle_system_failure(error, cleanup_failure=True)

                # 等待数据库关闭时首次出现的系统故障完成审计。
                if self.system_failure_audit_task is not None:
                    await self.system_failure_audit_task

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
