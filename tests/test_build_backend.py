"""验证打包预检不会读取现场配置或悄悄接受缺失的原生 OCR 依赖。"""

from __future__ import annotations

import importlib.util
import multiprocessing
from pathlib import Path
import runpy
import sys

import pytest

MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "build_backend.py"
SPEC = importlib.util.spec_from_file_location("build_backend", MODULE_PATH)
build_backend = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(build_backend)


def test_build_preflight_requires_python_312(monkeypatch, tmp_path):
    """验证解释器版本不满足时明确拒绝打包。

    Args:
        monkeypatch: pytest 属性替换工具。
        tmp_path: pytest 临时目录。

    Returns:
        完整返回示例：
        None  # 断言通过时结束
    """
    (tmp_path / "src" / "api").mkdir(parents=True)
    (tmp_path / "src" / "api" / "__main__.py").touch()
    monkeypatch.setattr(build_backend, "ROOT", tmp_path)
    monkeypatch.setattr(build_backend.sys, "version_info", (3, 10))
    monkeypatch.setattr(build_backend.importlib.util, "find_spec", lambda name: object())
    assert build_backend.check_environment(require_ocr=False) == ["需要 Python 3.12，请使用项目 .venv 的解释器。"]


def test_build_preflight_ocr_is_required_unless_explicitly_development(monkeypatch, tmp_path):
    """验证正式包要求 Paddle，开发验证包需要显式选择。

    Args:
        monkeypatch: pytest 属性替换工具。
        tmp_path: pytest 临时目录。

    Returns:
        完整返回示例：
        None  # 断言通过时结束
    """
    (tmp_path / "src" / "api").mkdir(parents=True)
    (tmp_path / "src" / "api" / "__main__.py").touch()
    monkeypatch.setattr(build_backend, "ROOT", tmp_path)
    monkeypatch.setattr(build_backend.sys, "version_info", (3, 12))
    monkeypatch.setattr(build_backend.importlib.util, "find_spec", lambda name: None if name == "paddle" else object())
    assert build_backend.check_environment(require_ocr=False) == []
    assert build_backend.check_environment(require_ocr=True) == ["缺少 paddle；请先安装到当前解释器环境。"]


def test_generated_entry_diverts_worker_before_backend_import(monkeypatch, tmp_path):
    """真实生成入口先分流 spawn，且构建命令收集 OCR 模块。

    Args:
        monkeypatch: 构建依赖替换工具。
        tmp_path: 所有构建输出使用的临时目录。

    Returns:
        None  # 未运行 PyInstaller，入口执行顺序和收集参数已核对
    """
    # 将构建路径和依赖检查替换为隔离的测试环境。
    monkeypatch.setattr(build_backend, "ROOT", tmp_path)
    monkeypatch.setattr(build_backend, "STAGING", tmp_path / "staging")
    monkeypatch.setattr(build_backend, "check_environment", lambda **arguments: [])
    monkeypatch.setattr(sys, "argv", ["build_backend.py"])
    commands = []

    def simulate_pyinstaller(command, **arguments):
        """记录构建命令并生成临时可执行文件占位。

        Args:
            command: PyInstaller 参数。
            arguments: 工作目录与返回码检查参数。

        Returns:
            None  # 构建脚本可以继续验证暂存步骤
        """
        commands.append(command)
        output = tmp_path / "build" / "backend" / "dist" / "beltvision-backend"
        output.mkdir(parents=True)
        name = "beltvision-backend.exe" if sys.platform == "win32" else "beltvision-backend"
        (output / name).touch()

    def divert_worker():
        """模拟冻结入口成功分流并立即离开主程序。

        Args:
            无外部参数。

        Returns:
            None  # 通过特定异常阻止任何后续后端导入
        """
        raise RuntimeError("worker diverted")

    # 用打包替身生成入口，并核对收集模块和搜索路径。
    monkeypatch.setattr(build_backend.subprocess, "run", simulate_pyinstaller)
    assert build_backend.build_backend() == 0
    assert "src.ocr.worker" in commands[0]
    assert "src.ocr.engine" in commands[0]
    assert "ocr.worker" not in commands[0]
    assert "ocr.engine" not in commands[0]
    assert str(tmp_path / "src") not in commands[0]
    assert commands[0].count("--paths") == 1
    assert commands[0][commands[0].index("--paths") + 1] == str(tmp_path)
    assert commands[0][commands[0].index("--collect-submodules") + 1] == "src"

    # 生成入口必须在导入 API 前调用 freeze_support。
    monkeypatch.setattr(multiprocessing, "freeze_support", divert_worker)
    monkeypatch.setitem(sys.modules, "src.api.__main__", None)
    with pytest.raises(RuntimeError, match="worker diverted"):
        runpy.run_path(str(tmp_path / "build" / "backend" / "entry.py"), run_name="__main__")
