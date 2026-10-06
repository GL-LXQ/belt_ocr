"""验证设备锁初始化失败时关闭文件并保留原始异常。"""

from pathlib import Path

import pytest

from src.runtime.hardware_lock import HardwareOwnershipError, HardwareOwnershipLock


@pytest.mark.parametrize("stage", ["stat", "write", "flush", "seek"])
@pytest.mark.parametrize("error_type", [OSError, KeyboardInterrupt])
@pytest.mark.parametrize("close_fails", [False, True])
def test_initialization_failure_closes_file_and_preserves_original(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    error_type: type[BaseException],
    close_fails: bool,
) -> None:
    """确认初始化失败关闭真实文件，保留首次异常，并允许修复后重试。

    Args:
        tmp_path: 本次测试独占的临时目录。
        monkeypatch: pytest 提供的属性替换工具。
        stage: 注入初始化失败的文件操作。
        error_type: 首次异常类型，覆盖文件错误和中断。
        close_fails: 关闭文件时是否同时抛出次要错误。

    Returns:
        返回示例：
            None  # 文件已关闭，首次异常身份不变，同一锁对象可以重新取得锁
    """
    # 将实例锁定位到本次测试的临时文件。
    lock = HardwareOwnershipLock()
    lock.path = tmp_path / "isolated-owner.lock"
    original_open = Path.open
    original_stat = Path.stat

    # 保留首次异常、次要异常与真实文件，供失败后核对。
    initialization_error = error_type("锁文件初始化失败")
    close_error = OSError("锁文件关闭失败")
    opened_files = []

    def fail_initialization(*arguments, **keyword_arguments):
        """在指定文件操作中抛出首次异常。

        Args:
            arguments: 原文件操作的位置参数。
            keyword_arguments: 原文件操作的命名参数。

        Returns:
            返回示例：
                None  # 不返回数据，始终抛出同一个首次异常
        """
        raise initialization_error

    def read_file_status(path, *arguments, **keyword_arguments):
        """仅让测试锁文件的状态查询失败。

        Args:
            path: 当前查询的文件路径。
            arguments: 原状态查询的位置参数。
            keyword_arguments: 原状态查询的命名参数。

        Returns:
            返回示例：
                os.stat_result(...)  # 其他文件仍返回真实状态
        """
        if path == lock.path:
            raise initialization_error
        return original_stat(path, *arguments, **keyword_arguments)

    def open_lock_file(path, *arguments, **keyword_arguments):
        """打开真实锁文件并在指定初始化步骤中注入异常。

        Args:
            path: 当前打开的文件路径。
            arguments: 原打开操作的位置参数。
            keyword_arguments: 原打开操作的命名参数。

        Returns:
            返回示例：
                open(...)  # 带有指定操作异常的真实文件对象
        """
        # 仅修改测试锁文件的指定操作。
        lock_file = original_open(path, *arguments, **keyword_arguments)
        if path != lock.path:
            return lock_file
        opened_files.append(lock_file)
        if stage != "stat":
            setattr(lock_file, stage, fail_initialization)

        # 关闭异常发生前仍执行真实文件关闭。
        if close_fails:
            original_close = lock_file.close

            def close_with_failure():
                """关闭真实描述符后抛出次要关闭异常。

                Args:
                    无外部参数。

                Returns:
                    返回示例：
                        None  # 描述符已关闭，随后抛出关闭异常
                """
                try:
                    original_close()
                finally:
                    raise close_error

            lock_file.close = close_with_failure
        return lock_file

    # 保留原始异常栈，核对失败路径主动关闭了文件。
    with monkeypatch.context() as patched:
        patched.setattr(Path, "open", open_lock_file)
        if stage == "stat":
            patched.setattr(Path, "stat", read_file_status)
        with pytest.raises(error_type) as retained_error:
            lock.acquire()
        assert retained_error.value is initialization_error
        assert lock.file is None
        lock.release()
        assert opened_files and all(lock_file.closed for lock_file in opened_files)

    # 移除故障后，同一个锁对象可以正常重新取得锁。
    lock.acquire()
    assert lock.file is not None
    lock.release()
    assert lock.file is None


def test_repeat_success_contention_release_and_reacquire(tmp_path: Path) -> None:
    """确认重复调用仍复用原锁，竞争者只能在释放后取得锁。

    Args:
        tmp_path: 本次测试独占的临时目录。

    Returns:
        返回示例：
            None  # 重复申请和释放保持原行为，操作系统锁仍排斥竞争者
    """
    # 让两个锁对象使用同一个隔离文件。
    owner = HardwareOwnershipLock()
    contender = HardwareOwnershipLock()
    owner.path = contender.path = tmp_path / "isolated-owner.lock"
    try:
        # 重复申请复用同一个已取得锁的文件。
        owner.acquire()
        owned_file = owner.file
        owner.acquire()
        assert owner.file is owned_file

        # 真实操作系统锁竞争继续转换为设备占用错误。
        with pytest.raises(HardwareOwnershipError) as retained_error:
            contender.acquire()
        assert isinstance(retained_error.value.__cause__, OSError)
        assert contender.file is None
        assert not owned_file.closed

        # 原持有者释放后，竞争者可以正常取得锁。
        owner.release()
        owner.release()
        assert owned_file.closed
        contender.acquire()
        assert contender.file is not None
    finally:
        owner.release()
        contender.release()
