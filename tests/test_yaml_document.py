"""验证公共 YAML 读取器对配置文件的解析规则。"""

from pathlib import Path

import pytest
import yaml

from src.yaml_document import load_yaml_document


@pytest.mark.parametrize("source_text", ["", "# 现场配置\n", "null\n"])
def test_load_yaml_document_normalizes_empty_root(tmp_path: Path, source_text: str) -> None:
    configuration_path = tmp_path / "config.yaml"
    configuration_path.write_text(source_text, encoding="utf-8")

    assert load_yaml_document(configuration_path) == {}


@pytest.mark.parametrize("source_text", ["false", "0", "[]", "''", "配置信息"])
def test_load_yaml_document_rejects_non_mapping_root(tmp_path: Path, source_text: str) -> None:
    configuration_path = tmp_path / "config.yaml"
    configuration_path.write_text(source_text, encoding="utf-8")

    with pytest.raises(ValueError, match="配置文件根节点必须是字典") as failure:
        load_yaml_document(configuration_path)
    assert str(configuration_path) in str(failure.value)


def test_load_yaml_document_distinguishes_io_encoding_and_syntax_errors(tmp_path: Path) -> None:
    configuration_path = tmp_path / "config.yaml"

    # 尚未创建的配置保留文件缺失异常。
    with pytest.raises(FileNotFoundError):
        load_yaml_document(configuration_path)

    # 无法解码的配置保留 UTF-8 解码异常。
    configuration_path.write_bytes(b"\xff")
    with pytest.raises(UnicodeDecodeError):
        load_yaml_document(configuration_path)

    # 语法错误报告文件路径并保留原始解析异常。
    configuration_path.write_text("application: [", encoding="utf-8")
    with pytest.raises(ValueError, match="配置文件解析失败") as failure:
        load_yaml_document(configuration_path)
    assert str(configuration_path) in str(failure.value)
    assert isinstance(failure.value.__cause__, yaml.YAMLError)
