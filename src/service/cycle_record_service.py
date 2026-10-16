"""读取周期记录并处理人工复核。"""

import json
import logging
import sqlite3
from datetime import date, datetime, time, timedelta, timezone

from src.logging_config import summarize_log_reason
from src.repo.cycle_record_repo import CycleRecordRepo
from src.exceptions import CycleRecordServiceError, CycleReviewAlreadyCompletedError, EvidenceAccessError


logger = logging.getLogger(__name__)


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
        raise CycleRecordServiceError("；".join(problems))


def prepare_reviewed_items(reviewed_items: list[dict[str, str]]) -> list[dict[str, str]]:
    """移除空项，标准化分类文字并检查条数和长度。

    Args:
        reviewed_items: 已由接口模型确认类别和字段类型的人工文字。

    Returns:
        list[dict]：按原输入顺序保留 category 和标准化后的 text。
    """
    # 忽略空白输入项。
    filled_items = [item for item in reviewed_items if item["text"].strip()]

    # 去掉空白并转为大写，将长文本类别统一为 long。
    normalized_items = [
        {
            "category": "long" if item["category"] == ">8" else item["category"],
            "text": "".join(item["text"].split()).upper(),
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
        raise CycleRecordServiceError("；".join(problems))

    # 检查原输入和标准化文字的长度。
    validate_reviewed_line_lengths(filled_items)
    validate_reviewed_line_lengths(normalized_items)
    return normalized_items


class CycleRecordService:
    """提供周期记录查询、统计和人工复核操作。"""

    def __init__(self, cycle_record_repo: CycleRecordRepo) -> None:
        """保存周期结果表访问对象。

        Args:
            cycle_record_repo: 负责周期结果表结构和读取的 Repo。

        Returns:
            返回示例：
                None  # 周期记录服务已初始化
        """
        self.cycle_record_repo = cycle_record_repo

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
        # 读取机器选项并将数据库错误转换为页面错误。
        try:
            return {
                "machines": self.cycle_record_repo.list_record_machines(),
            }
        except sqlite3.Error as error:
            # 记录数据库读取故障。
            logger.exception("历史机器读取失败，原因：%s", summarize_log_reason(error))

            # 抛出可直接展示的业务提示。
            raise CycleRecordServiceError("历史机器读取失败。") from error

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
        text_match_mode: str = "contains",
        text_length: str | int | None = None,
        additional_text_conditions: str | list[dict] | None = None,
    ) -> dict:
        """分页读取筛选结果并转换文字与复核字段。

        Args:
            review_status: None 表示全部，normal、pending、reviewed 表示查询状态。
            machine_id: None 表示全部机器，否则筛选指定机器。
            page: 当前页码，从 1 开始。
            page_size: 每页最多显示的记录数。
            start_date: 可选的本地开始日期。
            end_date: 可选的本地结束日期。
            text_query: 查询文字，入口统一去除空白并转大写。
            text_match_mode: contains 表示包含，exact 表示整行相等。
            text_length: long、8、3、2 表示业务类别，None 表示不限类别。
            additional_text_conditions: JSON 格式的附加文字条件数组。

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
                }
        """
        # 检查查询日期的先后顺序。
        if start_date is not None and end_date is not None and start_date > end_date:
            raise CycleRecordServiceError("开始日期不能晚于结束日期。")

        # 将前端传入的精确长度转换为整数。
        if text_length in ("8", "3", "2"):
            text_length = int(text_length)

        # 检查文字类别选项。
        if text_length not in (None, "long", 8, 3, 2):
            raise CycleRecordServiceError("文字位数无效，请选择全部、>8 位、8 位、3 位或 2 位。")

        # 将查询词统一为大写且无空白的文字。
        text_query = "".join((text_query or "").split()).upper() or None
        additional_conditions = self.normalize_additional_text_conditions(
            additional_text_conditions,
            text_length,
        )

        try:
            # 将本地开始日期转换为 UTC 下界。
            start_finish_time = None
            if start_date is not None:
                start_finish_time = datetime.combine(
                    start_date, time.min
                ).astimezone(timezone.utc).isoformat()

            # 将本地结束日期的次日零点转换为 UTC 上界。
            end_finish_time = None
            if end_date is not None:
                end_finish_time = datetime.combine(
                    end_date + timedelta(days=1), time.min
                ).astimezone(timezone.utc).isoformat()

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
                text_match_mode=text_match_mode,
                text_length=text_length,
                additional_text_conditions=additional_conditions,
            )
            records = record_page["records"]
            total = record_page["total"]

            # 转换当前页的存储字段。
            for record in records:
                self.decode_record_fields(record)

            # 整理分页业务结果。
            total_pages = max(1, (total + page_size - 1) // page_size)
            return {
                "records": records,
                "page": page,
                "page_size": page_size,
                "total": total,
                "total_pages": total_pages,
            }
        except (sqlite3.Error, json.JSONDecodeError) as error:
            # 记录数据库或 JSON 读取故障。
            logger.exception("历史记录读取失败 machine_id=%s，原因：%s", machine_id, summarize_log_reason(error))

            # 抛出可直接展示的业务提示。
            raise CycleRecordServiceError("历史记录读取失败。") from error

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
        if raw_conditions is None or raw_conditions == "":
            return []
        if isinstance(raw_conditions, str):
            try:
                parsed_conditions = json.loads(raw_conditions)
            except json.JSONDecodeError as error:
                raise CycleRecordServiceError("附加文字条件格式无效。") from error
        else:
            parsed_conditions = raw_conditions
        if not isinstance(parsed_conditions, list):
            raise CycleRecordServiceError("附加文字条件必须是数组。")

        allowed_lengths = {"long", "8", "3", "2"}
        normalized_main_length = str(main_text_length) if main_text_length is not None else None
        seen_lengths: set[str] = set()
        normalized_conditions: list[tuple[str, str]] = []
        for condition in parsed_conditions:
            if not isinstance(condition, dict) or set(condition) != {"length", "text"}:
                raise CycleRecordServiceError("附加文字条件必须包含 length 和 text 字段。")
            length = condition["length"]
            text = condition["text"]
            if not isinstance(length, str) or length not in allowed_lengths:
                raise CycleRecordServiceError("附加文字条件的文字位数无效。")
            if not isinstance(text, str):
                raise CycleRecordServiceError("附加文字条件的文字必须是文本。")
            if length in seen_lengths or length == normalized_main_length:
                raise CycleRecordServiceError("附加文字条件不能重复使用同一文字位数。")
            seen_lengths.add(length)
            normalized_text = "".join(text.split()).upper()
            if normalized_text:
                normalized_conditions.append((length, normalized_text))
        return normalized_conditions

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
        try:
            # 将本地日期零点转换为 UTC 下界。
            start_finish_time = datetime.combine(
                target_date,
                time.min,
            ).astimezone(timezone.utc).isoformat()

            # 将次日本地零点转换为 UTC 排他上界。
            end_finish_time = datetime.combine(
                target_date + timedelta(days=1),
                time.min,
            ).astimezone(timezone.utc).isoformat()

            # 一次读取并返回当天全部已入库记录数和待复核记录数。
            return self.cycle_record_repo.count_daily_summary(
                start_finish_time,
                end_finish_time,
            )
        except sqlite3.Error as error:
            # 记录数据库统计读取故障。
            logger.exception("今日检测统计读取失败，原因：%s", summarize_log_reason(error))

            # 转换为现有周期记录服务错误。
            raise CycleRecordServiceError("今日检测统计读取失败。") from error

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
            raise CycleRecordServiceError("周期编号 不能为空。")
        return cycle_id

    def get_record_details(self, cycle_id: str) -> dict[str, dict | None]:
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
        cycle_id = self.normalize_cycle_id(cycle_id)
        return self.get_record(cycle_id)

    def get_record(self, cycle_id: str) -> dict[str, dict | None]:
        """按原始周期编号精确读取周期记录并转换详情字段。

        Args:
            cycle_id: 原样匹配的周期编号，不清理首尾空白。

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
        try:
            record = self.cycle_record_repo.get_record(cycle_id)
            if record is not None:
                self.decode_record_fields(record)
            return {
                "record": record,
            }
        except (sqlite3.Error, json.JSONDecodeError) as error:
            # 记录数据库或 JSON 读取故障。
            logger.exception("历史详情读取失败 cycle_id=%s，原因：%s", cycle_id, summarize_log_reason(error))

            # 抛出可直接展示的业务提示。
            raise CycleRecordServiceError("历史详情读取失败。") from error

    def complete_review(
        self,
        cycle_id: str,
        edited_text: str | None,
        selected_image_ids: list[str],
        *,
        reviewed_items: list[dict[str, str]] | None = None,
    ) -> dict[str, int | bool]:
        """确认文字并保存留存图片，提交成功后清理未选图片。

        Args:
            cycle_id: 待复核的周期编号。
            edited_text: 人工编辑的多行文字；None 表示确认正式识别文字。
            selected_image_ids: 前端选择保留的证据图片编号。
            reviewed_items: 新版逐条提交的类别和文字；None 表示使用旧版纯文本。

        Returns:
            dict  # 包含留存数量、删除数量和清理失败状态
        """
        # 整理并检查待复核的周期编号。
        cycle_id = self.normalize_cycle_id(cycle_id)

        # 读取周期记录并检查复核状态。
        record = self.get_record(cycle_id)["record"]
        if record is None:
            raise CycleRecordServiceError("周期记录不存在。")
        if not record["needs_review"] or record["reviewed_at"] is not None:
            raise CycleReviewAlreadyCompletedError("该记录已完成复核。")

        # 未提交人工文字时保持复核文字为空。
        reviewed_lines = None

        # 新版按输入类别校验并保存分类结果。
        if reviewed_items is not None:
            normalized_items = prepare_reviewed_items(reviewed_items)
            reviewed_lines = json.dumps(normalized_items, ensure_ascii=False)
        elif edited_text is not None:
            # 按行去除所有空白并转为大写。
            normalized_lines = []
            for edited_line in edited_text.splitlines():
                normalized_line = "".join(edited_line.split()).upper()
                if normalized_line:
                    normalized_lines.append(normalized_line)

            # 拒绝没有有效文字的人工结果。
            if not normalized_lines:
                raise CycleRecordServiceError("人工复核结果至少需要一条有效文字。")

            # 旧版纯文本直接保存，不推断类别。
            reviewed_lines = json.dumps(normalized_lines, ensure_ascii=False)

        # 验证当前记录和人工选择的证据图片。
        from src.service.evidence_service import EvidenceService

        try:
            retained_names = EvidenceService(self).validate_selected_images(
                cycle_id, selected_image_ids
            )
        except EvidenceAccessError as error:
            raise CycleRecordServiceError(str(error)) from error

        # 使用当前 UTC 时间保存人工复核结果。
        reviewed_at = datetime.now(timezone.utc).isoformat()
        retained_json = json.dumps(retained_names, ensure_ascii=False)
        try:
            updated = self.cycle_record_repo.complete_review(
                cycle_id, reviewed_at, reviewed_lines, retained_json
            )
        except sqlite3.Error as error:
            # 记录复核写入的数据库故障。
            logger.exception("人工复核保存失败 cycle_id=%s，原因：%s", cycle_id, summarize_log_reason(error))

            # 抛出可直接展示的业务提示。
            raise CycleRecordServiceError("人工复核保存失败。") from error

        # 未更新记录时提示复核已完成。
        if not updated:
            raise CycleReviewAlreadyCompletedError("该记录已完成复核。")

        # 数据库提交后才清理未选择的图片。
        cleanup_result = EvidenceService(self).cleanup_unretained_images(cycle_id)
        return {
            "retained_count": len(retained_names),
            "deleted_count": int(cleanup_result["deleted_count"]),
            "cleanup_failed_count": int(cleanup_result["failed_count"]),
            "cleanup_pending": bool(cleanup_result["cleanup_pending"]),
        }

    def retry_evidence_cleanup(self, cycle_id: str) -> dict[str, int | bool]:
        """按数据库中已保存的留存清单重试证据清理。

        Args:
            cycle_id: 已完成复核的周期编号。

        Returns:
            dict  # 本次删除数量、失败数量和待清理状态
        """
        cycle_id = self.normalize_cycle_id(cycle_id)
        from src.service.evidence_service import EvidenceService

        try:
            return EvidenceService(self).cleanup_unretained_images(cycle_id)
        except EvidenceAccessError as error:
            raise CycleRecordServiceError(str(error)) from error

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
        record["evidence_cleanup_pending"] = bool(record.get("evidence_cleanup_pending", 0))
        record["evidence_cleanup_failed_count"] = int(record.get("evidence_cleanup_failed_count", 0))

