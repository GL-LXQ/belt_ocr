"""管理后台监测线程，并向客户端发送最新运行状态。"""

import asyncio
from collections import OrderedDict
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime, time, timedelta, timezone
import logging
from pathlib import Path
import sqlite3
import threading
from typing import TYPE_CHECKING
from uuid import uuid4

from src.logging_config import summarize_log_reason
from src.async_utils import run_blocking_operation
from src.config_util import ModelReviewSettings, load_config
from src.database import Database
from src.debug.belt_camera import BeltCameraDebug
from src.debug.frequency_camera import FrequencyCameraDebug
from src.exceptions import AppError, ConflictError, HardwareOwnershipError, ModelReviewCleanupError
from src.exceptions import OcrAbortedError, OcrProcessError
from src.runtime.hardware_lock import HardwareOwnershipLock
from src.runtime.system_runtime import SystemRuntime
from src.result import Result
from src.service.gpu_memory_service import GpuMemoryPeakMonitor

if TYPE_CHECKING:
    from src.service.model_review_service import ModelReviewService


logger = logging.getLogger(__name__)
timing_logger = logging.getLogger("cycle.timing")
MODEL_REVIEW_POLL_SECONDS = 10
MODEL_REVIEW_BLOCKERS = {
    "running": ("model_review_active", "大模型复核正在进行中。"),
    "stopping": ("model_review_stopping", "大模型复核正在停止，请等待资源释放。"),
    "cleanup_failed": ("model_review_cleanup_failed", "大模型复核资源清理失败，请退出后端。"),
}


def get_model_review_window_end(settings: ModelReviewSettings, now: datetime) -> datetime | None:
    """按本地时刻计算正在开放的自动预审窗口结束时间。"""
    if not settings.auto_enabled:
        return None

    start = time.fromisoformat(settings.start_time)
    end = time.fromisoformat(settings.end_time)
    local_time = now.time()
    end_date = now.date()
    if start < end:
        if not start <= local_time < end:
            return None
    elif local_time >= start:
        end_date += timedelta(days=1)
    elif local_time >= end:
        return None
    return datetime.combine(end_date, end, now.tzinfo)


def summarize_failure(error: Exception) -> str:
    """将已有故障转换为操作员可读的原因。

    Args:
        error: 已登记的原始异常。

    Returns:
        "OCR 识别超时"  # 界面提示，完整原始故障另行保留
    """
    if isinstance(error, OcrProcessError):
        if error.phase == "initialization":
            return "OCR 初始化超时" if error.timed_out else "OCR 初始化失败"
        if error.phase == "idle":
            return "OCR 进程响应超时" if error.timed_out else "OCR 进程异常"
        return "OCR 识别超时" if error.timed_out else "OCR 识别执行失败"
    return str(error).strip() or type(error).__name__


class RuntimeHost:
    """持有唯一监测任务，向客户端提供可完整替换的状态快照。"""

    def __init__(
        self,
        configuration_directory: Path,
        machine_reader: Callable[[], dict],
        runtime_factory: Callable = SystemRuntime,
        configuration_loader: Callable = load_config,
        max_clients: int = 16,
        queue_capacity: int = 8,
        gpu_memory_monitor: GpuMemoryPeakMonitor | None = None,
        belt_camera_debug: BeltCameraDebug | None = None,
    ) -> None:
        """保存启动依赖并建立命令锁和客户端容量限制。

        Args:
            configuration_directory: 公共 YAML 配置目录。
            machine_reader: 返回机器列表的业务查询函数。
            runtime_factory: 创建 SystemRuntime 的工厂，可在测试中替换。
            configuration_loader: 配置读取函数，可在测试中替换。
            max_clients: 同时连接的 SSE 客户端上限。
            queue_capacity: 每个客户端最多等待发送的完整快照数。
            gpu_memory_monitor: 共享的 GPU 显存峰值监控对象。
            belt_camera_debug: 可注入的皮带调试会话管理器。

        Returns:
            None  # 监测尚未启动，未连接现场硬件
        """
        # 记住本次运行使用的配置目录。
        self.configuration_directory = configuration_directory.resolve()

        # 为本次运行准备相机调试页的预览管理器。
        self.camera_debug = FrequencyCameraDebug(self.configuration_directory)
        self.belt_camera_debug = belt_camera_debug or BeltCameraDebug(
            self.configuration_directory, configuration_loader=configuration_loader,
        )

        # 记住启动正式监测时要使用的函数和显存监控器。
        self.machine_reader = machine_reader
        self.runtime_factory = runtime_factory
        self.configuration_loader = configuration_loader
        self.gpu_memory_monitor = gpu_memory_monitor or GpuMemoryPeakMonitor()

        # 创建启停命令锁和跨线程停止标志。
        self.command_lock = asyncio.Lock()
        self.stop_requested = threading.Event()
        self.application_exit_requested = threading.Event()
        self.runtime_lock = threading.Lock()

        # 保存监测对象、后台任务和 API 事件循环。
        self.runtime = None
        self.task: asyncio.Task | None = None
        self.loop: asyncio.AbstractEventLoop | None = None

        # 模型任务和自动调度只由 API 事件循环管理。
        self.model_review_service: ModelReviewService | None = None
        self.model_review_task: asyncio.Task | None = None
        self.model_review_scheduler: asyncio.Task | None = None
        self.model_review_cancel = threading.Event()
        self.model_review_settings = ModelReviewSettings()
        self.model_review_schedule_changed = asyncio.Event()
        self.model_review_deadline: asyncio.TimerHandle | None = None
        self.model_review_paused_until: datetime | None = None
        self.model_review_revision = 0
        self.model_review = {
            "job_id": None, "status": "idle", "source": None, "total": 0, "processed": 0,
            "succeeded": 0, "failed": 0, "skipped": 0, "error": "",
        }

        # 初始化展示状态，这些字段只在 API 事件循环中修改。
        self.status = "stopped"
        self.failure = ""
        self.failure_summary = ""
        self.started_at: str | None = None
        self.io_status: str | None = None
        self.sequence = 0
        # 异常版本跨监测启停保留，新增编号与人工处理变更分开记录。
        self.abnormal_events_revision = 0
        self.abnormal_events_latest_id = 0
        self.machine_states: list[dict] = []
        self.cycles: list[dict] = []

        # 保存状态订阅队列和客户端数量限制。
        self.clients: set[asyncio.Queue] = set()
        self.max_clients = max_clients
        self.queue_capacity = queue_capacity

        # 保存退出状态和清理失败时保留的设备锁。
        self.closing = False
        self.cleanup_failed = False
        self.retained_lock: HardwareOwnershipLock | None = None

    @property
    def is_active(self) -> bool:
        """判断机器和配置写入是否仍需保持锁定。

        Args:
            无外部参数。

        Returns:
            True  # 启动、运行、清理或清理失败时仍禁止配置写入
        """
        return self.status in {"starting", "running", "stopping"} or self.cleanup_failed

    def get_runtime_database(self) -> Database | None:
        """返回当前监测运行使用的数据库对象。

        Args:
            无外部参数。

        Returns:
            Database  # 当前运行数据库；未启动或数据库未就绪时为 None
        """
        with self.runtime_lock:
            return self.runtime.database if self.runtime is not None else None

    def publish_runtime(self, runtime: SystemRuntime) -> None:
        """发布已经完成数据库初始化的运行对象。

        Args:
            runtime: 已完成数据库初始化的当前运行对象。

        Returns:
            None  # 运行对象已发布，启动期间收到的停止请求已转发
        """
        with self.runtime_lock:
            runtime.database.abnormal_event_repo.notify_change = self.post_abnormal_events_change
            self.runtime = runtime
            if self.stop_requested.is_set():
                runtime.request_stop(self.application_exit_requested.is_set())

    def post_abnormal_events_change(self, abnormal_event_id: int | None) -> None:
        """将已提交的异常变更投递到 API 事件循环，不等待状态发布。

        Args:
            abnormal_event_id: 新增记录的编号，累计次数或变更处理状态时为 None。

        Returns:
            None  # 保存线程完成投递，不等待 SSE 客户端
        """
        if self.loop is None:
            return
        try:
            self.loop.call_soon_threadsafe(self.publish_abnormal_events_change, abnormal_event_id)
        except RuntimeError:
            # API 已退出时保留已提交记录，停止发送通知。
            logger.debug("API 事件循环已关闭，异常记录已保存。")

    def publish_abnormal_events_change(self, abnormal_event_id: int | None) -> None:
        """在 API 事件循环中递增版本并发布完整快照。"""
        self.abnormal_events_revision += 1
        if abnormal_event_id is not None:
            self.abnormal_events_latest_id = max(self.abnormal_events_latest_id, abnormal_event_id)
        self.publish_snapshot()

    def snapshot(self) -> dict:
        """复制当前完整机器和周期快照供查询或重连恢复。

        Args:
            无外部参数。

        Returns:
            {
                "status": "stopped",  # 宿主生命周期
                "running": False,  # 是否占用监测资源
                "failure": "",  # 最近故障
                "failure_summary": "",  # 操作员可读原因
                "cleanup_failed": False,  # 资源清理是否失败
                "started_at": None,  # 本次启动时间
                "io_status": None,  # 当前 IO 通信状态，未监测时为空
                "sequence": 0,  # 单调快照编号
                "abnormal_events_revision": 0,  # 已提交的异常变更版本
                "abnormal_events_latest_id": 0,  # 本次服务最近新增编号，未新增时为 0
                "machines": [],  # 全部机器的运行状态
                "cycles": [],  # 全部活动周期和有界最近周期
            }
        """
        return deepcopy({
            "status": self.status,
            "running": self.is_active,
            "failure": self.failure,
            "failure_summary": self.failure_summary,
            "cleanup_failed": self.cleanup_failed,
            "started_at": self.started_at,
            "io_status": self.io_status,
            "sequence": self.sequence,
            "abnormal_events_revision": self.abnormal_events_revision,
            "abnormal_events_latest_id": self.abnormal_events_latest_id,
            "model_review": self.model_review,
            "model_review_settings": self.model_review_settings.model_dump(),
            "model_review_revision": self.model_review_revision,
            "machines": self.machine_states,
            "cycles": self.cycles,
        })

    def publish_snapshot(self) -> None:
        """发布完整快照，慢客户端积压时丢弃旧快照并保留最新状态。

        Args:
            无外部参数。

        Returns:
            None  # 客户端收到的每一条都是完整可恢复状态
        """
        # 生成本次发布的完整状态快照。
        self.sequence += 1
        snapshot = self.snapshot()

        # 向所有客户端发送最新状态，队列满时丢弃积压快照。
        for queue in self.clients:
            if queue.full():
                while not queue.empty():
                    queue.get_nowait()
            queue.put_nowait(snapshot)

    def subscribe(self) -> asyncio.Queue:
        """为客户端创建有容量限制的队列，并发送当前完整状态。

        Args:
            无外部参数。

        Returns:
            asyncio.Queue()  # 首项是完整快照，连接过多时抛出 RuntimeError
        """
        if self.closing or len(self.clients) >= self.max_clients:
            raise RuntimeError("实时连接已达上限或服务正在退出，请稍后重试。")
        queue = asyncio.Queue(maxsize=self.queue_capacity)
        self.clients.add(queue)
        queue.put_nowait(self.snapshot())
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        """移除客户端，不改变后台监测任务。

        Args:
            queue: 需要移除的客户端队列。

        Returns:
            None  # 监测继续运行，客户端队列已解除引用
        """
        self.clients.discard(queue)

    async def refresh_machines(self) -> None:
        """在未运行时根据机器配置刷新初始展示状态。

        Args:
            无外部参数。

        Returns:
            None  # 机器配置已读入快照
        """
        rows = (await asyncio.to_thread(self.machine_reader))["machines"]
        self.machine_states = self.prepare_machine_states(rows)
        self.publish_snapshot()

    @staticmethod
    def prepare_machine_states(rows: list[dict]) -> list[dict]:
        """把机器配置转换为完整的初始展示状态。

        Args:
            rows: 业务服务读取的全部机器配置。

        Returns:
            [  # 初始机器展示状态
                {  # 单台机器
                    "id": "1",  # 机器编号
                    "machine_name": "一号机",  # 机器名称
                    "camera_serial": "CAM1",  # 相机序列号
                    "frequency_meter_serial": "FREQ1",  # 频率仪序列号
                    "enabled": True,  # 是否启用
                    "remark": "",  # 配置备注
                    "created_at": None,  # 配置创建时间
                    "updated_at": None,  # 配置更新时间
                    "camera_state": "未检测",  # 相机连接状态
                    "camera_error": "",  # 相机错误
                    "failure_reason": "",  # 机器故障原因
                    "status": "offline",  # 整体状态
                    "warning": "",  # 运行警告
                    "warning_version": 0,  # 本次运行拒收通知版本
                    "active_cycle_id": None,  # 现场活动周期
                    "waiting_cycle_reset": False,  # 是否等待信号复位
                    "inflight_count": 0,  # 未回收周期数
                },
            ]
        """
        return [dict(
            row,
            id=str(row["id"]),
            camera_state="未检测",
            camera_error="",
            failure_reason="",
            status="offline",
            warning="",
            warning_version=0,
            active_cycle_id=None,
            waiting_cycle_reset=False,
            inflight_count=0,
        ) for row in rows]

    async def close_camera_previews(self) -> None:
        """在命令锁内结束活动预览，等连拍写完并释放设备。"""
        if self.camera_debug.preview is not None:
            await run_blocking_operation(self.camera_debug.close_preview)
        if self.belt_camera_debug.preview is not None:
            await run_blocking_operation(self.belt_camera_debug.close_preview)

    async def start(self) -> Result:
        """开始正式监测。

        Args:
            无外部参数。

        Returns:
            success 表示是否接受启动请求，data 是当前运行状态，message 是给页面的提示。
        """
        # 等手头的设备操作结束后，再检查能否启动。
        async with self.command_lock:
            if self.model_review["status"] != "idle":
                blocker, message = MODEL_REVIEW_BLOCKERS[self.model_review["status"]]
                return self.runtime_conflict(blocker, message)

            # 接管调试设备时可能收到应用退出请求，等待后再确认能否开始。
            if not self.closing and not self.is_active:
                await self.close_camera_previews()
                try:
                    self.belt_camera_debug.check_cleanup()
                except ConflictError as error:
                    return Result.error(str(error), self.snapshot())

            if self.closing or self.status == "stopping" or self.cleanup_failed:
                return Result.error(
                    "监测仍在清理或服务正在退出，请等待完全停止。",
                    self.snapshot(),
                )
            if self.status in {"starting", "running"}:
                return Result.ok(self.snapshot())

            # 设置启动状态，准备期间禁止修改机器和配置。
            self.status = "starting"
            self.io_status = None
            self.failure = ""
            self.failure_summary = ""
            self.started_at = datetime.now(timezone.utc).isoformat()
            self.cycles = []

            # 清除上次运行的启动拒绝提示。
            for machine in self.machine_states:
                machine.update(warning="", warning_version=0)

            # 发布本次启动的初始状态。
            self.stop_requested.clear()
            self.loop = asyncio.get_running_loop()
            self.publish_snapshot()

            # 启动后台监测任务并登记取消后的恢复回调。
            self.task = asyncio.create_task(self.run_monitoring(), name="beltvision-monitoring")
            self.task.add_done_callback(self.recover_cancelled_start)
            return Result.ok(self.snapshot())

    def runtime_conflict(self, blocker: str, message: str) -> Result:
        """返回可供界面分辨的启停阻塞原因和完整状态。"""
        return Result.error(message, {"blocker": blocker, "snapshot": self.snapshot()})

    def start_model_review_scheduler(self, service: "ModelReviewService", settings: ModelReviewSettings) -> None:
        """登记共享预审服务和初始时段，并启动轻量自动扫描。"""
        self.model_review_service = service
        self.model_review_settings = settings
        self.model_review_scheduler = asyncio.create_task(
            self.run_model_review_schedule(), name="beltvision-model-review-schedule",
        )

    def apply_model_review_settings(self, settings: ModelReviewSettings) -> None:
        """让已保存的配置立即生效，在途自动预审同步调整截止时间。"""
        if settings == self.model_review_settings:
            return
        self.model_review_settings = settings
        self.model_review_paused_until = None
        self.model_review_schedule_changed.set()
        if self.model_review["status"] == "running" and self.model_review["source"] == "automatic":
            self.schedule_model_review_deadline()
        self.publish_snapshot()

    def schedule_model_review_deadline(self) -> None:
        """替换自动任务的截止计时，离开允许时段时立即停止在途调用。"""
        if self.model_review_deadline is not None:
            self.model_review_deadline.cancel()
        now = datetime.now()
        window_end = get_model_review_window_end(self.model_review_settings, now)
        if window_end is None:
            self.request_model_review_stop()
            return
        seconds_left = max(0, window_end.timestamp() - now.timestamp())
        self.model_review_deadline = asyncio.get_running_loop().call_later(
            seconds_left, self.request_model_review_stop,
        )

    async def run_model_review_schedule(self) -> None:
        """在允许时段内扫描候选，并通过与手动预审相同的命令入口启动。"""
        while not self.closing:
            now = datetime.now()
            window_end = get_model_review_window_end(self.model_review_settings, now)
            if window_end is None and self.model_review["source"] == "automatic":
                self.request_model_review_stop()
            if (window_end is not None and not self.is_active and self.model_review["status"] == "idle"
                    and (self.model_review_paused_until is None or now >= self.model_review_paused_until)):
                try:
                    cycle_ids = await run_blocking_operation(
                        self.model_review_service.list_candidates, self.application_exit_requested,
                    )
                except (AppError, OSError, sqlite3.Error):
                    logger.exception("扫描自动预审候选失败")
                else:
                    if cycle_ids:
                        await self.start_model_review(cycle_ids, automatic=True)

            try:
                await asyncio.wait_for(self.model_review_schedule_changed.wait(), MODEL_REVIEW_POLL_SECONDS)
            except TimeoutError:
                pass
            self.model_review_schedule_changed.clear()

    async def start_model_review(self, cycle_ids: list[str], *, automatic: bool = False) -> Result:
        """登记唯一模型预审任务，监测占用资源时返回冲突。"""
        async with self.command_lock:
            if self.closing:
                return self.runtime_conflict("closing", "后端正在退出。")
            if self.is_active:
                if self.cleanup_failed:
                    return self.runtime_conflict("monitoring_cleanup_failed", "监测清理失败，请退出后端。")
                if self.status == "stopping":
                    return self.runtime_conflict("monitoring_stopping", "监测正在停止，请等待资源释放。")
                return self.runtime_conflict("monitoring_active", "监测正在进行中。")
            if self.model_review["status"] != "idle":
                blocker, message = MODEL_REVIEW_BLOCKERS[self.model_review["status"]]
                return self.runtime_conflict(blocker, message)
            if automatic:
                now = datetime.now()
                if (get_model_review_window_end(self.model_review_settings, now) is None
                        or (self.model_review_paused_until is not None and now < self.model_review_paused_until)):
                    return Result.error("当前自动预审时段已结束或暂停。")

            # 先登记任务状态，再让后台开始调用适配器。
            self.model_review_cancel.clear()
            self.model_review.update(
                job_id=uuid4().hex, status="running", source="automatic" if automatic else "manual",
                total=len(cycle_ids), processed=0, succeeded=0, failed=0, skipped=0, error="",
            )
            self.model_review_task = asyncio.create_task(
                self.run_model_review(cycle_ids), name="beltvision-model-review",
            )
            self.model_review_task.add_done_callback(self.finish_model_review)
            if automatic:
                self.schedule_model_review_deadline()
            self.publish_snapshot()
            return Result.ok(self.snapshot())

    async def run_model_review(self, cycle_ids: list[str]) -> None:
        """串行处理已登记任务，根据实际写回刷新计数和记录版本。"""
        automatic = self.model_review["source"] == "automatic"
        for cycle_id in cycle_ids:
            if self.model_review_cancel.is_set():
                return
            if automatic and get_model_review_window_end(self.model_review_settings, datetime.now()) is None:
                return
            outcome = await self.model_review_service.review_cycle(
                cycle_id, self.model_review_cancel, automatic=automatic,
            )
            if outcome == "cancelled":
                return
            self.model_review["processed"] += 1
            self.model_review[outcome] += 1
            if outcome != "skipped":
                self.model_review_revision += 1
            self.publish_snapshot()

    def request_model_review_stop(self) -> None:
        """发出一次取消请求，继续保留任务占用直至实际退出。"""
        if self.model_review["status"] != "running":
            return
        self.model_review_cancel.set()
        self.model_review["status"] = "stopping"
        self.model_review_task.cancel()
        self.publish_snapshot()

    async def stop_model_review(self, job_id: str) -> Result:
        """受理指定任务的操作员停止请求，暂停本窗口内的自动触发。"""
        async with self.command_lock:
            if job_id != self.model_review["job_id"]:
                return Result.error("该大模型复核任务已变更，请重新确认。", self.snapshot())
            if self.model_review["status"] == "running":
                self.model_review_paused_until = get_model_review_window_end(self.model_review_settings, datetime.now())
                self.request_model_review_stop()
            return Result.ok(self.snapshot())

    def finish_model_review(self, task: asyncio.Task) -> None:
        """仅在后台任务真实退出后发布终态。"""
        if self.model_review_deadline is not None:
            self.model_review_deadline.cancel()
            self.model_review_deadline = None
        error = task.exception() if not task.cancelled() else None
        self.model_review_task = None
        self.model_review["status"] = "cleanup_failed" if isinstance(error, ModelReviewCleanupError) else "idle"
        if error is not None:
            self.model_review["error"] = summarize_failure(error)
            logger.error("大模型复核任务结束时发生错误", exc_info=error)
        if task.cancelled():
            # 取消等待时可能已有短事务提交，终态触发当前历史页回读。
            self.model_review_revision += 1
        self.publish_snapshot()

    def publish_model_review_change(self) -> None:
        """通知历史页重新读取已经结案的批量记录。"""
        self.model_review_revision += 1
        self.publish_snapshot()

    def recover_cancelled_start(self, task: asyncio.Task) -> None:
        """清理首次运行前即被取消的启动任务。

        Args:
            task: 已经结束的监测入口任务。

        Returns:
            None  # 尚未创建工作线程的取消请求恢复为停止状态
        """
        if task.cancelled() and self.task is task:
            self.task = None
            self.status = "stopped"
            self.publish_snapshot()

    async def stop(self) -> Result:
        """在命令锁内请求停止监测，资源释放前继续禁止配置写入。

        Args:
            无外部参数。

        Returns:
            Result(
                success=True,  # 停止请求已受理
                data={},  # 当前完整运行快照
                message="",  # 说明
            )
        """
        async with self.command_lock:
            if self.task is not None:
                self.stop_requested.set()
                with self.runtime_lock:
                    if self.runtime is not None:
                        self.runtime.request_stop(self.application_exit_requested.is_set())

                # 发布正在停止的状态，后台任务继续清理资源。
                self.status = "stopping"
                self.publish_snapshot()
            return Result.ok(self.snapshot())

    async def run_mutation(self, operation: Callable[[], Result]) -> Result:
        """在监测停止时保存机台或系统配置。

        Args:
            operation: 已经准备好数据的保存函数，直接调用即可写入。

        Returns:
            保存函数的结果。如果有监测占用设备，则返回失败原因。
        """
        async with self.command_lock:
            if self.is_active or self.closing:
                return Result.error(
                    "监测启动、运行或停止清理中，请等待完全停止后再修改配置。",
                )

            # 保存机台或系统配置前，等本程序的调试预览关闭。
            await self.close_camera_previews()
            try:
                self.belt_camera_debug.check_cleanup()
            except ConflictError as error:
                return Result.error(str(error))
            if self.closing:
                return Result.error("服务正在退出，未保存配置。")

            # 请求断开也要等写入结束后才释放命令锁。
            result = await run_blocking_operation(self.perform_locked_mutation, operation)

            # 写入成功后刷新机器列表。
            if result.success:
                try:
                    await self.refresh_machines()
                except Exception:
                    logger.exception("配置已保存，但机器列表刷新失败")
            return result

    def perform_locked_mutation(self, operation: Callable[[], Result]) -> Result:
        """在跨进程设备锁内执行一次业务写入。

        Args:
            operation: 已绑定参数的同步业务写入。

        Returns:
            Result(
                success=False,  # 设备所有权冲突
                data=None,  # 无附加数据
                message="其他监测实例正在占用设备。",  # 可读提示
            )
        """
        try:
            with HardwareOwnershipLock():
                return operation()
        except HardwareOwnershipError as error:
            return Result.error(str(error))

    async def run_monitoring(self) -> None:
        """在独立线程完成监测启动、持续运行和资源释放。

        Args:
            无外部参数。

        Returns:
            None  # 监测已终止，结果写入最终快照
        """
        try:
            # 在提交运行线程前启动显存采样，覆盖模型加载阶段。
            try:
                self.gpu_memory_monitor.start_sampling()
            except Exception as error:
                logger.warning("GPU 显存峰值采样启动失败：%s", summarize_log_reason(error))

            # 在独立线程运行监测主流程。
            worker = asyncio.get_running_loop().run_in_executor(None, self.run_runtime_thread)
            while True:
                try:
                    # 等待监测线程结束，取消外层任务不会中断线程。
                    await asyncio.shield(worker)
                    break
                except asyncio.CancelledError:
                    # 请求停止实际运行线程，并继续等待其释放资源。
                    if worker.cancelled():
                        raise
                    self.stop_requested.set()
                    with self.runtime_lock:
                        if self.runtime is not None:
                            self.runtime.request_stop(self.application_exit_requested.is_set())
                    self.status = "stopping"
                    self.publish_snapshot()
        except Exception as error:
            # 保存监测任务的首次故障。
            logger.exception("监测运行失败，原因：%s", summarize_log_reason(error))
            if not self.failure:
                self.failure = str(error)
                self.failure_summary = summarize_failure(error)
        finally:
            # 运行线程完成资源清理后停止显存采样并保留峰值。
            stop_sampling_task = asyncio.create_task(
                asyncio.to_thread(self.gpu_memory_monitor.stop_sampling),
                name="beltvision-gpu-memory-stop",
            )
            while True:
                try:
                    await asyncio.shield(stop_sampling_task)
                    break
                except asyncio.CancelledError:
                    # 外层任务取消时仍要等待采样线程实际退出。
                    continue
                except Exception as error:
                    logger.warning("GPU 显存峰值采样清理失败：%s", summarize_log_reason(error))
                    break

            # 根据最终故障状态标记监测已停止或失败。
            self.status = "failed" if self.failure else "stopped"
            self.io_status = None

            # 正常停止后重置机器连接和故障展示。
            if self.status == "stopped" and not self.cleanup_failed:
                for machine in self.machine_states:
                    machine.update(
                        status="offline",
                        camera_state="未检测",
                        camera_error="",
                        failure_reason="",
                    )
            # 清除后台任务引用并发布最终状态。
            self.task = None
            self.publish_snapshot()

    def run_runtime_thread(self) -> None:
        """创建专用事件循环，使同步 SDK 启动不会阻塞 HTTP 服务。

        Args:
            无外部参数。

        Returns:
            None  # 专用事件循环已完成清理
        """
        asyncio.run(self.run_runtime())

    def _is_stop_requested(self) -> bool:
        return self.stop_requested.is_set() or self.application_exit_requested.is_set()

    def _check_startup_stop(self) -> None:
        """在监测线程的准备阶段响应宿主停止请求。"""
        if self._is_stop_requested():
            raise OcrAbortedError("监测启动已取消")

    async def run_runtime(self) -> None:
        """运行设备监测主流程，并将运行状态发送到 API 线程。

        Args:
            无外部参数。

        Returns:
            None  # 正常停止；启动或运行故障继续传给宿主
        """
        ownership = HardwareOwnershipLock()
        runtime = None
        runtime_cycles: OrderedDict[str, dict] = OrderedDict()
        try:
            # 确认仍需启动后获取跨进程设备锁。
            self._check_startup_stop()
            ownership.acquire()
            self._check_startup_stop()

            # 标记本次监测开始读取系统配置。
            logger.debug("──────── 系统初始化 ────────")

            # 读取机器配置并提供启动失败提示。
            try:
                rows = self.machine_reader()["machines"]
            except sqlite3.Error as error:
                raise RuntimeError("机器列表读取失败。") from error

            self._check_startup_stop()

            # 发布机器初始展示状态。
            machine_states = {machine["id"]: machine for machine in self.prepare_machine_states(rows)}
            self.loop.call_soon_threadsafe(self.receive_runtime_snapshot, deepcopy(list(machine_states.values())), [])

            # 读取本次监测的运行配置。
            configuration = self.configuration_loader(self.configuration_directory)
            self._check_startup_stop()

            # 记录配置来源、Modbus 连接参数和运行期限。
            logger.debug(
                "配置目录：%s，Modbus：%s/%s/%s，OCR期限%sms，周期期限%sms",
                self.configuration_directory,
                configuration.modbus_serial_port,
                configuration.modbus_baudrate,
                configuration.modbus_unit_id,
                configuration.ocr_result_timeout_ms,
                configuration.max_cycle_open_ms,
            )

            # 使用本次配置创建监测对象。
            runtime = self.runtime_factory(
                configuration,
                configuration_directory=self.configuration_directory,
                hardware_lock=ownership,
            )
            self._check_startup_stop()

            # 启动监测并接入机器、周期和故障通知。
            runtime_callbacks = self.create_runtime_callbacks(machine_states, runtime_cycles, runtime)
            await runtime.start(
                **runtime_callbacks,
                notify_system_failure=lambda: self.post_runtime_failure(runtime),
                notify_runtime_ready=self.publish_runtime,
                is_host_stopping=self._is_stop_requested,
            )
            if not self._is_stop_requested():
                self.loop.call_soon_threadsafe(self.mark_running)

            # 周期状态由运行线程读取，避免跨线程读取活动周期容器。
            while not self._is_stop_requested() and runtime.failure is None:
                self.collect_runtime_snapshot(runtime, machine_states, runtime_cycles)
                await asyncio.sleep(0.1)
        except OcrAbortedError:
            logger.info("监测启动已取消")
        except Exception as error:
            # 运行对象创建前，读取等准备操作返回的异常按已收到的停止请求处理。
            if runtime is None and self._is_stop_requested():
                logger.info("监测启动已取消，准备阶段结束：%s", summarize_log_reason(error))
                return

            # 向 API 线程报告启动或运行异常。
            self.loop.call_soon_threadsafe(
                self.receive_system_failure,
                str(error),
                summarize_failure(error),
                False,
            )
            raise
        finally:
            # 停止监测并等待设备资源释放。
            if runtime is not None:
                try:
                    await runtime.stop()
                    if runtime.cleanup_failed:
                        if runtime.failure is not None:
                            logger.error("保留运行首因；设备资源清理失败，禁止重新启动")
                            raise runtime.failure
                        raise RuntimeError("设备资源清理失败，请退出后端进程后检查设备连接。")
                except BaseException:
                    # 清理失败时保留设备锁，禁止新运行使用未释放的设备。
                    self.cleanup_failed = True
                    self.retained_lock = ownership
                    if runtime.failure is not None:
                        raise runtime.failure
                    raise
                finally:
                    # 退出运行线程前保存实际占用数量和周期最终状态。
                    self.collect_runtime_snapshot(runtime, machine_states, runtime_cycles)
                    with self.runtime_lock:
                        if not self.cleanup_failed:
                            self.runtime = None
            # 资源清理成功后释放设备锁。
            try:
                ownership.release()
            except OSError:
                self.cleanup_failed = True
                self.retained_lock = ownership
                raise

        # 将监测期间的原始故障交给调用方。
        if runtime is not None and runtime.failure is not None:
            raise runtime.failure

    def post_runtime_failure(self, runtime) -> None:
        """在运行线程读取故障并投递给 API 循环。

        Args:
            runtime: 已保存首次故障的系统运行时。

        Returns:
            None  # API 循环已收到故障发布请求
        """
        self.loop.call_soon_threadsafe(
            self.receive_system_failure,
            str(runtime.failure),
            summarize_failure(runtime.failure),
            runtime.cleanup_failed,
        )

    def receive_system_failure(self, failure: str, summary: str, cleanup_failed: bool) -> None:
        """在 API 线程发布停止状态，保留首次故障和资源清理错误。

        Args:
            failure: 完整原始故障。
            summary: 操作员可读原因。
            cleanup_failed: 是否已有资源清理失败。

        Returns:
            None  # stopping 快照已发布，资源占用保持锁定
        """
        if not self.failure:
            self.failure = failure
            self.failure_summary = summary

        # 保留已发生的清理失败状态，不被后续通知清除。
        self.cleanup_failed = self.cleanup_failed or cleanup_failed
        self.status = "stopping"
        self.publish_snapshot()

    def mark_running(self) -> None:
        """启动完成后进入运行状态，保留已经提交的停止请求。

        Args:
            无外部参数。

        Returns:
            None  # 宿主状态与停止请求保持一致
        """
        if self.status == "starting":
            self.status = "running"
            self.publish_snapshot()

    def create_runtime_callbacks(
        self,
        machines: dict,
        cycles: OrderedDict,
        runtime,
    ) -> dict[str, Callable[..., None]]:
        """创建机器和周期状态的更新回调。

        Args:
            machines: 运行线程拥有的机器状态字典。
            cycles: 运行线程拥有的周期状态字典。
            runtime: 当前系统运行时。

        Returns:
            {  # 按 SystemRuntime.start 启动参数名组织的回调字典
                "notify_camera_state": update_camera_state,  # 更新相机状态
                "notify_cycle_progress": update_cycle_progress,  # 更新周期进度
                "notify_ocr_result": update_ocr_result,  # 更新识别文字
                "notify_onsite_phase_closed": mark_onsite_phase_closed,  # 标记进入现场关闭处理
                "notify_machine_status": update_machine_status,  # 更新机器状态
                "notify_machine_warning": update_machine_warning,  # 更新机器告警
                "notify_cycle_finished": update_finished_cycle,  # 保存周期最终状态
                "notify_io_status": ...,  # 向 API 线程投递 IO 通信状态
            }
        """
        def update_camera_state(machine_id, state, reason):
            """保存相机连接状态。

            Args:
                machine_id: 机器编号。
                state: 连接状态。
                reason: 失败原因。

            Returns:
                None  # 机器连接状态已更新
            """
            machines[machine_id].update(camera_state=state, camera_error=reason)
            self.collect_runtime_snapshot(runtime, machines, cycles)

        def update_cycle_progress(machine_id, cycle_id, stage, status):
            """按周期保存阶段变化。

            Args:
                machine_id: 机器编号。
                cycle_id: 周期编号。
                stage: 阶段枚举。
                status: 阶段状态枚举。

            Returns:
                None  # 指定周期的阶段已更新
            """
            runtime_cycle = self.ensure_runtime_cycle(cycles, machine_id, cycle_id)
            runtime_cycle["stages"][getattr(stage, "value", stage)] = getattr(status, "value", status)
            self.collect_runtime_snapshot(runtime, machines, cycles)

        def update_ocr_result(machine_id, cycle_id, lines):
            """按周期保存识别文字。

            Args:
                machine_id: 机器编号。
                cycle_id: 周期编号。
                lines: 正式识别文字。

            Returns:
                None  # 指定周期文字已更新
            """
            self.ensure_runtime_cycle(cycles, machine_id, cycle_id)["recognized_lines"] = list(lines)
            self.collect_runtime_snapshot(runtime, machines, cycles)

        def mark_onsite_phase_closed(machine_id, cycle_id):
            """标记对应周期已进入现场关闭处理。

            Args:
                machine_id: 机器编号。
                cycle_id: 进入现场关闭处理的周期编号。

            Returns:
                None  # 指定周期已标记进入现场关闭处理
            """
            self.ensure_runtime_cycle(cycles, machine_id, cycle_id)["onsite_phase_closed"] = True
            self.collect_runtime_snapshot(runtime, machines, cycles)

        def update_machine_status(machine_id, state):
            """保存机器整体状态。

            Args:
                machine_id: 机器编号。
                state: online、offline 或 fault。

            Returns:
                None  # 机器整体状态已更新
            """
            machines[machine_id]["status"] = state
            self.collect_runtime_snapshot(runtime, machines, cycles)

        def update_machine_warning(machine_id, message):
            """保存机器积压提示。

            Args:
                machine_id: 机器编号。
                message: 提示文字。

            Returns:
                None  # 机器提示已更新
            """
            machines[machine_id]["warning"] = message
            machines[machine_id]["warning_version"] += 1
            self.collect_runtime_snapshot(runtime, machines, cycles)

        def update_finished_cycle(cycle):
            """在周期资源释放后保存并发布最终状态。

            Args:
                cycle: 已结束且已经释放上下文的业务周期。

            Returns:
                None  # 最终错误、结束时间和频率已完整保留
            """
            display = self.ensure_runtime_cycle(cycles, cycle.machine_id, cycle.cycle_id)
            self.update_runtime_cycle(display, cycle)
            self.collect_runtime_snapshot(runtime, machines, cycles)

        return {
            "notify_io_status": lambda io_status: self.loop.call_soon_threadsafe(
                self.receive_io_status, io_status
            ),
            "notify_camera_state": update_camera_state,
            "notify_cycle_progress": update_cycle_progress,
            "notify_ocr_result": update_ocr_result,
            "notify_onsite_phase_closed": mark_onsite_phase_closed,
            "notify_machine_status": update_machine_status,
            "notify_machine_warning": update_machine_warning,
            "notify_cycle_finished": update_finished_cycle,
        }

    @staticmethod
    def ensure_runtime_cycle(cycles: OrderedDict, machine_id: str, cycle_id: str) -> dict:
        """为首次出现的周期建立完整展示字段。

        Args:
            cycles: 当前运行的周期字典。
            machine_id: 周期所属机器编号。
            cycle_id: 周期编号。

        Returns:
            {
                "machine_id": "1",  # 所属机器
                "cycle_id": "cycle-1",  # 周期编号
                "state": "RUNNING",  # 周期状态
                "onsite_phase_closed": False,  # 是否已进入现场关闭处理
                "stages": {},  # 各阶段状态
                "recognized_lines": [],  # 识别文字
                "final_frequency_hz": None,  # 最终频率
                "start_time": None,  # 开始时间
                "finish_time": None,  # 结束时间
                "errors": [],  # 周期错误
            }
        """
        if cycle_id not in cycles:
            cycles[cycle_id] = {
                "machine_id": machine_id,
                "cycle_id": cycle_id,
                "state": "RUNNING",
                "onsite_phase_closed": False,
                "stages": {},
                "recognized_lines": [],
                "final_frequency_hz": None,
                "start_time": None,
                "finish_time": None,
                "errors": [],
            }
        return cycles[cycle_id]

    @staticmethod
    def update_runtime_cycle(display: dict, cycle) -> None:
        """将周期状态、时间、错误和最终频率复制到展示数据。

        Args:
            display: 按周期编号维护的展示状态。
            cycle: 运行时业务周期对象。

        Returns:
            None  # 状态、起止时间、错误和频率已更新
        """
        display.update(
            state=cycle.state.value,
            start_time=cycle.start_time,
            finish_time=cycle.finish_time,
            errors=list(cycle.errors),
            final_frequency_hz=(cycle.final_frequency.value_hz if cycle.final_frequency else None),
        )

    def collect_runtime_snapshot(self, runtime, machines: dict, cycles: OrderedDict) -> None:
        """收集全部活动周期和最近一百条已结束周期的状态。

        Args:
            runtime: 当前 SystemRuntime。
            machines: 运行线程的机器展示状态。
            cycles: 运行线程的周期展示状态。

        Returns:
            None  # 完整状态已投递给 API 事件循环
        """
        # 读取各机器现场状态和仍在处理的周期。
        active_ids = set()
        for machine_id, machine in runtime.machines.items():
            machines[machine_id].update(
                failure_reason=machine.machine_failure_reason or "",
                active_cycle_id=machine.active_cycle_id,
                waiting_cycle_reset=machine.waiting_cycle_reset,
                inflight_count=len(machine.cycle_contexts),
            )
            for cycle_id, cycle_context in machine.cycle_contexts.items():
                active_ids.add(cycle_id)
                cycle = cycle_context.cycle
                display = self.ensure_runtime_cycle(cycles, machine_id, cycle_id)
                self.update_runtime_cycle(display, cycle)

        # 根据保存结果补齐已释放周期的最终状态。
        for cycle_id, runtime_cycle in cycles.items():
            if cycle_id not in active_ids:
                storage = runtime_cycle["stages"].get("evidence_storage")
                if storage == "success":
                    runtime_cycle["state"] = "COMMITTED"
                elif runtime_cycle["state"] in {"RUNNING", "SAVING_RESULT"}:
                    runtime_cycle["state"] = "FAILED"
        # 已结束的周期只保留最近一百条。
        retired = [cycle_id for cycle_id in cycles if cycle_id not in active_ids]
        for cycle_id in retired[:-100]:
            del cycles[cycle_id]

        # 复制状态后发送到 API 线程，避免两条线程共用可变数据。
        self.loop.call_soon_threadsafe(
            self.receive_runtime_snapshot,
            deepcopy(list(machines.values())),
            deepcopy(list(cycles.values())),
        )

    def receive_io_status(self, io_status: str) -> None:
        """在 API 事件循环中发布变化后的 IO 通信状态。

        Args:
            io_status: connected 表示正常，disconnected 表示正在重连。

        Returns:
            返回示例：
                None  # 状态变化已发布，重复通知未增加快照
        """
        if self.io_status == io_status:
            return

        # 更新 IO 状态并发布完整 HTTP/SSE 共用快照。
        self.io_status = io_status
        self.publish_snapshot()

    def receive_runtime_snapshot(self, machines: list[dict], cycles: list[dict]) -> None:
        """在 API 事件循环中发布变化后的完整机器与周期快照。

        Args:
            machines: 所有机器的展示状态。
            cycles: 当前完整周期展示状态。

        Returns:
            None  # 未变化时不增加消息数量
        """
        if self.machine_states == machines and self.cycles == cycles:
            return

        # 保存更新前每台机器的活动周期编号。
        previous_cycle_ids = {
            machine["id"]: machine["active_cycle_id"]
            for machine in self.machine_states
        }

        # 更新机器与周期状态并发布完整快照。
        self.machine_states = machines
        self.cycles = cycles
        self.publish_snapshot()

        # 只在新周期首次进入快照时记录发布位置。
        for machine in machines:
            cycle_id = machine["active_cycle_id"]
            if cycle_id and previous_cycle_ids.get(machine["id"]) != cycle_id:
                timing_logger.debug(
                    "%s 已发布周期启动状态 trace=CYCLE_STATE_PUBLISHED machine_id=%s cycle_id=%s sequence=%s "
                    "client_count=%s published_at=%s",
                    machine['machine_name'],
                    machine['id'],
                    cycle_id,
                    self.sequence,
                    len(self.clients),
                    datetime.now(timezone.utc).isoformat(),
                )

    async def shutdown(self) -> None:
        """在后台退出前结束相机操作和监测。

        Args:
            无外部参数。

        Returns:
            无返回值。监测收尾后会通知所有正在接收状态的页面。
        """
        # 通知本机后台即将退出。
        self.closing = True
        self.application_exit_requested.set()

        # 停止候选扫描和在途模型任务，再等待调试页完成拍摄。
        if self.model_review_scheduler is not None:
            self.model_review_scheduler.cancel()
        async with self.command_lock:
            self.request_model_review_stop()
            await self.close_camera_previews()

        # 通知正式监测停止。
        await self.stop()

        # 等待后台清理完成，取消请求不提前结束等待。
        monitoring_task = self.task
        tasks = [task for task in (monitoring_task, self.model_review_task, self.model_review_scheduler) if task]
        if tasks:
            completion = asyncio.gather(*tasks, return_exceptions=True)
            while not completion.done():
                try:
                    await asyncio.shield(completion)
                except asyncio.CancelledError:
                    continue
        if monitoring_task is not None:
            self.recover_cancelled_start(monitoring_task)

        # 向全部订阅客户端发送连接结束标记。
        for queue in self.clients:
            while not queue.empty():
                queue.get_nowait()
            queue.put_nowait(None)
        # 结束标记已交给各响应，迟到的快照不再进入这些队列。
        self.clients.clear()
