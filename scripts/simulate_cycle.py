"""使用本地测试图片运行一轮开发用周期。"""

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import cv2

# 将项目根目录加入脚本的模块搜索路径。
PROJECT_DIRECTORY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIRECTORY))

from src.camera.camera import Camera
from src.camera.hikrobot_sdk import (
    PIXEL_TYPE_MONO8,
    CameraFrame,
    convert_mono8_frame_to_array,
)
from src.config_util import load_config
from src.database import Database
from src.frequency_adapter import FrequencyReading, FrequencySnapshot
from src.enums import EventType, FrequencyMode, ProgressStage, ProgressStatus
from src.runtime.machine_runtime import MachineRuntime
from src.models import FrequencyMeasurement, RuntimeEvent
from src.repo.machine_repo import MachineRepo
from src.repo.cycle_record_repo import CycleRecordRepo
from src.service.cycle_record_service import CycleRecordService
from src.service.machine_service import MachineService
from src.text_recognizer import TextRecognizer
from src.async_utils import run_blocking_operation


def load_camera_frames(
    image_directory: Path,
    camera_serial: str,
    camera_region: tuple[int, int, int, int],
    *,
    input_is_roi: bool = False,
) -> tuple[CameraFrame, ...]:
    """将测试图片解码为连续编号的 Mono8 相机帧。

    Args:
        image_directory: 当前场景的 BMP 或 JPG 图片目录。
        camera_serial: 所选机器绑定的相机序列号。
        camera_region: 所选机器数据库中的 X、Y、宽、高。
        input_is_roi: 输入已由相机裁剪时直接使用原像素。

    Returns:
        返回示例：
            (CameraFrame(...),)  # 按文件名排列的 Mono8 原始像素帧
    """
    # 按文件名读取当前场景的全部测试图片。
    image_paths = sorted((
        *image_directory.glob("*.jpg"),
        *image_directory.glob("*.bmp"),
    ))
    if not image_paths:
        raise ValueError(f"没有可用测试图片：{image_directory}")

    # 将每张图片转换成模拟相机帧的灰度像素字节。
    frames = []
    for frame_number, image_path in enumerate(image_paths, start=1):
        image_numpy = cv2.imread(str(image_path), cv2.IMREAD_GRAYSCALE)
        if image_numpy is None:
            raise ValueError(f"测试图片无法读取：{image_path}")

        # 全幅输入按该机器区域裁剪，已裁剪输入保持原样。
        if not input_is_roi:
            offset_x, offset_y, region_width, region_height = camera_region
            if offset_x + region_width > image_numpy.shape[1] or offset_y + region_height > image_numpy.shape[0]:
                raise ValueError(f"测试图片尺寸不足以覆盖该机器 ROI：{image_path}")
            image_numpy = image_numpy[offset_y:offset_y + region_height, offset_x:offset_x + region_width]

        # 使用实际区域尺寸封装 Mono8 像素。
        height, width = image_numpy.shape
        frames.append(CameraFrame(
            camera_serial=camera_serial,
            frame_number=frame_number,
            device_timestamp=0,
            host_timestamp=0,
            received_monotonic=0.0,
            width=width,
            height=height,
            pixel_type=PIXEL_TYPE_MONO8,
            lost_packet_count=0,
            image_bytes=image_numpy.tobytes(),
        ))
    return tuple(frames)


class SimulatedCameraSdk:
    """提供现有 Camera 所需的测试帧和图片编码接口。"""

    def __init__(self, camera_serial: str, frames: tuple[CameraFrame, ...]) -> None:
        """保存待读取的原始帧并创建相机占用锁。

        Args:
            camera_serial: 本轮模拟相机的序列号。
            frames: 已解码的 Mono8 相机帧。

        Returns:
            返回示例：
                None  # 测试帧和相机状态已就绪
        """
        self.serial = camera_serial
        self.frames = frames
        self.next_frame_index = 0
        self.closed = False
        self.faulted = False
        self.capture_lock = threading.Lock()
        self.received_frame_count = 0
        self.abnormal_image_count = 0

        # 模拟设备的坏帧分类和预计帧率。
        self.packet_loss_frame_count = 0
        self.lost_packet_count = 0
        self.invalid_payload_frame_count = 0
        self.resulting_frame_rate = None

    def start_grabbing(self) -> None:
        """接收测试相机的开始取流调用。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 开始取流调用已完成
        """
        pass

    def prepare_capture_fps(self, target_fps: float) -> float:
        """接收固定帧率配置，模拟送帧不按该帧率计时。

        Args:
            target_fps: 本轮的固定目标帧率。

        Returns:
            本轮目标帧率。
        """
        return target_fps

    def read_frame(
        self, stop_requested: threading.Event, timeout_ms: int
    ) -> CameraFrame | None:
        """按顺序返回测试帧，全部读完后等待下一次采集检查。

        Args:
            stop_requested: 当前采集任务的停止通知。
            timeout_ms: 本次无帧等待的超时毫秒数。

        Returns:
            返回示例：
                CameraFrame(...)  # 本次返回的 Mono8 帧
                None  # 当前没有更多测试帧
        """
        # 返回下一张图片，并填入本次读取的时间。
        if self.next_frame_index < len(self.frames):
            frame = replace(
                self.frames[self.next_frame_index],
                host_timestamp=time.time_ns(),
                received_monotonic=time.monotonic(),
            )
            self.next_frame_index += 1
            self.received_frame_count += 1
            return frame

        # 图片已全部读完，等待停止通知或本次取帧超时。
        stop_requested.wait(timeout_ms / 1000)
        return None

    def stop_grabbing(self) -> None:
        """接收测试相机的停止取流调用。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 停止取流调用已完成
        """
        pass

    def encode_image(self, frame: CameraFrame, image_format: str = "jpg") -> bytes:
        """将本轮 Mono8 原始帧编码为指定格式的证据图片。

        Args:
            frame: 待保存的 Mono8 相机帧。
            image_format: 当前模拟使用的证据图片格式，接受 jpg 或 bmp。

        Returns:
            bytes  # 指定格式的完整图片字节
        """
        # 使用当前格式编码原始灰度像素。
        image_numpy = convert_mono8_frame_to_array(frame)
        encoded, image_data = cv2.imencode(f".{image_format}", image_numpy)
        if not encoded:
            raise RuntimeError("模拟证据图片编码失败")
        return image_data.tobytes()


class InjectedFrequencySource:
    """让离线周期通过手动注入的频率事件完成。"""

    is_black = False
    measurement_pending = False
    online = False

    def __init__(self) -> None:
        self.active_cycle_id: str | None = None

    def snapshot(self) -> FrequencySnapshot:
        """标记当前读数所属周期，离线注入没有实拍表屏画面。"""
        return FrequencySnapshot(
            None, None, self.is_black, self.measurement_pending, cycle_id=self.active_cycle_id, captured_at=None,
        )

    def start_cycle(self, cycle_id: str, ignore_start: bool, snapshot=None, *, discard_previous: bool = False) -> None:
        """接受周期开始，等待脚本投递本轮读数。"""
        self.active_cycle_id = cycle_id

    def finish_cycle(self, cycle_id: str) -> None:
        """接受周期结束。"""
        if self.active_cycle_id == cycle_id:
            self.active_cycle_id = None

    def detect_close_value(self, cycle_id: str, snapshot: FrequencySnapshot) -> None:
        """结束时没有可补读的表屏画面。"""


async def run_cycle_simulation(scenario: str, *, input_is_roi: bool = False) -> dict:
    """按正式事件顺序识别测试图片并保存一轮周期结果。

    Args:
        scenario: normal 或 review 测试场景。
        input_is_roi: 输入已裁剪时跳过按数据库 ROI 裁剪。

    Returns:
        返回示例：
            {
                "cycle_id": "abc123",  # 本轮唯一周期编号
                "machine_id": "1",  # 所选机器编号
                "recognized_lines": ("BELT20260414A", "1234567A"),  # 标准化后的正式识别文字
                "backup_lines": (),  # 本轮有效的备用检索文字
                "needs_review": False,  # 历史记录复核状态
                "final_frequency_hz": 50.0,  # 最终模拟频率
                "review_reason": None,  # 实际 OCR 复核原因
                "evidence_directory": "evidence/...",  # 本轮证据目录
                "evidence_image_format": "jpg",  # 本轮使用的保存格式
                "evidence_count": 1,  # 已保存证据图片数量
            }
    """
    # 读取正式存储配置，离线场景始终接收脚本注入的频率读数。
    config = load_config(PROJECT_DIRECTORY / "config")
    config = replace(
        config,
        frequency_mode=FrequencyMode.ENABLED,
        ocr_result_timeout_ms=600000,
        max_cycle_open_ms=600000,
        start_ignore_ms=0,
    )
    evidence_image_format = config.evidence_image_format
    scenario_directory_name = (
        "imgs" if scenario == "normal" else "test_images_without_results"
    )
    image_directory = PROJECT_DIRECTORY / "statistics" / scenario_directory_name

    # 初始化现有业务库和运行库，并选择一台已启用机器。
    database = Database(config)
    machine = None
    worker_task = None
    capture_executor = None
    try:
        database.initialize()
        machine_rows = MachineRepo(config.database_path).list_enabled()
        if not machine_rows:
            raise ValueError("没有启用的机器，请先在机器管理页添加并启用机器。")
        machine_config = MachineService.build_machine_config(machine_rows[0], config)

        # 文件顺序送图用于复现 OCR 与落盘，不参与正式监测的冷启动抽帧。
        machine_config = replace(machine_config, cold_start_duration_ms=0)
        frames = load_camera_frames(
            image_directory,
            machine_config.camera_serial,
            machine_config.camera_region,
            input_is_roi=input_is_roi,
        )

        # 待复核场景只使用首张会产生复核原因的测试图。
        if scenario == "review":
            frames = frames[:1]

        async def publish_event(event: RuntimeEvent) -> None:
            """将模拟输入和后台结果送入同一个机器队列。

            Args:
                event: 待处理的真实业务事件。

            Returns:
                返回示例：
                    None  # 事件已进入当前机器队列
            """
            await machine.queue.put(event)

        async def publish_and_wait(event: RuntimeEvent) -> None:
            """送入一个模拟业务事件并等待机器确认处理完成。

            Args:
                event: 要发送的启动、频率或关闭事件。

            Returns:
                返回示例：
                    None  # 机器已完成该事件的处理
            """
            acknowledgement = asyncio.get_running_loop().create_future()
            await publish_event(replace(event, acknowledgement=acknowledgement))
            await acknowledgement

        ocr_completed = asyncio.Event()
        ocr_failed = asyncio.Event()
        fatal_errors = []

        def notify_progress(
            machine_id: str,
            cycle_id: str,
            stage: ProgressStage,
            status: ProgressStatus,
        ) -> None:
            """记录字符识别阶段的真实完成状态。

            Args:
                machine_id: 进度所属机器编号。
                cycle_id: 进度所属周期编号。
                stage: 当前周期阶段。
                status: 当前阶段状态。

            Returns:
                返回示例：
                    None  # OCR 完成或失败通知已登记
            """
            if stage == ProgressStage.CHARACTER_RECOGNITION:
                if status == ProgressStatus.SUCCESS:
                    ocr_completed.set()
                elif status == ProgressStatus.FAILED:
                    ocr_failed.set()
            elif (
                stage == ProgressStage.IMAGE_CAPTURE
                and status == ProgressStatus.FAILED
            ):
                ocr_failed.set()

        def report_fatal_error(error: Exception) -> None:
            """记录采集或识别后台任务的异常。

            Args:
                error: 后台任务产生的异常。

            Returns:
                返回示例：
                    None  # 异常已登记供主流程检查
            """
            fatal_errors.append(error)
            ocr_failed.set()

        # 为本次单机模拟创建采集专用线程池。
        capture_executor = ThreadPoolExecutor(max_workers=1)

        # 模拟相机按图片顺序送帧。
        camera = Camera(
            machine_id=machine_config.machine_id,
            machine_name=machine_config.machine_name,
            camera_timeout_ms=config.camera_timeout_ms,
            publish_event=publish_event,
            on_system_failure=report_fatal_error,
            capture_executor=capture_executor,
            capture_timeout_ms=config.capture_timeout_ms,
            qualified_frame_count=config.capture_qualified_frame_count,
        )
        camera.sdk_camera = SimulatedCameraSdk(machine_config.camera_serial, frames)

        # 将手动注入的读数接入现有周期队列。
        machine = MachineRuntime(
            machine_config,
            config,
            camera,
            InjectedFrequencySource(),
            TextRecognizer(PROJECT_DIRECTORY / "config"),
            database,
            publish_event,
            notify_progress,
            report_fatal_error,
            asyncio.Event(),
        )
        # 初始化真实 OCR，并启动机器事件处理任务。
        await run_blocking_operation(machine.text_recognizer.initialize)
        machine.initialized = True
        worker_task = asyncio.create_task(machine.listen_events())

        # 发送 START 事件并取得新建的周期。
        await publish_and_wait(RuntimeEvent(
            EventType.MACHINE_STARTED, machine_config.machine_id
        ))
        cycle = machine.active_cycle
        if cycle is None:
            raise RuntimeError("模拟 START 未创建周期")
        cycle_id = cycle.cycle_id
        # 等待 OCR 完成或失败，同时检查机器事件任务是否提前退出。
        ocr_ready_task = asyncio.create_task(ocr_completed.wait())
        ocr_failed_task = asyncio.create_task(ocr_failed.wait())
        try:
            completed_tasks, _ = await asyncio.wait(
                (ocr_ready_task, ocr_failed_task, worker_task),
                timeout=config.ocr_result_timeout_ms / 1000 + 5,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if worker_task in completed_tasks:
                worker_task.result()
                raise RuntimeError("机器事件 worker 提前结束")
            if ocr_failed_task in completed_tasks:
                if fatal_errors:
                    raise fatal_errors[0]
                raise RuntimeError("真实 OCR 处理失败")
            if ocr_ready_task not in completed_tasks:
                raise TimeoutError("等待真实 OCR 完成超时")
        finally:
            ocr_ready_task.cancel()
            ocr_failed_task.cancel()
            await asyncio.gather(
                ocr_ready_task, ocr_failed_task, return_exceptions=True
            )

        # 核对本轮真实 OCR 终选结果与目标场景一致。
        ocr_result = cycle.ocr_result
        if ocr_result is None:
            raise RuntimeError("真实 OCR 未产生本轮结果")
        if scenario == "normal" and ocr_result.review_reason is not None:
            raise RuntimeError(f"正常场景实际需要复核：{ocr_result.review_reason}")
        if scenario == "review" and ocr_result.review_reason is None:
            raise RuntimeError("待复核场景实际没有产生 OCR 复核原因")
        ocr_review_reason = ocr_result.review_reason

        # 发送有效频率，并确认它已进入当前周期。
        measurement = FrequencyMeasurement(
            cycle_id, machine_config.frequency_meter_serial, 50.0
        )
        await publish_and_wait(RuntimeEvent(
            EventType.FREQUENCY_MEASURED,
            machine_config.machine_id,
            cycle_id,
            FrequencyReading(measurement),
        ))
        if cycle.measurement_frequencies[-1] != measurement:
            raise RuntimeError("模拟频率未进入本轮周期")
        # 发送 CLOSE 事件，正常结束本轮周期。
        await publish_and_wait(RuntimeEvent(
            EventType.MACHINE_CLOSED, machine_config.machine_id, cycle_id
        ))

        # 等待本轮后台保存完成后再读取正式记录。
        cycle_context = machine.cycle_contexts.get(cycle_id)
        if cycle_context is not None and cycle_context.result_storage_task is not None:
            await cycle_context.result_storage_task
        if fatal_errors:
            raise fatal_errors[0]

        # 读取刚保存的周期记录。
        cycle_record_service = CycleRecordService(
            CycleRecordRepo(config.database_path)
        )
        record = cycle_record_service.get_record(cycle_id)["record"]
        if record is None:
            raise RuntimeError("周期记录没有写入业务库")
        # 按本轮配置的格式读取已保存证据。
        evidence_directory = Path(record["evidence_directory"])
        evidence_paths = sorted(evidence_directory.glob(f"*.{evidence_image_format}"))

        # 核对复核状态、最终频率和证据图片是否与场景一致。
        expected_review = scenario == "review"
        if record["needs_review"] != expected_review:
            raise RuntimeError("历史记录复核状态与真实 OCR 结果不一致")
        if record["final_frequency_hz"] != 50.0:
            raise RuntimeError("历史记录没有保存模拟有效频率")
        if not evidence_directory.is_dir() or not evidence_paths:
            raise RuntimeError("本轮证据图片没有保存")
        if expected_review:
            if record["review_reason"] != ocr_review_reason:
                raise RuntimeError("历史复核原因与真实 OCR 结果不一致")
            if "缺少频率" in record["review_reason"]:
                raise RuntimeError("历史复核原因错误地包含缺少频率")
        elif not record["recognized_lines"]:
            raise RuntimeError("正常记录缺少最终 OCR 文字")

        # 输出刚完成的周期结果供历史页面核对。
        return {
            "cycle_id": cycle_id,
            "machine_id": record["machine_id"],
            "recognized_lines": record["recognized_lines"],
            "backup_lines": record["backup_lines"],
            "needs_review": record["needs_review"],
            "final_frequency_hz": record["final_frequency_hz"],
            "review_reason": record["review_reason"],
            "evidence_directory": str(evidence_directory),
            "evidence_image_format": evidence_image_format,
            "evidence_count": len(evidence_paths),
        }
    finally:
        try:
            # 停止本轮仍在运行的相机与识别任务。
            if machine is not None:
                try:
                    await run_blocking_operation(machine.text_recognizer.close)
                finally:
                    await machine.release_resources("PROGRAM_FAILED")
        finally:
            # 取消机器事件任务，并清空尚未处理的事件。
            if worker_task is not None:
                worker_task.cancel()
                await asyncio.gather(worker_task, return_exceptions=True)
                machine.discard_pending_events()

            # 等待模拟采集线程退出并关闭线程池。
            if capture_executor is not None:
                await run_blocking_operation(capture_executor.shutdown, wait=True)

            # 关闭数据库并释放进程锁。
            database.close()


def run_simulation_cli() -> None:
    """解析开发场景，运行一轮模拟并打印真实历史结果。

    Args:
        无外部参数。

    Returns:
        返回示例：
            None  # 本轮结果已打印，失败时抛出异常
    """
    argument_parser = argparse.ArgumentParser(description="使用真实 OCR 模拟一轮周期")
    argument_parser.add_argument("scenario", choices=("normal", "review"))
    argument_parser.add_argument("--input-is-roi", action="store_true", help="输入已裁剪，跳过数据库单机 ROI 裁剪")
    arguments = argument_parser.parse_args()
    result = asyncio.run(run_cycle_simulation(arguments.scenario, input_is_roi=arguments.input_is_roi))
    print(f"周期编号：{result['cycle_id']}")
    print(f"机器编号：{result['machine_id']}")
    print(f"OCR 结果：{result['recognized_lines']}")
    print(f"备用检索文字：{result['backup_lines']}")
    print(f"状态：{'待复核' if result['needs_review'] else '正常'}")
    print(f"最终频率：{result['final_frequency_hz']:.1f} Hz")
    print(f"复核原因：{result['review_reason'] or '--'}")
    print(f"证据目录：{result['evidence_directory']}")
    print(f"证据格式：{result['evidence_image_format'].upper()}")
    print(f"证据数量：{result['evidence_count']}")


if __name__ == "__main__":
    run_simulation_cli()

