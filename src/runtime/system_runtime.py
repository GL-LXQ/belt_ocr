"""组织多机周期的初始化、信号入口、结果等待和资源释放。"""

import asyncio
import logging
import time
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from src.runtime.hardware_lock import HardwareOwnershipLock
from datetime import datetime, timezone

from src.logging_config import format_exception_traceback, summarize_log_reason
from src.camera.camera import Camera
from src.camera.hikrobot_sdk import load_mvs_sdk
from src.exceptions import MvsError, OcrAbortedError, OcrProcessError
from src.config_util import AppConfig, MachineConfig, validate_io_configuration
from src.repo.machine_repo import MachineRepo
from src.frequency_adapter import FrequencyAdapter
from src.frame_screening import FrameMemoryBudget, FrameScreeningWorker
from src.runtime.machine_runtime import MachineRuntime
from src.enums import EventType, ProgressStage, ProgressStatus
from src.models import Cycle, RuntimeEvent
from src.async_utils import run_blocking_operation
from src.text_recognizer import TextRecognizer
from src.database import Database
from src.modbus_client import ModbusClient


logger = logging.getLogger(__name__)
timing_logger = logging.getLogger("cycle.timing")


@dataclass
class OcrInterruption:
    """保存一次全部 Worker 不可用期间的跳过数量和记录状态。"""

    create_time: float  # 全部 Worker 不可用的确认时间
    skipped_cycles: dict[str, int]  # 各机器跳过的周期数量
    changed: asyncio.Event = field(default_factory=asyncio.Event)  # 唤醒后台保存
    finished: bool = False  # 已恢复或监测已停止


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

        # 创建数据库和共享 OCR 处理器。
        self.database = Database(config)
        # 统一 OCR 和公共运行配置使用的目录。
        configuration_directory = (configuration_directory or Path(__file__).resolve().parents[2] / "config").resolve()
        self.text_recognizer = TextRecognizer(configuration_directory)

        # 为所有机器和未回收周期共用原图与初筛ROI内存预算。
        self.frame_screening_memory_budget = FrameMemoryBudget(
            config.frame_screening_memory_limit_mib * 1024 * 1024
        )

        # 登记机器运行对象与后台任务列表。
        self.machines: dict[str, MachineRuntime] = {}
        self.worker_tasks: list[asyncio.Task[None]] = []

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
        self.worker_failure_tasks = set()
        self.ocr_paused = False
        self.cleanup_diagnostics: list[str] = []

        # 保存当前 OCR 中断及等待现场关闭的跳过周期。
        self.ocr_interruption: OcrInterruption | None = None
        self.ocr_interruption_tasks: set[asyncio.Task[None]] = set()
        self.ocr_skipped_machine_ids: set[str] = set()

        # 登记 Modbus 客户端空位，客户端在启动校验通过后创建。
        self.modbus_client: ModbusClient | None = None

        # 初始化各 DI 通道的已确认状态和候选计时。
        self.io_previous_states: dict[int, bool] = {}
        self.io_candidate_states: dict[int, bool] = {}
        self.io_candidate_since: dict[int, float] = {}

        # 保存当前 IO 状态及其通知入口。
        self.io_status: str | None = None
        self.notify_io_status: Callable[[str], None] | None = None

        # 登记系统级 IO 中断异常的后台保存任务。
        self.io_interruption_tasks: set[asyncio.Task[None]] = set()

    def request_stop(self, application_exit: bool = False) -> None:
        """跨线程请求停止监测，初始化或应用退出时立即中止 OCR。

        Args:
            application_exit: 是否退出整个应用并跳过 OCR 排空。

        Returns:
            None  # 已设置停止标志，异步通知由运行线程处理
        """
        self.stop_requested.set()
        self.text_recognizer.stop_recovery()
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
                loop.call_soon_threadsafe(self.handle_worker_failure, error)
            except RuntimeError:
                # 运行线程已退出时记录迟到的 OCR 故障。
                logger.error("运行循环已结束，收到OCR故障，原因：%s", summarize_log_reason(error))

    def handle_worker_failure(self, error: OcrProcessError) -> None:
        """启动阶段保留系统故障，运行阶段只结束异常所属周期。"""
        if not self.has_started:
            self.handle_system_failure(error)
            return
        if error.cycle_id is None:
            return

        # 停止期间仍处理原周期故障，忽略重复通知和已结束周期。
        machine = self.machines.get(error.machine_id)
        if machine is None:
            return
        cycle_context = machine.cycle_contexts.get(error.cycle_id)
        if cycle_context is None or cycle_context.ocr_failure is not None:
            return
        cycle = machine.bind_ocr_failure(error)
        if cycle is None:
            return

        # 复用周期失败保存流程，不再额外写入 Worker 异常。
        failure_task = asyncio.create_task(
            machine.handle_cycle_failure(cycle, str(error))
        )
        self.worker_failure_tasks.add(failure_task)
        failure_task.add_done_callback(self.handle_worker_failure_finished)

    def handle_worker_failure_finished(self, task: asyncio.Task) -> None:
        """移除已结束的周期收尾任务，并上报收尾本身的异常。"""
        self.worker_failure_tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            self.handle_system_failure(task.exception())

    def update_ocr_availability(self, healthy_worker_count: int) -> None:
        """根据健康 Worker 数量暂停或恢复新周期，继续接收现场关闭。"""
        if self.stopping or self.stop_requested.is_set() or self.failure is not None:
            return

        # 重新检查旧进程清理结束后仍保留的周期资源。
        for machine in self.machines.values():
            for cycle_id in tuple(machine.cycle_contexts):
                machine.release_finished_cycle(cycle_id)
        paused = healthy_worker_count == 0
        if self.ocr_paused == paused:
            return

        # 单独设置 OCR 暂停状态，不关闭 IO 监听和事件入口。
        self.ocr_paused = paused
        for machine in self.machines.values():
            machine.ocr_paused = paused
        if paused:
            # 每次全部不可用时新建一条记录，后续只更新跳过数量。
            interruption = OcrInterruption(
                time.time(),
                {machine_id: 0 for machine_id in self.machines},
            )
            self.ocr_interruption = interruption
            interruption.changed.set()
            audit_task = asyncio.create_task(self.save_ocr_interruption(interruption))
            self.ocr_interruption_tasks.add(audit_task)
            audit_task.add_done_callback(self.ocr_interruption_tasks.discard)
            logger.warning("OCR 不可用，监测已暂停，等待本次重建或人工处理")
        else:
            # 结束本次累计，保留尚未收到 CLOSE 的机器复位状态。
            self.ocr_interruption.finished = True
            self.ocr_interruption.changed.set()
            self.ocr_interruption = None
            logger.info("OCR 已恢复，继续接收新周期，健康 Worker 数量：%s", healthy_worker_count)
        self.state_changed.set()

    async def save_ocr_interruption(self, interruption: OcrInterruption) -> None:
        """串行保存一次 OCR 中断及各机器跳过的周期数量。

        Args:
            interruption: 本次中断的确认时间、跳过数量和结束状态。

        Returns:
            None: 中断结束后的最终数量已保存，写入失败交给系统故障入口。
        """
        abnormal_event_id = None
        saved_counts = None
        try:
            while True:
                # 取得本次待保存数量，写入期间的新变化留待下一轮处理。
                await interruption.changed.wait()
                interruption.changed.clear()
                skipped_counts = interruption.skipped_cycles.copy()
                detail = "跳过周期数：" + "；".join(
                    f"机器 {machine_id}：{count}"
                    for machine_id, count in skipped_counts.items()
                )

                # 首次新建异常，后续更新同一条记录并保留人工处理状态。
                if abnormal_event_id is None:
                    abnormal_event_id = await run_blocking_operation(
                        self.database.save_abnormal_event,
                        "全部 OCR Worker 不可用，暂停期间跳过采集",
                        create_time=interruption.create_time,
                        detail=detail,
                    )
                elif skipped_counts != saved_counts:
                    await run_blocking_operation(
                        self.database.update_abnormal_event_details,
                        abnormal_event_id,
                        detail,
                    )
                saved_counts = skipped_counts

                # 恢复或停止后，等待最后一批数量写入完成再退出。
                if interruption.finished and not interruption.changed.is_set():
                    return
        except Exception as error:
            logger.exception("保存 OCR 中断及跳过周期数量失败")
            self.handle_system_failure(error)

    async def save_worker_failure(self, worker_index, stage, error):
        """为 Worker 的进程故障或单次重建失败保存一条告警。

        Args:
            worker_index: Worker 在进程池中的位置。
            stage: 进程故障或重建失败。
            error: 该阶段的实际异常。

        Returns:
            None  # 告警已保存，保存失败交给系统故障入口
        """
        reason = f"OCR Worker {worker_index + 1} {stage}"
        traceback_text = (
            getattr(error, "traceback_text", None) or format_exception_traceback(error)
        )
        try:
            # 记录 Worker 身份和真实错误，不创建虚假的周期关联。
            await run_blocking_operation(
                self.database.save_abnormal_event,
                reason,
                detail=str(error),
                traceback_text=traceback_text,
            )
        except Exception as audit_error:
            self.handle_system_failure(audit_error)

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
            notify_machine_warning: 可选机器积压提示，接收机器编号和说明。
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

        # 按启用机器数量创建本次监测共用的采集线程池。
        self.capture_executor = ThreadPoolExecutor(
            max_workers=len(enabled_machines),
            thread_name_prefix="camera-capture",
        )

        # 为每台启用机器创建周期所需的对象。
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
                camera_frame_rate_fps=self.config.camera_frame_rate_fps,
            )

            # 建立本机采集器，接入事件入口与系统故障回调。
            camera = Camera(
                machine_config.machine_id,
                machine_config.machine_name,
                self.config.capture_window_ms,
                self.config.capture_start_delay_ms,
                self.config.camera_timeout_ms,
                self.publish_event,
                self.handle_system_failure,
                self.capture_executor,
                capture_stop_mode=self.config.capture_stop_mode,
                capture_target_frame_count=self.config.capture_target_frame_count,
                capture_timeout_ms=self.config.capture_timeout_ms,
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
    ) -> None:
        """初始化本次运行的机器状态和存储，启动监听与处理任务。

        Args:
            notify_camera_state: 可选连接通知函数，接收机器编号、连接状态和失败原因；
                API 宿主将通知转换为状态快照，无界面时传 None。
            notify_cycle_progress: 可选进度通知函数，接收机器编号、周期编号、处理阶段和阶段状态。
            notify_ocr_result: 可选文字通知函数，接收机器编号、周期编号、正式识别文字。
            notify_onsite_phase_closed: 可选进入现场关闭处理的通知函数，接收机器编号和周期编号。
            notify_machine_warning: 可选机器积压提示，接收机器编号和说明。
            notify_cycle_finished: 可选周期结束通知，接收资源已释放的 Cycle 业务对象。
            notify_system_failure: 可选系统故障通知，在首次故障或资源清理错误更新后调用。
            notify_io_status: 可选 IO 通信状态通知，接收 connected 或 disconnected。
            notify_runtime_ready: 可选运行对象就绪通知，接收已完成数据库初始化的 SystemRuntime。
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

        # 保存本次运行的事件循环和故障回调。
        self.notify_system_failure = notify_system_failure
        self.notify_io_status = notify_io_status
        self.start_requested = True
        self.runtime_loop = asyncio.get_running_loop()
        self.text_recognizer.set_failure_handler(self.post_ocr_failure)
        self.text_recognizer.set_recovery_handlers(
            self.update_ocr_availability, self.save_worker_failure
        )

        # 获取设备锁，禁止其他进程同时连接现场设备。
        self.hardware_lock.acquire()

        # 记录监测系统开始启动。
        logger.info("监测系统开始启动")
        try:
            # 创建证据图片目录。
            self.config.evidence_directory.mkdir(parents=True, exist_ok=True)

            # 初始化运行数据库和周期结果数据库。
            self.database.initialize()

            # 数据库初始化完成后再通知宿主发布运行对象。
            if notify_runtime_ready is not None:
                notify_runtime_ready(self)

            # 读取启用机器并逐台建立机器运行对象。
            self.initialize_machines(
                notify_cycle_progress=notify_cycle_progress,
                notify_camera_state=notify_camera_state,
                notify_ocr_result=notify_ocr_result,
                notify_onsite_phase_closed=notify_onsite_phase_closed,
                notify_machine_status=notify_machine_status,
                notify_machine_warning=notify_machine_warning,
                notify_cycle_finished=notify_cycle_finished,
            )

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

            # 只记录参与本次采集控制的帧率和停止参数。
            camera_configuration_details.append(
                f"帧率限制{self.config.camera_frame_rate_fps:g}FPS"
                if self.config.camera_frame_rate_enabled
                else "帧率限制关闭"
            )
            camera_configuration_details.append(
                f"时间模式{self.config.capture_window_ms}ms"
                if self.config.capture_stop_mode == "duration"
                else f"帧数模式目标{self.config.capture_target_frame_count}帧"
            )

            # 补充采集超时、启动延迟和单次取帧超时。
            camera_configuration_details.extend([
                f"采集超时{self.config.capture_timeout_ms}ms",
                f"启动延迟{self.config.capture_start_delay_ms}ms",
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
            self.validate_io_configuration()

            # 串口名称缺失时拒绝启动。
            serial_port = self.config.modbus_serial_port
            if serial_port is None:
                raise ValueError("未配置 Modbus RTU 串口。")

            # 标记本次监测进入相机连接阶段。
            logger.debug("──────── 相机连接 ────────")

            # 加载相机驱动。
            self.camera_sdk = load_mvs_sdk(self.config.mvs_development_directory, self.config.mvs_dll_directory)

            # 收集本次启动中相机连接失败的信息。
            camera_connection_failures = []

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
                        frame_rate_fps=machine_config.camera_frame_rate_fps,
                    )
                # 记录单台相机设备连接失败。
                except MvsError as error:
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
                    if notify_camera_state is not None:
                        notify_camera_state(machine_config.machine_id, "连接失败", str(error))
                    raise

                # 记录本机相机连接成功。
                logger.info(
                    "相机连接成功 machine_id=%s，相机序列号：%s",
                    machine_config.machine_id,
                    machine_config.camera_serial,
                )

                # 打开成功时通知界面相机已连接。
                if notify_camera_state is not None:
                    notify_camera_state(machine_config.machine_id, "相机已连接", "IO、频率仪尚未接入")

            # 所有相机连接失败时结束本次启动。
            if all(machine.camera.sdk_camera is None for machine in self.machines.values()):
                raise MvsError("所有启用机器的相机均连接失败")

            # 部分相机连接成功时，异步保存每台失败相机的机器级异常。
            for machine, machine_id, camera_serial, failure_reason, create_time in camera_connection_failures:
                audit_task = asyncio.create_task(
                    run_blocking_operation(
                        self.database.save_abnormal_event,
                        "相机连接失败",
                        create_time=create_time,
                        machine_id=machine_id,
                        cycle_id=None,
                        detail=f"相机序列号：{camera_serial}；失败原因：{failure_reason}",
                    )
                )

                # 登记到本机后台审计，停止时等待保存完成。
                machine.background_audit_tasks.add(audit_task)
                audit_task.add_done_callback(machine.handle_background_audit_finished)

            # 等待全部 OCR Worker 完成模型初始化。
            logger.debug("──────── OCR 模型初始化 ────────", extra={"log_scope": "OCR"})
            logger.debug("开始初始化OCR Worker进程池", extra={"log_scope": "OCR"})
            await self.text_recognizer.initialize_async()

            # 初始化期间发生系统故障时抛出原始异常。
            if self.failure is not None:
                raise self.failure

            # 收到停止请求或已安排资源清理时结束启动。
            if self.stop_requested.is_set() or self.shutdown_task is not None:
                raise OcrAbortedError("监测启动已取消")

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
            input_count = max(
                self.config.io_machine_channels[machine_id]
                for machine_id in self.machines
            ) + 1
            try:
                initial_states = await self.modbus_client.read_discrete_inputs(
                    address=self.config.modbus_input_address,
                    count=input_count,
                )
            except Exception as error:
                # 记录底层读取异常。
                logger.exception("启动时读取 IO/DI 状态失败")

                # 已有系统故障时抛出原始异常。
                if self.failure is not None:
                    raise self.failure

                # 向上层返回明确的启动失败原因。
                raise RuntimeError("监测启动失败：无法读取 IO/DI 状态，请检查 Modbus 连接。") from error

            # 首次读取期间发生系统故障时抛出原始异常。
            if self.failure is not None:
                raise self.failure

            # 收到停止请求或已安排资源清理时结束启动。
            if self.stop_requested.is_set() or self.shutdown_task is not None:
                raise OcrAbortedError("监测启动已取消")

            # 未读到完整 DI 状态时拒绝本次启动。
            if initial_states is None or len(initial_states) < input_count:
                raise RuntimeError("监测启动失败：无法读取完整 IO/DI 状态，请检查 Modbus 连接。")

            # 将已初始化的机器设为等待现场复位。
            for machine in self.machines.values():
                machine.waiting_cycle_reset = True
                machine.initialized = True

            # 将首份 DI 保存为基线，不发送 START 或 CLOSE。
            await self.handle_io_states(initial_states)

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

                # 启动本机频率监听任务。
                self.worker_tasks.append(asyncio.create_task(self.run_worker(
                    f"{machine_config.machine_name} 频率监听",
                    machine.frequency_adapter.listen_measurements,
                )))

            # 完成启动并开始接收机器信号。
            self.has_started = True
            self.accepting_signals = True

            # 完成启动后逐台发布机器整体状态。
            for machine in self.machines.values():
                machine.notify_overall_status()

            # 统一记录本次监测的频率数据来源。
            logger.info("频率来源：模拟读数，未接入真实频率仪")

            # 记录 Runtime 已正式启动并开放现场信号入口。
            logger.info("监测系统启动完成，启用%s台机器，IO端口：%s", len(self.machines), serial_port)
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
        validate_io_configuration(self.config, set(self.machines))

    async def listen_io(self) -> None:
        """持续读取 DI 状态，连续失败达到确认期限后发送通信中断。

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

        # 保存连续读取失败的起始时间和中断通知状态。
        failure_started_monotonic = None
        failure_confirm_seconds = self.config.io_failure_confirm_ms / 1000
        io_failure_reported = False
        while not self.stopping:
            # 记录本轮 DI 读取的开始时间。
            read_started_monotonic = time.monotonic()

            # 读取全部启用机器覆盖范围内的 DI 状态。
            states = await self.modbus_client.read_discrete_inputs(
                address=self.config.modbus_input_address,
                count=input_count,
            )

            # 停止流程开始或信号入口关闭时结束监听。
            if self.stopping or not self.accepting_signals:
                break

            # 未读到完整 DI 时开始或继续通信失败计时。
            if states is None or len(states) < input_count:
                if not io_failure_reported:
                    current_monotonic = time.monotonic()
                    if failure_started_monotonic is None:
                        failure_started_monotonic = read_started_monotonic
                        logger.debug("IO读取暂时失败，等待下一次有效状态")

                    # 未达到中断确认期限时继续按正常轮询间隔读取。
                    failure_elapsed_seconds = (
                        current_monotonic - failure_started_monotonic
                    )
                    if failure_elapsed_seconds < failure_confirm_seconds:
                        await asyncio.sleep(self.config.modbus_poll_interval_ms / 1000)
                        continue

                    # 连续失败达到确认期限时只报告一次通信中断。
                    logger.warning(
                        "IO通信中断，等待自动重连，未结束周期将中断，端口：%s",
                        self.config.modbus_serial_port,
                        extra={"log_scope": "IO"},
                    )
                    io_failure_reported = True

                    # 固定本次中断的确认时间。
                    create_time = time.time()

                    # 确认中断后通知当前 IO 正在重连。
                    self.io_status = "disconnected"
                    if self.notify_io_status is not None:
                        self.notify_io_status(self.io_status)

                    # 按确认时间保存一次独立的 IO 中断异常。
                    interruption_task = asyncio.create_task(
                        self.save_io_interruption(create_time)
                    )

                    # 登记后台保存任务，完成后移除引用。
                    self.io_interruption_tasks.add(interruption_task)
                    interruption_task.add_done_callback(
                        self.io_interruption_tasks.discard
                    )

                    # 清空旧 DI 状态，恢复后的首份有效数据重新建立基线。
                    self.io_previous_states.clear()

                    # 每次断线向各机投递一次中断，由 worker 按 FIFO 确定当前周期。
                    for machine_id in self.machines:
                        await self.publish_event(RuntimeEvent(
                            EventType.IO_INTERRUPTED,
                            machine_id,
                        ))

                # 确认中断后按重连间隔等待下一轮读取。
                await asyncio.sleep(self.config.modbus_reconnect_interval_ms / 1000)
                continue

            # 收到完整 DI 数据后清除连续失败计时。
            recovery_baseline = io_failure_reported
            if failure_started_monotonic is not None:
                logger.info(
                    "IO通信已恢复，端口：%s",
                    self.config.modbus_serial_port,
                    extra={"log_scope": "IO"},
                )
            failure_started_monotonic = None
            io_failure_reported = False

            # 处理有效状态后按正常轮询间隔等待。
            await self.handle_io_states(states, recovery_baseline=recovery_baseline)

            # 恢复基线建立后通知 IO 已恢复连接。
            if recovery_baseline:
                self.io_status = "connected"
                if self.notify_io_status is not None:
                    self.notify_io_status(self.io_status)

            await asyncio.sleep(self.config.modbus_poll_interval_ms / 1000)

    async def save_io_interruption(self, create_time: float) -> None:
        """后台保存不关联机器或周期的 IO 通信中断异常。

        Args:
            create_time: 本次通信中断的确认时间，Unix 秒数。

        Returns:
            返回示例：
                None  # 独立异常已保存，保存失败已交给系统故障入口
        """
        # 将独立 IO 中断写入现有异常事件表。
        try:
            await run_blocking_operation(
                self.database.save_abnormal_event,
                "IO 通信中断",
                create_time=create_time,
                event_type=EventType.IO_INTERRUPTED,
                detail=f"Modbus 串口：{self.config.modbus_serial_port}，正在重连",
            )
        except Exception as error:
            # 将异常记录保存失败交给现有系统故障入口。
            logger.exception("保存 IO 中断异常失败", extra={"log_scope": "IO"})
            self.handle_system_failure(error)

    async def handle_io_states(
        self,
        states: list[bool],
        *,
        recovery_baseline: bool = False,
    ) -> None:
        """建立 DI 基线，并将稳定达到去抖期限的变化转为启停信号。

        Args:
            states: 从 Modbus 起始地址返回的零基 DI 状态列表。
            recovery_baseline: 是否将通信恢复后的首份状态按机器 FIFO 投递。

        Returns:
            返回示例：
                None  # 基线或候选已更新，确认后的变化已交给机器入口
        """
        # 获取本次读取所需的 DI 通道数量。
        input_count = max(
            self.config.io_machine_channels[machine_id] for machine_id in self.machines
        ) + 1

        # 状态数量不足时放弃整次读取结果。
        if len(states) < input_count:
            logger.debug(
                "IO响应数量不足，已忽略本次读取，需要 %s 个，实际 %s 个",
                input_count,
                len(states),
            )
            return

        # 恢复首读清除所有候选状态和计时。
        if recovery_baseline:
            self.io_candidate_states.clear()
            self.io_candidate_since.clear()

        # 固定本份有效 DI 的观察时间和去抖期限。
        current_monotonic = time.monotonic()
        debounce_seconds = self.config.di_debounce_ms / 1000

        # 收集同一份 DI 中已稳定确认变化的机器信号。
        changed_signals = []
        for machine_id, machine in self.machines.items():
            channel = self.config.io_machine_channels[machine_id]
            current_state = bool(states[channel])
            confirmed_state = self.io_previous_states.get(channel)

            # 首次或恢复首读直接重建该通道的基线。
            if confirmed_state is None or recovery_baseline:
                self.io_previous_states[channel] = current_state
                self.io_candidate_states.pop(channel, None)
                self.io_candidate_since.pop(channel, None)

                # 恢复基线通过原机器 FIFO 投递。
                if recovery_baseline:
                    await self.publish_event(RuntimeEvent(
                        EventType.IO_BASELINE_RECEIVED,
                        machine_id,
                        payload=current_state,
                    ))
                else:
                    # 启动首读直接初始化机器复位标志。
                    machine.apply_io_baseline(current_state)

                # 记录需要现场操作的初始状态。
                if current_state:
                    logger.info(
                        "IO通信恢复，等待现场停止复位" if recovery_baseline else "等待现场停止复位",
                        extra={"machine_id": machine_id},
                    )
                else:
                    logger.debug(
                        "IO通信恢复，通道%s，已关闭" if recovery_baseline else "IO初始状态正常，通道%s，已关闭",
                        channel,
                        extra={"machine_id": machine_id},
                    )
                continue

            # 电平回到已确认状态时取消该通道的候选变化。
            if current_state == confirmed_state:
                self.io_candidate_states.pop(channel, None)
                self.io_candidate_since.pop(channel, None)
                continue

            # 首次发现新电平时建立候选并开始计时。
            if self.io_candidate_states.get(channel) != current_state:
                self.io_candidate_states[channel] = current_state
                self.io_candidate_since[channel] = current_monotonic
                continue

            # 候选电平未达到稳定期限时继续等待有效读取。
            candidate_since = self.io_candidate_since[channel]
            if current_monotonic - candidate_since < debounce_seconds:
                continue

            # 确认稳定变化并清除该通道的候选计时。
            self.io_previous_states[channel] = current_state
            self.io_candidate_states.pop(channel, None)
            self.io_candidate_since.pop(channel, None)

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

        # 更新本次路由接收时间。
        event = replace(
            event,
            received_at=datetime.now(timezone.utc).isoformat(),
            received_monotonic=time.monotonic(),
        )

        # 在入口固定 START 是否跳过，同一轮重复 START 只累计一次。
        if event.event_type == EventType.MACHINE_STARTED:
            event = replace(event, ocr_paused_at_receipt=self.ocr_paused)
            if self.ocr_paused and not self.stopping:
                if event.machine_id not in self.ocr_skipped_machine_ids:
                    self.ocr_skipped_machine_ids.add(event.machine_id)
                    self.ocr_interruption.skipped_cycles[event.machine_id] += 1
                    self.ocr_interruption.changed.set()

        # 现场关闭后允许累计下一轮，IO 恢复时的关闭电平同样复位。
        if event.event_type == EventType.MACHINE_CLOSED or (
            event.event_type == EventType.IO_BASELINE_RECEIVED and not event.payload
        ):
            self.ocr_skipped_machine_ids.discard(event.machine_id)

        # 立即追加到本机 FIFO 队列，不等待空位或业务执行。
        try:
            machine.queue.put_nowait(event)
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
                detail=f"系统故障；error_type={type(error).__name__}",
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

    def handle_system_failure(self, error: Exception) -> None:
        """登记系统首因和缺失的异常记录，关闭信号入口并安排资源释放。

        Args:
            error: 相机或后台任务抛出的异常。

        Returns:
            返回示例：
                None  # 首因和审计任务已登记，资源清理任务已安排
        """
        # 忽略重复上报的原始故障，避免将其记为资源清理失败。
        if error is self.failure:
            return

        # 停止接收新的机器信号。
        self.accepting_signals = False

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
        else:
            self.cleanup_diagnostics.append(str(error))

        # 资源释放期间的新异常保留清理失败状态。
        if self.releasing_resources:
            self.cleanup_failed = True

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
        self.text_recognizer.stop_recovery()

        # 停止受理每台机器尚未处理的启动事件。
        for machine in self.machines.values():
            machine.accepting_starts = False

        # 立即取消延迟拍照或通知在途采集停止。
        for machine in self.machines.values():
            capture_task = machine.camera.current_capture
            if capture_task is not None:
                capture_task.stop_requested.set()
                capture_task.stop_notified.set()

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
            self.cleanup_failed = True
            self.text_recognizer.detach_failed_operation(error)
            self.handle_system_failure(error)

        # 取消事件处理、频率读取和 IO 监听任务。
        for task in self.worker_tasks:
            task.cancel()

        # 断开 Modbus 串口，不等待周期和异常记录写入。
        if self.modbus_client is not None:
            try:
                await self.modbus_client.disconnect()
            except Exception as error:
                logger.exception("关闭 Modbus 客户端失败")
                self.handle_system_failure(error)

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
                self.cleanup_failed = True
                self.handle_system_failure(result)

        # 等待采集线程全部退出并关闭专用线程池。
        if self.capture_executor is not None:
            await run_blocking_operation(self.capture_executor.shutdown, wait=True)
            self.capture_executor = None

        # 等待监听任务退出，包括其中尚未完成的异常记录写入。
        await asyncio.gather(*self.worker_tasks, return_exceptions=True)
        self.worker_tasks.clear()

        # 等待独立 IO 中断异常保存完成后再关闭数据库。
        await asyncio.gather(*self.io_interruption_tasks)

        # 等待局部 OCR 故障的周期收尾任务结束。
        await asyncio.gather(*tuple(self.worker_failure_tasks))

        # 停止本次 OCR 中断累计，保存最终数量后再关闭数据库。
        if self.ocr_interruption is not None:
            self.ocr_interruption.finished = True
            self.ocr_interruption.changed.set()
            self.ocr_interruption = None
        await asyncio.gather(*tuple(self.ocr_interruption_tasks))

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
            self.cleanup_failed = True
            self.handle_system_failure(error)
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
                self.handle_system_failure(error)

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
