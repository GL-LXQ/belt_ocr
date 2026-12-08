"""读取周期记录并处理人工复核。"""

import json
import logging
import re
import sqlite3
from _thread import LockType
from calendar import monthrange
from collections.abc import Callable
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from threading import Event, Lock
from typing import Literal
from weakref import WeakValueDictionary

from src.config_util import AppConfig, read_configuration_settings
from src.database import Database
from src.exceptions import ConflictError, MonthSchemaError, NotFoundError, ValidationError
from src.repo.cycle_record_repo import CycleRecordRepo, FrequencyRevision, RescanSaveOutcome
from src.repo.machine_repo import MachineRepo
from src.repo.sqlite_config import DATABASE_WRITE_LOCK


ALPHANUMERIC_PATTERN = re.compile(r"^[A-Za-z0-9]+$")
WHITESPACE_PATTERN = re.compile(r"\s+")
RESCAN_REVIEW_REASONS = frozenset({"初筛无合格图片", "无法确定文字方向", "未识别出有效文字", "缺少 >8位", "缺少 8位"})
REVIEW_BASELINE_CHANGED = "复核结果已更新，请重新读取后提交。"
logger = logging.getLogger(__name__)

OverviewPeriod = Literal["today", "week", "month"]


def build_overview_buckets(start: date, period: OverviewPeriod) -> list[str]:
    """生成完整自然周期的本地时间桶键，保留短月的实际天数。"""
    if period == "today":
        return [f"{start.isoformat()}T{hour:02d}" for hour in range(24)]
    days = 7 if period == "week" else monthrange(start.year, start.month)[1]
    return [(start + timedelta(days=offset)).isoformat() for offset in range(days)]


def validate_alphanumeric_text(text: str, label: str) -> str:
    """检查非空文字仅包含英文字母和数字并转为大写。

    Args:
        text: 待校验的非空文字。
        label: 报错提示使用的业务名称。

    Returns:
        str：转为大写的英文字母和数字文本。
    """
    if not ALPHANUMERIC_PATTERN.fullmatch(text):
        raise ValidationError(f"{label}仅支持英文字母和数字。")
    return text.upper()


def normalize_search_text(text: str, label: str) -> str | None:
    """去除搜索文字中的全部空白，非空时校验仅含英文字母和数字并转为大写。

    Args:
        text: 原始搜索文字。
        label: 报错提示使用的业务名称。

    Returns:
        标准化后的大写文字，去除空白后为空时返回 None。
    """
    # 移除首尾及中间的所有空白字符。
    cleaned_text = WHITESPACE_PATTERN.sub("", text)
    if cleaned_text == "":
        return None
    return validate_alphanumeric_text(cleaned_text, label)


def find_backup_matches(record: dict, conditions: list[tuple[str | None, str]]) -> list[str]:
    """找出满足本条记录剩余搜索条件的备用文字。

    Args:
        record: 已解析文字字段且有有效备用字的记录。
        conditions: 已标准化的类别和非空搜索词，类别为 None 时不限位数。

    Returns:
        按保存顺序列出各个剩余条件匹配到的备用文字。
    """
    # 在指定类别的正式字和备用字中查找相同片段。
    def matches_term(line: str, category: str | None, condition: tuple[str | None, str]) -> bool:
        term_category, term = condition
        return (term_category is None or term_category == category) and term in line

    # 有效备用字只需补足本条记录的 OCR 正式文字未满足的条件。
    unmet_conditions = [
        condition
        for condition in conditions
        if not any(matches_term(item["text"], item["category"], condition) for item in record["recognized_items"])
    ]

    # 每个备用字只列一次，即使同时满足多个剩余条件。
    matched_lines = []
    for line in record["backup_lines"]:
        category = "long" if len(line) > 8 else "8"
        if any(matches_term(line, category, condition) for condition in unmet_conditions):
            matched_lines.append(line)
    return matched_lines


def validate_reviewed_line_lengths(reviewed_items: list[dict[str, str]]) -> None:
    """按输入类别检查文字长度，不检查必填数量。

    Args:
        reviewed_items: 每项包含 category 类别和 text 文字。

    Returns:
        None；长度不合格时抛出可展示的错误。
    """
    # 逐条检查所属类别的长度要求。
    problems: list[str] = []
    for item in reviewed_items:
        category, text = item["category"], item["text"]
        if category in (">8", "long"):
            if len(text) <= 8:
                problems.append(">8位文字需要超过 8 位")
        elif len(text) > int(category):
            problems.append(f"{category}位文字最多允许{category}个字符：{text}")

    # 一次返回所有超出长度要求的文字。
    if problems:
        raise ValidationError("；".join(problems))


def prepare_reviewed_items(reviewed_items: list[dict[str, str]]) -> list[dict[str, str]]:
    """移除空项，校验仅含英文字母和数字，并检查条数和长度。

    Args:
        reviewed_items: 已由接口模型确认类别和字段类型的人工文字。

    Returns:
        list[dict]：按原输入顺序保留 category 和标准化后的 text。
    """
    # 忽略完全为空的输入项，含空格等字符交由下方字符校验拦截。
    filled_items = [item for item in reviewed_items if item["text"] != ""]

    # 检查非空文字仅包含英文字母和数字，不含空格和其他符号。
    character_problems: list[str] = []
    for item in filled_items:
        if not ALPHANUMERIC_PATTERN.fullmatch(item["text"]):
            label = ">8" if item["category"] in (">8", "long") else item["category"]
            character_problems.append(f"{label}位文字仅支持英文字母和数字：{item['text']}")
    if character_problems:
        raise ValidationError("；".join(character_problems))

    # 转为大写，并将长文本类别统一为 long。
    normalized_items = [
        {
            "category": "long" if item["category"] == ">8" else item["category"],
            "text": item["text"].upper(),
        }
        for item in filled_items
    ]

    # 按最终非空条目检查各类别的数量上限。
    problems: list[str] = []
    for category in ("long", "8", "3", "2"):
        count = sum(item["category"] == category for item in normalized_items)
        maximum_count = 10 if category == "8" else 1
        if count > maximum_count:
            label = ">8" if category == "long" else category
            problems.append(f"{label}位文字最多允许{maximum_count}条，当前{count}条")
    if problems:
        raise ValidationError("；".join(problems))

    # 检查标准化文字的长度。
    validate_reviewed_line_lengths(normalized_items)
    return normalized_items


class CycleRecordService:
    """提供周期记录查询、统计和人工复核操作。"""

    def __init__(
        self,
        cycle_record_repo: CycleRecordRepo,
        database_provider: Callable[[], Database | None] | None = None,
        *,
        configuration_directory: Path | None = None,
        max_total_count: int = CycleRecordRepo.MAX_RECORD_TOTAL_COUNT,
    ) -> None:
        """保存周期结果表访问对象、运行库写入入口和分页统计上限。

        Args:
            cycle_record_repo: 负责周期结果表结构和读取的 Repo。
            database_provider: 返回当前运行数据库对象的可选函数。
            configuration_directory: 停止监测时读取有效频率范围的配置目录。
            max_total_count: 单次列表查询允许统计和翻页的记录上限。

        Returns:
            返回示例：
                None  # 周期记录服务已初始化
        """
        self.cycle_record_repo = cycle_record_repo
        self.database_provider = database_provider
        self.configuration_directory = configuration_directory
        self.max_total_count = max_total_count
        self._cleanup_locks: WeakValueDictionary[str, LockType] = WeakValueDictionary()
        self._cleanup_locks_guard = Lock()

    def get_frequency_range(self) -> tuple[float, float]:
        """读取监测运行配置或停机后最近保存的频率范围。

        Args:
            无外部参数。

        Returns:
            已校验的有效频率下限和上限。
        """
        # 运行期间使用本次监测的配置快照。
        database = self.database_provider() if self.database_provider else None
        if database is not None:
            return database.config.get_frequency_range()

        # 停机期间重新读取已保存的配置。
        if self.configuration_directory is None:
            raise ValidationError("无法读取有效频率范围，请检查系统配置。")
        try:
            config = AppConfig(**read_configuration_settings(self.configuration_directory))
            return config.get_frequency_range()
        except (OSError, ValueError, TypeError, KeyError) as error:
            raise ValidationError(f"无法读取有效频率范围，请检查系统配置：{error}") from error

    def prepare_frequency_revision(self, frequency_text: str) -> FrequencyRevision:
        """校验提交的十进制读数，保留明确清空的修订。

        Args:
            frequency_text: 人工输入的原文，空字符串表示清空。

        Returns:
            可随数据库事务保存的频率修订。
        """
        # 按原文检查格式和小数位数。
        if frequency_text == "":
            return FrequencyRevision(None)
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", frequency_text):
            raise ValidationError("频率只能填写整数或最多 2 位小数，不能包含空格或其他符号。")

        # 使用十进制数比较配置边界，入库时再转换为 SQLite 实数。
        minimum, maximum = self.get_frequency_range()
        frequency = Decimal(frequency_text)
        if not Decimal(str(minimum)) <= frequency <= Decimal(str(maximum)):
            raise ValidationError(f"频率必须在 {minimum} 至 {maximum} Hz 之间（含边界）。")
        return FrequencyRevision(float(frequency))

    def list_record_machines(self) -> dict[str, list[dict]]:
        """读取历史记录中出现过的机器。

        Args:
            无外部参数。

        Returns:
            返回示例：
                {
                    "machines": [  # 有历史记录的机器列表
                        {
                            "machine_id": "1",  # 机器编号
                            "machine_name": "皮带机 1",  # 机器名称或编号
                        },
                    ],
                }
        """
        return {
            "machines": self.cycle_record_repo.list_record_machines(),
        }

    def list_records(
        self,
        review_status: str | None = None,
        machine_id: str | None = None,
        page: int = 1,
        page_size: int = 20,
        start_date: date | None = None,
        end_date: date | None = None,
        *,
        text_query: str | None = None,
        text_length: str | int | None = None,
        additional_text_conditions: str | list[dict] | None = None,
        include_backup_text: bool = False,
    ) -> dict:
        """分页读取筛选结果并转换文字与复核字段。

        Args:
            review_status: None 表示全部，normal、pending、reviewed 表示查询状态。
            machine_id: None 表示全部机器，否则筛选指定机器。
            page: 当前页码，从 1 开始。
            page_size: 每页最多显示的记录数。
            start_date: 可选的本地开始日期。
            end_date: 可选的本地结束日期。
            text_query: 要查找的文字片段，入口统一去除空白并转大写。
            text_length: long、8、3、2 表示业务类别，None 表示不限类别。
            additional_text_conditions: JSON 格式的附加文字条件数组。
            include_backup_text: 在检索范围中加入有效备用文字。

        Returns:
            返回示例：
                {
                    "records": [  # 周期记录列表
                        {
                            "cycle_id": "session-1",  # 周期编号
                            "machine_id": "1",  # 机器编号
                            "machine_name": "皮带机 1",  # 机器名称或编号
                            "finish_time": "2026-09-27T08:00:00+00:00",  # 结束时间
                            "recognized_lines": ("ABC",),  # 正式识别文字
                            "final_frequency_hz": 50.0,  # 最终频率
                            "original_frequency_hz": 48.0,  # 原始采集读数
                            "reviewed_frequency_hz": 50.0,  # 人工保存的读数
                            "frequency_reviewed": True,  # 已人工处理频率
                            "evidence_directory": "evidence/1",  # 已存证据目录
                            "needs_review": False,  # 是否需要人工复核
                            "reviewed_at": None,  # 人工复核时间
                            "reviewed_lines": None,  # 人工修改后的文字
                        },
                    ],
                    "page": 1,  # 当前页码
                    "page_size": 20,  # 每页记录数
                    "total": 1,  # 筛选后的记录总数
                    "total_pages": 1,  # 筛选后的总页数
                    "unavailable_months": [],  # 本次未能读取的月份，按月倒序
                }
        """
        # 检查查询日期的先后顺序。
        if start_date is not None and end_date is not None and start_date > end_date:
            raise ValidationError("开始日期不能晚于结束日期。")

        # 拒绝无法计算次日查询上界的结束日期。
        if end_date == date.max:
            raise ValidationError("结束日期不能晚于 9999-12-30。")

        # 将固定位数类别转换为整数。
        if text_length in ("8", "3", "2"):
            text_length = int(text_length)

        # 检查文字类别选项。
        if text_length not in (None, "long", 8, 3, 2):
            raise ValidationError("文字位数无效，请选择全部、>8 位、8 位、3 位或 2 位。")

        # 去除查询文字中的全部空白，校验仅含英文字母和数字并转为大写。
        text_query = normalize_search_text(text_query, "搜索文字") if text_query is not None else None
        additional_conditions = self.normalize_additional_text_conditions(additional_text_conditions, text_length)

        try:
            # 将本地开始日期转换为 UTC 下界。
            start_finish_time = None
            if start_date is not None:
                start_finish_time = datetime.combine(start_date, time.min).astimezone(timezone.utc).isoformat()

            # 将本地结束日期的次日零点转换为 UTC 上界。
            end_finish_time = None
            if end_date is not None:
                end_boundary = datetime.combine(end_date + timedelta(days=1), time.min)
                end_finish_time = end_boundary.astimezone(timezone.utc).isoformat()
        except (OverflowError, ValueError) as error:
            raise ValidationError("查询日期超出可用范围。") from error

        # 计算当前位置并从同一快照读取当前页和总数。
        offset = (page - 1) * page_size
        record_page = self.cycle_record_repo.get_record_page(
            review_status,
            machine_id,
            limit=page_size,
            offset=offset,
            start_finish_time=start_finish_time,
            end_finish_time=end_finish_time,
            text_query=text_query,
            text_length=text_length,
            additional_text_conditions=additional_conditions,
            include_backup_text=include_backup_text,
            max_total_count=self.max_total_count,
        )
        records = record_page["records"]
        total = record_page["total"]
        total_capped = bool(record_page.get("total_capped", False))

        # 命中提示只使用已提交的非空搜索词和对应类别。
        search_terms: list[tuple[str | None, str]] = list(additional_conditions)
        if text_query:
            main_length = str(text_length) if text_length is not None else None
            search_terms.append((main_length, text_query))

        # 逐条记录标出查询用到的备用文字。
        for record in records:
            self.decode_record_fields(record)
            record["matched_backup_lines"] = []
            if include_backup_text and search_terms and record["backup_lines"]:
                record["matched_backup_lines"] = find_backup_matches(record, search_terms)

        # 整理分页业务结果，总数超过上限时按上限计算总页数。
        total_pages = max(1, (total + page_size - 1) // page_size)
        return {
            "records": records,
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_capped": total_capped,
            "total_pages": total_pages,
            "unavailable_months": record_page["unavailable_months"],
        }

    @staticmethod
    def normalize_additional_text_conditions(
        raw_conditions: str | list[dict] | None,
        main_text_length: str | int | None,
    ) -> list[tuple[str, str]]:
        """解析并标准化附加文字条件。

        Args:
            raw_conditions: JSON 字符串或已解析的附加条件数组。
            main_text_length: 主筛选使用的文字位数。

        Returns:
            list[tuple[str, str]]  # 有效条件的位数和值，空文字已移除
        """
        # 解析附加文字筛选条件。
        if raw_conditions is None or raw_conditions == "":
            return []
        if isinstance(raw_conditions, str):
            try:
                parsed_conditions = json.loads(raw_conditions)
            except json.JSONDecodeError as error:
                raise ValidationError("附加文字条件格式无效。") from error
        else:
            parsed_conditions = raw_conditions
        if not isinstance(parsed_conditions, list):
            raise ValidationError("附加文字条件必须是数组。")

        # 检查附加条件的字段和位数。
        allowed_lengths = {"long", "8", "3", "2"}
        normalized_main_length = str(main_text_length) if main_text_length is not None else None
        seen_lengths: set[str] = set()
        normalized_conditions: list[tuple[str, str]] = []
        for condition in parsed_conditions:
            if not isinstance(condition, dict) or set(condition) != {"length", "text"}:
                raise ValidationError("附加文字条件必须包含 length 和 text 字段。")
            length = condition["length"]
            text = condition["text"]
            if not isinstance(length, str) or length not in allowed_lengths:
                raise ValidationError("附加文字条件的文字位数无效。")
            if not isinstance(text, str):
                raise ValidationError("附加文字条件的文字必须是文本。")
            if length in seen_lengths or length == normalized_main_length:
                raise ValidationError("附加文字条件不能重复使用同一文字位数。")

            # 去除附加文字中的全部空白，非空时校验仅含英文字母和数字并转为大写。
            seen_lengths.add(length)
            label = ">8位" if length == "long" else f"{length}位"
            normalized_text = normalize_search_text(text, f"{label}文字")
            if normalized_text is not None:
                normalized_conditions.append((length, normalized_text))
        return normalized_conditions

    def get_overview_summary(self, period: OverviewPeriod, now: datetime | None = None) -> dict:
        """从同一统计时刻生成三工位及全产线的检测总览。

        Args:
            period: 今日、本周或本月。
            now: 指定快照时刻，默认取系统当前时间。

        Returns:
            两期完整时间轴、同进度累计量、滚动计数和最近入库摘要。
        """
        local_now = (now or datetime.now(timezone.utc)).astimezone()
        today = local_now.date()
        if period == "today":
            start = today
            previous = start - timedelta(days=1)
        elif period == "week":
            start = today - timedelta(days=today.weekday())
            previous = start - timedelta(days=7)
        else:
            start = today.replace(day=1)
            previous = (start - timedelta(days=1)).replace(day=1)

        # 以本地日历对齐同星期或同月日，再转 UTC 比较原始入库时间。
        day_offset = (today - start).days
        previous_wall = datetime.combine(previous + timedelta(days=day_offset), local_now.time())
        tick = timedelta(microseconds=1)
        previous_end = min(
            previous_wall.astimezone(timezone.utc) + tick,
            datetime.combine(start, time.min).astimezone(timezone.utc),
        )
        instant = local_now.astimezone(timezone.utc)
        today_start = datetime.combine(today, time.min).astimezone(timezone.utc).isoformat()
        machines = MachineRepo(self.cycle_record_repo.database_path).list_overview_machines()
        rows, latest, today_pending_review_count = self.cycle_record_repo.read_overview_records(
            [str(machine["machine_id"]) for machine in machines],
            datetime.combine(previous, time.min).astimezone(timezone.utc).isoformat(),
            (instant + tick).isoformat(),
            previous_end.isoformat(),
            (instant - timedelta(minutes=10)).isoformat(),
            (instant - timedelta(hours=1)).isoformat(),
            hourly=period == "today",
            today_start_time=today_start,
        )

        # 所有工位共享时间轴。已历经的空桶为零，尚未到达的本期桶为空。
        current_buckets = build_overview_buckets(start, period)
        previous_buckets = build_overview_buckets(previous, period)
        current_index = local_now.hour if period == "today" else day_offset
        current_positions = {key: index for index, key in enumerate(current_buckets)}
        previous_positions = {key: index for index, key in enumerate(previous_buckets)}

        def create_empty_counts() -> dict:
            return {
                "current_counts": [0 if index <= current_index else None for index in range(len(current_buckets))],
                "previous_counts": [0] * len(previous_buckets),
                "total": 0,
                "previous_total": 0,
                "recent_ten": 0,
                "recent_hour": 0,
                "change_percent": None,
                "latest_record": None,
            }

        slots = [{**machine, **create_empty_counts()} for machine in machines]
        by_id = {str(slot["machine_id"]): slot for slot in slots}
        for machine_id, slot in by_id.items():
            record = latest.get(machine_id)
            if record is not None:
                slot["latest_record"] = {
                    **record,
                    "machine_id": slot["machine_id"],
                    "machine_name": slot["machine_name"],
                }
        while len(slots) < 3:
            slots.append({"machine_id": None, "machine_name": None, "enabled": False, **create_empty_counts()})

        # 同一批分机结果同时累加到全线，数字与曲线共用口径。
        line = create_empty_counts()
        for row in rows:
            bucket = row["bucket"]
            for counts in (by_id[row["machine_id"]], line):
                if bucket in current_positions:
                    counts["current_counts"][current_positions[bucket]] += row["quantity"]
                    counts["total"] += row["quantity"]
                else:
                    counts["previous_counts"][previous_positions[bucket]] += row["quantity"]
                for field in ("previous_total", "recent_ten", "recent_hour"):
                    counts[field] += row[field]

        for counts in [*slots, line]:
            baseline = counts["previous_total"]
            if baseline:
                counts["change_percent"] = (counts["total"] - baseline) * 100 / baseline
        line["latest_record"] = max(
            (slot["latest_record"] for slot in slots if slot["latest_record"] is not None),
            key=lambda record: (record["finish_time"], record["cycle_id"]),
            default=None,
        )
        return {
            "period": period,
            "as_of": local_now.isoformat(),
            "elapsed_days": day_offset + 1,
            "current_buckets": current_buckets,
            "previous_buckets": previous_buckets,
            "current_index": current_index,
            "today_pending_review_count": today_pending_review_count,
            "slots": slots,
            "line": line,
        }

    def get_daily_summary(self, target_date: date) -> dict[str, int]:
        """统计指定本地日期内已入库的识别记录和待复核记录。

        Args:
            target_date: 按系统本地时区统计的日期。

        Returns:
            返回示例：
                {
                    "recognition_count": 128,  # 当天全部已入库记录数
                    "pending_review_count": 6,  # 当天尚未完成人工复核的记录数
                }
        """
        # 将本地日期零点转换为 UTC 下界。
        start_finish_time = datetime.combine(target_date, time.min).astimezone(timezone.utc).isoformat()

        # 将次日本地零点转换为 UTC 排他上界。
        end_boundary = datetime.combine(target_date + timedelta(days=1), time.min)
        end_finish_time = end_boundary.astimezone(timezone.utc).isoformat()

        # 一次读取当天全部已入库记录数和待复核记录数。
        return self.cycle_record_repo.count_daily_summary(start_finish_time, end_finish_time)

    @staticmethod
    def normalize_cycle_id(cycle_id: str) -> str:
        """清理详情查询或人工复核的周期编号并检查空值。

        Args:
            cycle_id: 提交的周期编号。

        Returns:
            "session-1"  # 已去除首尾空白的非空周期编号
        """
        cycle_id = cycle_id.strip()
        if not cycle_id:
            raise ValidationError("周期编号 不能为空。")
        return cycle_id

    def get_record_details(self, cycle_id: str) -> dict[str, dict]:
        """整理周期编号并读取周期记录详情。

        Args:
            cycle_id: 提交的周期编号。

        Returns:
            {
                "record": {  # 周期记录详情
                    "cycle_id": "session-1",  # 周期编号
                    "machine_id": "1",  # 机器编号
                    "machine_name": "皮带机 1",  # 机器名称或编号
                    "start_time": "2026-09-27T07:59:00+00:00",  # 开始时间
                    "finish_time": "2026-09-27T08:00:00+00:00",  # 结束时间
                    "recognized_lines": ("ABC",),  # 正式识别文字
                    "final_frequency_hz": 50.0,  # 最终频率
                    "original_frequency_hz": 48.0,  # 原始采集读数
                    "reviewed_frequency_hz": 50.0,  # 人工保存的读数
                    "frequency_reviewed": True,  # 已人工处理频率
                    "evidence_directory": "evidence/1",  # 证据目录
                    "needs_review": False,  # 是否待复核
                    "review_reason": None,  # 复核原因
                    "reviewed_at": None,  # 人工复核时间
                    "reviewed_lines": None,  # 人工修改后的文字
                    "retained_evidence_filenames": None,  # 新流程保存的留存图片文件名
                    "evidence_cleanup_pending": False,  # 是否仍有图片待清理
                    "evidence_cleanup_failed_count": 0,  # 清理失败数量
                },
            }
        """
        # 整理周期编号后查询详情。
        cycle_id = self.normalize_cycle_id(cycle_id)
        record = self.get_record(cycle_id)["record"]
        if record is None:
            raise NotFoundError("未找到周期记录。")
        return {
            "record": record,
        }

    def get_record(self, cycle_id: str, *, month_path: Path | None = None) -> dict[str, dict | None]:
        """按原始周期编号精确读取周期记录并转换详情字段。

        Args:
            cycle_id: 原样匹配的周期编号，不清理首尾空白。
            month_path: 已定位的月库路径，省略时跨月定位。

        Returns:
            返回示例：
                {
                    "record": {  # 周期记录详情
                        "cycle_id": "session-1",  # 周期编号
                        "machine_id": "1",  # 机器编号
                        "machine_name": "皮带机 1",  # 机器名称或编号
                        "start_time": "2026-09-27T07:59:00+00:00",  # 开始时间
                        "finish_time": "2026-09-27T08:00:00+00:00",  # 结束时间
                        "recognized_lines": ("ABC",),  # 正式识别文字
                        "final_frequency_hz": 50.0,  # 最终频率
                        "evidence_directory": "evidence/1",  # 证据目录
                        "needs_review": False,  # 是否待复核
                        "review_reason": None,  # 复核原因
                        "reviewed_at": None,  # 人工复核时间
                        "reviewed_lines": None,  # 人工修改后的文字
                    "retained_evidence_filenames": None,  # 新流程保存的留存图片文件名
                    "evidence_cleanup_pending": False,  # 是否仍有图片待清理
                    "evidence_cleanup_failed_count": 0,  # 清理失败数量
                    },
                }
                {
                    "record": None,  # 周期编号没有对应记录
                }
        """
        # 查询详情并转换存储格式。
        record = self.cycle_record_repo.get_record(cycle_id, month_path=month_path)
        if record is not None:
            record["review_baseline"] = record["reviewed_lines"] if record["reviewed_lines"] is not None else "null"
            self.decode_record_fields(record)
        return {
            "record": record,
        }

    def list_rescan_candidates(
        self, stop_requested: Event | None = None, *, lookback: timedelta = timedelta(days=30),
    ) -> list[tuple[Path, str]]:
        """查找回看时段内因 OCR 待复核且未保存过复核文字的周期。

        Args:
            stop_requested: 扫描期间的任务停止信号。
            lookback: 按实际经过时间计算的回看时长，手动重扫默认 30 天。

        Returns:
            按周期结束时间倒序排列的月库路径和周期编号。
        """
        end_time = datetime.now(timezone.utc)
        start_time = end_time - lookback
        return [
            (month_path, cycle_id)
            for month_path, cycle_id, review_reason in self.cycle_record_repo.iter_rescan_candidates(
                start_time.isoformat(), end_time.isoformat(), stop_requested if stop_requested is not None else Event(),
            )
            if not RESCAN_REVIEW_REASONS.isdisjoint(review_reason.split("；"))
        ]

    def save_rescan_result(
        self,
        cycle_id: str,
        month_path: Path,
        items: list[dict[str, str]],
        retained_names: list[str],
        stop_requested: Event,
    ) -> RescanSaveOutcome:
        """保存重扫文字，自动结案后按来源帧清理证据。

        Args:
            cycle_id: 候选周期编号。
            month_path: 扫描定位的月库路径。
            items: OCR 已终选的分类文字。
            retained_names: 正式文字来源帧对应的去重文件名。
            stop_requested: 已取消的周期不再写入。

        Returns:
            未写入、写回后待复核或已自动结案。
        """
        from src.service.evidence_service import EvidenceService

        reviewed_lines = json.dumps(items, ensure_ascii=False)
        retained_json = json.dumps(retained_names, ensure_ascii=False)
        # 提交和删图共用周期锁，删图回写状态时再取得写库锁。
        with self._get_cleanup_lock(cycle_id):
            with DATABASE_WRITE_LOCK:
                outcome = self.cycle_record_repo.save_rescan_result(
                    cycle_id, month_path, reviewed_lines, datetime.now(timezone.utc).isoformat(),
                    retained_json, stop_requested,
                )
            if outcome == "reviewed" and not stop_requested.is_set():
                try:
                    cleanup_result = EvidenceService(self).cleanup_unretained_images(cycle_id, month_path=month_path)
                except Exception:
                    logger.exception("重扫结案后证据清理失败 cycle_id=%s", cycle_id)
                else:
                    if cleanup_result["cleanup_pending"]:
                        logger.warning("重扫结案后仍有未留存证据待清理 cycle_id=%s", cycle_id)
        return outcome

    def complete_review(
        self,
        cycle_id: str,
        edited_text: str | None,
        selected_image_ids: list[str],
        *,
        reviewed_items: list[dict[str, str]] | None = None,
        frequency_text: str | None = None,
        review_baseline: str | None = None,
    ) -> dict[str, int | bool]:
        """确认文字并保存留存图片，提交成功后清理未选图片。

        Args:
            cycle_id: 待复核的周期编号。
            edited_text: 人工编辑的多行文字；None 表示确认正式识别文字。
            selected_image_ids: 前端选择保留的证据图片编号。
            reviewed_items: 新版逐条提交的类别和文字；None 表示使用旧版纯文本。
            frequency_text: 人工频率原文，空字符串表示清空，省略时保持原值。
            review_baseline: 读取详情时返回的复核文字基线，省略兼容旧请求。

        Returns:
            dict  # 包含留存数量、删除数量和清理失败状态
        """
        # 整理并检查待复核的周期编号。
        cycle_id = self.normalize_cycle_id(cycle_id)

        # 读取周期记录并检查复核状态。
        record = self.get_record(cycle_id)["record"]
        if record is None:
            raise NotFoundError("周期记录不存在。")
        if review_baseline is not None and review_baseline != record["review_baseline"]:
            raise ConflictError(REVIEW_BASELINE_CHANGED, field="review_baseline")
        if not record["needs_review"] or record["reviewed_at"] is not None:
            raise ConflictError("该记录已完成复核。", data=True)

        # 只有请求包含频率时才准备修订。
        frequency = self.prepare_frequency_revision(frequency_text) if frequency_text is not None else None

        # 省略文字时保留当前复核文字，包括重扫先写入的结果。
        reviewed_lines = None

        # 新版按输入类别校验并保存分类结果。
        if reviewed_items is not None:
            normalized_items = prepare_reviewed_items(reviewed_items)
            reviewed_lines = json.dumps(normalized_items, ensure_ascii=False)
        elif edited_text is not None:
            # 逐行校验纯文本仅包含英文字母和数字并转为大写。
            normalized_lines = []
            for edited_line in edited_text.splitlines():
                if edited_line != "":
                    normalized_lines.append(validate_alphanumeric_text(edited_line, "人工复核文字"))

            # 拒绝没有有效文字的人工结果。
            if not normalized_lines:
                raise ValidationError("人工复核结果至少需要一条有效文字。")

            # 旧版纯文本直接保存，不推断类别。
            reviewed_lines = json.dumps(normalized_lines, ensure_ascii=False)

        from src.service.evidence_service import EvidenceService

        # 验证人工选择的证据图片。
        evidence_service = EvidenceService(self)
        try:
            retained_names = evidence_service.validate_selected_images(cycle_id, selected_image_ids)
        except (NotFoundError, ValidationError):
            # 证据缺失或选择无效时检查是否已有另一个请求完成复核。
            current_record = self.get_record(cycle_id)["record"]
            if current_record is not None and current_record["reviewed_at"] is not None:
                raise ConflictError("该记录已完成复核。", data=True) from None
            raise

        # 同一周期的复核提交、删图和状态回写与其他清理互斥。
        with self._get_cleanup_lock(cycle_id):
            reviewed_at = datetime.now(timezone.utc).isoformat()
            retained_json = json.dumps(retained_names, ensure_ascii=False)
            database = self.database_provider() if self.database_provider is not None else None
            if database is None:
                with DATABASE_WRITE_LOCK:
                    updated = self.cycle_record_repo.complete_review(
                        cycle_id,
                        reviewed_at,
                        reviewed_lines,
                        retained_json,
                        frequency,
                        review_baseline=review_baseline,
                    )
            else:
                updated = database.complete_cycle_review(
                    cycle_id, reviewed_at, reviewed_lines, retained_json, frequency, review_baseline=review_baseline,
                )

            # 只有本次提交成功才清理未选择的图片。
            if not updated:
                if review_baseline is not None:
                    raise ConflictError(REVIEW_BASELINE_CHANGED, field="review_baseline")
                raise ConflictError("该记录已完成复核。", data=True)
            cleanup_result = evidence_service.cleanup_unretained_images(cycle_id)
        return {
            "retained_count": len(retained_names),
            "deleted_count": int(cleanup_result["deleted_count"]),
            "cleanup_failed_count": int(cleanup_result["failed_count"]),
            "cleanup_pending": bool(cleanup_result["cleanup_pending"]),
        }

    def update_record(
        self,
        cycle_id: str,
        *,
        reviewed_items: list[dict[str, str]] | None = None,
        frequency_text: str | None = None,
    ) -> dict[str, dict]:
        """在单次事务中保存正常或已复核周期的人工文字和频率修改。

        Args:
            cycle_id: 要修改的周期编号。
            reviewed_items: 人工分类文字列表；None 表示不修改文字。
            frequency_text: 人工频率原文，空字符串表示清空；None 表示不修改频率。

        Returns:
            包含最新周期记录详情的字典。
        """
        # 校验周期编号，并确认至少提供一项修订内容。
        cycle_id = self.normalize_cycle_id(cycle_id)
        if reviewed_items is None and frequency_text is None:
            raise ValidationError("请至少提供文字或频率修订内容。")

        # 按与人工复核相同的规则分别校验文字和频率。
        reviewed_lines = None
        if reviewed_items is not None:
            normalized_items = prepare_reviewed_items(reviewed_items)
            reviewed_lines = json.dumps(normalized_items, ensure_ascii=False)
        frequency = self.prepare_frequency_revision(frequency_text) if frequency_text is not None else None

        # 在统一写锁内一次写入文字和频率，不改动状态与证据清单。
        database = self.database_provider() if self.database_provider else None
        if database is None:
            with DATABASE_WRITE_LOCK:
                updated = self.cycle_record_repo.update_record(cycle_id, reviewed_lines, frequency)
        else:
            updated = database.update_cycle_record(cycle_id, reviewed_lines, frequency)

        # 未更新时区分记录不存在和仍处于待复核状态。
        if not updated:
            if self.cycle_record_repo.get_record(cycle_id) is None:
                raise NotFoundError("周期记录不存在。")
            raise ConflictError("待复核记录请在完成复核时提交修改。")
        return self.get_record_details(cycle_id)

    def update_frequency(self, cycle_id: str, frequency_text: str) -> dict[str, float | None]:
        """单独保存正常或已复核周期的频率。

        Args:
            cycle_id: 要修改的周期编号。
            frequency_text: 人工输入的原文，空字符串表示清空。

        Returns:
            本次提交生效的最终频率。
        """
        # 检查周期编号和人工频率。
        cycle_id = self.normalize_cycle_id(cycle_id)
        frequency = self.prepare_frequency_revision(frequency_text)

        # 在统一写锁内更新频率。
        database = self.database_provider() if self.database_provider else None
        if database is None:
            with DATABASE_WRITE_LOCK:
                updated = self.cycle_record_repo.update_frequency(cycle_id, frequency)
        else:
            updated = database.update_cycle_frequency(cycle_id, frequency)

        # 未更新时区分记录不存在和仍待复核。
        if not updated:
            if self.cycle_record_repo.get_record(cycle_id) is None:
                raise NotFoundError("周期记录不存在。")
            raise ConflictError("待复核记录请在完成复核时提交频率。")
        return {
            "final_frequency_hz": frequency.value_hz,
        }

    def update_evidence_cleanup_status(
        self,
        cycle_id: str,
        cleanup_pending: bool,
        failed_count: int,
        *,
        month_path: Path | None = None,
    ) -> bool:
        """通过统一数据库写锁保存证据清理状态。

        Args:
            cycle_id: 已完成复核的周期编号。
            cleanup_pending: 是否仍有图片等待清理。
            failed_count: 本次清理失败的文件数量。
            month_path: 后台巡检已定位的月库。

        Returns:
            True  # 已更新对应记录
            False  # 记录不存在或没有留存清单
        """
        database = self.database_provider() if month_path is None and self.database_provider is not None else None
        if database is None:
            with DATABASE_WRITE_LOCK:
                return self.cycle_record_repo.update_evidence_cleanup_status(
                    cycle_id, cleanup_pending, failed_count, month_path=month_path,
                )
        return database.update_evidence_cleanup_status(cycle_id, cleanup_pending, failed_count)

    def retry_evidence_cleanup(self, cycle_id: str) -> dict[str, int | bool]:
        """按数据库中已保存的留存清单重试证据清理。

        Args:
            cycle_id: 已完成复核的周期编号。

        Returns:
            dict  # 本次删除数量、失败数量和待清理状态
        """
        cycle_id = self.normalize_cycle_id(cycle_id)
        from src.service.evidence_service import EvidenceService

        with self._get_cleanup_lock(cycle_id):
            record = self.get_record(cycle_id)["record"]
            if record is None:
                raise NotFoundError("周期记录不存在。")
            if not record["evidence_cleanup_pending"]:
                return {"deleted_count": 0, "failed_count": 0, "cleanup_pending": False}
            return EvidenceService(self).cleanup_unretained_images(cycle_id, record=record)

    def _get_cleanup_lock(self, cycle_id: str) -> LockType:
        """取得周期专用锁，最后一个使用者离开后自动移除。"""
        with self._cleanup_locks_guard:
            lock = self._cleanup_locks.get(cycle_id)
            if lock is None:
                lock = Lock()
                self._cleanup_locks[cycle_id] = lock
            return lock

    def cleanup_pending_evidence(self, stop_requested: Event) -> None:
        """逐月补清已复核周期，隔离月库或单条记录故障。

        Args:
            stop_requested: 停止后退出巡检，已开始的清理继续完成。

        Returns:
            本轮待清理记录已处理或已响应停止请求。
        """
        from src.service.evidence_service import EvidenceService

        if stop_requested.is_set():
            return
        evidence_service = EvidenceService(self)
        for month_path in self.cycle_record_repo.list_month_databases():
            if stop_requested.is_set():
                return
            try:
                cycle_ids = self.cycle_record_repo.list_pending_evidence_cleanup(month_path)
            except (MonthSchemaError, OSError, sqlite3.Error) as error:
                logger.warning("跳过无法读取的证据清理月库 month=%s，原因：%s", month_path.name, error)
                continue

            for cycle_id in cycle_ids:
                if stop_requested.is_set():
                    return

                # 交给正在处理的人工复核或重试，避免后台巡检等待同一周期。
                lock = self._get_cleanup_lock(cycle_id)
                if not lock.acquire(blocking=False):
                    continue
                try:
                    # 重新读取待清理状态，避免巡检扫描后重复执行已完成的清理。
                    record = self.cycle_record_repo.get_record(cycle_id, month_path=month_path)
                    if not record or not record["evidence_cleanup_pending"] or stop_requested.is_set():
                        continue
                    self.decode_record_fields(record)
                    evidence_service.cleanup_unretained_images(
                        cycle_id, automatic=True, record=record, month_path=month_path,
                    )
                except Exception:
                    logger.exception("自动补清证据失败 cycle_id=%s month=%s", cycle_id, month_path.name)
                finally:
                    lock.release()

    def decode_record_fields(self, record: dict) -> None:
        """将一条记录中的 JSON 文字和复核标志转成页面字段。

        Args:
            record: Repo 读取的周期记录字典。

        Returns:
            返回示例：
                None  # 记录中的文字列表和 needs_review 已原地转换
        """
        # 解析正式识别文字 JSON。
        record["recognized_lines"] = tuple(json.loads(record["recognized_lines"]))

        # 人工保存过文字（含主动清空）时，详情和列表都隐藏 OCR 备用字。
        record["backup_lines"] = tuple(json.loads(record["backup_lines"])) if record["reviewed_lines"] is None else ()

        # 按 OCR 终选和索引的类别规则提供原始文字标签。
        record["recognized_items"] = []
        for text in record["recognized_lines"]:
            length = len(text)
            category = "long" if length > 8 else str(length) if length in (8, 3, 2) else None
            record["recognized_items"].append({
                "category": category,
                "text": text,
            })

        # 读取新版分类结果，同时保留页面使用的纯文字列表。
        record["reviewed_items"] = None
        if record["reviewed_lines"] is not None:
            reviewed_lines = json.loads(record["reviewed_lines"])
            if not reviewed_lines or isinstance(reviewed_lines[0], dict):
                record["reviewed_items"] = reviewed_lines
                record["reviewed_lines"] = tuple(item["text"] for item in reviewed_lines)
            else:
                record["reviewed_lines"] = tuple(reviewed_lines)

        # 解析新流程保存的留存证据文件名，旧记录保持 None。
        if record.get("retained_evidence_filenames") is not None:
            retained_names = json.loads(record["retained_evidence_filenames"])
            if not isinstance(retained_names, list) or any(
                not isinstance(filename, str) for filename in retained_names
            ):
                raise json.JSONDecodeError("留存证据清单必须是字符串数组", "", 0)
            record["retained_evidence_filenames"] = retained_names

        # 将复核标志转换为布尔值。
        record["needs_review"] = bool(record["needs_review"])
        record["frequency_reviewed"] = bool(record["frequency_reviewed"])
        record["evidence_cleanup_pending"] = bool(record.get("evidence_cleanup_pending", 0))
        record["evidence_cleanup_failed_count"] = int(record.get("evidence_cleanup_failed_count", 0))

