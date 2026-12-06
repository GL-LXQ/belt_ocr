"""验证新周期按现场开始日期保存证据目录，并将实际路径写入数据库。"""

import asyncio
import errno
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import time
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from src import evidence_storage
from src.config_util import AppConfig, MachineConfig
from src.database import Database, initialize_database_schema
from src.enums import CycleState, EventType, FrequencyState, OCRState, ProgressStage, ProgressStatus
from src.exceptions import EvidenceWriteError, ImageEncodingError, MonthSchemaError
from src.frequency_adapter import FrequencyAdapter
from src.logging_config import RuntimeLogFormatter
from src.models import Cycle, CycleFrame, FrequencyMeasurement, OCRResult
from src.repo import cycle_record_repo
from src.repo.cycle_record_repo import CycleRecordRepo
from src.runtime import machine_runtime as machine_runtime_module
from src.runtime.machine_runtime import CycleContext, MachineRuntime
from src.runtime.system_runtime import SystemRuntime
from src.service.cycle_record_service import CycleRecordService
from src.service.evidence_service import EvidenceService
from test_ocr_failure_audit import ocr_environment


@pytest.fixture
def onsite_clock(monkeypatch):
    """固定现场时区和保存时刻，保留真实的开始时间转换。"""
    clock = SimpleNamespace(
        current=datetime(2026, 10, 19, 3, 0, 6, tzinfo=timezone.utc),
        local_timezone=timezone(timedelta(hours=9)),
    )

    class OnsiteDateTime(datetime):
        @classmethod
        def now(cls, target_timezone=None):
            return clock.current.astimezone(target_timezone)

        def astimezone(self, target_timezone=None):
            if target_timezone is None:
                target_timezone = clock.local_timezone
            return super().astimezone(target_timezone)

    monkeypatch.setattr(machine_runtime_module, "datetime", OnsiteDateTime)
    monkeypatch.setattr(cycle_record_repo, "datetime", OnsiteDateTime)
    return clock


@pytest.fixture(params=["jpg", "bmp"])
def evidence_runtime(tmp_path, request):
    """创建临时数据库，并以真实保存流程构造机器运行对象。"""
    # 使用独立配置根目录和临时 SQLite 数据库。
    configuration = AppConfig(
        database_path=tmp_path / "runtime.db",
        evidence_directory=tmp_path / "configured-evidence",
        mvs_development_directory=tmp_path,
        evidence_image_format=request.param,
    )
    initialize_database_schema(configuration.database_path)
    database = Database(configuration)
    failures = []

    # 在实际入库前检查本轮证据已经完整写入。
    write_record = database.write_cycle_record

    def write_after_images(record):
        image_paths = tuple(record.evidence_directory.iterdir())
        assert image_paths
        for image_path in image_paths:
            assert image_path.read_bytes() == b"encoded-image"
        write_record(record)

    database.write_cycle_record = Mock(side_effect=write_after_images)

    # 只替换相机编码与现场依赖，保留结果保存和数据库写入。
    def create_machine(machine_id):
        machine_configuration = MachineConfig(
            machine_id, f"机器{machine_id}", f"CAMERA{machine_id}", "FREQUENCY"
        )
        publish_event = AsyncMock()
        return MachineRuntime(
            machine_config=machine_configuration,
            config=configuration,
            camera=SimpleNamespace(encode_image=Mock(return_value=b"encoded-image")),
            frequency_adapter=FrequencyAdapter(machine_configuration, configuration, publish_event),
            text_recognizer=SimpleNamespace(
                has_pending_operation=Mock(return_value=False)
            ),
            database=database,
            publish_event=publish_event,
            notify_cycle_progress=None,
            on_system_failure=failures.append,
            state_changed=asyncio.Event(),
        )

    yield SimpleNamespace(
        configuration=configuration,
        database=database,
        failures=failures,
        create_machine=create_machine,
    )
    database.close()


def create_closed_cycle(machine, cycle_id, start_time):
    """登记现场已关闭且 OCR 已完成的周期，准备保存两张证据。"""
    # 保留周期原始身份、开始时间及已完成的现场状态。
    cycle = Cycle(
        cycle_id=cycle_id,
        machine_id=machine.machine_config.machine_id,
        camera_serial=machine.machine_config.camera_serial,
        frequency_meter_serial=machine.machine_config.frequency_meter_serial,
        capture_id=f"capture-{cycle_id}",
        start_time=start_time,
        capture_start_time=1.0,
        capture_stop_time=2.0,
        ocr_state=OCRState.COMPLETED,
        frequency_state=FrequencyState.SUCCESS,
    )
    cycle.final_frequency = FrequencyMeasurement(cycle_id, "FREQUENCY", 50.0)
    cycle.measurement_frequencies.append(cycle.final_frequency)

    # 为本轮准备两个独立编号的已选证据帧。
    frames = tuple(
        CycleFrame(
            cycle_id=cycle_id,
            capture_id=cycle.capture_id,
            camera_serial=cycle.camera_serial,
            frame_id=f"frame-{frame_number}",
            captured_at=start_time,
            captured_monotonic=1.0,
            camera_frame=object(),
        )
        for frame_number in (1, 2)
    )
    cycle.ocr_result = OCRResult(("12345678",), frames, (("frame-1", "frame-2"),))
    context = CycleContext(cycle)
    machine.cycle_contexts[cycle_id] = context
    return context


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "local_offset_hours, start_time, finish_time, expected_date",
    [
        (
            9,
            "2026-10-19T03:00:00+00:00",
            "2026-10-19T03:00:06+00:00",
            ("2026", "10", "19"),
        ),
        (
            9,
            "2026-02-02T23:00:00+00:00",
            "2026-02-02T23:00:06+00:00",
            ("2026", "02", "03"),
        ),
        (
            9,
            "2026-10-19T14:59:58+00:00",
            "2026-10-19T15:00:02+00:00",
            ("2026", "10", "20"),
        ),
        (
            9,
            "2026-10-31T14:59:58+00:00",
            "2026-10-31T15:00:02+00:00",
            ("2026", "11", "01"),
        ),
        (
            9,
            "2026-12-31T14:59:58+00:00",
            "2026-12-31T15:00:02+00:00",
            ("2027", "01", "01"),
        ),
        (
            9,
            "2025-12-31T15:30:00+00:00",
            "2025-12-31T15:30:06+00:00",
            ("2026", "01", "01"),
        ),
        (
            -5,
            "2026-10-20T04:59:58+00:00",
            "2026-10-20T05:00:02+00:00",
            ("2026", "10", "20"),
        ),
        (
            -5,
            "2026-11-01T04:59:58+00:00",
            "2026-11-01T05:00:02+00:00",
            ("2026", "11", "01"),
        ),
        (
            -5,
            "2027-01-01T04:59:58+00:00",
            "2027-01-01T05:00:02+00:00",
            ("2027", "01", "01"),
        ),
    ],
)
async def test_saved_evidence_uses_local_finish_date_and_matches_database(
    evidence_runtime,
    onsite_clock,
    local_offset_hours,
    start_time,
    finish_time,
    expected_date,
):
    # 设置现场时区，并让保存时刻独立于周期开始日期。
    onsite_clock.local_timezone = timezone(timedelta(hours=local_offset_hours))
    onsite_clock.current = datetime.fromisoformat(finish_time)
    machine = evidence_runtime.create_machine("1")
    context = create_closed_cycle(machine, "cycle-1", start_time)

    # 运行真实结果保存流程，等待图片与 SQLite 事务完成。
    await machine.try_finalize_cycle_result(context.cycle)
    await context.result_storage_task
    expected_directory = evidence_runtime.configuration.evidence_directory.joinpath(
        *expected_date, "1", "cycle-1"
    )
    service = CycleRecordService(
        CycleRecordRepo(evidence_runtime.configuration.database_path)
    )

    # 数据库保存完整新路径，证据查看直接读取该目录。
    record = service.get_record("cycle-1")["record"]
    assert record["evidence_directory"] == str(expected_directory)
    month_path = service.cycle_record_repo.find_record_month("cycle-1")
    assert month_path.name == f"{expected_date[0]}-{expected_date[1]}.sqlite3"
    assert record["start_time"] == start_time
    assert record["finish_time"] == finish_time
    assert context.cycle.state == CycleState.COMMITTED
    images, state = EvidenceService(service).list_files("cycle-1")
    assert state == "available"
    assert {image.path for image in images} == {
        expected_directory / f"frame-1.{machine.config.evidence_image_format}",
        expected_directory / f"frame-2.{machine.config.evidence_image_format}",
    }
    evidence_runtime.database.write_cycle_record.assert_called_once()
    assert evidence_runtime.failures == []


@pytest.mark.asyncio
async def test_machine_and_cycle_evidence_directories_stay_isolated(
    evidence_runtime, onsite_clock, caplog
):
    # 同时接收运行期和后台证据保存日志。
    caplog.set_level(logging.DEBUG, logger=machine_runtime_module.__name__)
    caplog.set_level(logging.DEBUG, logger=evidence_storage.__name__)

    # 为两台机器分别准备同日的两个周期。
    contexts = []
    storage_tasks = []
    for machine_id in ("1", "2"):
        machine = evidence_runtime.create_machine(machine_id)
        for cycle_number in (1, 2):
            context = create_closed_cycle(
                machine,
                f"cycle-{machine_id}-{cycle_number}",
                "2026-10-19T03:00:00+00:00",
            )
            contexts.append(context)
            await machine.try_finalize_cycle_result(context.cycle)
            storage_tasks.append(context.result_storage_task)

    # 并发保存到同一证据根目录，等待全部数据库事务结束。
    await asyncio.gather(*storage_tasks)
    await asyncio.sleep(0)
    repository = CycleRecordRepo(evidence_runtime.configuration.database_path)
    saved_directories = set()

    # 每个周期的目录只包含本轮选中的图片。
    for context in contexts:
        record = repository.get_record(context.cycle.cycle_id)
        expected_directory = (
            evidence_runtime.configuration.evidence_directory
            / "2026" / "10" / "19"
            / context.cycle.machine_id / context.cycle.cycle_id
        )
        assert record["evidence_directory"] == str(expected_directory)
        assert {path.name for path in expected_directory.iterdir()} == {
            f"frame-1.{evidence_runtime.configuration.evidence_image_format}",
            f"frame-2.{evidence_runtime.configuration.evidence_image_format}",
        }
        saved_directories.add(record["evidence_directory"])
    assert len(saved_directories) == 4
    assert evidence_runtime.failures == []

    # 四个交错周期各自保留完整身份和全部保存、释放日志。
    formatter = RuntimeLogFormatter(detailed=True)
    log_messages = [formatter.format(record) for record in caplog.records]
    for context in contexts:
        cycle = context.cycle
        identity = f"[machine_id={cycle.machine_id} cycle_id={cycle.cycle_id}]"
        cycle_messages = [message for message in log_messages if identity in message]
        assert len(cycle_messages) == 5
        assert sum("证据保存统计" in message for message in cycle_messages) == 1
        assert sum("周期结果已保存" in message for message in cycle_messages) == 1
        assert sum("周期结束，结果：成功" in message for message in cycle_messages) == 1
        assert sum("周期资源已释放" in message for message in cycle_messages) == 1

    # 证据存储直接使用所属记录的机器和周期身份。
    storage_records = [
        record for record in caplog.records
        if record.name == evidence_storage.__name__
    ]
    assert {
        (record.machine_id, record.cycle_id) for record in storage_records
    } == {
        (context.cycle.machine_id, context.cycle.cycle_id) for context in contexts
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("business_case", ["normal", "ocr_review", "frequency_missing"])
async def test_image_format_keeps_original_evidence_selection(
    evidence_runtime, onsite_clock, business_case, caplog
):
    # 接收实际结果保存、证据统计和资源释放日志。
    caplog.set_level(logging.DEBUG, logger=machine_runtime_module.__name__)
    caplog.set_level(logging.DEBUG, logger=evidence_storage.__name__)

    # 准备已选证据和本轮另外采集的原始帧。
    machine = evidence_runtime.create_machine("1")
    context = create_closed_cycle(machine, "cycle-1", "2026-10-19T03:00:00+00:00")
    selected_frames = context.cycle.ocr_result.selected_frames
    additional_frames = tuple(
        replace(frame, frame_id=f"frame-{frame_number}", camera_frame=object())
        for frame, frame_number in zip(selected_frames, (3, 4))
    )
    review_frames = (selected_frames[0], *additional_frames)

    # OCR 待复核时使用识别器给出的复核证据。
    review_reason = "无法确定文字方向" if business_case == "ocr_review" else None
    context.cycle.ocr_result = replace(
        context.cycle.ocr_result,
        review_frames=review_frames,
        review_reason=review_reason,
    )
    if business_case == "frequency_missing":
        context.cycle.final_frequency = None
        context.cycle.measurement_frequencies.clear()
        context.cycle.frequency_state = FrequencyState.FAILED

    # 等待后台保存和任务回调结束。
    await machine.try_finalize_cycle_result(context.cycle)
    storage_task = context.result_storage_task
    await storage_task
    await asyncio.sleep(0)

    # 图片数量、帧编号和编码输入始终遵循原有业务选择。
    repository = CycleRecordRepo(evidence_runtime.configuration.database_path)
    record = repository.get_record("cycle-1")
    saved_frames = review_frames if review_reason else selected_frames
    image_format = machine.config.evidence_image_format
    image_directory = evidence_runtime.configuration.evidence_directory.joinpath(
        "2026", "10", "19", "1", "cycle-1"
    )
    assert {image.name for image in image_directory.iterdir()} == {
        f"{frame.frame_id}.{image_format}" for frame in saved_frames
    }
    assert machine.camera.encode_image.call_count == len(saved_frames)
    for encode_call, frame in zip(
        machine.camera.encode_image.call_args_list, saved_frames
    ):
        assert encode_call.args == (frame.camera_frame,)
        assert encode_call.kwargs == {"image_format": image_format}

    # 周期记录保存复核状态，后台任务与图片引用均完成释放。
    assert record["needs_review"] == (business_case != "normal")
    assert context.cycle.state == CycleState.COMMITTED
    assert context.cycle.ocr_result is None
    assert context.result_storage_task is None
    assert "cycle-1" not in machine.cycle_contexts
    assert evidence_runtime.failures == []

    # 成功保存的复核状态与数据库一致，结束日志位于资源释放节点。
    review_messages = {
        "normal": "人工复核：否",
        "ocr_review": "人工复核：是，原因：无法确定文字方向",
        "frequency_missing": "人工复核：是，原因：缺少频率",
    }
    expected_events = (
        (logging.DEBUG, f"准备保存周期结果，证据：{len(saved_frames)}张"),
        (
            logging.DEBUG,
            f"证据保存统计，格式：{image_format.upper()}，图片：{len(saved_frames)}张，"
            f"已写入：{len(saved_frames)}张，编码：",
        ),
        (logging.INFO, "周期结果已保存，" + review_messages[business_case]),
        (logging.INFO, "周期结束，结果：成功"),
        (
            logging.DEBUG,
            "周期资源已释放，未结束周期：0/" + str(machine.config.max_inflight_cycles),
        ),
    )
    records = [
        log_record for log_record in caplog.records
        if log_record.name in {
            machine_runtime_module.__name__, evidence_storage.__name__
        }
    ]
    assert len(records) == len(expected_events)
    formatter = RuntimeLogFormatter(detailed=True)
    for log_record, (expected_level, expected_message) in zip(records, expected_events):
        assert log_record.levelno == expected_level
        formatted_message = formatter.format(log_record)
        assert "【机1·cycle-1】" + expected_message in formatted_message
        assert "[machine_id=1 cycle_id=cycle-1]" in formatted_message


@pytest.mark.asyncio
async def test_cycle_end_log_waits_for_resource_release(
    evidence_runtime, onsite_clock, monkeypatch, caplog
):
    """数据库已保存但图片仍待消费时，不提前记录周期结束。"""
    # 只控制机器运行时的单调时钟，保留异常记录使用的实际时间。
    clock = SimpleNamespace(seconds=2.0)
    monkeypatch.setattr(
        machine_runtime_module,
        "time",
        SimpleNamespace(monotonic=lambda: clock.seconds, time=time.time),
    )

    # 保留一项图片占用，让保存完成后的周期暂时无法释放。
    caplog.set_level(logging.DEBUG, logger=machine_runtime_module.__name__)
    machine = evidence_runtime.create_machine("1")
    context = create_closed_cycle(machine, "cycle-1", "2026-10-19T03:00:00+00:00")
    context.capture_result_pending = True

    # 运行真实保存流程，并等待保存任务回调完成。
    await machine.try_finalize_cycle_result(context.cycle)
    await context.result_storage_task
    await asyncio.sleep(0)
    repository = CycleRecordRepo(evidence_runtime.configuration.database_path)
    assert repository.get_record("cycle-1")["machine_id"] == "1"
    assert context.cycle.state == CycleState.COMMITTED
    assert context.result_storage_task is None

    # 剩余资源占用期间只记录保存成功，不记录结束或资源已释放。
    clock.seconds = 3.5
    machine.release_finished_cycle("cycle-1")
    assert machine.cycle_contexts["cycle-1"] is context
    assert sum("周期结果已保存" in record.getMessage() for record in caplog.records) == 1
    assert not any("周期结束" in record.getMessage() for record in caplog.records)
    assert not any("周期资源已释放" in record.getMessage() for record in caplog.records)

    # 消费图片后释放周期，并确认重复检查不产生重复结束日志。
    clock.seconds = 6.432
    context.capture_result_pending = False
    machine.release_finished_cycle("cycle-1")
    machine.release_finished_cycle("cycle-1")
    assert "cycle-1" not in machine.cycle_contexts
    assert context.cycle.ocr_result is None
    end_records = [
        record for record in caplog.records
        if record.getMessage().startswith("周期结束")
    ]
    resource_records = [
        record for record in caplog.records
        if record.getMessage().startswith("周期资源已释放")
    ]
    assert len(end_records) == len(resource_records) == 1

    # 结束和资源数量使用已释放周期的身份及当前容量。
    formatter = RuntimeLogFormatter(detailed=True)
    assert end_records[0].levelno == logging.INFO
    end_message = formatter.format(end_records[0])
    assert "【机1·cycle-1】周期结束，结果：成功，总耗时：5432ms" in end_message
    assert "[machine_id=1 cycle_id=cycle-1]" in end_message
    assert resource_records[0].levelno == logging.DEBUG
    resource_message = formatter.format(resource_records[0])
    assert "【机1·cycle-1】周期资源已释放，未结束周期：0/" in resource_message
    assert f"未结束周期：0/{machine.config.max_inflight_cycles}" in resource_message
    assert evidence_runtime.failures == []


@pytest.mark.asyncio
async def test_evidence_write_failure_does_not_log_success(
    evidence_runtime, onsite_clock, monkeypatch, caplog
):
    """部分证据写入失败时保留原故障流程，并只记录失败周期结束。"""
    # 控制本轮失败后的释放计时，异常记录继续使用实际时间。
    clock = SimpleNamespace(seconds=2.0)
    monkeypatch.setattr(
        machine_runtime_module,
        "time",
        SimpleNamespace(monotonic=lambda: clock.seconds, time=time.time),
    )

    # 接收本轮保存统计及失败流程日志。
    caplog.set_level(logging.DEBUG, logger=machine_runtime_module.__name__)
    caplog.set_level(logging.DEBUG, logger=evidence_storage.__name__)
    machine = evidence_runtime.create_machine("2")
    context = create_closed_cycle(machine, "cycle-2", "2026-10-19T03:00:00+00:00")
    original_save_image = evidence_storage.save_evidence_image
    attempted_image_paths = []

    def fail_second_image(image_data, image_path):
        """第一张正常写入，第二张触发磁盘故障。"""
        attempted_image_paths.append(image_path)
        if len(attempted_image_paths) == 2:
            clock.seconds = 8.125
            raise OSError("第二张证据写盘失败")
        original_save_image(image_data, image_path)

    # 让真实证据保存失败，并等待原有异常审计和完成回调。
    monkeypatch.setattr(evidence_storage, "save_evidence_image", fail_second_image)
    await machine.try_finalize_cycle_result(context.cycle)
    await context.result_storage_task
    if context.failure_audit_task is not None:
        await context.failure_audit_task
    await asyncio.sleep(0)

    # 本轮未写入正式结果，证据回滚，原系统故障正常上报。
    evidence_runtime.database.write_cycle_record.assert_not_called()
    assert not attempted_image_paths[0].exists()
    assert not attempted_image_paths[1].exists()
    assert context.cycle.state == CycleState.FAILED
    assert "cycle-2" not in machine.cycle_contexts
    assert len(evidence_runtime.failures) == 1
    assert isinstance(evidence_runtime.failures[0], EvidenceWriteError)
    assert not machine.accepting_starts

    # 失败统计保留实际写入数量，不出现成功保存或成功结束提示。
    formatter = RuntimeLogFormatter(detailed=True)
    messages = [formatter.format(record) for record in caplog.records]
    assert not any("周期结果已保存" in message for message in messages)
    assert not any("周期结束，结果：成功" in message for message in messages)
    assert not any("保存完成" in message for message in messages)
    assert sum("周期结束，结果：失败" in message for message in messages) == 1
    end_records = [
        record for record in caplog.records
        if record.getMessage().startswith("周期结束")
    ]
    assert end_records[0].levelno == logging.INFO
    end_message = formatter.format(end_records[0])
    assert "【机2·cycle-2】周期结束，结果：失败，总耗时：7125ms" in end_message
    assert "[machine_id=2 cycle_id=cycle-2]" in end_message
    statistics_records = [
        record for record in caplog.records
        if record.name == evidence_storage.__name__
    ]
    assert len(statistics_records) == 1
    statistics_message = formatter.format(statistics_records[0])
    assert "【机2·cycle-2】证据保存统计" in statistics_message
    assert "图片：2张，失败前写入：1张" in statistics_message
    assert "结果：保存失败，已尝试清理" in statistics_message
    assert "[machine_id=2 cycle_id=cycle-2]" in statistics_message
    assert any(
        record.levelno == logging.ERROR and "证据图片保存失败" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure_stage", "error_type", "error_text"),
    [
        ("encoding", ImageEncodingError, "频率证据 JPEG 编码失败"),
        ("publish", OSError, "月库发布失败"),
        ("schema", MonthSchemaError, "结构已变更"),
    ],
)
async def test_result_storage_failure_is_audited_once_by_cycle(
    ocr_environment, onsite_clock, monkeypatch, failure_stage, error_type, error_text,
):
    """从实际保存入口验证证据回滚、进度和系统故障保护。"""
    configuration, _, _ = ocr_environment
    runtime = SystemRuntime(configuration, Mock())
    notify_progress, notify_failure = Mock(), Mock()
    onsite_clock.current = datetime(2026, 11, 1, tzinfo=timezone.utc)
    evidence_directory = configuration.evidence_directory / "2026/11/01/1/cycle-1"
    evidence_directory.mkdir(parents=True)
    existing_image = evidence_directory / "existing.jpg"
    existing_image.write_bytes(b"existing")
    month_path = runtime.database.cycle_record_repo.month_directory / "2026-11.sqlite3"

    # 表屏编码、月库发布各在真实故障位置触发。
    if failure_stage == "encoding":
        monkeypatch.setattr(evidence_storage.cv2, "imencode", Mock(return_value=(False, None)))
    elif failure_stage == "publish":
        publish_error = OSError(error_text)
        replace_path = Path.replace

        def fail_month_publish(staged_path, destination):
            if destination == month_path:
                assert (evidence_directory / evidence_storage.FREQUENCY_IMAGE_PATH).is_file()
                raise publish_error
            return replace_path(staged_path, destination)

        monkeypatch.setattr(Path, "replace", fail_month_publish)

    try:
        await runtime.start(notify_cycle_progress=notify_progress, notify_system_failure=notify_failure)

        # 启动预检通过后出现旧版月库，验证在途周期落库失败时的保护。
        if failure_stage == "schema":
            month_path.parent.mkdir()
            with closing(sqlite3.connect(month_path)) as connection:
                connection.execute("PRAGMA user_version = 2")

        machine = runtime.machines["1"]
        monkeypatch.setattr(machine.camera, "encode_image", Mock(return_value=b"encoded-image"))
        context = create_closed_cycle(machine, "cycle-1", "2026-10-31T14:59:58+00:00")
        context.frequency_image = np.zeros((12, 20, 3), dtype=np.uint8)
        await machine.try_finalize_cycle_result(context.cycle)
        await asyncio.wait_for(context.result_storage_task, 5)
        if context.failure_audit_task is not None:
            await asyncio.wait_for(context.failure_audit_task, 5)

        # 编码错误只结束本轮。入库错误保留首因并等待全线完成停机。
        assert context.cycle.state is CycleState.FAILED
        if failure_stage == "encoding":
            assert runtime.failure is None and runtime.accepting_signals
            assert all(machine.accepting_starts for machine in runtime.machines.values())
            notify_failure.assert_not_called()
            next_context = create_closed_cycle(machine, "cycle-2", "2026-11-01T00:00:00+00:00")
            await machine.try_finalize_cycle_result(next_context.cycle)
            await asyncio.wait_for(next_context.result_storage_task, 5)
            assert next_context.cycle.state is CycleState.COMMITTED
        else:
            assert isinstance(runtime.failure, error_type)
            assert runtime.failure is machine.audited_system_error
            assert error_text in str(runtime.failure)
            assert runtime.shutdown_task is not None and not runtime.accepting_signals
            await asyncio.wait_for(asyncio.shield(runtime.shutdown_task), 5)
            notify_failure.assert_called_once()

        # 现存证据保留，本轮新建图片和频率目录一并回滚。
        assert list(evidence_directory.iterdir()) == [existing_image]
        assert existing_image.read_bytes() == b"existing"
        storage_progress = [
            call.args[3]
            for call in notify_progress.call_args_list
            if call.args[:3] == ("1", "cycle-1", ProgressStage.EVIDENCE_STORAGE)
        ]
        assert storage_progress == [ProgressStatus.RUNNING, ProgressStatus.FAILED]

        # 等待后台回调结束后读取主库，确认没有系统级或笼统的重复异常。
        repository = runtime.database.abnormal_event_repo
        event, = repository.list_events()
        assert (event["machine_id"], event["cycle_id"]) == ("1", "cycle-1")
        assert event["reason"] == ("证据图片编码失败" if failure_stage == "encoding" else "周期结果入库失败")
        if failure_stage == "encoding":
            assert error_text in event["detail"]
        trace = repository.get_event(event["abnormal_event_id"])["traceback_text"]
        assert "Traceback" in trace and error_type.__name__ in trace and error_text in trace
        assert runtime.system_failure_audit_task is None
    finally:
        await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("audit_fails", [False, True])
async def test_storage_failure_blocks_starts_before_audit(ocr_environment, monkeypatch, audit_fails):
    """审计等待期间，两类 START 均被忽略，已有周期仍能 CLOSE 并提交。"""
    configuration, _, _ = ocr_environment
    runtime = SystemRuntime(configuration, Mock())
    storage_error = sqlite3.OperationalError("周期写库失败")
    audit_started, release_audit = Event(), Event()
    queue_blocked, release_queue = asyncio.Event(), asyncio.Event()
    write_record = runtime.database.write_cycle_record
    save_event = runtime.database.save_abnormal_event

    def write_cycle(record):
        if record.cycle_id == "failed":
            raise storage_error
        write_record(record)

    def write_audit(reason, **fields):
        if fields.get("cycle_id") == "failed":
            audit_started.set()
            assert release_audit.wait(5)
            if audit_fails:
                raise sqlite3.OperationalError("异常记录写入失败")
        return save_event(reason, **fields)

    monkeypatch.setattr(runtime.database, "write_cycle_record", write_cycle)
    monkeypatch.setattr(runtime.database, "save_abnormal_event", write_audit)
    try:
        await runtime.start()
        first, second, third = (runtime.machines[str(number)] for number in (1, 2, 3))
        first.camera.encode_image = third.camera.encode_image = Mock(return_value=b"image")
        process_event = second.process_event

        # 让二号机在前一个 CLOSE 处等待，使故障前到达的 START 留在 FIFO 内。
        async def process_after_release(event):
            if event.event_type == EventType.MACHINE_CLOSED:
                queue_blocked.set()
                await release_queue.wait()
            return await process_event(event)

        monkeypatch.setattr(second, "process_event", process_after_release)
        await runtime.enqueue_machine_signal(EventType.MACHINE_CLOSED, "2")
        await asyncio.wait_for(queue_blocked.wait(), 5)
        await runtime.enqueue_machine_signal(EventType.MACHINE_STARTED, "2")

        # 三号机已停拍并有识别结果，仍在等待现场 CLOSE。
        start_time = "2026-11-28T01:00:00+00:00"
        pending = create_closed_cycle(third, "pending", start_time)
        third.active_cycle_id = pending.cycle.cycle_id
        failed = create_closed_cycle(first, "failed", start_time)
        await first.try_finalize_cycle_result(failed.cycle)
        assert await asyncio.to_thread(audit_started.wait, 5)
        audit_task = failed.failure_audit_task
        assert runtime.failure is None and runtime.accepting_signals
        assert all(not machine.accepting_starts for machine in runtime.machines.values())

        # 同一队列接收故障后的 START，两次均不得开周期或登记漏采。
        release_queue.set()
        await asyncio.wait_for(runtime.handle_start("2"), 5)
        assert not second.cycle_contexts and second.camera.current_capture is None
        await asyncio.wait_for(runtime.send_signal(EventType.MACHINE_CLOSED, "3"), 5)
        if pending.result_storage_task is not None:
            await asyncio.wait_for(pending.result_storage_task, 5)
        assert pending.cycle.state == CycleState.COMMITTED
        assert runtime.database.cycle_record_repo.get_record("pending") is not None

        # 审计成功或失败，两条路径都保留原始存储错误并完成停机。
        release_audit.set()
        await asyncio.wait_for(asyncio.gather(audit_task, return_exceptions=True), 5)
        assert runtime.failure is storage_error
        await asyncio.wait_for(asyncio.shield(runtime.shutdown_task), 5)
        event, = runtime.database.abnormal_event_repo.list_events()
        assert event["cycle_id"] == (None if audit_fails else "failed")
        assert runtime.database.cycle_record_repo.get_record("failed") is None
    finally:
        release_queue.set()
        release_audit.set()
        await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(("target_name", "failure", "attempt_count"), [
    ("frame-2.jpg", "transient", 2),
    ("frequency.jpg", "transient", 2),
    ("frequency.jpg", "locked", 3),
    ("frame-2.jpg", "disk_full", 1),
    ("frame-2.jpg", "access_denied", 1),
])
async def test_evidence_publish_retries(ocr_environment, monkeypatch, caplog, target_name, failure, attempt_count):
    """从临时文件发布验证短暂占用恢复、真实回滚和存储故障首因。"""
    configuration, _, _ = ocr_environment
    runtime = SystemRuntime(configuration, Mock())
    replace_path, open_path, unlink_path = evidence_storage.os.replace, Path.open, Path.unlink
    attempts, writes = [], []
    sharing_error = PermissionError(errno.EACCES, "证据文件共享冲突")
    sharing_error.winerror = 32
    publish_error = {
        "disk_full": OSError(errno.ENOSPC, "磁盘已满"),
        "access_denied": PermissionError(errno.EACCES, "拒绝访问"),
    }.get(failure, sharing_error)

    def publish_image(source, target):
        if target.name == target_name:
            attempts.append(source)
            if failure != "transient" or len(attempts) == 1:
                raise publish_error
        return replace_path(source, target)

    def open_image(path, mode="r", *args, **kwargs):
        if path.name == target_name + ".partial" and mode == "wb":
            writes.append(path)
        return open_path(path, mode, *args, **kwargs)

    def unlink_image(path, *args, **kwargs):
        if failure == "locked" and path.name == target_name + ".partial":
            raise PermissionError("临时文件仍被占用")
        return unlink_path(path, *args, **kwargs)

    try:
        await runtime.start()
        machine = runtime.machines["1"]
        machine.camera.encode_image = Mock(return_value=b"belt-image")
        encode_screen = Mock(wraps=evidence_storage.cv2.imencode)
        commit_record = Mock(wraps=runtime.database.write_cycle_record)
        sleep = Mock()
        monkeypatch.setattr(evidence_storage, "time", SimpleNamespace(perf_counter=time.perf_counter, sleep=sleep))
        monkeypatch.setattr(evidence_storage.cv2, "imencode", encode_screen)
        monkeypatch.setattr(evidence_storage.os, "replace", publish_image)
        monkeypatch.setattr(Path, "open", open_image)
        monkeypatch.setattr(Path, "unlink", unlink_image)
        monkeypatch.setattr(runtime.database, "write_cycle_record", commit_record)
        context = create_closed_cycle(machine, "cycle-1", "2026-11-28T01:00:00+00:00")
        context.frequency_image = np.zeros((12, 20, 3), dtype=np.uint8)
        await machine.try_finalize_cycle_result(context.cycle)
        await asyncio.wait_for(context.result_storage_task, 5)

        # 重试只改名；每张皮带图只编码一次，目标临时文件只写一次。
        partial_path, = writes
        assert attempts == [partial_path] * attempt_count
        assert [call.args for call in sleep.call_args_list] == [(0.05,)] * (attempt_count - 1)
        assert machine.camera.encode_image.call_count == 2
        assert encode_screen.call_count == int(target_name == "frequency.jpg" or failure == "transient")
        if failure == "transient":
            commit_record.assert_called_once()
            assert context.cycle.state == CycleState.COMMITTED
            assert runtime.database.cycle_record_repo.get_record("cycle-1") is not None
            assert partial_path.with_suffix("").is_file() and not partial_path.exists()
            assert runtime.failure is None and runtime.accepting_signals
            assert all(machine.accepting_starts for machine in runtime.machines.values())

            # 同一轮监测里，另一台机器的结果也能正常写入同一个月库。
            other_machine = runtime.machines["2"]
            other_machine.camera.encode_image = Mock(return_value=b"other-belt")
            next_context = create_closed_cycle(other_machine, "cycle-2", context.cycle.start_time)
            await other_machine.try_finalize_cycle_result(next_context.cycle)
            await asyncio.wait_for(next_context.result_storage_task, 5)
            assert next_context.cycle.state == CycleState.COMMITTED
            assert runtime.database.cycle_record_repo.get_record_page()["total"] == 2
        else:
            if context.failure_audit_task is not None:
                await asyncio.wait_for(context.failure_audit_task, 5)
            await asyncio.wait_for(asyncio.shield(runtime.shutdown_task), 5)
            commit_record.assert_not_called()
            assert context.cycle.state == CycleState.FAILED
            assert isinstance(runtime.failure, EvidenceWriteError)
            assert runtime.failure.__cause__ is publish_error
            assert not runtime.accepting_signals
            assert runtime.database.cycle_record_repo.get_record("cycle-1") is None
            files = [path for path in configuration.evidence_directory.rglob("*") if path.is_file()]
            assert files == ([partial_path] if failure == "locked" else [])
            if failure == "locked":
                assert "证据临时文件清理失败" in caplog.text
                assert "临时文件仍被占用" in caplog.text
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_background_storage_preserves_capacity_and_waits_during_stop(
    evidence_runtime, onsite_clock
):
    # 让第一张证据的编码在线程中等待。
    machine = evidence_runtime.create_machine("1")
    machine.config = replace(machine.config, max_inflight_cycles=1)
    machine.camera.available = True
    machine.camera.is_capturing = False
    machine.camera.stop = AsyncMock()
    context = create_closed_cycle(machine, "cycle-1", "2026-10-19T03:00:00+00:00")
    encoding_started = Event()
    finish_encoding = Event()
    encoding_thread_ids = []

    def encode_after_release(camera_frame, image_format="jpg"):
        encoding_thread_ids.append(get_ident())
        encoding_started.set()
        assert finish_encoding.wait(timeout=5)
        return b"encoded-image"

    machine.camera.encode_image.side_effect = encode_after_release
    event_loop_thread_id = get_ident()

    # 保存任务执行期间，事件循环继续运行且本轮仍占用周期位置。
    await machine.try_finalize_cycle_result(context.cycle)
    storage_task = context.result_storage_task
    shutdown_task = None
    try:
        assert await asyncio.to_thread(encoding_started.wait, 5)
        assert context.cycle.state == CycleState.SAVING_RESULT
        assert machine.cycle_contexts["cycle-1"] is context
        assert machine.get_cycle_start_rejection_reason() == "cycle_capacity"
        assert not storage_task.done()
        evidence_runtime.database.write_cycle_record.assert_not_called()

        # 停止监测继续等待已经开始的证据保存。
        shutdown_task = asyncio.create_task(machine.release_resources("停止监测"))
        await asyncio.sleep(0)
        assert not shutdown_task.done()
    finally:
        finish_encoding.set()
        await storage_task
        if shutdown_task is not None:
            await shutdown_task
        await asyncio.sleep(0)

    # 编码始终位于后台线程，保存完成后归还周期位置。
    assert encoding_thread_ids
    assert all(thread_id != event_loop_thread_id for thread_id in encoding_thread_ids)
    assert context.cycle.state == CycleState.COMMITTED
    assert context.result_storage_task is None
    assert "cycle-1" not in machine.cycle_contexts
    assert machine.get_cycle_start_rejection_reason() is None
    machine.camera.stop.assert_awaited_once()
    assert evidence_runtime.failures == []


@pytest.mark.asyncio
async def test_new_monitor_format_preserves_previous_cycle_images(
    evidence_runtime, onsite_clock
):
    # 第一轮监测按当前配置完成保存。
    first_machine = evidence_runtime.create_machine("1")
    first_context = create_closed_cycle(
        first_machine, "cycle-1", "2026-10-19T03:00:00+00:00"
    )
    await first_machine.try_finalize_cycle_result(first_context.cycle)
    await first_context.result_storage_task
    first_format = first_machine.config.evidence_image_format

    # 下一轮监测使用另一份格式配置和新的周期身份。
    second_machine = evidence_runtime.create_machine("1")
    second_format = "bmp" if first_format == "jpg" else "jpg"
    second_machine.config = replace(
        second_machine.config, evidence_image_format=second_format
    )
    second_context = create_closed_cycle(
        second_machine, "cycle-2", "2026-10-19T03:00:00+00:00"
    )
    await second_machine.try_finalize_cycle_result(second_context.cycle)
    await second_context.result_storage_task

    # 两轮保留各自后缀、原始身份和完整图片内容。
    cycle_directory = evidence_runtime.configuration.evidence_directory.joinpath(
        "2026", "10", "19", "1"
    )
    for cycle_id, image_format in (
        ("cycle-1", first_format),
        ("cycle-2", second_format),
    ):
        image_paths = tuple((cycle_directory / cycle_id).iterdir())
        assert {image.name for image in image_paths} == {
            f"frame-1.{image_format}",
            f"frame-2.{image_format}",
        }
        assert all(image.read_bytes() == b"encoded-image" for image in image_paths)
    assert first_machine.config.evidence_image_format == first_format
    assert evidence_runtime.failures == []
