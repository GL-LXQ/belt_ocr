"""统一配置 SQLite 连接的锁超时、同步模式、内存缓存和锁冲突判断。"""

import sqlite3
import threading

# 运行库写入和月度归档共用业务库写锁。
DATABASE_WRITE_LOCK = threading.Lock()

# 统一数据库锁等待上限（秒），避免并发写入或慢查询短暂竞争时立即失败。
SQLITE_BUSY_TIMEOUT_SECONDS = 15

# 为连接配置 64MB 页缓存（负数表示单位为 KiB）。
SQLITE_CACHE_SIZE_KIB = -65536


def configure_sqlite_connection(connection: sqlite3.Connection) -> sqlite3.Connection:
    """为已打开的 SQLite 连接设置 WAL 推荐同步模式和内存缓存。

    Args:
        connection: 已打开的 SQLite 数据库连接。

    Returns:
        sqlite3.Connection  # 已应用性能与并发参数的同一连接对象
    """
    # WAL 模式下使用 NORMAL 同步，兼顾掉电安全与写入吞吐。
    connection.execute("PRAGMA synchronous=NORMAL")

    # 增大连接页缓存并将临时排序和临时表留在内存中。
    connection.execute(f"PRAGMA cache_size={SQLITE_CACHE_SIZE_KIB}")
    connection.execute("PRAGMA temp_store=MEMORY")
    return connection


def is_sqlite_busy_error(error: sqlite3.Error) -> bool:
    """判断数据库异常是否属于 SQLite 写锁竞争。

    Args:
        error: SQLite 抛出的数据库异常。

    Returns:
        True  # 属于 SQLITE_BUSY 或 database is locked
        False  # 不属于写锁竞争
    """
    error_name = getattr(error, "sqlite_errorname", None)
    if isinstance(error_name, str):
        return error_name.startswith("SQLITE_BUSY")
    return str(error).lower() == "database is locked"
