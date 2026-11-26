"""验证整月归档的实际文件、事务、页面接口与触发边界。"""

import codecs
from contextlib import closing
import csv
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import errno
import json
import logging
from pathlib import Path
import sqlite3
import threading

from fastapi.testclient import TestClient
import pytest
import yaml

from src.api.app import create_app
from src.camera.hikrobot_sdk import MVS_BINDING_RELATIVE_PATH
from src.config_util import load_config
from src.database import Database, initialize_database_schema
from src.evidence_storage import FREQUENCY_IMAGE_PATH
from src.exceptions import ConfigurationValidationError, ValidationError
from src.repo import archive_repo
from src.repo.archive_repo import ArchiveRepo
from src.repo.cycle_record_repo import CycleRecord, FrequencyRevision
from src.runtime.archive_coordinator import ArchiveCoordinator
from src.runtime.runtime_host import RuntimeHost
from src.service import archive_service
from src.service.archive_service import ArchiveService, get_retention_start
from src.service.configuration_service import ConfigurationService


NOW = datetime(2026, 11, 2, 0, 5)
HEADERS = [
    "周期编号", "机器编号", "机器名称", "开始时间", "完成时间", "最终文字", "原始识别文字",
    "人工复核文字", "最终频率(Hz)", "原始频率(Hz)", "人工复核频率(Hz)",
    "状态", "复核原因", "复核时间", "皮带图片相对路径", "频率图片相对路径",
]


@pytest.fixture
def installation(tmp_path):
    """建立不含归档段的旧配置与真实业务库。"""
    directory = tmp_path / "config"
    directory.mkdir()
    document = {
        "application": {
            "database_path": "../database/main.db",
            "evidence_directory": "../evidence",
        },
        "camera": {
            "mvs_development_directory": "mvs",
        },
        "io": {
            "modbus_serial_port": "COM3",
        },
    }
    (directory / "config.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")

    # 创建主库及一台名称含中文和逗号的机器。
    config = load_config(directory)
    initialize_database_schema(config.database_path)
    database = Database(config)
    database.machine_repo.insert('一号机,"甲"', "camera", "meter", enabled=False)
    return (
        directory,
        database,
        ArchiveService(ArchiveRepo(config.database_path)),
    )


def add_cycle(
    database,
    cycle_id,
    local_finish,
    *,
    image=True,
    pending=False,
    frequency_image_path=None,
    frequency=51.25,
):
    """按本地开始日保存原图，并将完成时间以 UTC 写入真实业务库。"""
    finish = datetime.fromisoformat(local_finish)
    start = finish - timedelta(minutes=1)
    directory = database.config.evidence_directory / start.strftime("%Y/%m/%d") / "1" / cycle_id
    if image:
        directory.mkdir(parents=True)
        (directory / "图01.jpg").write_bytes(cycle_id.encode())

    # 正常与待复核记录都通过正式写入入口建立文字索引。
    database.write_cycle_record(CycleRecord(
        machine_id="1",
        cycle_id=cycle_id,
        start_time=start.astimezone(timezone.utc).isoformat(),
        finish_time=finish.astimezone(timezone.utc).isoformat(),
        recognized_lines=("ABC", "003"),
        final_frequency_hz=frequency,
        measurement_frequencies=(),
        evidence_directory=directory,
        needs_review=pending,
        review_reason="请复核" if pending else None,
        frequency_image_path=frequency_image_path,
    ))
    return directory


def read_csv(month):
    """以 Excel 使用的 BOM 编码解析完整台账。"""
    with (month / "records.csv").open(encoding="utf-8-sig", newline="") as ledger:
        return list(csv.reader(ledger))


def save_archive_settings(directory, settings):
    """通过配置服务保存本次调度检查使用的字段。"""
    service = ConfigurationService(directory)
    snapshot = service.read_configuration()
    service.save_configuration(settings, lambda: {"machines": []}, expected_revision=snapshot["revision"])


def test_configuration_defaults_save_and_reload(installation):
    directory, database, _ = installation
    config = database.config
    assert config.archive_directory == (directory / "../archive").resolve()
    assert (config.auto_archive_enabled, config.archive_time, config.archive_retention_months) == (True, "03:00", 3)

    # 在旧 YAML 中新增整段配置，下午时间也应按字符串重新读取。
    service = ConfigurationService(directory)
    snapshot = service.read_configuration()
    draft = {
        "auto_archive_enabled": False,
        "archive_time": "17:45",
        "archive_retention_months": 1,
    }
    saved = service.save_configuration(draft, lambda: {"machines": []}, expected_revision=snapshot["revision"])
    assert saved["settings"]["archive_directory"] == config.archive_directory
    updated = load_config(directory)
    assert (updated.auto_archive_enabled, updated.archive_time, updated.archive_retention_months) == (False, "17:45", 1)


@pytest.mark.parametrize(
    ("other_field", "other_value", "expected_message"),
    [
        ("capture_timeout_ms", 5000, "归档设置已保存，下次归档检查时生效。"),
        ("capture_timeout_ms", 4500, "配置已保存，下次启动监测时生效。"),
        ("mvs_development_directory", "new-sdk", "SDK 路径已保存，请完全退出并重新打开软件后再启动监测。"),
    ],
    ids=["archive-only", "archive-and-monitoring", "archive-and-sdk"],
)
def test_archive_configuration_save_message(installation, other_field, other_value, expected_message):
    directory, _, _ = installation
    binding = directory / "new-sdk" / MVS_BINDING_RELATIVE_PATH
    binding.parent.mkdir(parents=True)
    binding.touch()

    # 通过配置接口同时提交归档时间和其他字段。
    token = "a" * 32
    with TestClient(
        create_app(directory, token=token),
        base_url="http://127.0.0.1/api/v1/",
        client=("127.0.0.1", 50000),
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        revision = client.get("configuration").json()["data"]["revision"]
        payload = {
            "revision": revision,
            "settings": {
                "archive_time": "04:00",
                other_field: other_value,
            },
        }
        response = client.put("configuration", json=payload)
        assert response.status_code == 200
        assert response.json()["message"] == expected_message


@pytest.mark.parametrize(("key", "value"), [
    ("archive_retention_months", 0), ("archive_retention_months", -1), ("archive_retention_months", 1.5),
    ("archive_retention_months", True), ("archive_retention_months", "3"), ("auto_archive_enabled", 1),
    ("archive_time", "3:00"), ("archive_time", "24:00"), ("archive_time", "03:60"), ("archive_time", 300),
    ("archive_directory", "elsewhere"),
])
def test_invalid_draft_keeps_original_file(installation, key, value):
    directory, _, _ = installation
    service = ConfigurationService(directory)
    snapshot = service.read_configuration()
    original = service.configuration_path.read_bytes()

    # 非法草稿和只读路径都返回字段名，保留原配置的每个字节。
    with pytest.raises(ValidationError) as caught:
        service.save_configuration({key: value}, lambda: {"machines": []}, expected_revision=snapshot["revision"])
    assert caught.value.field == key
    assert service.configuration_path.read_bytes() == original


@pytest.mark.parametrize("archive_path", ["../evidence", "../evidence/old", "..", "../evidence/sub/.."])
def test_nested_directories_rejected(installation, archive_path):
    directory, database, service = installation
    config = replace(database.config, archive_directory=(directory / archive_path).resolve())
    with pytest.raises(ConfigurationValidationError, match="互相包含"):
        service.archive_expired_months(config, NOW, "manual")

    # 从 YAML 直接加载时也检查嵌套。
    path = directory / "config.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    document["archive"] = {"archive_directory": archive_path}
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    with pytest.raises(ConfigurationValidationError, match="互相包含"):
        load_config(directory)


@pytest.mark.parametrize("root_field", ["archive_directory", "evidence_directory"])
def test_archive_with_relative_root(installation, monkeypatch, root_field):
    directory, database, service = installation
    config = database.config
    add_cycle(database, "relative", "2026-07-10T12:00")

    # 直接构造使用相对根目录的配置，并归档已有原图。
    monkeypatch.chdir(directory)
    relative_root = Path("..") / getattr(config, root_field).name
    result = service.archive_expired_months(replace(config, **{root_field: relative_root}), NOW, "manual")
    assert result["status"] == "success"
    assert result["archived_months"] == ["2026-07"]
    assert f"归档位置：{config.archive_directory / '2026-07'}" in result["message"]
    month = config.archive_directory / "2026-07"
    assert (month / read_csv(month)[1][-2] / "图01.jpg").read_bytes() == b"relative"


def test_archive_rejects_link_below_relative_root(installation, monkeypatch):
    directory, database, service = installation
    source = add_cycle(database, "linked", "2026-07-10T12:00")
    month = database.config.archive_directory / "2026-07"
    month.mkdir(parents=True)
    other_directory = directory / "other"
    other_directory.mkdir()
    try:
        (month / "evidence").symlink_to(other_directory, target_is_directory=True)
    except OSError:
        pytest.skip("当前环境无法创建符号链接。")

    # 归档根目录可用相对路径，月份内的目录链接仍须跳过。
    monkeypatch.chdir(directory)
    config = replace(database.config, archive_directory=Path("../archive"))
    result = service.archive_expired_months(config, NOW, "manual")
    assert result["skipped_count"] == 1
    assert (source / "图01.jpg").is_file()
    assert database.cycle_record_repo.get_record("linked") is not None
    assert not list(other_directory.iterdir())


def test_local_month_ledger_indexes_and_append(installation, monkeypatch):
    _, database, service = installation
    monkeypatch.setattr(archive_repo, "ARCHIVE_BATCH_SIZE", 2)
    config = database.config
    root = config.archive_directory

    # 跨日跨月周期的原图位于五月，台账应进入六月。
    original = add_cycle(database, "cross", "2026-06-01T00:00:25")
    add_cycle(database, "normal", "2026-07-01T09:00:00")
    add_cycle(database, "reviewed", "2026-07-21T10:00:00", pending=True)
    add_cycle(database, "pending", "2026-07-31T23:59:59.999999", image=False, pending=True)
    add_cycle(database, "retained", "2026-08-01T00:00:00")
    add_cycle(database, "current", "2026-11-01T00:00:00")

    # 写入真实复核结果，并保留指向待归档周期的异常事件。
    reviewed_at = datetime(2026, 7, 22, 12).astimezone(timezone.utc).isoformat()
    database.complete_cycle_review("reviewed", reviewed_at, '[{"category":"3","text":"XYZ"}]', "[]")
    database.save_abnormal_event("设备故障", cycle_id="cross")
    with closing(sqlite3.connect(config.database_path)) as connection:
        events = connection.execute("SELECT * FROM abnormal_events").fetchall()
        assert connection.execute("SELECT count(*) FROM cycle_text_fts WHERE cycle_text_fts MATCH 'XYZ'").fetchone()[0]

    # 核对实际产物、空目录边界以及全部十六列的值。
    summary = service.archive_expired_months(config, NOW, "manual")
    assert (summary["archived_count"], summary["moved_count"], summary["skipped_count"]) == (4, 3, 0)
    assert summary["archive_directory"] == str(root)
    assert summary["archived_months"] == ["2026-06", "2026-07"]
    assert f"归档位置：{root}（2026-06、2026-07）" in summary["message"]
    assert sorted(path.name for path in root.iterdir()) == ["2026-06", "2026-07"]
    assert original.exists() is False
    assert not (config.evidence_directory / "2026/05").exists()
    assert config.evidence_directory.is_dir()
    assert config.evidence_directory.joinpath("2026/07/31/1/retained").is_dir()
    assert (root / "2026-06/evidence/01/1/cross/图01.jpg").read_bytes() == b"cross"
    assert (root / "2026-07/records.csv").read_bytes().startswith(codecs.BOM_UTF8)
    assert sorted({file.suffix for file in root.rglob("*") if file.is_file()}) == [".csv", ".jpg"]
    header, normal, reviewed, pending = read_csv(root / "2026-07")
    assert header == HEADERS
    assert normal == [
        "normal", "1", '一号机,"甲"', "2026-07-01 08:59:00", "2026-07-01 09:00:00", "ABC\n003", "ABC\n003",
        "", "51.25", "51.25", "", "正常", "", "", "evidence/01/1/normal", "",
    ]
    assert reviewed[5:] == [
        "XYZ", "ABC\n003", "XYZ", "51.25", "51.25", "", "已复核", "请复核",
        "2026-07-22 12:00:00", "evidence/21/1/reviewed", "",
    ]
    assert pending[8:] == ["51.25", "51.25", "", "待复核", "请复核", "", "", ""]

    # 删除触发器清理两种索引，异常事件的每个字段均原样保留。
    with closing(sqlite3.connect(config.database_path)) as connection:
        for table in ("cycle_records", "cycle_text_index"):
            ids = connection.execute(f"SELECT DISTINCT cycle_id FROM {table} ORDER BY cycle_id").fetchall()
            assert ids == [("current",), ("retained",)]
        assert not connection.execute("SELECT rowid FROM cycle_text_fts WHERE cycle_text_fts MATCH 'XYZ'").fetchall()
        assert connection.execute("SELECT * FROM abnormal_events").fetchall() == events

    # 同月追加旧版纯文本复核、空复核及确认原文，只写一次表头。
    for cycle_id, review in (("legacy", '["EDIT"]'), ("empty", "[]"), ("confirmed", None)):
        add_cycle(database, cycle_id, "2026-07-10T01:00", pending=True)
        database.complete_cycle_review(cycle_id, reviewed_at, review, "[]")
    service.archive_expired_months(config, NOW, "manual")
    rows = read_csv(root / "2026-07")
    assert rows.count(HEADERS) == 1
    assert {row[0]: row[5] for row in rows[-3:]} == {"confirmed": "ABC\n003", "empty": "", "legacy": "EDIT"}
    assert (root / "2026-07/records.csv").read_bytes().count(codecs.BOM_UTF8) == 1


@pytest.mark.parametrize("legacy", [False, True])
def test_archive_exports_frequency_revisions_under_existing_header(installation, legacy):
    _, database, service = installation
    month = database.config.archive_directory / "2026-07"
    ledger = month / "records.csv"
    original_bytes = b""

    # 模拟同月份已经交付的十四列台账，保存原文件字节。
    if legacy:
        month.mkdir(parents=True)
        with ledger.open("w", encoding="utf-8-sig", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(HEADERS[:9] + HEADERS[11:])
            writer.writerow(["已有周期"] + [""] * 13)
        original_bytes = ledger.read_bytes()

    # 准备未动、补填、修改、清空以及采集缺失的读数。
    examples = [
        ("unchanged", 133.0, None, ["133.0", "133.0", ""]),
        ("filled", None, FrequencyRevision(133.25), ["133.25", "", "133.25"]),
        ("corrected", 133.0, FrequencyRevision(145.2), ["145.2", "133.0", "145.2"]),
        ("cleared", 133.0, FrequencyRevision(None), ["", "133.0", ""]),
        ("missing", None, None, ["", "", ""]),
    ]
    for cycle_id, original, revision, _ in examples:
        add_cycle(database, cycle_id, "2026-07-10T01:00", frequency=original)
        if revision:
            database.update_cycle_frequency(cycle_id, revision)

    # 核对每行宽度、生效频率和原有台账字节。
    assert service.archive_expired_months(database.config, NOW, "manual")["archived_count"] == len(examples)
    header, *rows = read_csv(month)
    assert header == (HEADERS[:9] + HEADERS[11:] if legacy else HEADERS)
    assert all(len(row) == len(header) for row in rows)
    assert ledger.read_bytes().startswith(original_bytes)
    records = {row[0]: row for row in rows}
    for cycle_id, _, _, expected in examples:
        row = records[cycle_id]
        if legacy:
            assert row[8:10] == [expected[0], "正常"]
        else:
            assert row[8:11] == expected


def test_archive_exports_normal_record_post_hoc_text_edits(installation):
    _, database, service = installation
    add_cycle(database, "normal-edited", "2026-07-10T01:00", frequency=51.25)
    add_cycle(database, "normal-cleared", "2026-07-10T01:01", frequency=51.25)

    # 正常记录事后修改或清空文字，不改写状态与复核时间。
    edited_items = [
        {
            "category": "3",
            "text": "999",
        },
    ]
    assert database.update_cycle_record("normal-edited", reviewed_lines=json.dumps(edited_items, ensure_ascii=False))
    assert database.update_cycle_record("normal-cleared", reviewed_lines="[]")

    assert service.archive_expired_months(database.config, NOW, "manual")["archived_count"] == 2
    _, *rows = read_csv(database.config.archive_directory / "2026-07")
    by_id = {row[0]: row for row in rows}
    assert by_id["normal-edited"][5:8] == ["999", "ABC\n003", "999"]
    assert by_id["normal-edited"][11] == "正常"
    assert by_id["normal-cleared"][5:8] == ["", "ABC\n003", ""]
    assert by_id["normal-cleared"][11] == "正常"


def test_missing_and_failed_move_then_retry(installation, monkeypatch, caplog):
    _, database, service = installation
    config = database.config
    locked = add_cycle(database, "locked", "2026-07-12T12:00")
    add_cycle(database, "missing", "2026-07-12T12:01", image=False)
    add_cycle(database, "ready", "2026-07-12T12:02")

    # 只让一条记录的真实移动操作报错。
    rename = Path.rename
    def reject_locked(source, destination):
        if source == locked:
            raise PermissionError("被占用")
        return rename(source, destination)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", reject_locked)
        summary = service.archive_expired_months(config, NOW, "manual")

    # 核对跳过记录留在主库，缺图周期图片列为空。
    assert summary["status"] == "partial"
    assert (summary["archived_count"], summary["moved_count"], summary["skipped_count"]) == (2, 1, 1)
    assert "locked" in caplog.text and "被占用" in caplog.text
    assert database.cycle_record_repo.get_record("locked") and locked.is_dir()
    month = config.archive_directory / "2026-07"
    assert [(row[0], row[-2]) for row in read_csv(month)[1:]] == [("missing", ""), ("ready", "evidence/12/1/ready")]

    # 重新初始化仍可读上次结果，重试成功后只追加失败的记录。
    initialize_database_schema(config.database_path)
    assert ArchiveRepo(config.database_path).read_last_run() == summary
    assert service.archive_expired_months(config, NOW, "manual")["archived_count"] == 1
    assert [row[0] for row in read_csv(month)[1:]] == ["missing", "ready", "locked"]
    assert list(config.evidence_directory.iterdir()) == []


def test_archive_records_frequency_image_only_when_file_exists(installation):
    # 准备有表屏图、表屏图已丢失以及历史记录三种情况。
    _, database, service = installation
    source = add_cycle(database, "present", "2026-07-12T12:00", frequency_image_path=FREQUENCY_IMAGE_PATH)
    add_cycle(database, "missing", "2026-07-12T12:01", frequency_image_path=FREQUENCY_IMAGE_PATH)
    add_cycle(database, "legacy", "2026-07-12T12:02")
    frequency_path = source / FREQUENCY_IMAGE_PATH
    frequency_path.parent.mkdir()
    frequency_path.write_bytes(b"frequency")

    # 归档整份证据目录并核对截图路径列。
    summary = service.archive_expired_months(database.config, NOW, "manual")
    assert summary["archived_count"] == 3
    month = database.config.archive_directory / "2026-07"
    header, present, missing, legacy = read_csv(month)
    assert header[-1] == "频率图片相对路径"
    assert present[-2] == "evidence/12/1/present"
    assert present[-1] == f"{present[-2]}/{FREQUENCY_IMAGE_PATH}"
    assert missing[-1] == legacy[-1] == ""
    assert (month / present[-1]).read_bytes() == b"frequency"
    assert not source.exists()


@pytest.mark.parametrize("link_directory", [False, True])
def test_cross_volume_archive_does_not_follow_frequency_links(installation, monkeypatch, tmp_path, link_directory):
    """跨盘归档时不读取指向周期目录之外的表屏文件。"""
    # 准备一个常规皮带图目录和指向外部的表屏截图链接。
    _, database, service = installation
    config = database.config
    source = add_cycle(database, "linked", "2026-07-12T12:00", frequency_image_path=FREQUENCY_IMAGE_PATH)
    external_directory = tmp_path / "outside"
    external_directory.mkdir()
    external_file = external_directory / "frequency.jpg"
    external_file.write_bytes(b"outside")
    frequency_path = source / FREQUENCY_IMAGE_PATH
    try:
        if link_directory:
            frequency_path.parent.symlink_to(external_directory, target_is_directory=True)
        else:
            frequency_path.parent.mkdir()
            frequency_path.symlink_to(external_file)
    except OSError:
        pytest.skip("当前环境无法创建符号链接。")

    # 强制使用跨盘复制路径。
    rename = Path.rename

    def rename_across_volumes(original, destination):
        if original == source:
            raise OSError(errno.EXDEV, "跨盘")
        return rename(original, destination)

    monkeypatch.setattr(Path, "rename", rename_across_volumes)
    assert service.archive_expired_months(config, NOW, "manual")["archived_count"] == 1

    # 台账不登记表屏路径，外部文件未被复制或删除。
    month = config.archive_directory / "2026-07"
    _, record = read_csv(month)
    assert record[-1] == ""
    assert (month / record[-2]).is_dir()
    assert not (month / record[-2] / FREQUENCY_IMAGE_PATH).exists()
    assert external_file.read_bytes() == b"outside"


def test_empty_run_and_year_boundary(installation):
    _, database, service = installation
    config = replace(database.config, archive_retention_months=1)
    assert get_retention_start(date(2027, 1, 1), 1) == date(2026, 12, 1)
    assert get_retention_start(date(2027, 1, 1), 999999) == date.min
    add_cycle(database, "december", "2026-12-01T00:00", image=False)
    manual = service.archive_expired_months(config, datetime(2027, 1, 2), "manual")
    assert manual["status"] == "empty" and "当前没有可归档的整月记录" in manual["message"]
    assert service.archive_expired_months(config, datetime(2027, 1, 3), "auto") is None
    assert service.repository.read_last_run() == manual
    assert not config.archive_directory.exists()


@pytest.mark.parametrize("prior_rows", [False, True], ids=["first-append", "later-append"])
def test_interrupted_fsync_preserves_prior_rows_and_recovers_images(installation, monkeypatch, prior_rows):
    _, database, service = installation
    config = database.config
    month = config.archive_directory / "2026-07"
    ledger = month / "records.csv"
    if prior_rows:
        add_cycle(database, "first", "2026-07-15T12:00")
        service.archive_expired_months(config, NOW, "manual")
    previous_content = ledger.read_bytes() if prior_rows else None
    add_cycle(database, "second", "2026-07-16T12:00")

    # 模拟台账已同步、删除事务尚未提交时进程退出。
    sync = archive_service.os.fsync
    def interrupt_after_sync(descriptor):
        sync(descriptor)
        raise SystemExit()
    with monkeypatch.context() as patch:
        patch.setattr(archive_service.os, "fsync", interrupt_after_sync)
        with pytest.raises(SystemExit):
            service.archive_expired_months(config, NOW, "manual")
    assert database.cycle_record_repo.get_record("second") is not None

    # 重启后撤回未提交的追加，月份首次建账时移除台账。
    restarted = ArchiveService(ArchiveRepo(config.database_path))
    assert ledger.is_file()
    with closing(restarted.repository.connect()) as connection:
        archive_service.recover_csv_append(connection)
        assert (ledger.read_bytes() if ledger.exists() else None) == previous_content
        assert connection.execute("SELECT pending_csv FROM cycle_archive_state").fetchone()[0] is None

    # 再次归档复用已移动的图片，每条记录只出现一次。
    assert restarted.archive_expired_months(config, NOW, "manual")["archived_count"] == 1
    rows = read_csv(month)
    assert [row[0] for row in rows] == (["周期编号", "first", "second"] if prior_rows else ["周期编号", "second"])
    assert (month / rows[-1][-2] / "图01.jpg").read_bytes() == b"second"
    assert database.cycle_record_repo.get_record("second") is None


def test_cross_device_retry_preserves_complete_copy(installation, monkeypatch):
    _, database, service = installation
    config = database.config
    original = add_cycle(database, "crossdisk", "2026-07-10T12:00")
    rename = Path.rename
    remove_tree = archive_service.shutil.rmtree

    # 模拟跨盘移动，删除源图一半时文件被占用。
    def rename_across_volumes(source, destination):
        if source == original:
            raise OSError(errno.EXDEV, "跨盘")
        return rename(source, destination)
    def interrupt_removal(path):
        if path == original:
            (path / "图01.jpg").unlink()
            raise PermissionError("目录占用")
        return remove_tree(path)
    monkeypatch.setattr(Path, "rename", rename_across_volumes)
    with monkeypatch.context() as patch:
        patch.setattr(archive_service.shutil, "rmtree", interrupt_removal)
        skipped = service.archive_expired_months(config, NOW, "manual")
    month = config.archive_directory / "2026-07"
    assert skipped["skipped_count"] == 1 and not (month / "records.csv").exists()
    assert database.cycle_record_repo.get_record("crossdisk")

    # 从上次完整副本继续发布，最终月份目录只保留图片与台账。
    assert service.archive_expired_months(config, NOW, "manual")["archived_count"] == 1
    assert (month / read_csv(month)[1][-2] / "图01.jpg").read_bytes() == b"crossdisk"
    assert not list(month.rglob("*.moving"))


@pytest.mark.asyncio
async def test_monitor_prompt_boundaries(installation):
    directory, database, service = installation
    host = RuntimeHost(directory, lambda: {"machines": []})
    coordinator = ArchiveCoordinator(host, service, None)
    host.archive = coordinator
    assert not await coordinator.should_prompt(NOW)

    # 刚到期的七月要等一号首个定时点，次日零点也提示。
    add_cycle(database, "july", "2026-07-31T23:59:59.999999", image=False)
    assert not await coordinator.should_prompt(datetime(2026, 11, 1, 2, 59, 59))
    assert await coordinator.should_prompt(datetime(2026, 11, 1, 3))
    assert await coordinator.should_prompt(datetime(2026, 11, 2))

    # 更老的六月在一号凌晨也需要提示，关闭开关后直接跳过。
    add_cycle(database, "june", "2026-06-30T23:59", image=False)
    assert await coordinator.should_prompt(datetime(2026, 11, 1))
    save_archive_settings(directory, {"auto_archive_enabled": False})
    assert not await coordinator.should_prompt(NOW)


@pytest.mark.asyncio
async def test_scheduler_online_time_and_monitor_exclusion(installation, caplog):
    directory, database, service = installation
    host = RuntimeHost(directory, lambda: {"machines": []})
    coordinator = ArchiveCoordinator(host, service, None)
    host.archive = coordinator
    caplog.set_level(logging.INFO)
    add_cycle(database, "overdue", "2026-07-10T00:00", image=False)

    # 白天启动不补跑，当日未触发过也须等到下一天。
    coordinator.previous_check = datetime(2026, 11, 2, 11)
    await coordinator.check_schedule(datetime(2026, 11, 2, 11, 1))
    assert coordinator.task is None
    host.status = "running"
    await coordinator.check_schedule(datetime(2026, 11, 3, 3))
    assert coordinator.task is None and host.status == "running"
    assert not host.stop_requested.is_set() and "跳过定时归档" in caplog.text
    assert service.repository.read_last_run() is None

    # 停止监测后等到新的归档时间点，关闭开关的日期也不执行。
    host.status = "stopped"
    await coordinator.check_schedule(datetime(2026, 11, 3, 4))
    assert coordinator.task is None
    save_archive_settings(directory, {"auto_archive_enabled": False})
    await coordinator.check_schedule(datetime(2026, 11, 4, 3))
    assert coordinator.task is None
    save_archive_settings(directory, {"auto_archive_enabled": True})
    await coordinator.check_schedule(datetime(2026, 11, 5, 2, 59, 59))
    assert coordinator.task is None
    await coordinator.check_schedule(datetime(2026, 11, 5, 3))
    assert coordinator.task is not None
    await coordinator.task
    summary = coordinator.last_run
    assert summary["trigger"] == "auto" and summary["archived_count"] == 1

    # 同一设定时间不重复触发，无到期记录的定时检查保留上次真实摘要。
    coordinator.previous_check = datetime(2026, 11, 5, 2, 59)
    await coordinator.check_schedule(datetime(2026, 11, 5, 3))
    assert coordinator.task is None
    await coordinator.check_schedule(datetime(2026, 11, 6, 3))
    assert coordinator.task is None and service.repository.read_last_run() == summary


def test_api_interlock_live_settings_and_persistent_result(installation, monkeypatch):
    directory, database, _ = installation
    add_cycle(database, "history", "2010-07-01T10:00")
    application = create_app(directory, token="a" * 32)
    client_options = {
        "base_url": "http://127.0.0.1/api/v1/",
        "client": ("127.0.0.1", 50000),
        "headers": {"Authorization": f"Bearer {'a' * 32}"},
    }

    # 配置保存后立即影响启动前检查，跳过仅对当次请求有效。
    with TestClient(application, **client_options) as client:
        host = application.state.runtime_host
        finished = threading.Event()
        async def finish_monitoring():
            host.status = "stopped"
            host.task = None
            host.publish_snapshot()
            finished.set()
        monkeypatch.setattr(host, "run_monitoring", finish_monitoring)

        def save_settings(settings):
            snapshot = client.get("configuration").json()["data"]
            payload = {
                "settings": settings,
                "revision": snapshot["revision"],
            }
            assert client.put("configuration", json=payload).status_code == 200

        assert client.post("monitoring/start").json()["data"]["field"] == "archive_due"
        assert client.post("monitoring/start?skip_archive=true").status_code == 200
        assert finished.wait(2)
        assert client.post("monitoring/start").status_code == 409
        save_settings({"auto_archive_enabled": False})
        finished.clear()
        assert client.post("monitoring/start").status_code == 200 and finished.wait(2)
        save_settings({"auto_archive_enabled": True, "archive_retention_months": 999999})
        finished.clear()
        assert client.post("monitoring/start").status_code == 200 and finished.wait(2)
        save_settings({
            "archive_retention_months": 3,
            "archive_time": "12:30",
        })
        assert load_config(directory).archive_time == "12:30"
        assert client.post("monitoring/start").status_code == 409

        # 工作线程等待时，状态查询仍能返回，两种启动请求都被拒绝。
        entered = threading.Event()
        release = threading.Event()
        run_archive = host.archive.service.archive_expired_months
        def wait_in_worker(*args):
            entered.set()
            assert release.wait(5)
            return run_archive(*args)
        monkeypatch.setattr(host.archive.service, "archive_expired_months", wait_in_worker)
        try:
            assert client.post("archive/start").json()["data"]["archiving"]
            assert entered.wait(2)
            assert client.get("state").json()["data"]["archiving"]
            for path in ("archive/start", "monitoring/start", "monitoring/start?skip_archive=true"):
                response = client.post(path)
                assert response.status_code == 409 and "正在归档" in response.json()["message"]
        finally:
            release.set()

        # 等待应用正常退出，确保后台已完成台账和摘要提交。
    restarted = create_app(directory, token="a" * 32)
    with TestClient(restarted, **client_options) as client:
        state = client.get("state").json()["data"]
        summary = state["last_archive"]
        assert not state["archiving"] and not state["running"]
        assert summary["executed_at"] and summary["status"] == "success" and summary["trigger"] == "manual"
        assert (summary["archived_count"], summary["moved_count"], summary["skipped_count"]) == (1, 1, 0)

        # 监测中的手工归档接口也必须拒绝执行，但归档目录接口仍可供查看备份。
        restarted.state.runtime_host.status = "running"
        response = client.post("archive/start")
        assert response.status_code == 409 and "停止监测" in response.json()["message"]
        assert client.get("state").json()["data"]["last_archive"] == summary
        directory_response = client.get("configuration/archive-directory")
        assert directory_response.status_code == 200
        assert directory_response.json()["data"]["directory"] == str(database.config.archive_directory)
        assert database.config.archive_directory.is_dir()


def test_failed_delete_rolls_back_csv_and_retries(installation):
    _, database, service = installation
    config = database.config
    add_cycle(database, "saved", "2026-07-03T07:00")
    service.archive_expired_months(config, NOW, "manual")
    month = config.archive_directory / "2026-07"
    original = (month / "records.csv").read_bytes()

    # 在台账同步后令主库删除失败，已完成的台账内容应逐字节保留。
    add_cycle(database, "retry", "2026-07-04T07:00")
    with closing(sqlite3.connect(config.database_path)) as connection, connection:
        connection.execute("""
            CREATE TRIGGER reject_archive BEFORE DELETE ON cycle_records
            BEGIN SELECT RAISE(ABORT, '事务失败'); END
        """)
    failed = service.archive_expired_months(config, NOW, "manual")
    assert failed["status"] == "failed" and failed["archived_count"] == 0
    assert failed["moved_count"] == 1 and (month / "records.csv").read_bytes() == original
    assert database.cycle_record_repo.get_record("retry") is not None

    # 下次重试使用已移动的图片，只提交一条新台账。
    with closing(sqlite3.connect(config.database_path)) as connection, connection:
        connection.execute("DROP TRIGGER reject_archive")
    assert service.archive_expired_months(config, NOW, "manual")["archived_count"] == 1
    rows = read_csv(month)
    assert [row[0] for row in rows] == ["周期编号", "saved", "retry"]
    assert (month / rows[-1][-2] / "图01.jpg").read_bytes() == b"retry"


@pytest.mark.asyncio
async def test_external_yaml_change_and_offset_month_boundary(installation):
    directory, database, service = installation
    host = RuntimeHost(directory, lambda: {"machines": []})
    host.archive = ArchiveCoordinator(host, service, None)
    config = database.config
    before = datetime(2026, 8, 1) - timedelta(microseconds=1)
    after = datetime(2026, 8, 1)
    add_cycle(database, "last", before.isoformat())
    add_cycle(database, "keep", after.isoformat())

    # 以不同 UTC 偏移保存月界两侧的时间，仍按同一本地月份判断。
    with closing(sqlite3.connect(config.database_path)) as connection, connection:
        connection.executemany("UPDATE cycle_records SET finish_time = ? WHERE cycle_id = ?", [
            (before.astimezone(timezone(timedelta(hours=14))).isoformat(), "last"),
            (after.astimezone(timezone(-timedelta(hours=12))).isoformat(), "keep"),
        ])

    # 在线修改只读目录和定时时间，下一次检查直接使用文件的新值。
    path = directory / "config.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    document["archive"] = {
        "archive_directory": "../new-archive",
        "archive_time": "18:15",
    }
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    host.archive.previous_check = datetime(2026, 11, 1, 18, 14)
    await host.archive.check_schedule(datetime(2026, 11, 1, 18, 15))
    assert host.archive.task is not None
    await host.archive.task

    month = directory.parent / "new-archive/2026-07"
    assert [row[0] for row in read_csv(month)] == ["周期编号", "last"]
    assert database.cycle_record_repo.get_record("keep")
    assert not config.archive_directory.exists()


@pytest.mark.asyncio
async def test_recurring_archive_failures(installation, monkeypatch):
    directory, database, service = installation
    host = RuntimeHost(directory, lambda: [])
    coordinator = ArchiveCoordinator(host, service, None)
    host.archive = coordinator
    add_cycle(database, "broken", "2026-07-10T12:00")

    # 自动任务先返回失败摘要，次日工作线程直接抛错。
    def fail_archive(config, now, trigger):
        if now.day == 2:
            return {"status": "failed", "message": "写入台账失败"}
        raise PermissionError("原图目录不可写")

    monkeypatch.setattr(service, "archive_expired_months", fail_archive)
    for day in (2, 3):
        coordinator.previous_check = datetime(2026, 11, day, 2, 59)
        await coordinator.check_schedule(datetime(2026, 11, day, 3))
        await coordinator.task

    # 两次失败合并为同一条系统记录，最近原因和堆栈来自第二次。
    events = database.abnormal_event_repo.list_events(system_only=True)
    assert len(events) == 1 and events[0]["occurrence_count"] == 2
    assert events[0]["reason"] == "定时自动归档失败" and events[0]["cycle_id"] is None
    assert "原图目录不可写" in events[0]["detail"]
    saved = database.abnormal_event_repo.get_event(events[0]["abnormal_event_id"])
    assert "PermissionError" in saved["traceback_text"]


@pytest.mark.asyncio
async def test_partial_archive_cause(installation, monkeypatch):
    directory, database, service = installation
    coordinator = ArchiveCoordinator(RuntimeHost(directory, lambda: []), service, None)
    locked = add_cycle(database, "belt-locked", "2026-07-12T12:00")
    add_cycle(database, "belt-ready", "2026-07-13T12:00")
    rename = Path.rename

    # 模拟单卷原图移动失败，其他周期继续正常归档。
    def reject_locked(source, destination):
        if source == locked:
            raise PermissionError("图片被占用")
        return rename(source, destination)

    monkeypatch.setattr(Path, "rename", reject_locked)
    coordinator.previous_check = datetime(2026, 11, 2, 2, 59)
    await coordinator.check_schedule(datetime(2026, 11, 2, 3))
    await coordinator.task

    # 归档摘要与系统异常都包含受影响的卷号和文件错误。
    assert coordinator.last_run["status"] == "partial" and coordinator.last_run["archived_count"] == 1
    saved = database.abnormal_event_repo.list_events(system_only=True)
    assert len(saved) == 1 and "belt-locked" in saved[0]["detail"] and "图片被占用" in saved[0]["detail"]
