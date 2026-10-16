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
from src.repo.abnormal_event_repo import AbnormalEventRepo
from src.repo.cycle_record_repo import CycleRecordRepo
from src.repo.machine_repo import MachineRepo
from src.runtime.runtime_host import RuntimeHost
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


@pytest.mark.parametrize("operation", ["insert", "handling"])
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
