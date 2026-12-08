"""定义事件、采集结果和周期状态。"""

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from uuid import uuid4
from datetime import datetime, timezone

from src.camera.hikrobot_sdk import CameraFrame
from src.config_util import DEFAULT_CAMERA_REGION

from src.enums import OCRState, FrequencyState, CycleState, EventType


@dataclass(frozen=True)
class RuntimeEvent:
    """送入机器事件队列的一条业务事件。"""

    event_type: EventType  # 事件类型
    machine_id: str  # 事件归属的机器编号
    cycle_id: str | None = None  # 事件所属的周期编号，机器级事件为空
    payload: Any = None  # 事件携带的业务数据
    event_id: str = field(default_factory=lambda: uuid4().hex)  # 本次事件的唯一编号
    acknowledgement: asyncio.Future[str | None] | None = None  # 处理回执，中断时携带实际受影响的周期编号

    # 事件创建时的 UTC 时间。
    occurred_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    # 事件路由入队时的 UTC 时间。
    received_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    received_monotonic: float = field(default_factory=time.monotonic)  # 事件路由入队时的单调时间
    traceback_text: str | None = None  # 失败现场的真实 Python 堆栈
    signal_sequence: int | None = None  # 本机 START / CLOSE 的入队顺序


# 事件路由入口的函数类型，接收事件并异步返回。
PublishEvent = Callable[[RuntimeEvent], Awaitable[None]]


@dataclass(frozen=True)
class CycleFrame:
    """保存原始相机帧及其周期、采集编号和接收时间。"""

    cycle_id: str  # 本帧所属的周期编号
    capture_id: str  # 本轮采集编号，用于生成图片编号
    camera_serial: str  # 拍到本帧的相机序列号
    frame_id: str  # 本帧在本轮内的唯一图片编号
    captured_at: str  # 本帧接收时刻换算出的 UTC 时间
    captured_monotonic: float  # 本帧接收时的单调时间
    camera_frame: CameraFrame = field(repr=False)  # 本帧的原始图像及像素格式
    sensor_roi_y: int = DEFAULT_CAMERA_REGION[1]  # 相机 ROI 在传感器上的起始行


@dataclass(frozen=True)
class FrequencyMeasurement:
    """保存当前周期收到的一条有效频率读数。"""

    cycle_id: str  # 读数所属的周期编号
    frequency_meter_serial: str  # 产生本读数的频率仪序列号
    value_hz: float  # 读数频率，单位赫兹


@dataclass(frozen=True)
class OCRResult:
    """保存本轮最终文字、证据图片或待复核原始帧。"""

    recognized_lines: tuple[str, ...]  # 按终选顺序排列的规范化正式识别文字
    selected_frames: tuple[CycleFrame, ...]  # 最终选中的内存图片
    line_frame_ids: tuple[tuple[str, ...], ...]  # 每条文字对应的证据图片编号
    review_frames: tuple[CycleFrame, ...] = ()  # 按 OCR 复核原因选出的原始证据帧
    review_reason: str | None = None  # 待复核原因
    recognized_confidences: tuple[float, ...] = ()  # 与最终文字按索引对应的原始识别置信度
    backup_lines: tuple[str, ...] = ()  # 按票序保留的长文本和 8 位备用编号
    recognized_vote_count: int = 0  # 入选正式字的累计有效票数

    @property
    def evidence_frame_ids(self) -> tuple[str, ...]:
        """按正式文字顺序返回去重的来源帧编号。"""
        return tuple(dict.fromkeys(frame_id for sources in self.line_frame_ids for frame_id in sources))


@dataclass(frozen=True)
class CaptureResult:
    """保存成功采集的全部原始帧和统计。"""

    frames: tuple[CameraFrame, ...] = field(default=(), repr=False)  # 本轮全部原始帧
    statistics: dict = field(default_factory=dict)  # 本轮采集统计


@dataclass
class Cycle:
    """保存一次受理 START 后的周期身份、状态和业务数据。"""

    cycle_id: str  # 本轮周期编号
    machine_id: str  # 本轮归属的机器编号
    camera_serial: str  # 本轮使用的相机序列号
    frequency_meter_serial: str  # 本轮使用的频率仪序列号
    capture_id: str  # 本轮采集编号，用于生成图片编号
    start_time: str  # 本轮创建时的 UTC 时间
    capture_start_time: float  # START 接收时的单调时间，直接调用启动时记录当前时间
    capture_stop_time: float | None = None  # 本轮相机采集图片的停止截止时间，关闭或中断时记录，单调时钟秒数
    finish_time: str | None = None  # 本轮准备保存结果或处理失败时的 UTC 时间
    state: CycleState = CycleState.RUNNING  # 本轮任务的整体处理状态
    capture_summary: dict = field(default_factory=dict)  # 本轮相机采集汇总，包含帧数、耗时和错误信息
    ocr_state: OCRState = OCRState.WAITING  # 本轮文字识别状态
    ocr_result: OCRResult | None = None  # 本轮终选后的文字与图片
    measurement_frequencies: list[FrequencyMeasurement] = field(default_factory=list)  # 本轮收到的频率明细
    frequency_state: FrequencyState = FrequencyState.RUNNING  # 频率采集生命周期，仅 RUNNING 接收读数
    final_frequency: FrequencyMeasurement | None = None  # 本轮频率采集结束时选定的最终频率
    errors: list[str] = field(default_factory=list)  # 本轮累计的错误原因
