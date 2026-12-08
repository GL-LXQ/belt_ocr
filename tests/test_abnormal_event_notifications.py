"""验证异常事务提交后的 SSE 版本通知，不连接现场硬件。"""

import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.models import RuntimeSnapshot
from src.config_util import AppConfig
from src.database import Database, initialize_database_schema
from src.enums import AbnormalHandlingStatus
from src.exceptions import OcrProcessError
from src.repo.abnormal_event_repo import AbnormalEventRepo
from src.repo.cycle_record_repo import CycleRecordRepo
from src.repo.machine_repo import MachineRepo
from src.runtime.runtime_host import RuntimeHost
from src.service import abnormal_event_service
from src.service.abnormal_event_service import AbnormalEventService
from src.service.configuration_service import ConfigurationService
from src.service.cycle_record_service import CycleRecordService
from src.service.machine_service import MachineService


def create_database(directory: Path) -> Database:
    """初始化真实临时数据库及写入入口。"""
    database_path = directory / "runtime.sqlite3"
    initialize_database_schema(database_path)
    return Database(AppConfig(
        database_path=database_path,
        evidence_directory=directory / "evidence",
        mvs_development_directory=directory,
    ))


def test_notification_reads_committed_insert_and_handling(tmp_path: Path) -> None:
    database = create_database(tmp_path)
    repository = database.abnormal_event_repo
    changes = []

    # 从另一条连接读取通知时已经提交的数据。
    def read_committed_change(abnormal_event_id: int | None) -> None:
        events = repository.list_events()
        changes.append((abnormal_event_id, events[0]["handling_status"]))

    repository.notify_change = read_committed_change
    event_id = database.save_abnormal_event("相机连接失败", machine_id="1")
    database.set_abnormal_event_handling(event_id, AbnormalHandlingStatus.HANDLED, 10)
    database.set_abnormal_event_handling(event_id, AbnormalHandlingStatus.PENDING, 11)
    database.set_abnormal_event_handling(999, AbnormalHandlingStatus.HANDLED, 12)
    assert changes == [(event_id, "pending"), (None, "handled"), (None, "pending")]


def test_system_failure_records_details_and_notifies_by_existing_merge_rule(tmp_path, monkeypatch):
    repository = create_database(tmp_path).abnormal_event_repo
    service = AbnormalEventService(repository)
    changes = []
    repository.notify_change = changes.append
    report_times = iter([100.0, 200.0, 300.0])
    monkeypatch.setattr(abnormal_event_service, "system_time", SimpleNamespace(time=lambda: next(report_times)))

    def record_failure(error):
        try:
            raise error
        except RuntimeError as failure:
            return service.record_system_failure("定时重扫失败", failure)

    event_id = record_failure(RuntimeError("月库不可读"))
    first = repository.get_event(event_id)
    assert "Traceback (most recent call last)" in first["traceback_text"]
    assert "RuntimeError: 月库不可读" in first["traceback_text"]

    worker_error = OcrProcessError("工作进程故障", traceback_text="worker.py：真实子进程堆栈")
    assert record_failure(worker_error) == event_id
    events = service.list_events(system_only=True)["events"]
    assert [event["abnormal_event_id"] for event in events] == [event_id]
    event = repository.get_event(event_id)
    assert (event["machine_id"], event["cycle_id"], event["event_type"]) == (None, None, None)
    assert event["occurrence_count"] == 2 and event["detail"] == "工作进程故障"
    assert event["traceback_text"] == worker_error.traceback_text

    repository.set_handling_status(event_id, AbnormalHandlingStatus.HANDLED, 250)
    recurrence = record_failure(RuntimeError("识别超时"))
    assert recurrence > event_id
    assert changes == [event_id, None, None, recurrence]
    assert repository.get_event_page(after_event_id=event_id)["has_new_pending_events"]


@pytest.mark.parametrize("operation", ["insert", "handling", "system_failure"])
def test_failed_commit_does_not_notify(tmp_path: Path, monkeypatch, operation: str) -> None:
    database = create_database(tmp_path)
    event_id = database.save_abnormal_event("原异常")
    changes = []
    database.abnormal_event_repo.notify_change = changes.append
    connect = sqlite3.connect

    # 在事务提交阶段回滚，覆盖语句执行成功但提交失败的边界。
    class FailedCommitConnection(sqlite3.Connection):
        def __exit__(self, exception_type, exception, traceback):
            self.rollback()
            raise sqlite3.OperationalError("模拟提交失败")

    with monkeypatch.context() as context:
        context.setattr(sqlite3, "connect", lambda *args, **kwargs: connect(
            *args, **kwargs, factory=FailedCommitConnection,
        ))
        with pytest.raises(sqlite3.OperationalError, match="模拟提交失败"):
            if operation == "insert":
                database.save_abnormal_event("不应写入")
            elif operation == "system_failure":
                service = AbnormalEventService(database.abnormal_event_repo)
                service.record_system_failure("定时重扫失败", RuntimeError("工作进程异常退出"))
            else:
                database.set_abnormal_event_handling(event_id, AbnormalHandlingStatus.HANDLED, 10)

    # 失败操作未改变历史记录，也未发送成功通知。
    assert changes == []
    events = database.abnormal_event_repo.list_events()
    assert len(events) == 1
    assert events[0]["handling_status"] == "pending"


def test_thread_notifications_keep_latest_revision_in_full_snapshot(tmp_path: Path) -> None:
    database = create_database(tmp_path)

    async def scenario() -> None:
        host = RuntimeHost(tmp_path, lambda: {"machines": []}, queue_capacity=1)
        host.loop = asyncio.get_running_loop()
        host.publish_runtime(SimpleNamespace(database=database))
        queue = host.subscribe()

        # 在线程中连续保存不同机器异常，挤满 SSE 队列。
        event_ids = await asyncio.gather(*[
            asyncio.to_thread(database.save_abnormal_event, "相机连接失败", machine_id=str(number))
            for number in range(1, 8)
        ])
        await asyncio.sleep(0)
        snapshot = RuntimeSnapshot.model_validate(queue.get_nowait())
        assert snapshot.abnormal_events_revision == 7
        assert snapshot.abnormal_events_latest_id == max(event_ids)
        assert queue.empty()

        # 人工处理只改变版本，普通快照保留版本和最近新增编号。
        await asyncio.to_thread(
            database.set_abnormal_event_handling, event_ids[0], AbnormalHandlingStatus.HANDLED, 20,
        )
        await asyncio.sleep(0)
        host.publish_snapshot()
        assert queue.get_nowait()["abnormal_events_revision"] == 8
        assert host.snapshot()["abnormal_events_latest_id"] == max(event_ids)
        assert host.status == "stopped"
        assert host.failure == ""

        # 订阅重连直接拿到包含异常版本的完整快照。
        host.unsubscribe(queue)
        assert host.subscribe().get_nowait()["abnormal_events_revision"] == 8

    asyncio.run(scenario())


def test_stopped_api_handling_updates_pending_count_and_snapshot(tmp_path: Path) -> None:
    database = create_database(tmp_path)
    event_ids = [database.save_abnormal_event(f"异常 {number}") for number in range(7)]
    database_path = database.config.database_path
    application = create_app(
        tmp_path,
        token="a" * 32,
        machine_service=MachineService(MachineRepo(database_path)),
        cycle_record_service=CycleRecordService(CycleRecordRepo(database_path)),
        abnormal_event_service=AbnormalEventService(AbnormalEventRepo(database_path)),
        configuration_service=ConfigurationService(tmp_path),
    )
    headers = {"Authorization": "Bearer " + "a" * 32}

    # 未启动监测时仍能通过公共处理接口通知同一运行宿主。
    with TestClient(
        application, headers=headers, base_url="http://127.0.0.1", client=("127.0.0.1", 50000),
    ) as client:
        pending = "/api/v1/abnormal-events?handling_status=pending&page=1&page_size=5"
        result = client.get(pending).json()["data"]
        assert result["total"] == 7
        assert len(result["events"]) == 5
        baseline = client.get(pending + "&after_event_id=0").json()["data"]
        assert baseline["latest_event_id"] == max(event_ids)
        assert baseline["has_new_pending_events"] is True
        synchronized = client.get(pending + f"&after_event_id={max(event_ids)}").json()["data"]
        assert synchronized["has_new_pending_events"] is False
        assert client.get(pending + "&after_event_id=-1").status_code == 422
        assert client.get("/api/v1/state").json()["data"]["abnormal_events_revision"] == 0

        for revision, handling_status, total in [(1, "handled", 6), (2, "pending", 7)]:
            response = client.put(
                f"/api/v1/abnormal-events/{event_ids[0]}/handling",
                json={"handling_status": handling_status},
            )
            assert response.status_code == 200
            snapshot = client.get("/api/v1/state").json()["data"]
            assert snapshot["abnormal_events_revision"] == revision
            assert snapshot["abnormal_events_latest_id"] == 0
            assert snapshot["status"] == "stopped"
            assert client.get(pending).json()["data"]["total"] == total


def test_closed_api_loop_does_not_turn_saved_event_into_write_failure(tmp_path: Path) -> None:
    database = create_database(tmp_path)
    host = RuntimeHost(tmp_path, lambda: {"machines": []})
    host.loop = asyncio.new_event_loop()
    host.loop.close()
    database.abnormal_event_repo.notify_change = host.post_abnormal_events_change
    event_id = database.save_abnormal_event("退出时保存完成")
    assert database.abnormal_event_repo.get_event(event_id)["reason"] == "退出时保存完成"
    assert host.abnormal_events_revision == 0


def test_new_handled_event_does_not_use_old_pending_event_to_notify(tmp_path: Path) -> None:
    database = create_database(tmp_path)
    old_event_id = database.save_abnormal_event("历史待处理")
    new_event_id = database.save_abnormal_event("新增后立即处理")
    database.set_abnormal_event_handling(new_event_id, AbnormalHandlingStatus.HANDLED, 10)

    # 总数仍为一，但新增编号范围内没有待处理记录。
    result = database.abnormal_event_repo.get_event_page(
        handling_status=AbnormalHandlingStatus.PENDING, after_event_id=old_event_id,
    )
    assert result["total"] == 1
    assert result["latest_event_id"] == new_event_id
    assert result["has_new_pending_events"] is False


def test_notification_baseline_includes_handled_history_and_checks_beyond_first_page(tmp_path: Path) -> None:
    database = create_database(tmp_path)
    for number in range(5):
        database.save_abnormal_event(f"历史待处理 {number}", create_time=100 + number)
    handled_id = database.save_abnormal_event("历史已处理", create_time=200)
    database.set_abnormal_event_handling(handled_id, AbnormalHandlingStatus.HANDLED, 201)
    repository = database.abnormal_event_repo

    # 初次基线包含已处理记录，恢复历史待处理不属于新增。
    baseline = repository.get_event_page(
        handling_status=AbnormalHandlingStatus.PENDING, limit=5, after_event_id=0,
    )["latest_event_id"]
    assert baseline == handled_id
    database.set_abnormal_event_handling(handled_id, AbnormalHandlingStatus.PENDING, 202)
    assert repository.get_event_page(after_event_id=baseline)["has_new_pending_events"] is False

    # 延迟入库的记录时间较早，不在前五条中也能被新增存在性查询找到。
    delayed_id = database.save_abnormal_event("延迟保存的新异常", create_time=1)
    result = repository.get_event_page(
        handling_status=AbnormalHandlingStatus.PENDING, limit=5, after_event_id=baseline,
    )
    assert delayed_id not in [event["abnormal_event_id"] for event in result["events"]]
    assert result["latest_event_id"] == delayed_id
    assert result["has_new_pending_events"] is True


def test_concurrent_fault_merging(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime
    from src.enums import EventType

    database = create_database(tmp_path)
    repository = database.abnormal_event_repo
    notified_ids = []
    repository.notify_change = notified_ids.append

    # 多个独立 SQLite 连接同时报告同一设备故障，晚到的旧现场不覆盖新现场。
    def report_queue_fault(report_number):
        return repository.insert(
            100 + report_number, "1", None, "积压", event_type=EventType.MACHINE_STARTED,
            detail=f"第 {report_number} 次", event_id=f"start-{report_number}", occupied=report_number, capacity=50,
            frequency_value_hz=report_number / 2, frequency_meter_serial=f"FM-{report_number}",
        )
    # 第二次故障先取得写锁，之后补写首次故障，再并发写入后续事件。
    reported_event_ids = [report_queue_fault(1), report_queue_fault(0)]
    with ThreadPoolExecutor(max_workers=8) as workers:
        reported_event_ids.extend(workers.map(report_queue_fault, range(2, 32)))
    assert len(set(reported_event_ids)) == 1
    event_id = reported_event_ids[0]
    merged_event = repository.get_event(event_id)
    assert merged_event["create_time"] == 100
    assert merged_event["occurrence_count"] == 32 and merged_event["detail"] == "第 31 次"
    assert datetime.fromisoformat(merged_event["last_occurred_time"]).timestamp() == 131
    assert (merged_event["occupied"], merged_event["capacity"], merged_event["frequency_value_hz"]) == (31, 50, 15.5)
    assert (merged_event["frequency_meter_serial"], merged_event["event_id"]) == ("FM-31", "start-31")
    assert notified_ids.count(event_id) == 1 and notified_ids.count(None) == 31
    assert not repository.get_event_page(after_event_id=event_id)["has_new_pending_events"]

    # 处理后复发生成新编号并重新提醒，带周期的记录每次独立创建。
    repository.set_handling_status(event_id, AbnormalHandlingStatus.HANDLED, 140)
    recurrence_id = report_queue_fault(45)
    assert recurrence_id > event_id and repository.get_event(recurrence_id)["occurrence_count"] == 1
    assert repository.get_event_page(after_event_id=event_id)["has_new_pending_events"]
    cycle_event_ids = [repository.insert(150, "1", cycle_id, "积压", occupied=index)
                 for index, cycle_id in enumerate(["卷一", "卷二", "卷一"])]
    assert len(set(cycle_event_ids)) == 3
    assert [repository.get_event(cycle_event_id)["occupied"] for cycle_event_id in cycle_event_ids] == [0, 1, 2]


def test_legacy_event_migration(tmp_path):
    from contextlib import closing
    from datetime import datetime

    path = tmp_path / "old.db"
    with closing(sqlite3.connect(path)) as connection, connection:
        AbnormalEventRepo.prepare_event_table(connection)
        connection.execute("INSERT INTO abnormal_events (abnormal_event_id, create_time, update_time, reason, "
                           "handling_status) VALUES (34, 1234, 1456, '旧记录', 'handled')")

    # 连续初始化两次保留主键、处理时间和原始状态。
    initialize_database_schema(path)
    initialize_database_schema(path)
    event = AbnormalEventRepo(path).get_event(34)
    assert event["handling_status"] == "handled" and event["update_time"] == 1456
    assert event["occurrence_count"] == 1 and datetime.fromisoformat(event["last_occurred_time"]).timestamp() == 1234
    with closing(sqlite3.connect(path)) as connection:
        indexes = {row[1] for row in connection.execute("PRAGMA index_list(abnormal_events)")}
        stored_time = connection.execute("SELECT last_occurred_time FROM abnormal_events").fetchone()[0]
    assert datetime.fromisoformat(stored_time).timestamp() == 1234
    assert {"idx_abnormal_status_id", "idx_abnormal_status_created"} <= indexes
    assert {"idx_abnormal_created", "idx_abnormal_pending_device"} <= indexes
    assert {"idx_abnormal_recent", "idx_abnormal_status_recent"} <= indexes


def test_merged_event_pagination(tmp_path):
    from src.enums import EventType

    repository = create_database(tmp_path).abnormal_event_repo
    first = repository.insert(100, "1", None, "超时", event_type=EventType.CAPTURE_FAILED)
    different_machine = repository.insert(101, "2", None, "超时", event_type=EventType.CAPTURE_FAILED)
    different_type = repository.insert(102, "1", None, "超时", event_type=EventType.OCR_FAILED)
    different_reason = repository.insert(103, "1", None, "掉线", event_type=EventType.CAPTURE_FAILED)
    assert len({first, different_machine, different_type, different_reason}) == 4

    # 早期记录复发后回到第一页，铃铛仍以异常编号判断新增。
    assert repository.insert(150, "1", None, "超时", event_type=EventType.CAPTURE_FAILED, detail="最新帧") == first
    page = repository.get_event_page(
        handling_status=AbnormalHandlingStatus.PENDING,
        limit=2,
        after_event_id=different_reason,
    )
    assert [row["abnormal_event_id"] for row in page["events"]] == [first, different_reason]
    assert page["events"][0]["detail"] == "最新帧" and page["events"][0]["occurrence_count"] == 2
    assert page["has_new_pending_events"] is False

    # 相同的最近发生时间按编号倒序，人工处理不改变发生顺序。
    tied = repository.insert(150, "3", None, "同一时刻")
    repository.set_handling_status(different_machine, AbnormalHandlingStatus.HANDLED, 200)
    expected = [tied, first, different_reason, different_type, different_machine]
    assert [row["abnormal_event_id"] for row in repository.list_events()] == expected
    assert [row["abnormal_event_id"] for row in repository.get_event_page(limit=2, offset=2)["events"]] == expected[2:4]
