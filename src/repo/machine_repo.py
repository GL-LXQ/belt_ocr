"""封装 machine 表的数据库操作。"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from src.capture_fps import validate_capture_fps
from src.config_util import (
    DEFAULT_CAMERA_REGION,
    DEFAULT_COLD_START_DURATION_MS,
    DEFAULT_COLD_START_INTERVAL_MS,
    DEFAULT_FREQUENCY_EXPOSURE,
    DEFAULT_FREQUENCY_REGION,
    DEFAULT_MOTION_BAND,
    FREQUENCY_MACHINE_FIELDS,
    FREQUENCY_ROI_FIELDS,
    MACHINE_ROI_FIELDS,
    MAX_DI_CHANNEL,
    MIN_MOTION_HEIGHT,
    MOTION_BAND_FIELDS,
)
from src.repo.sqlite_config import DATABASE_WRITE_LOCK, SQLITE_BUSY_TIMEOUT_SECONDS, configure_sqlite_connection


MACHINE_CONFIGURATION_COLUMNS = {
    "roi_x": "INTEGER NOT NULL DEFAULT 0 CHECK (roi_x >= 0)",
    "roi_y": "INTEGER NOT NULL DEFAULT 436 CHECK (roi_y >= 0)",
    "roi_width": "INTEGER NOT NULL DEFAULT 1280 CHECK (roi_width > 0)",
    "roi_height": "INTEGER NOT NULL DEFAULT 192 CHECK (roi_height > 0)",
    "capture_fps": "REAL CHECK (capture_fps > 0)",
    "cold_start_duration_ms": (
        f"INTEGER NOT NULL DEFAULT {DEFAULT_COLD_START_DURATION_MS} "
        "CHECK (typeof(cold_start_duration_ms) = 'integer' AND cold_start_duration_ms >= 0)"
    ),
    "cold_start_interval_ms": (
        f"INTEGER NOT NULL DEFAULT {DEFAULT_COLD_START_INTERVAL_MS} "
        "CHECK (typeof(cold_start_interval_ms) = 'integer' AND cold_start_interval_ms > 0)"
    ),
}


def read_legacy_capture_fps(schedule_json: str | None) -> float | None:
    """从旧时间表的首档读取有效的零毫秒帧率。"""
    if schedule_json is None:
        return None

    # 读取旧数组并定位首档。
    try:
        schedule = json.loads(schedule_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(schedule, list) or not schedule or not isinstance(schedule[0], dict):
        return None

    # 校验首档时间和帧率。
    first_step = schedule[0]
    start_time = first_step.get("after_ms")
    if type(start_time) is not int or start_time != 0:
        return None
    try:
        return validate_capture_fps(first_step.get("fps"))
    except ValueError:
        return None


class MachineRepo:
    """管理机器表结构和机器信息写入。"""

    def __init__(self, database_path: Path):
        """保存机器信息所在的业务数据库路径。

        Args:
            database_path: 业务数据库文件路径。

        Returns:
            返回示例：
                None  # 初始化机器表访问对象
        """
        self.database_path = database_path

    def insert(
        self,
        machine_name: str,
        camera_serial: str,
        frequency_meter_serial: str,
        enabled: bool = True,
        remark: str | None = None,
        *,
        di_channel: int | None = None,
        camera_region: tuple[int, int, int, int] = DEFAULT_CAMERA_REGION,
        motion_band: tuple[int, int] = DEFAULT_MOTION_BAND,
        capture_fps: float | None = None,
        cold_start_duration_ms: int = DEFAULT_COLD_START_DURATION_MS,
        cold_start_interval_ms: int = DEFAULT_COLD_START_INTERVAL_MS,
        frequency_region: tuple[int, int, int, int] = DEFAULT_FREQUENCY_REGION,
        frequency_exposure: float = DEFAULT_FREQUENCY_EXPOSURE,
    ) -> int:
        """插入一台机器的信息并返回自增主键。

        Args:
            machine_name: 机器显示名称。
            camera_serial: 绑定的相机序列号。
            frequency_meter_serial: 绑定的频率相机标识。
            enabled: 是否启用，默认启用。
            remark: 机器备注，默认无备注。
            di_channel: 本机 DI 通道，旧机台可为空。
            camera_region: 已校验的本机 X、Y、宽、高。
            motion_band: 本机位移条带的传感器起始行和结束行。
            capture_fps: 已校验的固定帧率；省略时保存为空。
            cold_start_duration_ms: 冷启动抽帧时间窗，毫秒。
            cold_start_interval_ms: 冷启动抽帧间隔，毫秒。
            frequency_region: 已校验的频率相机 ROI。
            frequency_exposure: 已校验的频率相机手动曝光值。

        Returns:
            返回示例：
                1  # 新增机器记录的数据库自增主键
        """
        # 在一条语句中插入机器信息和两台相机的采集设置。
        with closing(
            sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        ) as connection, connection:
            configure_sqlite_connection(connection)
            cursor = connection.execute(
                "INSERT INTO machine "
                "(machine_name, camera_serial, frequency_meter_serial, enabled, remark, di_channel, "
                "roi_x, roi_y, roi_width, roi_height, motion_roi_top, motion_roi_bottom, capture_fps, "
                "cold_start_duration_ms, cold_start_interval_ms, "
                "frequency_roi_x, frequency_roi_y, frequency_roi_width, frequency_roi_height, frequency_exposure) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    machine_name,
                    camera_serial,
                    frequency_meter_serial,
                    enabled,
                    remark,
                    di_channel,
                    *camera_region,
                    *motion_band,
                    capture_fps,
                    cold_start_duration_ms,
                    cold_start_interval_ms,
                    *frequency_region,
                    frequency_exposure,
                ),
            )

            # 返回新增机器的编号。
            return cursor.lastrowid

    def find_duplicate_field(
        self,
        machine_name: str,
        camera_serial: str,
        frequency_meter_serial: str,
        exclude_id: int | None = None,
        *,
        di_channel: int | None = None,
    ) -> str | None:
        """查询未删除机器的名称、相机和 DI 绑定，返回首个重复字段。

        Args:
            machine_name: 待保存的机器名称。
            camera_serial: 待绑定的相机序列号。
            frequency_meter_serial: 待绑定的频率相机标识。
            exclude_id: 编辑时排除的机器编号，新增时为 None。
            di_channel: 提交的通道索引，省略绑定时为 None。

        Returns:
            返回示例：
                "machine_name"  # 机器名称重复
                "camera_serial"  # 相机序列号重复
                "frequency_meter_serial"  # 频率相机标识重复
                "di_channel"  # DI 通道重复
                None  # 均未重复
        """
        # 排除正在编辑的机器，停用机台仍占用已有绑定。
        with closing(
            sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        ) as connection:
            configure_sqlite_connection(connection)
            duplicates = connection.execute(
                "SELECT "
                "EXISTS(SELECT 1 FROM machine WHERE machine_name = ? AND is_deleted = 0 AND id IS NOT ?), "
                "EXISTS(SELECT 1 FROM machine WHERE camera_serial = ? AND is_deleted = 0 AND id IS NOT ?), "
                "EXISTS(SELECT 1 FROM machine WHERE frequency_meter_serial = ? AND is_deleted = 0 AND id IS NOT ?), "
                "EXISTS(SELECT 1 FROM machine WHERE di_channel = ? AND is_deleted = 0 AND id IS NOT ?)",
                (
                    machine_name, exclude_id,
                    camera_serial, exclude_id,
                    frequency_meter_serial, exclude_id,
                    di_channel, exclude_id,
                ),
            ).fetchone()

        # 按名称、相机和 DI 通道的顺序返回首个重复项。
        fields = ("machine_name", "camera_serial", "frequency_meter_serial", "di_channel")
        for field, duplicated in zip(fields, duplicates):
            if duplicated:
                return field

        return None

    def list_all(self) -> list[dict]:
        """按编号读取全部未删除机器信息。

        Args:
            无外部参数。

        Returns:
            返回示例：
                [{
                    "id": 1,  # 机器编号
                    "machine_name": "皮带机",  # 机器名称
                    "camera_serial": "CAM001",  # 相机序列号
                    "frequency_meter_serial": "FREQ001",  # 频率相机标识
                    "di_channel": 0,  # 单机 DI 通道
                    "enabled": True,  # 是否启用
                    "created_at": "2026-09-20 08:00:00",  # UTC 创建时间
                    "updated_at": "2026-09-20 08:00:00",  # UTC 修改时间
                    "remark": "",  # 备注，无备注时为空字符串
                }]
        """
        # 查询未删除机器字段并关闭读取连接。
        with closing(
            sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        ) as connection:
            configure_sqlite_connection(connection)
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT id, machine_name, camera_serial, frequency_meter_serial, di_channel, "
                "enabled, created_at, updated_at, remark, roi_x, roi_y, roi_width, roi_height, capture_fps, "
                "motion_roi_top, motion_roi_bottom, cold_start_duration_ms, cold_start_interval_ms, "
                "frequency_roi_x, frequency_roi_y, frequency_roi_width, frequency_roi_height, frequency_exposure "
                "FROM machine "
                "WHERE is_deleted = 0 ORDER BY id"
            ).fetchall()

        # 将数据库字段转换为页面使用的数据格式。
        machines = []
        for row in rows:
            machine = dict(row)
            machine["enabled"] = bool(machine["enabled"])
            machine["remark"] = machine["remark"] or ""
            machines.append(machine)
        return machines

    def list_overview_machines(self) -> list[dict]:
        """读取按编号映射到三个物理工位的在册机台。

        Args:
            无。

        Returns:
            最多三台机的编号、现名和启用状态。
        """
        target = self.database_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(target, uri=True, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)) as connection:
            rows = connection.execute(
                "SELECT id, machine_name, enabled FROM machine WHERE is_deleted = 0 ORDER BY id LIMIT 3"
            )
            return [
                {"machine_id": machine_id, "machine_name": name, "enabled": bool(enabled)}
                for machine_id, name, enabled in rows
            ]

    def list_enabled(self) -> list[dict]:
        """按编号读取全部已启用机器信息。

        Args:
            无外部参数。

        Returns:
            返回示例：
                [{
                    "id": 1,  # 机器编号
                    "machine_name": "皮带机",  # 机器名称
                    "camera_serial": "CAM001",  # 相机序列号
                    "frequency_meter_serial": "FREQ001",  # 频率相机标识
                    "di_channel": 0,  # 单机 DI 通道
                    "enabled": True,  # 是否启用
                    "created_at": "2026-09-20 08:00:00",  # UTC 创建时间
                    "updated_at": "2026-09-20 08:00:00",  # UTC 修改时间
                    "remark": "",  # 备注，无备注时为空字符串
                }]
        """
        # 复用全部机器查询并过滤出已启用机器。
        return [machine for machine in self.list_all() if machine["enabled"]]

    def get_camera_regions(self, machine_id: int) -> dict[str, int] | None:
        """读取局部更新需要的两台相机区域和位移条带。

        Args:
            machine_id: 未删除机器的编号。

        Returns:
            皮带相机纵向范围、位移条带和频率相机 ROI。机器不存在时返回 None。
        """
        # 读取校验区域边界所需的原值。
        region_fields = ("roi_y", "roi_height", *MOTION_BAND_FIELDS, *FREQUENCY_ROI_FIELDS)
        columns = ", ".join(region_fields)
        with closing(sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)) as connection:
            configure_sqlite_connection(connection)
            row = connection.execute(
                f"SELECT {columns} FROM machine WHERE id = ? AND is_deleted = 0",
                (machine_id,),
            ).fetchone()
        return dict(zip(region_fields, row)) if row is not None else None

    def update(
        self,
        machine_id: int,
        machine_name: str,
        camera_serial: str,
        frequency_meter_serial: str,
        enabled: bool,
        remark: str | None,
        *,
        di_channel: int | None = None,
        camera_region: tuple[int, int, int, int] | None = None,
        motion_band: tuple[int, int] | None = None,
        capture_fps: float | None = None,
        cold_start_duration_ms: int | None = None,
        cold_start_interval_ms: int | None = None,
        frequency_settings: dict[str, int | float] | None = None,
    ) -> int:
        """按编号更新机器信息并返回受影响行数。

        Args:
            machine_id: 要修改的机器编号。
            machine_name: 修改后的机器名称。
            camera_serial: 修改后的相机序列号。
            frequency_meter_serial: 修改后的频率相机标识。
            enabled: 修改后的启用状态。
            remark: 修改后的备注，无备注时为 None。
            di_channel: 本次提交的 DI 通道，省略时保留原值。
            camera_region: 本机区域；未提交时保留数据库中的区域。
            motion_band: 提交的本机位移条带。
            capture_fps: 单机固定帧率；未提交时保留该机器已有值。
            cold_start_duration_ms: 冷启动时间窗；未提交时保留原值。
            cold_start_interval_ms: 冷启动抽帧间隔；未提交时保留原值。
            frequency_settings: 提交且已校验的频率相机字段。

        Returns:
            返回示例：
                1  # 受影响行数，0 表示没有对应记录
        """
        # 省略区域时只更新原机器字段。
        assignments = "machine_name = ?, camera_serial = ?, frequency_meter_serial = ?, enabled = ?, remark = ?"
        values = (machine_name, camera_serial, frequency_meter_serial, enabled, remark)
        if di_channel is not None:
            assignments += ", di_channel = ?"
            values += (di_channel,)

        if camera_region is not None:
            assignments += ", roi_x = ?, roi_y = ?, roi_width = ?, roi_height = ?"
            values += camera_region

        # 只在编辑条带时更新两个传感器行号。
        if motion_band is not None:
            assignments += ", motion_roi_top = ?, motion_roi_bottom = ?"
            values += motion_band

        # 只在提交帧率时替换该机器已有的帧率。
        if capture_fps is not None:
            assignments += ", capture_fps = ?"
            values += (capture_fps,)

        # 各冷启动字段按提交情况独立更新。
        if cold_start_duration_ms is not None:
            assignments += ", cold_start_duration_ms = ?"
            values += (cold_start_duration_ms,)
        if cold_start_interval_ms is not None:
            assignments += ", cold_start_interval_ms = ?"
            values += (cold_start_interval_ms,)

        # 只更新本次提交的频率相机字段。
        if frequency_settings:
            for name in FREQUENCY_MACHINE_FIELDS:
                if name in frequency_settings:
                    assignments += f", {name} = ?"
                    values += (frequency_settings[name],)

        # 一次更新本机字段并显式刷新修改时间。
        with closing(
            sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        ) as connection, connection:
            configure_sqlite_connection(connection)
            cursor = connection.execute(
                f"UPDATE machine SET {assignments}, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND is_deleted = 0",
                (*values, machine_id),
            )

            # 返回受影响行数。
            return cursor.rowcount

    def update_frequency_roi_by_binding(
        self,
        binding: str,
        region: tuple[int, int, int, int],
    ) -> dict | None:
        """按频率相机绑定标识仅更新目标机台的频率 ROI。

        Args:
            binding: 频率相机固定绑定标识。
            region: 已校验的 (X, Y, 宽, 高) 像素区域。

        Returns:
            匹配并更新成功时返回 machine_id 与 machine_name；未绑定或已删除时返回 None。
        """
        # 同一事务内定位唯一未删除机台并仅更新频率 ROI 四列。
        with closing(
            sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        ) as connection, connection:
            configure_sqlite_connection(connection)
            row = connection.execute(
                "SELECT id, machine_name FROM machine WHERE frequency_meter_serial = ? AND is_deleted = 0",
                (binding,),
            ).fetchone()
            if row is None:
                return None

            connection.execute(
                "UPDATE machine "
                "SET frequency_roi_x = ?, frequency_roi_y = ?, frequency_roi_width = ?, frequency_roi_height = ?, "
                "updated_at = CURRENT_TIMESTAMP "
                "WHERE id = ? AND is_deleted = 0",
                (*region, row[0]),
            )
            return {
                "machine_id": row[0],
                "machine_name": row[1],
            }

    def update_frequency_exposure_by_binding(
        self,
        binding: str,
        exposure: float,
    ) -> dict | None:
        """按频率相机绑定标识仅更新目标机台的频率手动曝光。

        Args:
            binding: 频率相机固定绑定标识。
            exposure: 已校验的频率相机手动曝光档位。

        Returns:
            匹配并更新成功时返回 machine_id 与 machine_name；未绑定或已删除时返回 None。
        """
        # 同一事务内定位唯一未删除机台并仅更新频率手动曝光列。
        with closing(
            sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        ) as connection, connection:
            configure_sqlite_connection(connection)
            row = connection.execute(
                "SELECT id, machine_name FROM machine WHERE frequency_meter_serial = ? AND is_deleted = 0",
                (binding,),
            ).fetchone()
            if row is None:
                return None

            connection.execute(
                "UPDATE machine "
                "SET frequency_exposure = ?, updated_at = CURRENT_TIMESTAMP "
                "WHERE id = ? AND is_deleted = 0",
                (exposure, row[0]),
            )
            return {
                "machine_id": row[0],
                "machine_name": row[1],
            }

    def update_belt_capture_by_serial(
        self,
        serial: str,
        roi: tuple[int, int, int, int],
        motion_band: tuple[int, int],
        capture_fps: float | None,
        *,
        replace_roi: bool,
    ) -> dict | None:
        """按皮带相机序列号原子写入指定的采集设置。

        Args:
            serial: 绑定的皮带相机序列号。
            roi: 已校验的 ROI；仅写帧率时须匹配现有 ROI。
            motion_band: 已校验的绝对行号。
            capture_fps: 要保存的帧率；None 时保留现值。
            replace_roi: 是否同步写入 ROI 和位移条带。

        Returns:
            当前存储值；仅写帧率但 ROI 不符时返回原值，未绑定时返回 None。
        """
        geometry_fields = (*MACHINE_ROI_FIELDS, *MOTION_BAND_FIELDS)
        fields = ", ".join(geometry_fields)
        with DATABASE_WRITE_LOCK, closing(
            sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS),
        ) as connection, connection:
            configure_sqlite_connection(connection)
            connection.execute("BEGIN IMMEDIATE")

            # 在同一写事务内核对帧率实测区域和当前绑定。
            row = connection.execute(
                f"SELECT id, machine_name, {fields}, capture_fps FROM machine "
                "WHERE camera_serial = ? AND is_deleted = 0",
                (serial,),
            ).fetchone()
            if row is None:
                return None
            machine_id, machine_name, x, y, width, height, top, bottom, saved_fps = row
            saved_roi = (x, y, width, height)
            saved_band = (top, bottom)

            if replace_roi or saved_roi == roi:
                updates = dict(zip(geometry_fields, (*roi, *motion_band))) if replace_roi else {}
                if capture_fps is not None:
                    updates["capture_fps"] = capture_fps
                    saved_fps = capture_fps
                assignments = ", ".join(f"{name} = ?" for name in updates)
                connection.execute(
                    f"UPDATE machine SET {assignments}, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (*updates.values(), machine_id),
                )
                if replace_roi:
                    saved_roi, saved_band = roi, motion_band

        return {
            "machine_id": machine_id,
            "machine_name": machine_name,
            "roi": list(saved_roi),
            "motion_band": list(saved_band),
            "capture_fps": saved_fps,
        }


    def soft_delete(self, machine_id: int) -> int:
        """按编号标记删除机器并返回受影响行数。

        Args:
            machine_id: 要删除的机器编号。

        Returns:
            返回示例：
                1  # 受影响行数，0 表示没有对应记录
        """
        # 置删除标记并显式刷新修改时间，保留原记录。
        with closing(
            sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        ) as connection, connection:
            configure_sqlite_connection(connection)
            cursor = connection.execute(
                "UPDATE machine SET is_deleted = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (machine_id,),
            )

            # 返回受影响行数。
            return cursor.rowcount

    @staticmethod
    def migrate_capture_fps(connection: sqlite3.Connection, existing_columns: set[str]) -> None:
        """将两种旧时间表的首档迁移到固定帧率字段。

        Args:
            connection: 已持有写锁的初始化事务连接。
            existing_columns: 初始化前机器表已有的配置字段。

        Returns:
            无返回值；保留原时间表和已配置的固定帧率。
        """
        # 检查该数据库曾使用的两种时间表存储结构。
        has_schedule_column = "capture_schedule_json" in existing_columns
        legacy_table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'machine_frame_rate_schedule'"
        ).fetchone()
        if not has_schedule_column and legacy_table is None:
            return

        # 同时读取未配置帧率机器的旧列和旧表记录。
        schedule_column = "machine.capture_schedule_json" if has_schedule_column else "NULL"
        legacy_column = "legacy.steps_json" if legacy_table is not None else "NULL"
        legacy_join = (
            "LEFT JOIN machine_frame_rate_schedule AS legacy ON machine.id = legacy.machine_id"
            if legacy_table is not None else ""
        )
        machine_rows = connection.execute(
            f"SELECT machine.id, {schedule_column}, {legacy_column} "
            f"FROM machine {legacy_join} WHERE machine.capture_fps IS NULL"
        ).fetchall()

        # 依次尝试机器表和旧独立表中的首档，保留机器原修改时间。
        for machine_id, schedule_json, legacy_json in machine_rows:
            capture_fps = read_legacy_capture_fps(schedule_json) or read_legacy_capture_fps(legacy_json)
            if capture_fps is not None:
                connection.execute("UPDATE machine SET capture_fps = ? WHERE id = ?", (capture_fps, machine_id))

    @staticmethod
    def create_table(
        connection: sqlite3.Connection,
        *,
        default_motion_band: tuple[int, int] | None = DEFAULT_MOTION_BAND,
        default_frequency_region: tuple[int, int, int, int] = DEFAULT_FREQUENCY_REGION,
        default_frequency_exposure: float = DEFAULT_FREQUENCY_EXPOSURE,
    ) -> None:
        """创建机器表和只约束未删除记录的唯一索引，保留已有记录。

        Args:
            connection: 初始化流程提供的数据库连接。
            default_motion_band: 旧库补列时使用的默认条带。为 None 时采用各机完整 ROI。
            default_frequency_region: 已校验的频率相机 ROI 默认值。
            default_frequency_exposure: 已校验的频率相机手动曝光默认值。

        Returns:
            返回示例：
                None  # 机器表已就绪
        """
        # 将当前默认值写入频率相机列定义。
        configuration_columns = MACHINE_CONFIGURATION_COLUMNS.copy()
        for name, value, minimum in zip(FREQUENCY_ROI_FIELDS, default_frequency_region, (0, 0, 1, 1)):
            configuration_columns[name] = f"INTEGER NOT NULL DEFAULT {value:d} CHECK ({name} >= {minimum})"
        configuration_columns["frequency_exposure"] = f"REAL NOT NULL DEFAULT {int(default_frequency_exposure):d}"

        # 用 YAML 的条带默认值创建两列。
        for name, value in zip(MOTION_BAND_FIELDS, default_motion_band or DEFAULT_MOTION_BAND):
            configuration_columns[name] = f"INTEGER NOT NULL DEFAULT {value:d} CHECK ({name} >= 0)"

        # 旧库补列留空，待操作员核对现场接线后填写。
        configuration_columns["di_channel"] = (
            "INTEGER CHECK (di_channel IS NULL OR "
            f"(typeof(di_channel) = 'integer' AND di_channel BETWEEN 0 AND {MAX_DI_CHANNEL}))"
        )

        # 新库与旧库迁移共用相同的机器配置列定义。
        configuration_columns_sql = ",\n".join(
            f"{name} {definition}" for name, definition in configuration_columns.items()
        )
        connection.execute(f"""
            CREATE TABLE IF NOT EXISTS machine (
                id INTEGER PRIMARY KEY AUTOINCREMENT, -- 数据库内部自增主键
                machine_name TEXT NOT NULL, -- 机器显示名称
                camera_serial TEXT NOT NULL, -- 绑定的相机序列号
                frequency_meter_serial TEXT NOT NULL, -- 绑定的频率相机标识
                enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)), -- 是否启用，1启用、0停用
                is_deleted INTEGER NOT NULL DEFAULT 0 CHECK (is_deleted IN (0, 1)), -- 是否已删除，1已删除、0正常
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, -- 创建时间，UTC，格式为YYYY-MM-DD HH:MM:SS
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, -- 修改时间，UTC，保存修改时由写入方更新
                remark TEXT, -- 机器备注，可为空
                {configuration_columns_sql}
            );
        """)

        # 在外层初始化事务中仅补齐缺失配置列。
        existing_columns = {row[1] for row in connection.execute("PRAGMA table_info(machine)")}
        for name, definition in configuration_columns.items():
            if name not in existing_columns:
                connection.execute(f"ALTER TABLE machine ADD COLUMN {name} {definition}")

        # 首次补条带列时，将装不下默认条带的旧机器设为完整 ROI。
        if not existing_columns.issuperset(MOTION_BAND_FIELDS):
            connection.execute(
                "UPDATE machine SET motion_roi_top = roi_y, motion_roi_bottom = roi_y + roi_height "
                "WHERE ? OR motion_roi_top < roi_y OR motion_roi_bottom > roi_y + roi_height "
                "OR motion_roi_bottom - motion_roi_top < ?",
                (default_motion_band is None, MIN_MOTION_HEIGHT),
            )

        # 为有旧配置的机器迁移首档帧率。
        MachineRepo.migrate_capture_fps(connection, existing_columns)

        # 未删除机台的名称、相机标识与已绑定的 DI 通道分别唯一。
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS machine_name_active ON machine(machine_name) WHERE is_deleted = 0"
        )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS machine_camera_serial_active "
            "ON machine(camera_serial) WHERE is_deleted = 0"
        )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS machine_frequency_meter_serial_active "
            "ON machine(frequency_meter_serial) WHERE is_deleted = 0"
        )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS machine_di_channel_active "
            "ON machine(di_channel) WHERE is_deleted = 0 AND di_channel IS NOT NULL"
        )
