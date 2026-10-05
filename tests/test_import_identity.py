"""验证正常调用链在新进程中只加载一份 src 模块身份。"""

import os
from pathlib import Path
import subprocess
import sys
from textwrap import dedent


def test_backend_module_identity_in_fresh_process(tmp_path: Path) -> None:
    """只通过项目根目录导入后端，核对共享类型及源码模块身份。

    Args:
        tmp_path: 子进程的临时工作目录。

    Returns:
        返回示例：
            None  # 类型身份一致，src 源码没有裸模块名或重复加载
    """
    # 子进程仅以项目根目录定位后端，不继承 pytest 的模块搜索路径。
    project_directory = Path(__file__).resolve().parents[1]
    process_environment = dict(os.environ, PYTHONPATH=str(project_directory), PYTHONIOENCODING="utf-8")
    source = dedent('''
        import sqlite3
        import sys
        from contextlib import closing
        from pathlib import Path

        from src.api import app
        from src import database, enums, models
        from src.ocr import process
        from src.repo import measurement_record_repo
        from src.runtime import machine_runtime, runtime_host, system_runtime
        from src.service import measurement_record_service

        # API、Service 和写入链引用同一份 Repo 及业务输入类型。
        assert app.MeasurementRecordRepo is measurement_record_service.MeasurementRecordRepo
        assert app.MeasurementRecordRepo is measurement_record_repo.MeasurementRecordRepo
        assert database.MeasurementRecord is machine_runtime.MeasurementRecord
        assert database.MeasurementRecord is measurement_record_repo.MeasurementRecord
        assert machine_runtime.CommitIntegrityConflictError is measurement_record_repo.CommitIntegrityConflictError

        # 各层使用同一份 OCR 故障类型及运行时枚举。
        assert runtime_host.OcrProcessError is system_runtime.OcrProcessError
        assert system_runtime.OcrProcessError is machine_runtime.OcrProcessError
        assert machine_runtime.OcrProcessError is process.OcrProcessError
        assert system_runtime.EventType is machine_runtime.EventType is enums.EventType
        assert machine_runtime.SessionState is models.SessionState is enums.SessionState
        assert machine_runtime.OCRState is models.OCRState is enums.OCRState

        # 默认 worker 保持轻量导入，不加载推理引擎或模型依赖。
        default_worker = process.OcrProcess.__init__.__kwdefaults__["worker"]
        assert default_worker.__module__ == "src.ocr.worker"
        assert "src.ocr.engine" not in sys.modules
        assert "paddle" not in sys.modules

        # 由真实 Repo 抛出冲突，并用机器运行时引用的异常类型捕获。
        repository = measurement_record_repo.MeasurementRecordRepo
        record_values = ("1", "start", "finish", "[]", None, "evidence", "[]", 0, None)
        with closing(sqlite3.connect(":memory:")) as connection, connection:
            repository.create_table(connection)
            assert repository.insert_or_verify_record(connection, "session-1", record_values)
            try:
                repository.insert_or_verify_record(connection, "session-1", ("2", *record_values[1:]))
            except machine_runtime.CommitIntegrityConflictError as error:
                assert type(error) is measurement_record_repo.CommitIntegrityConflictError
            else:
                raise AssertionError("提交冲突未被拒绝")

        # 项目 src 目录不作为独立模块搜索路径。
        source_directory = Path(sys.argv[1]).resolve() / "src"
        assert source_directory not in {Path(path).resolve() for path in sys.path}

        # 已加载的项目源码只使用 src 名称，每个文件仅有一个模块身份。
        loaded_source_paths = {}
        for module_name, module in tuple(sys.modules.items()):
            module_file = getattr(module, "__file__", None)
            if module_file is None:
                continue
            module_path = Path(module_file).resolve()
            if not module_path.is_relative_to(source_directory):
                continue
            assert module_name == "src" or module_name.startswith("src."), module_name
            assert module_path not in loaded_source_paths, (module_name, loaded_source_paths.get(module_path))
            loaded_source_paths[module_path] = module_name
    ''')

    # 在全新解释器中执行正常导入链，不启动监测、模型或硬件。
    result = subprocess.run(
        [sys.executable, "-c", source, str(project_directory)],
        cwd=tmp_path,
        env=process_environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
