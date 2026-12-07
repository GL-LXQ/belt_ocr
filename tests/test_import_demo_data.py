"""通过正式服务、HTTP 入口和磁盘产物验证离线演示导入。"""

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from PIL import Image

from scripts import import_demo_data as importer
from scripts.demo_dataset import ASSET_DIRECTORY, BELT_MARK
from src.api.app import create_app
from src.config_util import load_config
from src.database import initialize_database_schema
from src.repo.abnormal_event_repo import AbnormalEventRepo
from src.repo.cycle_record_repo import CycleRecordRepo
from src.repo.machine_repo import MachineRepo
from src.service.cycle_record_service import CycleRecordService
from src.service.machine_service import MachineService


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    directory = (tmp_path / "隔离配置").resolve()
    monkeypatch.setenv("BELTVISION_CONFIG_DIR", str(directory))
    monkeypatch.delenv("BELTVISION_LOG_DIRECTORY", raising=False)
    return directory


@pytest.fixture
def demo(isolated):
    return importer.import_demo()


def client_for(directory):
    token = "d" * 32
    return TestClient(create_app(directory, token=token), headers={"Authorization": f"Bearer {token}"},
                      base_url="http://127.0.0.1", client=("127.0.0.1", 50000))


def data(response):
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_single_command_uses_bundled_assets_and_real_overview(isolated, tmp_path):
    # 从仓库外执行，禁止无意使用开发机素材或当前目录。
    script = importer.PROJECT_DIRECTORY / "scripts" / "import_demo_data.py"
    other_log = tmp_path / "其他日志"
    run = subprocess.run([sys.executable, str(script)], cwd=tmp_path, capture_output=True, encoding="utf-8", check=True,
                         env={**os.environ, "BELTVISION_LOG_DIRECTORY": str(other_log)})
    assert str(isolated / "log") in run.stdout
    assert any((isolated / "log" / "debug").glob("*.log")) and not other_log.exists()
    images = sorted(ASSET_DIRECTORY.glob("*.jpg"))
    assert len(images) >= 4 and sum(path.stat().st_size for path in images) < 1024 * 1024
    for path in images:
        with Image.open(path) as image:
            assert (image.format, image.size, image.mode) == ("JPEG", (1280, 192), "L")

    with client_for(isolated) as client:
        machines = data(client.get("/api/v1/machines"))["machines"]
        assert [bool(machine["enabled"]) for machine in machines] == [True, True, True, False]
        assert [machine["di_channel"] for machine in machines] == [0, 1, 2, 3]
        settings = load_config(isolated)
        for machine in machines:
            config = MachineService.build_machine_config(machine, settings)
            assert config.capture_fps > 0
            assert machine["roi_y"] <= machine["motion_roi_top"] < machine["motion_roi_bottom"]
            assert machine["motion_roi_bottom"] <= machine["roi_y"] + machine["roi_height"]
            assert machine["frequency_roi_width"] > 0 and machine["frequency_exposure"] is not None
        for period in ("today", "week", "month"):
            overview = data(client.get("/api/v1/overview", params={"period": period}))
            assert [slot["machine_id"] for slot in overview["slots"]] == [1, 2, 3]
            assert all(slot["total"] and slot["previous_total"] and sum(slot["previous_counts"])
                       for slot in overview["slots"])
            line = overview["line"]
            assert line["total"] == sum(slot["total"] for slot in overview["slots"])
            assert line["recent_hour"] >= line["recent_ten"] > 0
            assert line["change_percent"] == pytest.approx((line["total"] / line["previous_total"] - 1) * 100)


@pytest.mark.parametrize("local", [datetime(2024, 1, 1), datetime(2024, 3, 31, 0, 2)])
def test_year_midnight_and_short_previous_month_keep_all_baselines(isolated, local):
    result = importer.import_demo(now=local)
    repo = CycleRecordRepo(result["database"])
    service = CycleRecordService(repo)
    assert len(result["months"]) >= 2
    for period in ("today", "week", "month"):
        summary = service.get_overview_summary(period, local)
        for slot in summary["slots"]:
            assert slot["total"] > 0 and slot["previous_total"] > 0 and slot["recent_ten"] > 0
    for path in repo.list_month_databases():
        with repo.open_month_database(path) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 3
            for start, finish, machine, cycle, directory in db.execute(
                "SELECT start_time, finish_time, machine_id, cycle_id, evidence_directory FROM cycle_records"
            ):
                moment = datetime.fromisoformat(finish)
                assert moment.utcoffset() == datetime.fromisoformat(start).utcoffset() == timedelta(0)
                assert moment <= local.astimezone(timezone.utc)
                assert moment.astimezone().strftime("%Y-%m") == path.stem
                day = moment.astimezone().strftime("%Y/%m/%d")
                assert Path(directory) == result["evidence"] / day / machine / cycle


def test_history_search_edits_and_review_evidence(isolated, demo):
    samples = demo["samples"]
    repo = CycleRecordRepo(demo["database"])
    with client_for(isolated) as client:
        history = "/api/v1/records"
        previous_month = demo["months"][-2]
        previous_day = datetime.strptime(previous_month + "-01", "%Y-%m-%d").date()
        filters = {"text_length": "long", "text_query": "VEGA", "start_date": previous_day.isoformat(),
                   "additional_text_conditions": json.dumps([{"length": "3", "text": "001"}])}
        total = 0
        for month in demo["months"][-2:]:
            begin = datetime.strptime(month + "-01", "%Y-%m-%d").date()
            last = (begin.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
            in_month = data(client.get(history, params=filters | {"start_date": str(begin), "end_date": str(last)}))
            assert in_month["total"] > 0
            total += in_month["total"]
        assert data(client.get(history, params=filters))["total"] == total
        for text, case in [("4299991E", "review-frequency"), ("4299992E", "review-text"), ("4299993E", "edited")]:
            query = {"text_length": "8", "text_query": text}
            assert data(client.get(history, params=query))["total"] == 0
            hits = data(client.get(history, params=query | {"include_backup_text": True}))["records"]
            if case == "review-frequency":
                assert [(row["cycle_id"], row["matched_backup_lines"]) for row in hits] == [(samples[case], [text])]
                record = data(client.get(f"{history}/{samples[case]}"))["record"]
                assert record["reviewed_lines"] is None and record["frequency_reviewed"] and record["reviewed_at"]
                assert record["original_frequency_hz"] is None and record["final_frequency_hz"] > 0
            else:
                assert hits == []
                record = data(client.get(f"{history}/{samples[case]}"))["record"]
                assert record["reviewed_items"] and record["recognized_lines"] != record["reviewed_lines"]
                assert record["backup_lines"] == []
                month = datetime.fromisoformat(record["finish_time"]).astimezone().strftime("%Y-%m")
                with repo.open_month_database(repo.month_directory / f"{month}.sqlite3") as db:
                    backup, = db.execute("SELECT backup_lines FROM cycle_records WHERE cycle_id = ?",
                                         (samples[case],)).fetchone()
                    assert text in json.loads(backup)
            if case.startswith("review-"):
                actual_names = sorted(path.name for path in Path(record["evidence_directory"]).glob("*.jpg"))
                assert sorted(record["retained_evidence_filenames"]) == actual_names
        retired = data(client.get(history, params={"machine_id": "5"}))["records"]
        assert retired and all(row["machine_name"] == "退役样机" for row in retired)
        missing = data(client.get(f"{history}/{samples['missing-photos']}/evidence"))
        assert missing["state"] == "missing_directory" and missing["relative_directory"]

        pending = data(client.get(history, params={"review_status": "pending"}))["records"]
        pending_cases = ("missing-code", "orientation", "screening", "missing-frequency")
        assert {row["cycle_id"] for row in pending} == {samples[case] for case in pending_cases}
        cycle = samples["missing-frequency"]
        endpoint = f"{history}/{cycle}"
        record = data(client.get(endpoint))["record"]
        evidence = Path(record["evidence_directory"])
        before = data(client.get(endpoint + "/evidence"))
        assert len(before["images"]) >= 3
        for asset in [before["images"][0], before["frequency_image"]]:
            for field in ("url", "thumbnail_url"):
                response = client.get(asset[field])
                assert response.status_code == 200
                with Image.open(BytesIO(response.content)) as image:
                    image.load()
                    assert image.width > 0
        selected = before["images"][1]
        response = data(client.post(endpoint + "/review", json={
            "selected_image_ids": [selected["image_id"]], "reviewed_frequency_hz": "52.31",
            "reviewed_items": [{"category": "long", "text": BELT_MARK}, {"category": "8", "text": "4226152E"}],
        }))
        assert response["deleted_count"] == len(before["images"]) - 1 and not response["cleanup_pending"]
        after = data(client.get(endpoint))["record"]
        assert after["retained_evidence_filenames"] == [selected["filename"]]
        assert [p.name for p in evidence.glob("*.jpg")] == [selected["filename"]]
        assert (evidence / "frequency" / "frequency.jpg").is_file() and after["final_frequency_hz"] == 52.31
        changed = data(client.put(endpoint, json={"reviewed_frequency_hz": "51.22"}))["record"]
        assert changed["final_frequency_hz"] == 51.22 and changed["reviewed_lines"] == after["reviewed_lines"]


def test_event_filters_context_and_batch_handling(isolated, demo):
    with client_for(isolated) as client:
        base = "/api/v1/abnormal-events"
        events = data(client.get(base))["events"]
        assert len(events) == demo["events"] and {row["handling_status"] for row in events} == {"pending", "handled"}
        alarms = data(client.get(base, params={"system_only": True, "keyword": "Modbus"}))["events"]
        assert len(alarms) == 3 and all(alarm["occurrence_count"] == 1 for alarm in alarms)
        assert {event["event_type"] for event in events if event["cycle_id"]} == {"CaptureFailed", "OCRTimeout"}
        for event in events:
            event_id = event["abnormal_event_id"]
            context = data(client.get(f"{base}/{event_id}/log-context"))
            assert context["status"] == "available" and context["matched_by"] == "abnormal_event_id"
            row = context["text"].splitlines()[context["match_line"] - 1]
            assert f"abnormal_event_id={event_id}" in row
            expected_date = datetime.fromisoformat(event["last_occurred_time"]).astimezone().date()
            assert context["file"] == f"debug/{expected_date}.log"
            assert row in (demo["logs"] / context["file"]).read_text(encoding="utf-8")
            if event["cycle_id"]:
                assert f"cycle_id={event['cycle_id']}" in row
                matches = data(client.get(base, params={"cycle_id": event["cycle_id"]}))["events"]
                assert [match["abnormal_event_id"] for match in matches] == [event_id]
                assert client.get(f"/api/v1/records/{event['cycle_id']}").status_code == 404
        pending = [row["abnormal_event_id"] for row in events if row["handling_status"] == "pending"]
        response = client.put(base + "/handling", json={"abnormal_event_ids": pending})
        assert response.status_code == 200
        assert not data(client.get(base, params={"handling_status": "pending"}))["events"]


@pytest.mark.parametrize("occupied", [
    "machine", "event", "evidence", "2025-12.sqlite3", "2025-12.sqlite3-wal", "2025-12.sqlite3-shm",
    "2025-12.sqlite3-journal",
])
def test_nonempty_targets_are_untouched(isolated, occupied):
    config = load_config(importer.select_configuration())
    main = config.database_path
    if occupied in {"machine", "event"}:
        initialize_database_schema(main)
        if occupied == "machine":
            repo = MachineRepo(main)
            repo.soft_delete(repo.insert("旧机", "C", "F", False))
        else:
            AbnormalEventRepo(main).insert(1, "1", None, "旧异常")
        protected = main
    elif occupied == "evidence":
        protected = config.evidence_directory / "old.jpg"
    else:
        protected = main.parent / "cycles" / occupied
    if not protected.exists():
        protected.parent.mkdir(parents=True, exist_ok=True)
        protected.write_bytes(b"existing data")
    original = protected.read_bytes()
    with pytest.raises(ValueError, match="--reset"):
        importer.import_demo()
    assert protected.read_bytes() == original and not (isolated / "log").exists()


def test_isolated_reset_is_repeatable_and_failed_publish_rolls_back(isolated, monkeypatch):
    now = datetime(2026, 1, 1, 0, 2).astimezone()
    # 桌面已启动过但没有业务数据的空库也允许首次导入。
    initialize_database_schema(load_config(importer.select_configuration()).database_path)
    original = importer.import_demo(now=now)
    main, evidence, log = original["database"], original["evidence"], original["logs"]
    sentinel = evidence / "old.jpg"
    sentinel.write_bytes(b"old evidence")
    (log / "old.log").write_bytes(b"old log")
    month_note = main.parent / "cycles" / "note.txt"
    month_note.write_text("保留", encoding="utf-8")
    old_db = main.read_bytes()
    with monkeypatch.context() as patch:
        replace_file = Path.replace

        def fail_last_publish(path, target):
            if target == main and path.parent.name.startswith(".demo-db-"):
                raise OSError("模拟发布失败")
            return replace_file(path, target)

        patch.setattr(Path, "replace", fail_last_publish)
        with pytest.raises(OSError, match="模拟发布失败"):
            importer.import_demo(reset=True, now=now)
    assert main.read_bytes() == old_db and sentinel.read_bytes() == b"old evidence" and (log / "old.log").exists()
    regenerated = importer.import_demo(reset=True, now=now)
    assert regenerated == original and not sentinel.exists() and not (log / "old.log").exists()
    assert month_note.read_text(encoding="utf-8") == "保留"
    lines = {path: path.read_bytes() for path in log.rglob("*.log")}
    assert importer.import_demo(reset=True, now=now) == original
    assert all(path.read_bytes() == content for path, content in lines.items())


def test_ordinary_import_only_appends_to_existing_logs(tmp_path, monkeypatch):
    monkeypatch.delenv("BELTVISION_CONFIG_DIR", raising=False)
    monkeypatch.setenv("BELTVISION_LOG_DIRECTORY", str(tmp_path / "其他日志"))
    root = tmp_path.resolve()
    (root / "config").mkdir()
    shutil.copy(importer.PROJECT_DIRECTORY / "config" / "config.yaml", root / "config")
    monkeypatch.setattr(importer, "PROJECT_DIRECTORY", root)
    now = datetime(2025, 11, 27, 13)
    target = root / "log" / "debug" / "2025-11-27.log"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"existing equipment log\r\n")
    old = target.stat()
    importer.import_demo(now=now)
    first = target.read_bytes()
    assert first.startswith(b"existing equipment log\r\n") and b"abnormal_event_id=" in first
    importer.import_demo(reset=True, now=now + timedelta(minutes=1))
    assert target.read_bytes().startswith(first) and target.stat().st_ino == old.st_ino
    assert not (root / "其他日志").exists()


def test_external_images_use_configured_paths_and_roi(isolated, tmp_path):
    config_file = importer.select_configuration() / "config.yaml"
    config = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    config["application"].update(database_path="../biz/custom.sqlite3", evidence_directory="../photos")
    config_file.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    external = tmp_path / "原始帧"
    external.mkdir()
    source = Image.new("L", (1280, 1024))
    source.paste(185, (0, 436, 1280, 628))
    source.save(external / "frame.bmp")
    result = importer.import_demo(image_directory=external)
    assert result["database"] == (tmp_path / "biz" / "custom.sqlite3").resolve()
    assert result["evidence"] == (tmp_path / "photos").resolve()
    with Image.open(next(result["evidence"].rglob("frame-01.jpg"))) as cropped:
        assert cropped.format == "JPEG" and cropped.size == (1280, 192) and cropped.getextrema() == (185, 185)
    Image.new("L", (10, 10)).save(external / "bad.png")
    with pytest.raises(ValueError, match="ROI"):
        importer.import_demo(image_directory=external, reset=True)
    assert result["database"].is_file()
