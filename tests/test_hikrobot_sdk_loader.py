"""验证 MVS 加载器在监测重启和初始化失败后复用搜索目录。"""

import ctypes
import importlib
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, call

import pytest

from src.camera import hikrobot_sdk


BINDING_NAMES = ("MvCameraControl_class", "CameraParams_header", "MvErrorDefine_const")


class LoaderEnvironment(dict):
    """隔离环境变量，并记录 PATH 写入和一次性失败。"""

    def __init__(self, common_directory: Path) -> None:
        """保存测试环境变量和写入计数。

        Args:
            common_directory: 测试用 Windows 公共文件目录。

        Returns:
            返回示例：
                None  # 环境变量和计数已建立
        """
        super().__init__({"PATH": "existing-path", "CommonProgramFiles(x86)": str(common_directory)})
        self.path_write_attempts = 0
        self.path_write_successes = 0
        self.path_error: OSError | None = None

    def __setitem__(self, key: str, value: str) -> None:
        """记录 PATH 写入，并在指定时抛出一次异常。

        Args:
            key: 本次写入的环境变量名称。
            value: 本次写入的环境变量值。

        Returns:
            返回示例：
                None  # 写入成功，或抛出已配置的异常
        """
        if key == "PATH":
            self.path_write_attempts += 1
            if self.path_error is not None:
                error = self.path_error
                self.path_error = None
                raise error
            self.path_write_successes += 1
        super().__setitem__(key, value)


@pytest.fixture(name="loader_state")
def create_loader_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    """建立不接触真实 DLL 和进程环境变量的加载器依赖。

    Args:
        monkeypatch: 恢复模块和依赖替换的 pytest 工具。
        tmp_path: 本用例的独立临时目录。

    Returns:
        返回示例：
            SimpleNamespace(
                development_directory=Path("Development"),  # 绑定开发目录
                import_directory=Path("MvImport"),  # Python 绑定目录
                dll_directory=Path("Runtime"),  # DLL 搜索目录
                common_directory=Path("Common Files"),  # 默认目录根路径
                environment={},  # 隔离的环境变量
                cookie=object(),  # 记录关闭调用的测试句柄
                add_directory=Mock(),  # 目录注册入口
                camera_class=object(),  # SDK 初始化和结束入口
                modules={},  # 已缓存的最小绑定模块
                import_module=Mock(),  # 绑定导入入口
            )
    """
    # 隔离每个用例的绑定目录和搜索目录登记。
    monkeypatch.setattr(hikrobot_sdk, "_binding_directories", None)
    monkeypatch.setattr(hikrobot_sdk, "_dll_directory_handles", {})
    monkeypatch.setattr(hikrobot_sdk, "_dll_path_directories", set())

    # 临时文件只满足路径检查，厂商绑定由测试缓存提供。
    development_directory = tmp_path / "Development"
    import_directory = development_directory / "Samples" / "Python" / "MvImport"
    import_directory.mkdir(parents=True)
    (import_directory / "MvCameraControl_class.py").write_text("# 测试绑定标记。\n", encoding="utf-8")
    dll_directory = tmp_path / "Runtime"
    common_directory = tmp_path / "Common Files"

    # 仅替换加载器持有的 os 和 sys 引用，不改变真实进程环境。
    environment = LoaderEnvironment(common_directory)
    cookie = SimpleNamespace(close=Mock())
    add_directory = Mock(return_value=cookie)
    monkeypatch.setattr(hikrobot_sdk, "os", SimpleNamespace(
        environ=environment, pathsep=";", add_dll_directory=add_directory,
    ))
    monkeypatch.setattr(hikrobot_sdk, "sys", SimpleNamespace(path=list(sys.path)))

    # 提供初始化和结束方法，避免调用任何实际 SDK。
    camera_class = SimpleNamespace(MV_CC_Initialize=Mock(return_value=0), MV_CC_Finalize=Mock(return_value=0))
    modules = {name: ModuleType(name) for name in BINDING_NAMES}
    modules["MvCameraControl_class"].MvCamera = camera_class
    modules["MvErrorDefine_const"].MV_OK = 0
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)

    # 导入仍走 Python 模块缓存，并保留各次导入的调用记录。
    import_module = Mock(wraps=importlib.import_module)
    monkeypatch.setattr(hikrobot_sdk, "importlib", SimpleNamespace(import_module=import_module))
    return SimpleNamespace(
        development_directory=development_directory,
        import_directory=import_directory,
        dll_directory=dll_directory,
        common_directory=common_directory,
        environment=environment,
        cookie=cookie,
        add_directory=add_directory,
        camera_class=camera_class,
        modules=modules,
        import_module=import_module,
    )


def test_loader_reuses_search_registration_across_three_sdk_lifetimes(loader_state: SimpleNamespace) -> None:
    """确认三次监测启停各自初始化 SDK，但只登记一次搜索目录。

    Args:
        loader_state: 已隔离的加载器依赖。

    Returns:
        返回示例：
            None  # 三个 SDK 均已结束，搜索句柄仍被保留
    """
    # 重复创建和结束独立 SDK，复用进程缓存中的绑定模块。
    sdks = []
    for cycle in range(3):
        sdk = hikrobot_sdk.load_mvs_sdk(loader_state.development_directory, loader_state.dll_directory)
        sdks.append(sdk)
        sdk.close()
        assert sdk.closed
        assert sdk.binding.camera_class is loader_state.camera_class

    # SDK 生命周期不关闭仍供缓存模块使用的搜索句柄。
    assert len({id(sdk) for sdk in sdks}) == 3
    assert loader_state.camera_class.MV_CC_Initialize.call_count == 3
    assert loader_state.camera_class.MV_CC_Finalize.call_count == 3
    loader_state.cookie.close.assert_not_called()
    assert all(sys.modules[name] is module for name, module in loader_state.modules.items())

    # 每次仍导入并初始化，但目录注册和 PATH 前缀保持有界。
    assert loader_state.import_module.call_args_list == [call(name) for name in BINDING_NAMES] * 3
    loader_state.add_directory.assert_called_once_with(str(loader_state.dll_directory))
    assert len(hikrobot_sdk._dll_directory_handles) == 1
    assert loader_state.environment["PATH"] == f"{loader_state.dll_directory};existing-path"
    assert loader_state.environment.path_write_successes == 1
    assert hikrobot_sdk.sys.path.count(str(loader_state.import_directory)) == 1


def test_loader_retains_registration_after_partial_binding_import_failure(loader_state: SimpleNamespace) -> None:
    """确认部分绑定导入失败后重试仍复用已有搜索目录。

    Args:
        loader_state: 已隔离的加载器依赖。

    Returns:
        返回示例：
            None  # 首次异常原样抛出，重试未重复注册或写入 PATH
    """
    # 在相机模块已成功返回后模拟参数绑定导入失败。
    import_error = ImportError("参数绑定暂时不可用")
    loader_state.import_module.side_effect = [loader_state.modules[BINDING_NAMES[0]], import_error]
    with pytest.raises(ImportError) as raised:
        hikrobot_sdk.load_mvs_sdk(loader_state.development_directory, loader_state.dll_directory)
    assert raised.value is import_error
    assert loader_state.import_module.call_args_list == [call(name) for name in BINDING_NAMES[:2]]

    # 尚未初始化 SDK，先前取得的句柄和缓存模块继续保留。
    assert len(hikrobot_sdk._dll_directory_handles) == 1
    loader_state.cookie.close.assert_not_called()
    loader_state.camera_class.MV_CC_Initialize.assert_not_called()
    loader_state.camera_class.MV_CC_Finalize.assert_not_called()
    assert sys.modules[BINDING_NAMES[0]] is loader_state.modules[BINDING_NAMES[0]]

    # 恢复普通缓存导入后重试，成功 SDK 使用结束时正常反初始化。
    loader_state.import_module.side_effect = None
    sdk = hikrobot_sdk.load_mvs_sdk(loader_state.development_directory, loader_state.dll_directory)
    sdk.close()
    loader_state.add_directory.assert_called_once_with(str(loader_state.dll_directory))
    assert len(hikrobot_sdk._dll_directory_handles) == 1
    assert loader_state.environment.path_write_successes == 1
    assert loader_state.environment["PATH"] == f"{loader_state.dll_directory};existing-path"
    assert hikrobot_sdk.sys.path.count(str(loader_state.import_directory)) == 1
    loader_state.camera_class.MV_CC_Initialize.assert_called_once_with()
    loader_state.camera_class.MV_CC_Finalize.assert_called_once_with()
    loader_state.cookie.close.assert_not_called()


def test_loader_retries_failed_dll_directory_registration(loader_state: SimpleNamespace) -> None:
    """确认目录注册失败不被记录为成功，并可在下次重试。

    Args:
        loader_state: 已隔离的加载器依赖。

    Returns:
        返回示例：
            None  # 首次失败未修改 PATH，重试成功后只保留一个句柄
    """
    # 首次目录注册失败时，不得继续修改 PATH 或导入 SDK。
    registration_error = OSError("DLL 搜索目录暂时不可用")
    loader_state.add_directory.side_effect = [registration_error, loader_state.cookie]
    with pytest.raises(OSError) as raised:
        hikrobot_sdk.load_mvs_sdk(loader_state.development_directory, loader_state.dll_directory)
    assert raised.value is registration_error
    assert len(hikrobot_sdk._dll_directory_handles) == 0
    assert loader_state.environment.path_write_attempts == 0
    assert loader_state.environment["PATH"] == "existing-path"
    loader_state.import_module.assert_not_called()
    loader_state.camera_class.MV_CC_Initialize.assert_not_called()

    # 第二次注册成功后，只保留本次取得的有效句柄。
    sdk = hikrobot_sdk.load_mvs_sdk(loader_state.development_directory, loader_state.dll_directory)
    sdk.close()
    assert loader_state.add_directory.call_args_list == [call(str(loader_state.dll_directory))] * 2
    assert len(hikrobot_sdk._dll_directory_handles) == 1
    assert loader_state.environment.path_write_successes == 1
    assert loader_state.environment["PATH"] == f"{loader_state.dll_directory};existing-path"
    assert hikrobot_sdk.sys.path.count(str(loader_state.import_directory)) == 1
    loader_state.camera_class.MV_CC_Initialize.assert_called_once_with()
    loader_state.camera_class.MV_CC_Finalize.assert_called_once_with()
    loader_state.cookie.close.assert_not_called()


def test_loader_retries_only_path_write_after_assignment_failure(loader_state: SimpleNamespace) -> None:
    """确认 PATH 写入失败保留成功注册的句柄，并只重试 PATH。

    Args:
        loader_state: 已隔离的加载器依赖。

    Returns:
        返回示例：
            None  # 一次目录注册、两次 PATH 写入尝试、一次成功写入
    """
    # 仅让隔离映射的首次 PATH 赋值失败，不接触系统环境变量。
    path_error = OSError("测试 PATH 写入失败")
    loader_state.environment.path_error = path_error
    with pytest.raises(OSError) as raised:
        hikrobot_sdk.load_mvs_sdk(loader_state.development_directory, loader_state.dll_directory)
    assert raised.value is path_error
    assert len(hikrobot_sdk._dll_directory_handles) == 1
    assert loader_state.environment["PATH"] == "existing-path"
    assert loader_state.environment.path_write_attempts == 1
    assert loader_state.environment.path_write_successes == 0
    loader_state.import_module.assert_not_called()
    loader_state.camera_class.MV_CC_Initialize.assert_not_called()
    loader_state.cookie.close.assert_not_called()

    # 重试复用已登记句柄，成功写入后再导入和初始化 SDK。
    sdk = hikrobot_sdk.load_mvs_sdk(loader_state.development_directory, loader_state.dll_directory)
    sdk.close()
    loader_state.add_directory.assert_called_once_with(str(loader_state.dll_directory))
    assert len(hikrobot_sdk._dll_directory_handles) == 1
    assert loader_state.environment.path_write_attempts == 2
    assert loader_state.environment.path_write_successes == 1
    assert loader_state.environment["PATH"] == f"{loader_state.dll_directory};existing-path"
    assert hikrobot_sdk.sys.path.count(str(loader_state.import_directory)) == 1
    loader_state.camera_class.MV_CC_Initialize.assert_called_once_with()
    loader_state.camera_class.MV_CC_Finalize.assert_called_once_with()
    loader_state.cookie.close.assert_not_called()


def test_loader_reuses_registration_after_sdk_initialize_failure(loader_state: SimpleNamespace) -> None:
    """确认 SDK 初始化失败后仍复用绑定模块和搜索目录。

    Args:
        loader_state: 已隔离的加载器依赖。

    Returns:
        返回示例：
            None  # 初始化重试成功，仅对成功实例执行反初始化
    """
    # 使用现有 SDK 返回码契约触发初始化失败。
    loader_state.camera_class.MV_CC_Initialize.side_effect = [7, 0]
    with pytest.raises(hikrobot_sdk.MvsError, match=r"Initialize.*0x00000007"):
        hikrobot_sdk.load_mvs_sdk(loader_state.development_directory, loader_state.dll_directory)
    assert len(hikrobot_sdk._dll_directory_handles) == 1
    loader_state.camera_class.MV_CC_Finalize.assert_not_called()
    loader_state.cookie.close.assert_not_called()

    # 第二次仍初始化新 SDK，但不再登记目录或追加 PATH。
    sdk = hikrobot_sdk.load_mvs_sdk(loader_state.development_directory, loader_state.dll_directory)
    sdk.close()
    loader_state.add_directory.assert_called_once_with(str(loader_state.dll_directory))
    assert len(hikrobot_sdk._dll_directory_handles) == 1
    assert loader_state.environment.path_write_successes == 1
    assert loader_state.environment["PATH"] == f"{loader_state.dll_directory};existing-path"
    assert hikrobot_sdk.sys.path.count(str(loader_state.import_directory)) == 1
    assert loader_state.camera_class.MV_CC_Initialize.call_count == 2
    loader_state.camera_class.MV_CC_Finalize.assert_called_once_with()
    loader_state.cookie.close.assert_not_called()
    assert all(sys.modules[name] is module for name, module in loader_state.modules.items())


def test_loader_reuses_equal_path_values(loader_state: SimpleNamespace) -> None:
    """确认内容相同的独立 Path 对象共享目录登记。

    Args:
        loader_state: 已隔离的加载器依赖。

    Returns:
        返回示例：
            None  # 相等目录值只登记一次，未进行路径规范化或目录切换
    """
    # 使用两个独立但相等的目录值模拟后续读取相同配置。
    equal_directory = Path(str(loader_state.dll_directory))
    assert equal_directory == loader_state.dll_directory
    assert equal_directory is not loader_state.dll_directory
    first_sdk = hikrobot_sdk.load_mvs_sdk(loader_state.development_directory, loader_state.dll_directory)
    first_sdk.close()
    second_sdk = hikrobot_sdk.load_mvs_sdk(loader_state.development_directory, equal_directory)
    second_sdk.close()

    # 相等路径共享搜索资源，SDK 实例和初始化仍保持独立。
    assert first_sdk is not second_sdk
    loader_state.add_directory.assert_called_once_with(str(loader_state.dll_directory))
    assert len(hikrobot_sdk._dll_directory_handles) == 1
    assert loader_state.environment.path_write_successes == 1
    assert loader_state.environment["PATH"] == f"{loader_state.dll_directory};existing-path"
    assert loader_state.camera_class.MV_CC_Initialize.call_count == 2
    assert loader_state.camera_class.MV_CC_Finalize.call_count == 2
    loader_state.cookie.close.assert_not_called()


@pytest.mark.parametrize("changed_path", ["development", "dll"])
@pytest.mark.parametrize(
    "stage",
    ["loaded", "first_import", "partial_import", "initialize"],
)
def test_loader_rejects_changed_paths_after_import(loader_state, changed_path, stage):
    """拒绝切换已开始导入的 SDK 目录，原目录仍可重新加载。

    Args:
        loader_state: 已隔离的加载器依赖。
        changed_path: 本次修改开发目录或动态库目录。
        stage: 首次加载正常完成或在指定阶段失败。

    Returns:
        返回示例：
            None  # 新目录被拒绝且搜索状态未改变，原目录重试成功
    """
    # 覆盖完整加载、绑定导入失败和 SDK 初始化失败。
    development_directory = loader_state.development_directory
    dll_directory = loader_state.dll_directory
    if stage in ("first_import", "partial_import"):
        import_error = ImportError("测试绑定导入失败")
        loader_state.import_module.side_effect = (
            [import_error] if stage == "first_import"
            else [loader_state.modules[BINDING_NAMES[0]], import_error]
        )
        with pytest.raises(ImportError):
            hikrobot_sdk.load_mvs_sdk(development_directory, dll_directory)
    elif stage == "initialize":
        loader_state.camera_class.MV_CC_Initialize.side_effect = [7, 0]
        with pytest.raises(hikrobot_sdk.MvsError, match="Initialize"):
            hikrobot_sdk.load_mvs_sdk(development_directory, dll_directory)
    else:
        sdk = hikrobot_sdk.load_mvs_sdk(development_directory, dll_directory)
        sdk.close()

    # 保存拒绝启动前的搜索环境和导入次数。
    original_search_path = list(hikrobot_sdk.sys.path)
    original_environment = dict(loader_state.environment)
    original_import_count = loader_state.import_module.call_count
    initialization_count = loader_state.camera_class.MV_CC_Initialize.call_count

    # 准备另一套合法路径，确保拒绝来自目录切换检查。
    if changed_path == "development":
        development_directory = development_directory.parent / "OtherDevelopment"
        import_directory = development_directory / "Samples" / "Python" / "MvImport"
        import_directory.mkdir(parents=True)
        (import_directory / "MvCameraControl_class.py").write_text(
            "# 测试另一套绑定。\n", encoding="utf-8"
        )
    else:
        dll_directory = dll_directory.parent / "OtherRuntime"

    # 新路径不得触发导入、初始化或搜索目录变更。
    with pytest.raises(hikrobot_sdk.MvsError, match="SDK 路径修改后请重启应用"):
        hikrobot_sdk.load_mvs_sdk(development_directory, dll_directory)
    assert hikrobot_sdk.sys.path == original_search_path
    assert dict(loader_state.environment) == original_environment
    assert loader_state.import_module.call_count == original_import_count
    assert loader_state.camera_class.MV_CC_Initialize.call_count == initialization_count
    loader_state.add_directory.assert_called_once_with(str(loader_state.dll_directory))

    # 保留原目录的重试能力。
    loader_state.import_module.side_effect = None
    sdk = hikrobot_sdk.load_mvs_sdk(
        loader_state.development_directory,
        loader_state.dll_directory,
    )
    sdk.close()


@pytest.mark.parametrize("pointer_size, architecture", [(8, "Win64_x64"), (4, "Win32_i86")])
def test_loader_reuses_default_directory(
    loader_state: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    pointer_size: int,
    architecture: str,
) -> None:
    """确认重复计算出的默认 SDK 目录只登记一次。

    Args:
        loader_state: 已隔离的加载器依赖。
        monkeypatch: 恢复指针大小查询替换的 pytest 工具。
        pointer_size: 当前用例模拟的指针字节数。
        architecture: 对应的 SDK 架构目录名。

    Returns:
        返回示例：
            None  # 默认目录计算保持原样，重复使用不增长搜索资源
    """
    # 只替换当前加载器的位数查询，覆盖已有的两种默认架构路径。
    size_query = Mock(return_value=pointer_size)
    monkeypatch.setattr(hikrobot_sdk, "ctypes", SimpleNamespace(sizeof=size_query, c_void_p=ctypes.c_void_p))
    directory = loader_state.common_directory / "MVS" / "Runtime" / architecture
    for cycle in range(2):
        sdk = hikrobot_sdk.load_mvs_sdk(loader_state.development_directory)
        sdk.close()

    # 默认路径每次正常计算，目录资源只在首次使用时登记。
    assert size_query.call_args_list == [call(ctypes.c_void_p)] * 2
    loader_state.add_directory.assert_called_once_with(str(directory))
    assert len(hikrobot_sdk._dll_directory_handles) == 1
    assert loader_state.environment.path_write_successes == 1
    assert loader_state.environment["PATH"] == f"{directory};existing-path"
    assert hikrobot_sdk.sys.path.count(str(loader_state.import_directory)) == 1
    assert loader_state.camera_class.MV_CC_Initialize.call_count == 2
    assert loader_state.camera_class.MV_CC_Finalize.call_count == 2
    loader_state.cookie.close.assert_not_called()
