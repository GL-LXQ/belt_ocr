"""验证按图片编号读取时省去整目录排序且保留授权检查。"""

import hashlib
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import src.service.evidence_service as evidence_module
from src.service.evidence_service import EvidenceAccessError, EvidenceService


@pytest.fixture
def evidence_service(tmp_path):
    """为临时目录建立周期服务。

    Args:
        tmp_path: pytest 临时目录。

    Returns:
        (
            EvidenceService(...),  # 临时证据服务
            records,  # 周期记录替身
            tmp_path,  # 仅供本测试使用的目录
        )
    """
    # 只授权读取 pytest 创建的临时目录。
    record = {
        "record": {
            "evidence_directory": str(tmp_path),
        },
    }
    records = SimpleNamespace(get_record=Mock(return_value=record))
    return (
        EvidenceService(records),
        records,
        tmp_path,
    )


def test_image_lookup_does_not_materialize_or_sort_full_directory(evidence_service, monkeypatch):
    """验证原图读取只查找匹配编号且仍核对最新记录。

    Args:
        evidence_service: 临时证据服务、记录替身和目录。
        monkeypatch: pytest 提供的属性替换工具。

    Returns:
        None  # 三张图片读取正确，未创建整目录列表或排序键，记录共读取六次
    """
    # 建立多个带有不同内容的临时图片文件。
    service, records, directory = evidence_service
    for frame in range(64):
        (directory / f"frame-{frame}.jpg").write_bytes(str(frame).encode())

    # 让整目录图片对象构造和排序在调用时立即失败。
    materialize = Mock(side_effect=AssertionError("原图读取不能创建整目录图片列表"))
    sort_key = Mock(side_effect=AssertionError("原图读取不能构造排序键"))
    monkeypatch.setattr(evidence_module, "EvidenceFile", materialize)
    monkeypatch.setattr(evidence_module, "build_evidence_image_sort_key", sort_key)

    # 按不透明编号读取不同位置的图片，并核对返回内容。
    for frame in (0, 17, 63):
        image_id = hashlib.sha256(f"frame-{frame}.jpg".encode()).hexdigest()
        image_file, filename, size = service.open_image("cycle", image_id)
        with image_file:
            assert image_file.read() == str(frame).encode()
            assert filename == f"frame-{frame}.jpg"
            assert size == len(str(frame))

    # 每次打开前后各查询一次记录，不执行整目录对象构造或排序。
    assert records.get_record.call_count == 6
    materialize.assert_not_called()
    sort_key.assert_not_called()


@pytest.mark.parametrize(
    ("record", "message", "status"),
    [
        (None, "周期记录不存在。", 404),
        ({
            "evidence_directory": "",
        }, "该记录未保存证据目录。", 404),
        ({
            "evidence_directory": "relative",
        }, "证据目录不是绝对路径，请核对原始记录。", 409),
    ],
)
def test_image_lookup_preserves_record_errors(evidence_service, record, message, status):
    """验证原有记录授权错误文字和状态保持不变。

    Args:
        evidence_service: 临时证据服务、记录替身和目录。
        record: 记录服务本次返回的记录。
        message: 预期错误提示文字。
        status: 预期 HTTP 状态码。

    Returns:
        None  # 缺失记录、空目录或相对路径保留原有错误响应
    """
    # 将原记录替换为指定的无效授权数据。
    service, records, _ = evidence_service
    records.get_record.return_value = {
        "record": record,
    }

    # 核对图片读取没有改写记录授权错误的文字和状态。
    with pytest.raises(EvidenceAccessError) as result:
        service.open_image("cycle", "missing")
    assert (str(result.value), result.value.status_code) == (message, status)


@pytest.mark.parametrize("error", [PermissionError(), FileNotFoundError(), OSError()])
def test_image_lookup_preserves_directory_scan_errors(evidence_service, monkeypatch, error):
    """验证无法枚举目录时保留原始通用提示。

    Args:
        evidence_service: 临时证据服务、记录替身和目录。
        monkeypatch: pytest 提供的属性替换工具。
        error: 模拟目录枚举抛出的错误。

    Returns:
        None  # 枚举错误仍返回原有目录不可读取提示和 404 状态
    """
    # 在真实目录验证之后模拟枚举失败。
    service, _, _ = evidence_service
    monkeypatch.setattr(evidence_module.os, "scandir", Mock(side_effect=error))

    # 核对枚举失败被转换为原有访问提示。
    with pytest.raises(EvidenceAccessError) as result:
        service.open_image("cycle", "missing")
    assert (str(result.value), result.value.status_code) == ("证据目录不可读取，请刷新后重试。", 404)


@pytest.mark.parametrize("entry_kind", ["missing", "directory", "symlink", "text"])
def test_image_lookup_rejects_non_image_entries(evidence_service, entry_kind):
    """验证不存在、目录、链接和非 JPG 文件不进入读取。

    Args:
        evidence_service: 临时证据服务、记录替身和目录。
        entry_kind: 需要拒绝的目录项类型。

    Returns:
        None  # 非普通 JPG 条目仍返回图片不存在提示和 404 状态
    """
    # 根据测试类型确定需要查询的文件名。
    service, _, directory = evidence_service
    filename = "entry.txt" if entry_kind == "text" else "entry.jpg"
    path = directory / filename

    # 创建目录或指向其他文件的符号链接。
    if entry_kind == "directory":
        path.mkdir()
    elif entry_kind == "symlink":
        target = directory / "other.jpg"
        target.write_bytes(b"outside")
        try:
            path.symlink_to(target)
        except OSError:
            pytest.skip("当前平台未允许创建测试链接")
    elif entry_kind == "text":
        path.write_bytes(b"text")

    # 即使编号与文件名匹配，非图片条目仍不能读取。
    with pytest.raises(EvidenceAccessError) as result:
        service.open_image("cycle", hashlib.sha256(filename.encode()).hexdigest())
    assert (str(result.value), result.value.status_code) == ("图片已不存在，请刷新图片列表。", 404)


def test_image_lookup_revalidates_record_directory_after_open(evidence_service, monkeypatch):
    """验证打开文件后目录授权变化仍关闭句柄并拒绝返回。

    Args:
        evidence_service: 临时证据服务、记录替身和目录。
        monkeypatch: pytest 提供的属性替换工具。

    Returns:
        None  # 最新记录目录不匹配时返回 409，已打开的文件关闭
    """
    # 建立原图片及记录即将切换到的另一个目录。
    service, records, directory = evidence_service
    (directory / "entry.jpg").write_bytes(b"image")
    other_directory = directory / "other"
    other_directory.mkdir()
    actual_fdopen = evidence_module.os.fdopen
    opened_files = []

    def change_saved_directory(descriptor, mode):
        """记录打开的文件，并更改后续返回的授权目录。

        Args:
            descriptor: 已打开的测试文件描述符。
            mode: 二进制文件打开模式。

        Returns:
            file_object  # 由被测逻辑负责关闭的二进制文件
        """
        image_file = actual_fdopen(descriptor, mode)
        opened_files.append(image_file)
        records.get_record.return_value = {
            "record": {
                "evidence_directory": str(other_directory),
            },
        }
        return image_file

    # 在文件成功打开后更改记录，再执行原有的最终路径核对。
    monkeypatch.setattr(evidence_module.os, "fdopen", change_saved_directory)
    with pytest.raises(EvidenceAccessError) as result:
        service.open_image("cycle", hashlib.sha256(b"entry.jpg").hexdigest())

    # 检查路径变化提示和已打开句柄的关闭结果。
    assert (str(result.value), result.value.status_code) == ("图片路径已改变，请刷新后重试。", 409)
    assert opened_files and all(image_file.closed for image_file in opened_files)


@pytest.mark.skipif(os.name == "nt", reason="Windows 默认共享模式不允许替换已打开文件")
def test_image_lookup_rejects_replaced_inode_and_closes_file(evidence_service, monkeypatch):
    """验证打开后路径被另一个普通文件替换仍拒绝返回。

    Args:
        evidence_service: 临时证据服务、记录替身和目录。
        monkeypatch: pytest 提供的属性替换工具。

    Returns:
        None  # inode 不匹配时返回 409，已打开的文件关闭
    """
    # 建立内容不同的原图和替换文件。
    service, _, directory = evidence_service
    path = directory / "entry.jpg"
    path.write_bytes(b"original")
    replacement = directory / "replacement.jpg"
    replacement.write_bytes(b"replacement")

    # 保存真实文件操作并收集被测逻辑打开的句柄。
    actual_fstat = evidence_module.os.fstat
    actual_fdopen = evidence_module.os.fdopen
    opened_files = []

    def capture_file(descriptor, mode):
        """记录测试过程中打开的文件句柄。

        Args:
            descriptor: 已打开的测试文件描述符。
            mode: 二进制文件打开模式。

        Returns:
            file_object  # 由被测逻辑负责关闭的二进制文件
        """
        image_file = actual_fdopen(descriptor, mode)
        opened_files.append(image_file)
        return image_file

    def replace_after_open(descriptor):
        """取得打开文件的属性后替换当前路径。

        Args:
            descriptor: 已打开的测试文件描述符。

        Returns:
            os.stat_result(...)  # 路径替换前已打开文件的属性
        """
        result = actual_fstat(descriptor)
        os.replace(replacement, path)
        return result

    # 在读取句柄属性后替换路径，触发 inode 一致性核对。
    monkeypatch.setattr(evidence_module.os, "fdopen", capture_file)
    monkeypatch.setattr(evidence_module.os, "fstat", replace_after_open)
    with pytest.raises(EvidenceAccessError) as result:
        service.open_image("cycle", hashlib.sha256(b"entry.jpg").hexdigest())

    # 检查文件变化提示和已打开句柄的关闭结果。
    assert (str(result.value), result.value.status_code) == ("图片已改变，请刷新后重试。", 409)
    assert opened_files and all(image_file.closed for image_file in opened_files)


@pytest.mark.skipif(os.name == "nt", reason="Windows 默认共享模式不允许替换已打开文件")
def test_image_lookup_rejects_replaced_symlink_and_closes_file(evidence_service, monkeypatch):
    """验证文件打开后路径被替换为链接时关闭句柄并拒绝返回。

    Args:
        evidence_service: 临时证据服务、记录替身和目录。
        monkeypatch: pytest 提供的属性替换工具。

    Returns:
        None  # 路径变为符号链接时返回 409，已打开的文件关闭
    """
    # 建立原图及替换链接指向的另一个文件。
    service, _, directory = evidence_service
    path = directory / "entry.jpg"
    path.write_bytes(b"original")
    target = directory / "target.jpg"
    target.write_bytes(b"target")

    # 准备替换链接，并收集被测逻辑打开的句柄。
    replacement = directory / "replacement.jpg"
    replacement.symlink_to(target)
    actual_fdopen = evidence_module.os.fdopen
    opened_files = []

    def replace_after_open(descriptor, mode):
        """在取得原图句柄后将原路径替换为符号链接。

        Args:
            descriptor: 已打开的测试文件描述符。
            mode: 二进制文件打开模式。

        Returns:
            file_object  # 由被测逻辑负责关闭的原图句柄
        """
        image_file = actual_fdopen(descriptor, mode)
        opened_files.append(image_file)
        os.replace(replacement, path)
        return image_file

    # 在文件打开后替换路径，触发最终符号链接核对。
    monkeypatch.setattr(evidence_module.os, "fdopen", replace_after_open)
    with pytest.raises(EvidenceAccessError) as result:
        service.open_image("cycle", hashlib.sha256(b"entry.jpg").hexdigest())

    # 检查链接变化提示和已打开句柄的关闭结果。
    assert (str(result.value), result.value.status_code) == ("图片路径已改变，请刷新后重试。", 409)
    assert opened_files and all(image_file.closed for image_file in opened_files)
