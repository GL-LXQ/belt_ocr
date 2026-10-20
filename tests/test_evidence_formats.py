"""验证历史证据的格式识别、分页、缩略图和空目录状态。"""

from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from src.api.evidence_routes import create_evidence_router
from src.exceptions import EvidenceAccessError
from src.service.evidence_service import EvidenceService


@pytest.fixture(name="evidence_history")
def create_evidence_history(tmp_path: Path):
    """建立通过数据库记录授权的证据目录和 HTTP 客户端。"""
    # 使用记录中的绝对目录创建证据服务。
    record = {
        "evidence_directory": str(tmp_path),
        "retained_evidence_filenames": None,
    }
    service = SimpleNamespace(get_record=Mock(return_value={"record": record}))
    evidence_service = EvidenceService(service)

    # 将现有证据路由挂载到测试应用。
    application = FastAPI()
    application.include_router(create_evidence_router(service), prefix="/api/v1")
    with TestClient(application) as client:
        yield SimpleNamespace(
            directory=tmp_path,
            service=evidence_service,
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


def test_empty_directory_uses_format_neutral_state(evidence_history) -> None:
    response = evidence_history.client.get("/api/v1/records/cycle-1/evidence")
    assert response.status_code == 200
    result = response.json()["data"]
    assert result["state"] == "no_images"
    assert result["count"] == 0
    assert result["images"] == []

    with pytest.raises(EvidenceAccessError, match="JPG / JPEG / BMP"):
        evidence_history.service.validate_selected_images("cycle-1", ["missing"])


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
