"""验证图片初筛资源配置的默认值、文件读取和外部输入边界。"""

from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from src.config_util import AppConfig, load_config


def create_configuration():
    """构造不依赖现场设备的公共配置。"""
    return AppConfig(
        database_path=Path("database.sqlite3"),
        evidence_directory=Path("evidence"),
        mvs_development_directory=Path("mvs"),
    )


def test_frame_screening_defaults_match_confirmed_resource_limits():
    configuration = create_configuration()
    configuration.validate()

    assert configuration.frame_screening_worker_count == 1
    assert configuration.frame_screening_queue_capacity == 1024
    assert configuration.frame_screening_memory_limit_mib == 4096


@pytest.mark.parametrize(
    "parameter_name",
    [
        "frame_screening_worker_count",
        "frame_screening_queue_capacity",
        "frame_screening_memory_limit_mib",
    ],
)
@pytest.mark.parametrize("parameter_value", [0, -1, 1.5, True, False, "2", None])
def test_frame_screening_resource_limits_require_positive_integers(
    parameter_name, parameter_value
):
    # 将单个外部资源参数替换为非法值，保留其余合法配置。
    configuration = replace(
        create_configuration(), **{parameter_name: parameter_value}
    )

    with pytest.raises(ValueError, match=f"{parameter_name} 必须是正整数"):
        configuration.validate()


@pytest.mark.parametrize("include_screening_limits", [False, True])
def test_frame_screening_limits_load_from_application_and_machine_sections(
    tmp_path, include_screening_limits
):
    # 写入包含所需路径的最小配置，兼容尚未配置初筛资源的旧文件。
    document = {
        "application": {
            "database_path": "database.sqlite3",
            "evidence_directory": "evidence",
        },
        "camera": {
            "mvs_development_directory": "mvs",
        },
        "machine": {},
    }

    # 将全局内存预算和单机线程、队列容量写入各自业务段落。
    if include_screening_limits:
        document["application"]["frame_screening_memory_limit_mib"] = 1024
        document["machine"]["frame_screening_worker_count"] = 2
        document["machine"]["frame_screening_queue_capacity"] = 64

    # 从 YAML 文件构造并校验运行配置。
    configuration_path = tmp_path / "config.yaml"
    configuration_path.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    configuration = load_config(tmp_path)

    if include_screening_limits:
        assert configuration.frame_screening_memory_limit_mib == 1024
        assert configuration.frame_screening_worker_count == 2
        assert configuration.frame_screening_queue_capacity == 64
    else:
        assert configuration.frame_screening_memory_limit_mib == 4096
        assert configuration.frame_screening_worker_count == 1
        assert configuration.frame_screening_queue_capacity == 1024
