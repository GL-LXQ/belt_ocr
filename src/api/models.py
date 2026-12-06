"""定义 HTTP 请求和可序列化的统一结果模型。"""

from datetime import date
from typing import Annotated, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, StringConstraints, TypeAdapter, WithJsonSchema
from pydantic import field_validator, model_validator

from src.config_util import DEFAULT_COLD_START_DURATION_MS, DEFAULT_COLD_START_INTERVAL_MS, MAX_DI_CHANNEL
from src.config_util import ModelReviewSettings
from src.enums import AbnormalHandlingStatus


ResponseData = TypeVar("ResponseData")
DiChannel = Annotated[int, Field(strict=True, ge=0, le=MAX_DI_CHANNEL)]


class ApiResult(BaseModel, Generic[ResponseData]):
    """固定成功标志、JSON 数据和用户可读提示。"""

    success: bool
    data: ResponseData | None = None
    message: str = ""


class RecordPageData(BaseModel):
    """历史页在可读月份中的分页结果，以及本次未能读取的月份。"""

    records: list[dict[str, JsonValue]]
    page: int
    page_size: int
    total: int
    total_capped: bool
    total_pages: int
    unavailable_months: list[str]


class GpuMemoryStatus(BaseModel):
    """定义 GPU 显存查询接口的响应数据。"""

    available: bool
    used_gb: float | None
    total_gb: float | None
    peak_gb: float | None


class DiskStatus(BaseModel):
    """定义证据存储磁盘查询接口的响应数据。"""

    available: bool
    volume: str | None
    total_bytes: int | None
    used_bytes: int | None
    free_bytes: int | None
    status: Literal["normal", "warning", "critical", "unavailable"]


class MachineInput(BaseModel):
    """限制机器配置写入字段和基础输入长度。"""

    model_config = ConfigDict(extra="forbid")
    machine_name: str = Field(min_length=1, max_length=200)
    camera_serial: str = Field(min_length=1, max_length=200)
    frequency_meter_serial: str = Field(min_length=1, max_length=200)
    di_channel: DiChannel
    enabled: StrictBool = True
    remark: str | None = Field(default=None, max_length=2000)
    roi_x: int | None = Field(default=None, strict=True)
    roi_y: int | None = Field(default=None, strict=True)
    roi_width: int | None = Field(default=None, strict=True)
    roi_height: int | None = Field(default=None, strict=True)
    motion_roi_top: int | None = Field(default=None, strict=True)
    motion_roi_bottom: int | None = Field(default=None, strict=True)
    capture_fps: float | None = Field(default=None, strict=True)
    cold_start_duration_ms: int = Field(default=DEFAULT_COLD_START_DURATION_MS, strict=True, ge=0)
    cold_start_interval_ms: int = Field(default=DEFAULT_COLD_START_INTERVAL_MS, strict=True, gt=0)
    frequency_roi_x: int | None = Field(default=None, strict=True)
    frequency_roi_y: int | None = Field(default=None, strict=True)
    frequency_roi_width: int | None = Field(default=None, strict=True)
    frequency_roi_height: int | None = Field(default=None, strict=True)
    frequency_exposure: float | None = Field(default=None, strict=True)

    @field_validator("capture_fps")
    @classmethod
    def validate_capture_fps_presence(cls, value: float | None) -> float:
        """拒绝显式提交空值，省略帧率时保留原配置。"""
        if value is None:
            raise ValueError("固定帧率不能为 null。")
        return value


class MachineUpdateInput(MachineInput):
    """修改机台时可省略已有 DI 绑定。"""

    # None 只标记省略，接口文档与实际请求均只接受整数。
    di_channel: Annotated[
        DiChannel | None, WithJsonSchema(TypeAdapter(DiChannel).json_schema()),
    ] = Field(default_factory=lambda: None)

    @field_validator("di_channel")
    @classmethod
    def validate_di_channel_presence(cls, value: int | None) -> int:
        """拒绝显式清空通道，省略字段时保留原值。"""
        if value is None:
            raise ValueError("DI 通道不能为 null。")
        return value


class ReviewItem(BaseModel):
    """保存人工输入区域对应的类别和文字。"""

    model_config = ConfigDict(extra="forbid")
    category: Literal["long", ">8", "8", "3", "2"]
    text: str


class FrequencyInput(BaseModel):
    """接收必填的频率修订字段，支持十进制文本、JSON 数字和空值。"""

    model_config = ConfigDict(extra="forbid")
    reviewed_frequency_hz: str | int | float | None

    @field_validator("reviewed_frequency_hz", mode="before")
    @classmethod
    def validate_frequency_type(cls, value):
        """只接受空值、文本和数值。"""
        if value is not None and type(value) not in (str, int, float):
            raise ValueError("频率必须是十进制数或空值。")
        return value


class RecordEditInput(FrequencyInput):
    """保存正常或已复核周期的事后文字与频率修改。"""

    model_config = ConfigDict(extra="forbid")
    reviewed_items: list[ReviewItem] | None = None
    reviewed_frequency_hz: str | int | float | None = None

    @model_validator(mode="after")
    def validate_edit_fields(self) -> "RecordEditInput":
        """要求至少提交文字或频率中的一项修订。"""
        has_text = self.reviewed_items is not None
        has_frequency = "reviewed_frequency_hz" in self.model_fields_set
        if not has_text and not has_frequency:
            raise ValueError("请至少提供文字或频率修订内容。")
        return self


class ReviewInput(FrequencyInput):
    """保存本次人工复核文字、频率和最终留存证据图片。"""

    model_config = ConfigDict(extra="forbid")
    reviewed_frequency_hz: str | int | float | None = None
    edited_text: str | None = Field(default=None, max_length=20000)
    reviewed_items: list[ReviewItem] | None = None
    selected_image_ids: list[str]

    @model_validator(mode="after")
    def validate_review_format(self) -> "ReviewInput":
        """拒绝同时提供两种人工文字格式的请求。"""
        if self.edited_text is not None and self.reviewed_items is not None:
            raise ValueError("人工复核不能同时提交纯文本和分类文字。")
        return self

    @field_validator("selected_image_ids")
    @classmethod
    def validate_selected_image_ids(cls, image_ids: list[str]) -> list[str]:
        """拒绝没有留存图片的复核请求。"""
        if not image_ids:
            raise ValueError("请至少选择一张留存证据图片。")
        return image_ids


CycleIdentifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class ModelReviewCyclesInput(BaseModel):
    """当前页提交的周期集合。"""

    model_config = ConfigDict(extra="forbid")
    cycle_ids: list[CycleIdentifier] = Field(min_length=1)

    @field_validator("cycle_ids")
    @classmethod
    def validate_cycle_ids(cls, cycle_ids: list[str]) -> list[str]:
        """去重后限定为一个历史页的最大容量。"""
        unique_cycle_ids = list(dict.fromkeys(cycle_ids))
        if len(unique_cycle_ids) > 200:
            raise ValueError("一次最多处理 200 条周期记录。")
        return unique_cycle_ids


class StopModelReviewInput(BaseModel):
    """指定操作员正在查看的预审任务。"""

    model_config = ConfigDict(extra="forbid")
    job_id: str = Field(min_length=1)


class ModelReviewConfirmationEntry(BaseModel):
    """锁定操作员确认过的周期和建议版本。"""

    model_config = ConfigDict(extra="forbid")
    cycle_id: CycleIdentifier
    revision: str = Field(min_length=1)


class ModelReviewConfirmationInput(BaseModel):
    """逐条确认已预览的模型建议。"""

    model_config = ConfigDict(extra="forbid")
    entries: list[ModelReviewConfirmationEntry] = Field(min_length=1, max_length=200)

    @field_validator("entries")
    @classmethod
    def validate_entries(cls, entries: list[ModelReviewConfirmationEntry]) -> list[ModelReviewConfirmationEntry]:
        """同一个确认请求内每个周期只提交一次。"""
        if len({entry.cycle_id for entry in entries}) != len(entries):
            raise ValueError("批量确认不能包含重复的周期记录。")
        return entries


class AbnormalHandlingInput(BaseModel):
    """指定异常事件的人工处理目标状态。"""

    model_config = ConfigDict(extra="forbid")
    handling_status: AbnormalHandlingStatus


class AbnormalEventFilters(BaseModel):
    """与异常列表共用的批量处理范围。"""

    model_config = ConfigDict(extra="forbid")
    machine_id: str | None = None
    system_only: bool = False
    cycle_id: str | None = None
    keyword: str | None = Field(default=None, max_length=500)
    start_date: date | None = None
    end_date: date | None = None
    handling_status: AbnormalHandlingStatus | None = None


class AbnormalBatchHandlingInput(BaseModel):
    """明确选择勾选记录或已应用的筛选条件。"""

    model_config = ConfigDict(extra="forbid")
    abnormal_event_ids: list[Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]] | None = Field(
        default=None, min_length=1,
    )
    filters: AbnormalEventFilters | None = None

    @model_validator(mode="after")
    def validate_scope(self) -> "AbnormalBatchHandlingInput":
        """仅接收一种明确指定的处理范围。"""
        if (self.abnormal_event_ids is None) == (self.filters is None):
            raise ValueError("请选择事件编号或当前筛选条件。")
        return self


class ConfigurationInput(BaseModel):
    """传递业务服务允许修改的配置字段。"""

    model_config = ConfigDict(extra="forbid")
    settings: dict[str, JsonValue]


class ConfigurationSaveInput(ConfigurationInput):
    """要求配置保存携带读取版本，避免多个窗口互相覆盖。"""

    revision: str = Field(pattern=r"^[0-9a-f]{64}$")


class RuntimeMachine(BaseModel):
    """定义实时机器卡片和现场占用状态。"""

    id: str
    machine_name: str
    camera_serial: str
    frequency_meter_serial: str
    enabled: bool
    roi_x: int = 0
    roi_y: int = 436
    roi_width: int = 1280
    roi_height: int = 192
    capture_fps: float | None = None
    remark: str = ""
    created_at: str | None = None
    updated_at: str | None = None
    camera_state: str
    camera_error: str
    failure_reason: str = ""
    status: Literal["online", "offline", "fault"]
    warning: str
    warning_version: int = Field(default=0, ge=0)
    active_cycle_id: str | None
    waiting_cycle_reset: bool
    inflight_count: int = Field(ge=0)


class RuntimeCycle(BaseModel):
    """定义按周期编号隔离的周期阶段、结果和频率。"""

    machine_id: str
    cycle_id: str
    state: Literal["RUNNING", "SAVING_RESULT", "COMMITTED", "FAILED"]
    onsite_phase_closed: bool
    stages: dict[
        Literal["cycle_start", "image_capture", "frequency_collection", "character_recognition", "evidence_storage"],
        Literal["running", "success", "failed"],
    ]
    recognized_lines: list[str]
    final_frequency_hz: float | None
    start_time: str | None
    finish_time: str | None
    errors: list[str]


class ModelReviewProgress(BaseModel):
    """展示当前模型任务，空闲时保留最近一次终态。"""

    job_id: str | None = None
    status: Literal["idle", "running", "stopping", "cleanup_failed"] = "idle"
    source: Literal["manual", "automatic"] | None = None
    total: int = Field(default=0, ge=0)
    processed: int = Field(default=0, ge=0)
    succeeded: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    skipped: int = Field(default=0, ge=0)
    error: str = ""


class RuntimeSnapshot(BaseModel):
    """定义 HTTP 和每次 SSE 事件共用的完整恢复快照。"""

    status: Literal["stopped", "starting", "running", "stopping", "failed"]
    running: bool
    failure: str
    failure_summary: str = ""
    cleanup_failed: bool = False
    started_at: str | None
    io_status: Literal["connected", "disconnected"] | None = None
    sequence: int = Field(ge=0)
    abnormal_events_revision: int = Field(default=0, ge=0)
    abnormal_events_latest_id: int = Field(default=0, ge=0)
    model_review: ModelReviewProgress = Field(default_factory=ModelReviewProgress)
    model_review_settings: ModelReviewSettings = Field(default_factory=ModelReviewSettings)
    model_review_revision: int = Field(default=0, ge=0)
    machines: list[RuntimeMachine]
    cycles: list[RuntimeCycle]


class RuntimeConflict(BaseModel):
    """为命令互斥弹窗保留稳定阻塞原因及当前快照。"""

    blocker: Literal[
        "monitoring_active", "monitoring_stopping", "monitoring_cleanup_failed",
        "model_review_active", "model_review_stopping", "model_review_cleanup_failed", "closing",
    ]
    snapshot: RuntimeSnapshot
