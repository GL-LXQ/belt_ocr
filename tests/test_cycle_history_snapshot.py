"""验证历史分页与并发入库、人工复核使用一致的数据快照。"""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock

import pytest

from src.config_util import AppConfig
from src.database import Database
from src.repo.cycle_record_repo import CycleRecord, CycleRecordRepo
from src.service.cycle_record_service import (
    CycleRecordService,
    CycleRecordServiceError,
    CycleReviewAlreadyCompletedError,
)


@pytest.fixture
def history_database(tmp_path: Path) -> tuple[Database, CycleRecord]:
    """通过正式写入入口建立含二十一条待复核记录的临时 WAL 业务库。

    Args:
        tmp_path: pytest 提供的临时目录。

    Returns:
        返回示例：
            (
                Database(...),  # 已写入二十一条周期记录的临时数据库
                CycleRecord(...),  # 保留原始文字和证据目录的首条记录
            )
    """
    # 通过正式初始化入口创建临时 WAL 业务库。
    config = AppConfig(
        database_path=tmp_path / "history.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
    )
    database = Database(config)
    database.initialize_result_database()

    # 为每条周期记录保留相同识别文字和独立周期编号。
    sample_record = CycleRecord(
        machine_id="1",
        cycle_id="session-00",
        start_time="2026-10-02T08:00:00+00:00",
        finish_time="2026-10-02T08:01:00+00:00",
        recognized_lines=("ABCD1234567890123456", "2926215C", "003", "12"),
        final_frequency_hz=50.0,
        measurement_frequencies=(),
        evidence_directory=config.evidence_directory / "session-00",
        needs_review=True,
        review_reason="需要人工复核",
    )
    for record_number in range(21):
        cycle_id = f"session-{record_number:02}"
        database.write_cycle_record(replace(
            sample_record,
            cycle_id=cycle_id,
            evidence_directory=config.evidence_directory / cycle_id,
        ))
    return (
        database,
        sample_record,
    )


@pytest.mark.parametrize(
    "evidence_directory",
    [
        "/restored snapshots/历史证据/unrelated-session",
        r"D:\backup\evidence\different-session",
        "legacy/../evidence//stored-directory",
    ],
)
def test_record_lists_preserve_stored_evidence_directory(
    history_database: tuple[Database, CycleRecord],
    evidence_directory: str,
) -> None:
    """验证列表和分页原样返回数据库中的证据目录。

    Args:
        history_database: 含二十一条待复核记录的临时数据库及首条记录。
        evidence_directory: 不按当前证据根目录和周期编号推导的已存路径。

    Returns:
        返回示例：
            None  # Repo 列表、快照分页和 Service 均保留原始目录字符串
    """
    # 写入与当前配置和周期编号不同的历史证据目录。
    database, _ = history_database
    with closing(sqlite3.connect(database.config.database_path)) as connection, connection:
        connection.execute(
            "UPDATE cycle_records SET evidence_directory = ? WHERE cycle_id = ?",
            (evidence_directory, "session-20"),
        )

    # 通过两个 Repo 入口和 Service 分别读取同一条记录。
    repo = CycleRecordRepo(database.config.database_path)
    service = CycleRecordService(repo)
    record_lists = (
        repo.list_records(limit=1),
        repo.get_record_page(limit=1)["records"],
        service.list_records(page_size=1)["records"],
    )

    # 不规范化路径，也不使用当前配置重新拼接目录。
    for records in record_lists:
        assert len(records) == 1
        assert records[0]["cycle_id"] == "session-20"
        assert records[0]["evidence_directory"] == evidence_directory


@pytest.mark.parametrize("text_match_mode", ["contains", "exact"])
def test_evidence_page_keeps_twelve_record_limit_and_combined_filters(
    history_database: tuple[Database, CycleRecord],
    text_match_mode: str,
) -> None:
    """验证证据列表沿用全部 AND 筛选、十二条分页和一致的记录总数。

    Args:
        history_database: 含二十一条待复核记录的临时数据库及首条记录。
        text_match_mode: 本次查询的包含或整行精确匹配方式。

    Returns:
        返回示例：
            None  # 两页分别返回十二条和九条，且每条保留已存证据目录
    """
    # 按 Service 的本地日期规则准备查询上下界。
    database, sample_record = history_database
    service = CycleRecordService(CycleRecordRepo(database.config.database_path))
    selected_date = datetime.fromisoformat(sample_record.finish_time).astimezone().date()
    start_time = datetime.combine(selected_date, time.min).astimezone(timezone.utc)
    end_time = datetime.combine(selected_date + timedelta(days=1), time.min).astimezone(timezone.utc)

    # 为每个筛选条件加入只违反该条件的独立记录。
    excluded_records = (
        replace(sample_record, cycle_id="excluded-normal", needs_review=False),
        replace(sample_record, cycle_id="excluded-reviewed"),
        replace(sample_record, cycle_id="excluded-machine", machine_id="2"),
        replace(
            sample_record,
            cycle_id="excluded-before-start",
            finish_time=(start_time - timedelta(microseconds=1)).isoformat(),
        ),
        replace(sample_record, cycle_id="excluded-at-end", finish_time=end_time.isoformat()),
        replace(sample_record, cycle_id="excluded-text", recognized_lines=("NO_MATCH",)),
        replace(sample_record, cycle_id="excluded-length", recognized_lines=("X2926215C", "87654321")),
    )
    for record in excluded_records:
        database.write_cycle_record(record)
    service.complete_review("excluded-reviewed")

    # 查询两页，并在所有条件同时生效后应用十二条分页。
    records = []
    for page_number, expected_size in ((1, 12), (2, 9)):
        result = service.list_records(
            "pending",
            "1",
            page_number,
            12,
            selected_date,
            selected_date,
            text_query=" 62 15 " if text_match_mode == "contains" else "29 26215c",
            text_match_mode=text_match_mode,
            text_length=8,
        )
        assert result["page"] == page_number
        assert result["page_size"] == 12
        assert result["total"] == 21
        assert result["total_pages"] == 2
        assert len(result["records"]) == expected_size
        records.extend(result["records"])

    # 核对跨页稳定排序与每条记录自己的证据目录。
    expected_cycles = [f"session-{record_number:02}" for record_number in reversed(range(21))]
    assert [record["cycle_id"] for record in records] == expected_cycles
    assert [record["evidence_directory"] for record in records] == [
        str(database.config.evidence_directory / cycle_id) for cycle_id in expected_cycles
    ]


def test_history_read_transaction_does_not_block_cycle_record_write(
    history_database: tuple[Database, CycleRecord],
) -> None:
    """验证历史读事务保持打开时，另一线程的正式周期入库成功提交。

    Args:
        history_database: 含二十一条待复核记录的临时 WAL 数据库及首条记录。

    Returns:
        返回示例：
            None  # 写入在读事务关闭前完成，旧快照不变，新查询可见新周期
    """
    # 读取已初始化的临时数据库配置。
    database, sample_record = history_database
    database_path = database.config.database_path

    # 准备新的实时周期结果。
    new_record = replace(
        sample_record,
        cycle_id="session-new",
        finish_time="2026-10-02T08:02:00+00:00",
        evidence_directory=database.config.evidence_directory / "session-new",
    )

    # 建立通过独立连接读取历史记录的服务。
    service = CycleRecordService(CycleRecordRepo(database_path))

    # 准备按历史分页顺序读取周期编号的真实查询。
    history_query = (
        "SELECT cycle_id FROM cycle_records "
        "ORDER BY finish_time DESC, cycle_id DESC"
    )

    # 准备已有历史周期的预期顺序。
    original_cycles = [
        (f"session-{record_number:02}",) for record_number in reversed(range(21))
    ]

    # 为并发写入建立独立线程。
    with ThreadPoolExecutor(max_workers=1) as executor:
        # 在写线程退出前释放历史读连接。
        with closing(sqlite3.connect(database_path)) as history_connection:
            # 用普通读事务和真实 SELECT 建立历史快照。
            history_connection.execute("BEGIN")
            original_rows = history_connection.execute(history_query).fetchall()
            assert original_rows == original_cycles
            assert history_connection.in_transaction

            # 保持读连接打开，等待另一线程通过正式入口完成写入。
            write_future = executor.submit(database.write_cycle_record, new_record)
            assert write_future.result(timeout=2) is None
            assert history_connection.in_transaction

            # 正式写入返回后，原读事务仍读取最初的历史快照。
            snapshot_rows = history_connection.execute(history_query).fetchall()
            assert snapshot_rows == original_rows
            assert (new_record.cycle_id,) not in snapshot_rows

            # 在原读事务关闭前，通过独立查询核对新周期已实际提交。
            saved_record = service.get_record(new_record.cycle_id)["record"]
            assert saved_record["recognized_lines"] == new_record.recognized_lines
            assert saved_record["finish_time"] == new_record.finish_time
            assert saved_record["evidence_directory"] == str(
                new_record.evidence_directory
            )
            assert history_connection.in_transaction

    # 关闭旧读事务后，新的历史分页能够读取全部记录和新增周期。
    latest_page = service.list_records(page_size=30)
    latest_cycles = [(record["cycle_id"],) for record in latest_page["records"]]
    assert latest_page["total"] == 22
    assert latest_cycles == [(new_record.cycle_id,), *original_rows]


@pytest.mark.parametrize("write_action", ["insert", "review", "review_into_empty_result"])
def test_history_page_keeps_count_and_rows_in_one_snapshot(
    history_database: tuple[Database, CycleRecord],
    monkeypatch: pytest.MonkeyPatch,
    write_action: str,
) -> None:
    """验证统计后发生的正式入库或复核不会混入当前页的数据快照。

    Args:
        history_database: 含二十一条待复核记录的临时数据库及首条记录。
        monkeypatch: pytest 提供的对象替换工具。
        write_action: 在统计与读取记录之间执行的正式写入操作。

    Returns:
        返回示例：
            None  # 当前页保持同一快照，下一次查询读取最新写入结果
    """
    # 读取并发写入前的完整分页结果。
    database, sample_record = history_database
    service = CycleRecordService(CycleRecordRepo(database.config.database_path))
    empty_result = write_action == "review_into_empty_result"
    query = {
        "review_status": "reviewed" if empty_result else "pending",
        "machine_id": "1",
        "page": 1 if empty_result else 2,
        "page_size": 20,
        "text_query": "2926217C" if empty_result else "2926215C",
        "text_match_mode": "exact",
        "text_length": 8,
    }
    original_page = service.list_records(**query)
    original_connect = sqlite3.connect
    write_completed = False

    class ConcurrentWriteConnection(sqlite3.Connection):
        """在分页记录查询前提交另一个连接的测量或复核。"""

        def execute(self, sql: str, parameters: tuple = ()) -> sqlite3.Cursor:
            """在列表查询开始前完成一次并发写入。

            Args:
                sql: 当前连接要执行的 SQL。
                parameters: SQL 对应的绑定参数。

            Returns:
                返回示例：
                    sqlite3.Cursor(...)  # 当前语句的执行结果
            """
            nonlocal write_completed

            # 在统计结束后、读取本页记录前触发一次正式写入。
            if sql.startswith("SELECT record.cycle_id") and not write_completed:
                write_completed = True
                if write_action == "insert":
                    database.write_cycle_record(replace(
                        sample_record,
                        cycle_id="session-new",
                        finish_time="2026-10-02T08:02:00+00:00",
                        evidence_directory=database.config.evidence_directory / "session-new",
                    ))
                else:
                    service.complete_review("session-00", "2926217C")

            # 继续执行当前连接的原始 SQL。
            return super().execute(sql, parameters)

    # 仅替换连接类型，查询和写入仍由真实 SQLite 执行。
    monkeypatch.setattr(
        sqlite3,
        "connect",
        lambda *args, **kwargs: original_connect(*args, **kwargs, factory=ConcurrentWriteConnection),
    )
    concurrent_page = service.list_records(**query)
    assert write_completed
    assert concurrent_page == original_page

    # 下一次查询读取已提交写入，并保留空页和末页回退所需的总页数。
    latest_page = service.list_records(**query)
    if write_action == "insert":
        assert latest_page["total"] == 22
        assert latest_page["total_pages"] == 2
        assert [record["cycle_id"] for record in latest_page["records"]] == ["session-01", "session-00"]
    elif empty_result:
        assert latest_page["total"] == 1
        assert latest_page["total_pages"] == 1
        assert latest_page["records"][0]["cycle_id"] == "session-00"
        assert latest_page["records"][0]["reviewed_lines"] == ("2926217C",)
    else:
        assert latest_page["total"] == 20
        assert latest_page["total_pages"] == 1
        assert latest_page["records"] == []
        query["page"] = latest_page["total_pages"]
        assert len(service.list_records(**query)["records"]) == 20

    # 原始文字、时间和证据目录不被分页或复核修改。
    detail = service.get_record("session-00")["record"]
    assert detail["recognized_lines"] == sample_record.recognized_lines
    assert detail["finish_time"] == sample_record.finish_time
    assert detail["evidence_directory"] == str(sample_record.evidence_directory)


def test_history_empty_and_out_of_range_pages_preserve_pagination(
    history_database: tuple[Database, CycleRecord],
) -> None:
    """验证无记录和超过末页的请求保留现有分页返回约定。

    Args:
        history_database: 含二十一条待复核记录的临时数据库及首条记录。

    Returns:
        返回示例：
            None  # 空结果至少一页，超出末页不在 Service 内修改请求页码
    """
    # 无匹配文字时返回空列表和一页。
    database, _ = history_database
    service = CycleRecordService(CycleRecordRepo(database.config.database_path))
    empty_page = service.list_records(text_query="2926216C", text_match_mode="exact", text_length=8)
    assert empty_page["records"] == []
    assert empty_page["total"] == 0
    assert empty_page["page"] == 1
    assert empty_page["total_pages"] == 1

    # 超出末页时继续返回实际总数，交给页面现有流程回退。
    missing_page = service.list_records(page=3)
    assert missing_page["records"] == []
    assert missing_page["total"] == 21
    assert missing_page["page"] == 3
    assert missing_page["total_pages"] == 2


@pytest.mark.parametrize("read_failure", [False, True])
def test_history_page_releases_its_only_connection(
    history_database: tuple[Database, CycleRecord],
    monkeypatch: pytest.MonkeyPatch,
    read_failure: bool,
) -> None:
    """验证分页完成或读取失败后都关闭唯一的快照连接。

    Args:
        history_database: 含二十一条待复核记录的临时数据库及首条记录。
        monkeypatch: pytest 提供的对象替换工具。
        read_failure: 是否在统计完成后触发本页读取故障。

    Returns:
        返回示例：
            None  # 分页只打开一个连接，成功和失败后均已关闭
    """
    # 保存本次分页创建的真实连接。
    database, _ = history_database
    repo = CycleRecordRepo(database.config.database_path)
    service = CycleRecordService(repo)
    original_connect = sqlite3.connect
    opened_connections = []

    def open_connection(*args, **kwargs) -> sqlite3.Connection:
        """记录本次打开的 SQLite 连接。

        Args:
            args: SQLite 连接的位置参数。
            kwargs: SQLite 连接的关键字参数。

        Returns:
            返回示例：
                sqlite3.Connection(...)  # 新建的真实数据库连接
        """
        connection = original_connect(*args, **kwargs)
        opened_connections.append(connection)
        return connection

    # 在正常查询或读取异常中检查服务结果。
    monkeypatch.setattr(sqlite3, "connect", open_connection)
    if read_failure:
        monkeypatch.setattr(repo, "_read_record_rows", Mock(side_effect=sqlite3.OperationalError("read failed")))
        with pytest.raises(CycleRecordServiceError, match="历史记录读取失败。"):
            service.list_records()
    else:
        assert service.list_records()["total"] == 21

    # 事务结束后不保留任何可用的读取连接。
    assert len(opened_connections) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        opened_connections[0].execute("SELECT 1")


def test_simultaneous_reviews_preserve_first_committed_result(
    history_database: tuple[Database, CycleRecord],
) -> None:
    """验证两个连接同时复核时只有一个结果能成功保存。

    Args:
        history_database: 含二十一条待复核记录的临时数据库及首条记录。

    Returns:
        返回示例：
            None  # 一次成功、一次拒绝，原始文字和首次人工结果保留
    """
    database, sample_record = history_database
    start_review = Barrier(2)

    def submit_review(edited_text: str) -> str | None:
        """同步启动一次复核并返回成功保存的文字。

        Args:
            edited_text: 本次人工复核提交的文字。

        Returns:
            返回示例：
                "2926217C"  # 本次成功保存的人工文字
                None  # 其他连接已先完成复核
        """
        # 为本次复核建立独立服务并等待另一提交者。
        service = CycleRecordService(CycleRecordRepo(database.config.database_path))
        start_review.wait(timeout=5)

        # 使用正式条件更新提交结果并识别重复复核。
        try:
            service.complete_review("session-00", edited_text)
            return edited_text
        except CycleReviewAlreadyCompletedError:
            return None

    # 两个线程通过不同连接同时提交复核。
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = tuple(executor.map(submit_review, ("2926217C", "2926219C")))
    saved_results = [result for result in results if result is not None]
    assert len(saved_results) == 1

    # 核对最终文字和原始测量内容。
    service = CycleRecordService(CycleRecordRepo(database.config.database_path))
    detail = service.get_record("session-00")["record"]
    assert detail["reviewed_lines"] == tuple(saved_results)
    assert detail["recognized_lines"] == sample_record.recognized_lines
    assert detail["evidence_directory"] == str(sample_record.evidence_directory)
