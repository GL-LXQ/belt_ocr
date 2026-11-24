"""读取和解析项目共用的 YAML 配置文档。"""

from pathlib import Path

import yaml


def parse_yaml_document(source_bytes: bytes, configuration_path: Path) -> dict:
    """解析已读取的 UTF-8 配置字节。

    Args:
        source_bytes: 配置文件的原始字节。
        configuration_path: 用于错误提示的配置路径。

    Returns:
        YAML 根节点的字典，空文档返回空字典。
    """
    # 解码配置文件内容。
    source_text = source_bytes.decode("utf-8")

    # 解析 YAML 并报告具体的语法错误。
    try:
        document = yaml.safe_load(source_text)
    except yaml.YAMLError as error:
        raise ValueError(f"配置文件解析失败：{configuration_path}\n{error}") from error

    # 将空文档统一转换为空字典。
    if document is None:
        return {}

    # 拒绝不是字典的根节点。
    if not isinstance(document, dict):
        raise ValueError(f"配置文件根节点必须是字典：{configuration_path}")
    return document


def load_yaml_document(configuration_path: Path) -> dict:
    """读取配置文件并解析 YAML 文档。

    Args:
        configuration_path: 配置文件路径。

    Returns:
        YAML 根节点的字典，文件读取错误由调用方处理。
    """
    source_bytes = configuration_path.read_bytes()
    return parse_yaml_document(source_bytes, configuration_path)
