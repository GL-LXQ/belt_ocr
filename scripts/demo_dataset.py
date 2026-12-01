"""通过正式仓储生成展示用机台、检测记录、证据和异常现场。"""

import json
import logging
from calendar import monthrange
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from io import BytesIO
from math import ceil, floor
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from src.config_util import load_default_camera_region
from src.database import Database, initialize_database_schema
from src.enums import AbnormalHandlingStatus, EventType
from src.logging_config import RuntimeLogFormatter
from src.repo.cycle_record_repo import CycleRecord, FrequencyRevision, get_local_finish_date
from src.service.cycle_record_service import prepare_reviewed_items
from src.service.machine_service import MachineService


ASSET_DIRECTORY = Path(__file__).resolve().with_name("demo_assets")
MACHINE_NAMES = ("一号成型机", "二号精整机", "三号检验机", "备用试制机", "退役样机")
BELT_MARK = "2449787VEGAX6EPJ1152"
BELT_CODES = ("4226152E", "4226153E", "4226154E", "4226155E", "4226156E")
METER_IMAGE_PATH = "frequency/frequency.jpg"
EDIT_BACKUPS = {"review-frequency": "4299991E", "review-text": "4299992E", "edited": "4299993E"}
REVIEW_REASONS = {
    "missing-code": "缺少 8位", "orientation": "无法确定文字方向", "screening": "初筛无合格图片",
    "missing-frequency": "缺少频率", "review-frequency": "缺少频率", "review-text": "缺少频率",
}


def read_belt_images(directory: Path, configuration: Path) -> list[bytes]:
    """读取随仓实拍帧或按配置裁切外部原图。

    Args:
        directory: 随仓素材或外部图片目录。
        configuration: 含皮带相机默认 ROI 的配置目录。

    Returns:
        按文件名顺序排列的 ROI 灰度 JPEG 字节。
    """
    x, y, width, height = load_default_camera_region(configuration)
    images = []
    for path in sorted(directory.iterdir()):
        if not path.is_file() or path.suffix.lower() not in {".jpg", ".jpeg", ".bmp", ".png"}:
            continue
        if directory == ASSET_DIRECTORY:
            images.append(path.read_bytes())
            continue
        with Image.open(path) as frame:
            if frame.size == (width, height):
                cropped = frame.convert("L")
            elif frame.width >= x + width and frame.height >= y + height:
                cropped = frame.crop((x, y, x + width, y + height)).convert("L")
            else:
                raise ValueError(f"外部图片 {path.name} 的尺寸 {frame.size} 无法覆盖配置 ROI。")
            with BytesIO() as encoded:
                cropped.save(encoded, format="JPEG", quality=90)
                images.append(encoded.getvalue())
    if not images:
        raise ValueError(f"素材目录中没有可读的 JPG、BMP 或 PNG 图片：{directory}")
    return images


@lru_cache(maxsize=128)
def render_meter(value: float) -> bytes:
    """将当条周期的实际演示读数绘制成可放大的表屏 JPEG。"""
    image = Image.new("RGB", (640, 320), "#293234")
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((18, 18, 622, 302), radius=18, fill="#b9c4a5", outline="#111c1c", width=5)
    ink = "#26352e"
    draw.text((43, 42), "BELT TENSION  /  FREQUENCY", fill=ink, font=ImageFont.load_default(23))
    draw.line((42, 86, 596, 86), fill="#788773", width=2)
    reading = f"{value:.2f}".rstrip("0").rstrip(".")
    size = min(110, 670 // len(reading))
    draw.text((535, 198), reading, fill=ink, font=ImageFont.load_default(size), anchor="rs")
    draw.text((550, 196), "Hz", fill=ink, font=ImageFont.load_default(29), anchor="ls")
    draw.text((44, 253), "DEMO  /  CAPTURED READING", fill=ink, font=ImageFont.load_default(19))
    with BytesIO() as encoded:
        image.save(encoded, format="JPEG", quality=84)
        return encoded.getvalue()


def plan_cycles(now: datetime) -> list[tuple[datetime, int, str]]:
    """按本地日历安排逐时走势、同期基线和可操作样例。

    Args:
        now: 统一的 UTC 导入时刻。

    Returns:
        按完成时刻排序的 UTC 时间、工位序号和业务场景。
    """
    today = now.astimezone().date()
    midnight = datetime.combine(today, time.min)
    wall = now.astimezone().replace(tzinfo=None)
    month = today.replace(day=1)
    previous_month = (month - timedelta(days=1)).replace(day=1)
    monday = today - timedelta(days=today.weekday())
    samples = []

    # 自然日分别转换为 UTC，跨夏令时及月末仍按当地完成日归档。
    day = min(previous_month, monday - timedelta(weeks=1))
    while day <= today:
        for slot in range(3):
            for shift in range(1 + (day.toordinal() + slot) % 3):
                finish = datetime.combine(day, time(7 + 4 * shift + slot, (day.day * 7 + 11 * slot) % 60))
                if finish <= wall:
                    samples.append((finish.astimezone(timezone.utc), slot, "normal"))
        day += timedelta(days=1)

    # 今日和昨日提供完整逐时轮廓，在零点也为三台机保留可比的同期锚点。
    prior_day = min(today.day, monthrange(previous_month.year, previous_month.month)[1])
    reference_days = (today - timedelta(days=1), today - timedelta(weeks=1), previous_month.replace(day=prior_day))
    for slot in range(3):
        lag = timedelta(minutes=1 + slot * 2)
        samples.append((max(midnight.astimezone(timezone.utc), now - lag), slot, "normal"))
        for day in reference_days:
            same_progress = datetime.combine(day, wall.time())
            finish = max(datetime.combine(day, time.min), same_progress - lag)
            samples.append((finish.astimezone(timezone.utc), slot, "normal"))
        for offset in (0, 1):
            for hour in range(6, 22):
                for run in range((hour + slot * 2 + offset) % 4):
                    finish = datetime.combine(today - timedelta(days=offset), time(hour, 4 + 11 * run + slot))
                    if finish <= wall:
                        samples.append((finish.astimezone(timezone.utc), slot, "normal"))
        samples.append((now - timedelta(minutes=28 + slot * 5), slot, "normal"))

    # 最近一页同时有待复核、已复核和事后修订记录；旧机保留采集时名称。
    for index, case in enumerate((*REVIEW_REASONS, "edited")):
        finish = max(midnight.astimezone(timezone.utc), now - timedelta(minutes=3 + index * 4))
        samples.append((finish, index % 3, case))
    samples.extend([
        (now - timedelta(days=2), 3, "normal"),
        (now - timedelta(days=6), 4, "normal"),
        (datetime.combine(previous_month, time(1)).astimezone(timezone.utc), 3, "missing-photos"),
    ])
    return sorted(samples)


def write_cycle_images(directory: Path, images: list[bytes], index: int, count: int, reading: float) -> list[str]:
    """轮换使用实拍帧，并在独立的 frequency 子目录保存此次读数。"""
    directory.mkdir(parents=True)
    names = []
    for number in range(count):
        name = f"frame-{number + 1:02d}.jpg"
        (directory / name).write_bytes(images[(2 * index + number) % len(images)])
        names.append(name)
    screen = directory / METER_IMAGE_PATH
    screen.parent.mkdir()
    screen.write_bytes(render_meter(reading))
    return names


def write_cycles(database: Database, configuration: Path, evidence_stage: Path, evidence_root: Path,
                 images: list[bytes], now: datetime) -> tuple[int, dict[str, str]]:
    """写入 v3 月库与证据，建立可直接操作的检索和复核样例。

    Args:
        database: 暂存主库与月库。
        configuration: 用于单机参数校验的正式配置目录。
        evidence_stage, evidence_root: 写图的暂存根、记录中保存的最终证据根。
        images: 已编码的 ROI 皮带 JPG。
        now: 统一的 UTC 导入时刻。

    Returns:
        检测条数和各特殊场景对应的历史周期编号。
    """
    limits = database.config.get_frequency_range()
    low, high = ceil(Decimal(str(limits[0])) * 100), floor(Decimal(str(limits[1])) * 100)
    if low > high:
        raise ValueError("配置频率范围内没有可进行人工复核的两位小数读数。")
    base = max(low, min(4450, high - 750))
    span = min(750, high - base) + 1
    initialize_database_schema(database.config.database_path)
    machines = MachineService(database.machine_repo, configuration)
    machine_ids = [
        machines.create_machine(name, f"DEMO-CAM-{slot + 1}", f"DEMO-FREQ-{slot + 1}", slot < 3,
                                "离线演示机台", di_channel=slot, capture_fps=80 + slot * 10)["machine_id"]
        for slot, name in enumerate(MACHINE_NAMES)
    ]
    samples = plan_cycles(now)
    examples = {}
    for index, (finish, slot, case) in enumerate(samples):
        cycle_id = f"DEMO-{finish.astimezone():%Y%m%d}-{index + 1:04d}"
        machine_id = str(machine_ids[slot])
        finish_iso = finish.astimezone(timezone.utc).isoformat()
        relative = Path(get_local_finish_date(finish_iso).strftime("%Y/%m/%d")) / machine_id / cycle_id
        directory = evidence_stage / relative
        value = (base + (37 * (index % 23) + 47 * slot) % span) / 100
        # 正式 8 位编号有六条时才会产生备用编号。人工改字样例包含一条误读的原值。
        codes = BELT_CODES[index % 3:index % 3 + 3]
        backups = ("2449787VEGAX6EPJ115Z",)
        if case in EDIT_BACKUPS or (case == "normal" and index % 3 == 0):
            last_code = "4226159E" if case in {"review-text", "edited"} else "4226157E"
            codes = (*BELT_CODES, last_code)
            backups += (EDIT_BACKUPS.get(case, "4226158E"),)
        lines = (BELT_MARK, *codes, "001", "14")
        if case == "missing-code":
            lines = (BELT_MARK, "001", "14")
        elif case in {"orientation", "screening"}:
            lines = backups = ()

        # 待复核保留多帧供勾选；已复核只写实际选留的证据。表屏与皮带图分别归档。
        frequency = None if REVIEW_REASONS.get(case) == "缺少频率" else value
        names = []
        screen = None
        if case != "missing-photos":
            count = 4 if case in REVIEW_REASONS and case not in EDIT_BACKUPS else 2
            names = write_cycle_images(directory, images, index, count, value)
            screen = METER_IMAGE_PATH
        readings = () if frequency is None else (
            {"cycle_id": cycle_id, "frequency_meter_serial": f"DEMO-FREQ-{slot + 1}", "value_hz": frequency},
        )
        record = CycleRecord(
            machine_id=machine_id, cycle_id=cycle_id, machine_name=MACHINE_NAMES[slot],
            start_time=(finish - timedelta(seconds=4)).isoformat(), finish_time=finish_iso,
            recognized_lines=lines, backup_lines=backups, final_frequency_hz=frequency,
            measurement_frequencies=readings, evidence_directory=evidence_root / relative, frequency_image_path=screen,
            needs_review=case in REVIEW_REASONS, review_reason=REVIEW_REASONS.get(case),
        )
        database.write_cycle_record(record)

        # 通过复核和事后编辑仓储维护原值、留存清单与备用字索引。
        if case in EDIT_BACKUPS:
            reviewed = None
            if case != "review-frequency":
                items = [
                    {"category": "long", "text": BELT_MARK},
                    *({"category": "8", "text": code} for code in BELT_CODES),
                    {"category": "3", "text": "001"}, {"category": "2", "text": "14"},
                ]
                reviewed = json.dumps(prepare_reviewed_items(items), ensure_ascii=False)
            repo = database.cycle_record_repo
            if case == "edited":
                repo.update_record(cycle_id, reviewed_lines=reviewed)
            else:
                revision = FrequencyRevision(value) if frequency is None else None
                reviewed_at = min(now, finish + timedelta(minutes=2)).isoformat()
                repo.complete_review(cycle_id, reviewed_at, reviewed, json.dumps(names), revision)
                repo.update_evidence_cleanup_status(cycle_id, False, 0)
        if case != "normal":
            examples[case] = cycle_id

    machines.delete_machine(machine_ids[4])
    return len(samples), examples


def write_events(database: Database, now: datetime) -> tuple[int, dict[Path, list[bytes]]]:
    """生成异常事件及正式格式的摘要和详细日志。

    Args:
        database: 暂存主库。
        now: 统一的 UTC 导入时刻。

    Returns:
        实际保存的异常数及各相对日志路径下的 UTF-8 日志行。
    """
    stations = database.machine_repo.list_overview_machines()
    capture_machine = str(stations[2]["machine_id"])
    ocr_machine = str(stations[1]["machine_id"])
    capture_time = now - timedelta(minutes=13)
    ocr_time = now - timedelta(minutes=7)

    # 每次 IO 中断独立留档。失败周期单独编号，仅写入异常和日志。
    events = [
        (now - timedelta(days=3), ocr_machine, None, EventType.CAPTURE_FAILED,
         "海康相机连接中断", "连接已恢复", True),
        (now - timedelta(days=1), "", None, EventType.IO_INTERRUPTED, "Modbus IO 断线", "串口读取超时", False),
        (now - timedelta(minutes=19), "", None, EventType.IO_INTERRUPTED, "Modbus IO 断线", "串口重连未完成", False),
        (now, "", None, EventType.IO_INTERRUPTED, "Modbus IO 断线", "等待 IO 恢复后重新建立基线", False),
        (capture_time, capture_machine, f"DEMO-CAPTURE-{capture_time:%Y%m%d%H%M%S}",
         EventType.CAPTURE_FAILED, "相机采集失败", "海康采集在本轮取流时中断", False),
        (ocr_time, ocr_machine, f"DEMO-OCR-{ocr_time:%Y%m%d%H%M%S}",
         EventType.OCR_TIMEOUT, "OCR 识别超时", "本轮识别在等待期限内未完成", True),
    ]
    logs = defaultdict(list)
    event_ids = set()
    repo = database.abnormal_event_repo
    for order, event in enumerate(sorted(events, key=lambda event: event[0])):
        when, machine, cycle, kind, reason, detail, handled = event
        stamp = when.timestamp()
        event_id = repo.insert(stamp, machine, cycle, reason, event_type=kind, event_id=f"DEMO-E{order}", detail=detail)
        event_ids.add(event_id)
        if handled:
            repo.set_handling_status(event_id, AbnormalHandlingStatus.HANDLED, min(now.timestamp(), stamp + 60))
        record = logging.LogRecord("beltvision.demo", logging.WARNING, __file__, 0,
                                   f"[BeltVision 演示] abnormal_event_id={event_id} {reason}，{detail}", (), None)
        record.created = stamp
        record.abnormal_event_id = event_id
        record.machine_id = machine or None
        record.cycle_id = cycle
        filename = when.astimezone().date().isoformat() + ".log"
        for detailed, path in ((True, Path("debug", filename)), (False, Path(filename))):
            logs[path].append((RuntimeLogFormatter(detailed).format(record) + "\n").encode("utf-8"))
    return len(event_ids), logs
