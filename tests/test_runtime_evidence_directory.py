"""验证新周期按现场开始日期保存证据目录，并将实际路径写入数据库。"""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.config_util import AppConfig, MachineConfig
from src.database import Database, initialize_database_schema
from src.enums import CycleState, FrequencyState, OCRState
from src.models import Cycle, CycleFrame, FrequencyMeasurement, OCRResult
from src.repo.cycle_record_repo import CycleRecordRepo
from src.runtime import machine_runtime as machine_runtime_module
from src.runtime.machine_runtime import CycleContext, MachineRuntime
from src.service.cycle_record_service import CycleRecordService
from src.service.evidence_service import EvidenceService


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
    return clock


@pytest.fixture
def evidence_runtime(tmp_path):
    """创建临时数据库，并以真实保存流程构造机器运行对象。"""
    # 使用独立配置根目录和临时 SQLite 数据库。
    configuration = AppConfig(
        database_path=tmp_path / "runtime.db",
        evidence_directory=tmp_path / "configured-evidence",
        mvs_development_directory=tmp_path,
    )
    initialize_database_schema(configuration.database_path)
    database = Database(configuration)
    failures = []

    # 在实际入库前检查本轮两张证据已经完整写入。
    write_record = database.write_cycle_record

    def write_after_images(record):
        assert {path.name for path in record.evidence_directory.iterdir()} == {
            "frame-1.jpg",
            "frame-2.jpg",
        }
        for image_path in record.evidence_directory.iterdir():
            assert image_path.read_bytes() == b"encoded-image"
        write_record(record)

    database.write_cycle_record = Mock(side_effect=write_after_images)

    # 只替换相机编码与现场依赖，保留结果保存和数据库写入。
    def create_machine(machine_id):
        machine_configuration = MachineConfig(
            machine_id, f"机器{machine_id}", f"CAMERA{machine_id}", "FREQUENCY"
        )
        return MachineRuntime(
            machine_config=machine_configuration,
            config=configuration,
            camera=SimpleNamespace(encode_image=Mock(return_value=b"encoded-image")),
            frequency_adapter=SimpleNamespace(active_cycle_id=None),
            text_recognizer=SimpleNamespace(
                has_pending_operation=Mock(return_value=False)
            ),
            database=database,
            publish_event=AsyncMock(),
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
            ("2026", "10", "19"),
        ),
        (
            9,
            "2026-10-31T14:59:58+00:00",
            "2026-10-31T15:00:02+00:00",
            ("2026", "10", "31"),
        ),
        (
            9,
            "2026-12-31T14:59:58+00:00",
            "2026-12-31T15:00:02+00:00",
            ("2026", "12", "31"),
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
            ("2026", "10", "19"),
        ),
        (
            -5,
            "2026-11-01T04:59:58+00:00",
            "2026-11-01T05:00:02+00:00",
            ("2026", "10", "31"),
        ),
        (
            -5,
            "2027-01-01T04:59:58+00:00",
            "2027-01-01T05:00:02+00:00",
            ("2026", "12", "31"),
        ),
    ],
)
async def test_saved_evidence_uses_local_start_date_and_matches_database(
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
    assert record["start_time"] == start_time
    assert record["finish_time"] == finish_time
    assert context.cycle.state == CycleState.COMMITTED
    images, state = EvidenceService(service).list_files("cycle-1")
    assert state == "available"
    assert {image.path for image in images} == {
        expected_directory / "frame-1.jpg",
        expected_directory / "frame-2.jpg",
    }
    evidence_runtime.database.write_cycle_record.assert_called_once()
    assert evidence_runtime.failures == []


@pytest.mark.asyncio
async def test_machine_and_cycle_evidence_directories_stay_isolated(
    evidence_runtime, onsite_clock
):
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
            "frame-1.jpg",
            "frame-2.jpg",
        }
        saved_directories.add(record["evidence_directory"])
    assert len(saved_directories) == 4
    assert evidence_runtime.failures == []
