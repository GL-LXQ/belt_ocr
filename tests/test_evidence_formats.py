"""验证历史证据的格式识别、分页、缩略图和访问状态。"""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from errno import ELOOP
from io import BytesIO
from pathlib import Path
from threading import BoundedSemaphore, Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from src.api import evidence_routes
from src.api.app import handle_app_error
from src.evidence_storage import FREQUENCY_IMAGE_PATH
from src.exceptions import AppError, ConflictError, ForbiddenError, NotFoundError, ValidationError
from src.service import evidence_service
from src.service.evidence_service import EvidenceService


@pytest.fixture(name="evidence_history")
def create_evidence_history(tmp_path: Path):
    """建立通过数据库记录授权的证据目录和 HTTP 客户端。"""
    # 使用记录中的绝对目录创建证据服务。
    record = {
        "evidence_directory": str(tmp_path),
        "retained_evidence_filenames": None,
    }
    service = SimpleNamespace(
        get_record=Mock(return_value={"record": record}),
        database_provider=lambda: SimpleNamespace(config=SimpleNamespace(evidence_directory=tmp_path)),
    )
    evidence = EvidenceService(service)

    # 使用正式的业务异常处理器测试证据路由。
    application = FastAPI()
    application.add_exception_handler(AppError, handle_app_error)
    application.include_router(evidence_routes.create_evidence_router(service), prefix="/api/v1")
    with TestClient(application) as client:
        yield SimpleNamespace(
            directory=tmp_path,
            record=record,
            service=evidence,
            client=client,
        )


def test_mixed_formats_are_paginated_in_numeric_frame_order(evidence_history) -> None:
    # 为同一采集编号准备三种扩展名和大小写。
    capture_id = "0123456789ab4def8123456789abcdef"
    filenames = [
        f"{capture_id}-2.BMP",
        f"{capture_id}-10.jpg",
        f"{capture_id}-12.JPEG",
    ]
    for filename in filenames:
        (evidence_history.directory / filename).write_bytes(b"image")
    (evidence_history.directory / "notes.txt").write_text("说明", encoding="utf-8")

    # 分页结果按帧号排序，并保留全部格式的访问地址。
    response = evidence_history.client.get(
        "/api/v1/records/cycle-1/evidence", params={"page_size": 2}
    )
    assert response.status_code == 200
    first_page = response.json()["data"]
    assert first_page["state"] == "available"
    assert first_page["count"] == 3
    assert first_page["total_pages"] == 2
    assert [image["filename"] for image in first_page["images"]] == filenames[:2]
    assert all(
        image["thumbnail_url"].endswith("?thumbnail=true")
        for image in first_page["images"]
    )

    second_page = evidence_history.client.get(
        "/api/v1/records/cycle-1/evidence", params={"page": 2, "page_size": 2}
    ).json()["data"]
    assert [image["filename"] for image in second_page["images"]] == filenames[2:]


@pytest.mark.parametrize(
    "filename, image_format, media_type",
    [
        ("frame.jpg", "JPEG", "image/jpeg"),
        ("frame.JPEG", "JPEG", "image/jpeg"),
        ("frame.BMP", "BMP", "image/bmp"),
        ("frame.jpg", "BMP", "image/bmp"),
    ],
)
def test_original_response_uses_actual_format(
    evidence_history, filename: str, image_format: str, media_type: str
) -> None:
    # 写入真实编码图片。
    image_path = evidence_history.directory / filename
    Image.new("RGB", (12, 9), (37, 83, 151)).save(image_path, format=image_format)
    original_content = image_path.read_bytes()

    # 通过当前周期编号生成图片身份。
    image_id = evidence_history.service.build_image_id("cycle-1", filename)

    # 原图响应返回完整字节和实际图片格式。
    response = evidence_history.client.get(f"/api/v1/records/cycle-1/images/{image_id}")
    assert response.status_code == 200
    assert response.headers["content-type"] == media_type
    assert int(response.headers["content-length"]) == len(original_content)
    assert response.headers["cache-control"] == "private, no-store"
    assert response.content == original_content


def test_bmp_thumbnail_does_not_change_original(evidence_history) -> None:
    # 保存超过缩略图尺寸的原始 BMP 图片。
    image_path = evidence_history.directory / "frame.bmp"
    Image.new("RGB", (960, 720), (37, 83, 151)).save(image_path, format="BMP")
    original_content = image_path.read_bytes()
    image_id = evidence_history.service.build_image_id("cycle-1", image_path.name)

    # 读取内存中生成的 JPEG 缩略图。
    response = evidence_history.client.get(
        f"/api/v1/records/cycle-1/images/{image_id}", params={"thumbnail": True}
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    with Image.open(BytesIO(response.content)) as thumbnail:
        assert thumbnail.format == "JPEG"
        assert thumbnail.size == (640, 480)

    # 缩略图请求不改写原图，也不创建额外文件。
    assert image_path.read_bytes() == original_content
    assert list(evidence_history.directory.iterdir()) == [image_path]


def test_thumbnail_waits_for_slot_before_opening_image(evidence_history, monkeypatch) -> None:
    # 占住唯一名额，观察另一个请求进入等待时是否已经打开图片。
    waiting_for_slot = Event()
    opened_files = []
    closed_before_release = []

    class ObservedSemaphore(BoundedSemaphore):
        def __enter__(self):
            waiting_for_slot.set()
            return super().__enter__()

        def __exit__(self, *arguments):
            closed_before_release.append(opened_files[0].closed)
            return super().__exit__(*arguments)

    def open_image(service, cycle_id, image_id):
        result = original_open(service, cycle_id, image_id)
        opened_files.append(result[0])
        return result

    slots = ObservedSemaphore(1)
    original_open = EvidenceService.open_image
    monkeypatch.setattr(evidence_routes, "THUMBNAIL_SLOTS", slots)
    monkeypatch.setattr(EvidenceService, "open_image", open_image)
    path = evidence_history.directory / "frame.bmp"
    Image.new("RGB", (12, 9)).save(path)
    save_image = Image.Image.save

    def save_after_release(image, *args, **kwargs):
        assert closed_before_release == [True]
        return save_image(image, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "save", save_after_release)
    image_id = EvidenceService.build_image_id("cycle-1", path.name)
    url = f"/api/v1/records/cycle-1/images/{image_id}?thumbnail=true"

    with ThreadPoolExecutor(max_workers=1) as executor:
        slots.acquire()
        try:
            request = executor.submit(evidence_history.client.get, url)
            assert waiting_for_slot.wait(timeout=5)
            assert not opened_files
        finally:
            slots.release()
        assert request.result(timeout=5).status_code == 200

    assert closed_before_release == [True]


@pytest.mark.parametrize("error_type", [NotFoundError, ForbiddenError, ConflictError])
def test_thumbnail_preserves_open_image_error(evidence_history, monkeypatch, error_type) -> None:
    failure = error_type("读取证据失败")
    monkeypatch.setattr(EvidenceService, "open_image", Mock(side_effect=failure))

    response = evidence_history.client.get("/api/v1/records/cycle-1/images/image-id?thumbnail=true")

    assert response.status_code == failure.status_code
    assert response.json()["message"] == str(failure)


def test_empty_directory_uses_format_neutral_state(evidence_history) -> None:
    response = evidence_history.client.get("/api/v1/records/cycle-1/evidence")
    assert response.status_code == 200
    result = response.json()["data"]
    assert result["state"] == "no_images"
    assert result["count"] == 0
    assert result["images"] == []
    assert result["frequency_image"] is None

    with pytest.raises(ValidationError, match="JPG / JPEG / BMP"):
        evidence_history.service.validate_selected_images("cycle-1", ["missing"])


def test_frequency_image_uses_existing_original_and_thumbnail_routes(evidence_history) -> None:
    # 创建同名皮带图和独立表屏图，只将皮带图加入复核留存清单。
    directory = evidence_history.directory
    image_path = directory / FREQUENCY_IMAGE_PATH
    image_path.parent.mkdir()
    Image.new("RGB", (960, 720), (235, 198, 12)).save(image_path)
    Image.new("RGB", (12, 9), (37, 83, 151)).save(directory / image_path.name)
    evidence_history.record.update({
        "frequency_image_path": FREQUENCY_IMAGE_PATH,
        "retained_evidence_filenames": [image_path.name],
    })

    # 皮带图继续独立分页，表屏图使用不同的图片编号。
    records_url = "/api/v1/records/cycle-1"
    page = evidence_history.client.get(f"{records_url}/evidence").json()["data"]
    assert page["count"] == 1
    belt_image, = page["images"]
    frequency_image = page["frequency_image"]
    assert frequency_image["filename"] == belt_image["filename"] == "frequency.jpg"
    assert frequency_image["image_id"] != belt_image["image_id"]

    # 表屏原图和缩略图都由已有接口返回。
    original = evidence_history.client.get(frequency_image["url"])
    assert original.status_code == 200
    assert original.headers["content-type"] == "image/jpeg"
    assert original.content == image_path.read_bytes()
    thumbnail = evidence_history.client.get(frequency_image["thumbnail_url"])
    assert thumbnail.status_code == 200
    with Image.open(BytesIO(thumbnail.content)) as decoded:
        assert decoded.format == "JPEG"
        assert decoded.size == (640, 480)

    # 其他周期的编号不能读取该表屏图。
    other_id = EvidenceService.build_image_id("cycle-2", FREQUENCY_IMAGE_PATH)
    assert evidence_history.client.get(f"{records_url}/images/{other_id}").status_code == 404


@pytest.mark.parametrize("link_target", ["directory", "file"])
def test_frequency_image_rejects_symbolic_links(evidence_history, link_target: str) -> None:
    # 把表屏子目录或截图替换为指向其他位置的链接。
    directory = evidence_history.directory
    target_directory = directory / "other"
    target_directory.mkdir()
    image_path = directory / FREQUENCY_IMAGE_PATH
    target_image = target_directory / image_path.name
    Image.new("RGB", (12, 9)).save(target_image)
    try:
        if link_target == "directory":
            image_path.parent.symlink_to(target_directory, target_is_directory=True)
        else:
            image_path.parent.mkdir()
            image_path.symlink_to(target_image)
    except OSError:
        pytest.skip("当前环境无法创建符号链接。")
    evidence_history.record["frequency_image_path"] = FREQUENCY_IMAGE_PATH

    # 表屏图列表隐藏链接，直接访问也拒绝打开。
    records_url = "/api/v1/records/cycle-1"
    image_id = EvidenceService.build_image_id("cycle-1", FREQUENCY_IMAGE_PATH)
    assert evidence_history.client.get(f"{records_url}/evidence").json()["data"]["frequency_image"] is None
    assert evidence_history.client.get(f"{records_url}/images/{image_id}").status_code == 403


@pytest.mark.parametrize("recorded_path", ["../other.jpg", "frequency/../other.jpg", FREQUENCY_IMAGE_PATH])
def test_frequency_image_ignores_invalid_paths_and_missing_images(evidence_history, recorded_path: str) -> None:
    # 留下其他证据图，表屏路径不可用时不影响正常证据列表。
    Image.new("RGB", (12, 9)).save(evidence_history.directory / "other.jpg")
    evidence_history.record["frequency_image_path"] = recorded_path
    records_url = "/api/v1/records/cycle-1"
    page = evidence_history.client.get(f"{records_url}/evidence").json()["data"]
    assert page["frequency_image"] is None
    assert [image["filename"] for image in page["images"]] == ["other.jpg"]

    # 用无效路径生成的编号也无法读取图片。
    image_id = EvidenceService.build_image_id("cycle-1", recorded_path)
    assert evidence_history.client.get(f"{records_url}/images/{image_id}").status_code == 404


def test_bmp_cannot_be_opened_with_another_cycle_image_id(evidence_history) -> None:
    Image.new("RGB", (12, 9)).save(evidence_history.directory / "frame.bmp")
    image_id = evidence_history.service.build_image_id("other-cycle", "frame.bmp")

    response = evidence_history.client.get(f"/api/v1/records/cycle-1/images/{image_id}")
    assert response.status_code == 404
    assert response.json()["success"] is False


@pytest.mark.parametrize("thumbnail", [False, True])
def test_invalid_image_is_rejected_without_modifying_file(
    evidence_history, thumbnail: bool
) -> None:
    image_path = evidence_history.directory / "frame.bmp"
    image_path.write_bytes(b"invalid image")
    image_id = evidence_history.service.build_image_id("cycle-1", image_path.name)

    response = evidence_history.client.get(
        f"/api/v1/records/cycle-1/images/{image_id}",
        params={"thumbnail": thumbnail},
    )
    assert response.status_code == 422
    assert "原始文件仍保留" in response.json()["message"]
    assert image_path.read_bytes() == b"invalid image"


@pytest.mark.parametrize(
    "directory_kind, directory_state, error_status, error_message",
    [
        ("missing", "missing_directory", 404, "证据目录不存在。"),
        ("symlink", "access_denied", 403, "证据目录包含链接，无法安全打开。"),
        ("junction", "access_denied", 403, "证据目录包含链接，无法安全打开。"),
        ("unreadable", "access_denied", 403, "没有证据目录访问权限。"),
        ("read_error", "read_error", None, None),
    ],
)
def test_unavailable_directory_keeps_list_state_and_direct_access_error(
    evidence_history,
    monkeypatch: pytest.MonkeyPatch,
    directory_kind: str,
    directory_state: str,
    error_status: int | None,
    error_message: str | None,
) -> None:
    # 将周期证据目录指向不可用的路径。
    directory = evidence_history.directory / "unavailable"
    evidence_history.record["evidence_directory"] = str(directory)
    if directory_kind in ("symlink", "junction"):
        check_name = "is_symlink" if directory_kind == "symlink" else "is_junction"
        link_check = getattr(Path, check_name)
        monkeypatch.setattr(Path, check_name, lambda path: path == directory or link_check(path))
    elif directory_kind in ("unreadable", "read_error"):
        directory.mkdir()
        directory_scanner = os.scandir
        scan_error = PermissionError("目录访问被拒绝") if directory_kind == "unreadable" else OSError("目录读取失败")

        def scan_unavailable_directory(path):
            """打开目标目录时抛出指定的故障。"""
            if path == directory:
                raise scan_error
            return directory_scanner(path)

        monkeypatch.setattr(os, "scandir", scan_unavailable_directory)

    # 列表以目录状态返回，并保留未知图片总数。
    records_url = "/api/v1/records/cycle-1"
    list_response = evidence_history.client.get(f"{records_url}/evidence")
    assert list_response.status_code == 200
    result = list_response.json()["data"]
    assert (result["state"], result["count"], result["images"]) == (directory_state, None, [])

    # 直接查看目录或图片时返回相应的业务错误。
    if error_status is None:
        return
    for resource in ("evidence-directory", "images/image-id"):
        response = evidence_history.client.get(f"{records_url}/{resource}")
        assert response.status_code == error_status
        assert response.json() == {
            "success": False,
            "data": None,
            "message": error_message,
        }


@pytest.mark.parametrize("config_text", [None, "application: [", "camera: [bad]", "application: {}"])
def test_missing_evidence_with_unreadable_config(evidence_history, config_text) -> None:
    # 停机时分别模拟配置丢失、语法错误、段落类型错误和缺少必填项。
    service = evidence_history.service.cycle_record_service
    service.database_provider = None
    service.configuration_directory = evidence_history.directory
    if config_text is not None:
        (service.configuration_directory / "config.yaml").write_text(config_text, encoding="utf-8")

    # 缺图列表正常返回，省略无法计算的相对路径。
    evidence_history.record["evidence_directory"] = str(evidence_history.directory / "missing")
    response = evidence_history.client.get("/api/v1/records/cycle-1/evidence")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["state"] == "missing_directory" and data["images"] == []
    assert data["relative_directory"] is None


@pytest.mark.parametrize("root_kind", ["parent", "alias"])
def test_missing_evidence_normalizes_configured_root(evidence_history, root_kind) -> None:
    # 用含上级目录或符号别名的绝对路径配置同一个证据根目录。
    root = evidence_history.directory / "photos"
    root.mkdir()
    configured_root = root / ".." / root.name
    if root_kind == "alias":
        configured_root = evidence_history.directory / "photo-alias"
        try:
            configured_root.symlink_to(root, target_is_directory=True)
        except OSError:
            pytest.skip("当前环境无法创建符号链接。")
    service = evidence_history.service.cycle_record_service
    config = SimpleNamespace(evidence_directory=configured_root)
    service.database_provider = lambda: SimpleNamespace(config=config)

    # 使用记录中保存的真实路径计算显示值。
    relative = "2026/04/18/1/cycle-1"
    evidence_history.record["evidence_directory"] = str(root / relative)
    response = evidence_history.client.get("/api/v1/records/cycle-1/evidence")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["state"] == "missing_directory"
    assert data["relative_directory"] == relative

    # 根外的缺图记录仍省略路径。
    evidence_history.record["evidence_directory"] = str(evidence_history.directory / "outside" / relative)
    outside = evidence_history.client.get("/api/v1/records/cycle-1/evidence").json()["data"]
    assert outside["state"] == "missing_directory" and outside["relative_directory"] is None

    # 记录自身经过链接时仍拒绝访问。
    if root_kind == "alias":
        evidence_history.record["evidence_directory"] = str(configured_root / relative)
        linked = evidence_history.client.get("/api/v1/records/cycle-1/evidence").json()["data"]
        assert linked["state"] == "access_denied" and linked["relative_directory"] is None


def test_direct_image_link_is_forbidden(evidence_history) -> None:
    # 创建指向普通图片的证据链接。
    image_path = evidence_history.directory / "frame.bmp"
    Image.new("RGB", (12, 9)).save(image_path)
    linked_image = evidence_history.directory / "linked.bmp"
    try:
        linked_image.symlink_to(image_path)
    except OSError:
        pytest.skip("当前环境无法创建符号链接。")

    # 直接请求链接返回 403，证据列表只展示普通图片。
    record_url = "/api/v1/records/cycle-1"
    image_id = evidence_history.service.build_image_id("cycle-1", linked_image.name)
    response = evidence_history.client.get(f"{record_url}/images/{image_id}")
    assert response.status_code == 403
    response = evidence_history.client.get(f"{record_url}/evidence")
    assert [image["filename"] for image in response.json()["data"]["images"]] == [image_path.name]


def test_image_link_swap_is_forbidden(evidence_history, monkeypatch: pytest.MonkeyPatch) -> None:
    # 准备一张能够在目录中找到的普通图片。
    image_path = evidence_history.directory / "frame.bmp"
    Image.new("RGB", (12, 9)).save(image_path)
    image_id = evidence_history.service.build_image_id("cycle-1", image_path.name)

    # 模拟文件打开时发现图片路径被换成链接。
    file_opener = os.open

    def open_with_link_error(path, *args, **kwargs):
        """打开目标图片时抛出链接错误。"""
        if Path(path) == image_path:
            raise OSError(ELOOP, "图片路径已替换")
        return file_opener(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_with_link_error)

    # 原图接口返回禁止访问并使用固定提示。
    response = evidence_history.client.get(f"/api/v1/records/cycle-1/images/{image_id}")
    assert response.status_code == 403
    assert response.json()["message"] == "证据图片包含链接，无法安全打开。"


def test_cleanup_status_database_failure_keeps_cleanup_pending(
    evidence_history,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 准备一条已复核并需要保存清理状态的记录。
    evidence_history.record.update(
        {
            "reviewed_at": "2026-10-11T00:00:01+00:00",
            "retained_evidence_filenames": ["retained.bmp"],
        }
    )
    failure = sqlite3.OperationalError("database unavailable")
    repository = SimpleNamespace(update_evidence_cleanup_status=Mock(side_effect=failure))
    evidence_history.service.cycle_record_service.cycle_record_repo = repository

    # 回写失败时保留待清理状态，并记录原始异常。
    result = evidence_history.service.cleanup_unretained_images("cycle-1")
    assert result == {
        "deleted_count": 0,
        "failed_count": 1,
        "cleanup_pending": True,
    }
    repository.update_evidence_cleanup_status.assert_called_once_with("cycle-1", False, 0)
    assert "证据清理状态保存失败 cycle_id=cycle-1" in caplog.text
    assert "sqlite3.OperationalError: database unavailable" in caplog.text


def test_cleanup_retries_permission_errors_in_batches(evidence_history, monkeypatch, caplog) -> None:
    # 同批准备可立即删除、暂时占用、持续占用和其他 I/O 错误的文件。
    directory = evidence_history.directory
    for index in range(1, 7):
        (directory / f"{index}.jpg").touch()
    evidence_history.record.update({
        "reviewed_at": "2026-10-11T00:00:01+00:00",
        "retained_evidence_filenames": ["1.jpg"],
    })
    save_status = Mock(return_value=True)
    evidence_history.service.cycle_record_service.update_evidence_cleanup_status = save_status
    attempts = []
    original_unlink = Path.unlink
    blocked_attempts = {"2.jpg": 1, "3.jpg": 2, "6.jpg": 3}

    def unlink_image(path, *arguments, **options):
        attempts.append(path.name)
        if path.name == "4.jpg":
            raise OSError("文件系统读取失败")
        if attempts.count(path.name) <= blocked_attempts.get(path.name, 0):
            raise PermissionError("文件被占用")
        return original_unlink(path, *arguments, **options)

    monkeypatch.setattr(Path, "unlink", unlink_image)
    monkeypatch.setattr(evidence_service, "sleep", attempts.append)

    result = evidence_history.service.cleanup_unretained_images("cycle-1")

    assert attempts == [
        "2.jpg", "3.jpg", "4.jpg", "5.jpg", "6.jpg",
        0.05, "2.jpg", "3.jpg", "6.jpg",
        0.1, "3.jpg", "6.jpg",
    ]
    assert result == {"deleted_count": 3, "failed_count": 2, "cleanup_pending": True}
    assert {path.name for path in directory.iterdir()} == {"1.jpg", "4.jpg", "6.jpg"}
    save_status.assert_called_once_with("cycle-1", True, 2)
    assert [entry.args[0].name for entry in caplog.records if entry.name == evidence_service.__name__] == [
        "4.jpg", "6.jpg",
    ]


def test_cleanup_does_not_follow_a_directory_link_added_during_retry(evidence_history, monkeypatch) -> None:
    # 模拟首轮删除被占用后，原目录路径在等待期间被替换成链接。
    directory = evidence_history.directory / "cycle"
    directory.mkdir()
    moved_directory = directory.with_name("moved")
    outside_directory = directory.with_name("outside")
    outside_directory.mkdir()
    (directory / "extra.jpg").touch()
    outside_image = outside_directory / "extra.jpg"
    outside_image.touch()
    evidence_history.record.update({
        "evidence_directory": str(directory),
        "reviewed_at": "2026-10-11T00:00:01+00:00",
        "retained_evidence_filenames": ["kept.jpg"],
    })
    save_status = Mock(return_value=True)
    evidence_history.service.cycle_record_service.update_evidence_cleanup_status = save_status
    unlink_image = Mock(side_effect=PermissionError("文件被占用"))
    monkeypatch.setattr(Path, "unlink", unlink_image)

    def replace_directory(delay):
        directory.rename(moved_directory)
        try:
            directory.symlink_to(outside_directory, target_is_directory=True)
        except OSError:
            pytest.skip("当前环境无法创建符号链接。")

    monkeypatch.setattr(evidence_service, "sleep", replace_directory)

    result = evidence_history.service.cleanup_unretained_images("cycle-1")

    unlink_image.assert_called_once_with()
    assert result == {"deleted_count": 0, "failed_count": 1, "cleanup_pending": True}
    assert outside_image.exists()


@pytest.mark.parametrize("filename", ["", "invalid\0.jpg", "folder/kept.jpg", "folder\\kept.jpg", "other.txt"])
def test_automatic_cleanup_rejects_invalid_retained_names(evidence_history, filename) -> None:
    original = evidence_history.directory / "kept.jpg"
    original.touch()
    evidence_history.record.update({
        "reviewed_at": "2026-10-11T00:00:01+00:00",
        "retained_evidence_filenames": [filename],
    })

    with pytest.raises(ConflictError, match="无效图片文件名"):
        evidence_history.service.cleanup_unretained_images("cycle-1", automatic=True)

    assert original.exists()
