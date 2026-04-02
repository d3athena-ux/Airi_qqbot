import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional, Tuple
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger

from nonebot import get_bot, get_driver, logger, on_message
from nonebot.adapters.onebot.v11 import (
    Bot,
    GroupMessageEvent,
    Message,
    MessageEvent,
    MessageSegment,
    PrivateMessageEvent,
)
from nonebot.rule import Rule

# =========================================================
# ▼▼▼ Reminder 插件（APScheduler + SQLite 持久化版）▼▼▼
# =========================================================

CN_TZ = ZoneInfo("Asia/Shanghai")

MAX_SECONDS = 7 * 24 * 60 * 60
MIN_SECONDS = 1
DEFAULT_SNOOZE_SECONDS = 30 * 60
COOLDOWN_SECONDS = 60
LAST_TRIGGERED_EXPIRE_SECONDS = 7 * 24 * 60 * 60

BASE_DIR = os.path.dirname(__file__)
DB_PATH = os.path.join(BASE_DIR, "reminder.sqlite3")

scheduler = AsyncIOScheduler(timezone=CN_TZ)
_scheduler_started = False

_CN_NUM = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}


@dataclass
class ReminderData:
    id: int
    chat_type: str
    group_id: Optional[int]
    target_qq: int
    requester_qq: int
    source_message_id: int
    remind_text: str
    trigger_at_ts: int
    status: str


# =========================================================
# ▼▼▼ 数据库 ▼▼▼
# =========================================================

def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_conn()
    cur = conn.cursor()

    cur.execute("""
    CREATE TABLE IF NOT EXISTS reminders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_type TEXT NOT NULL,
        group_id INTEGER,
        target_qq INTEGER NOT NULL,
        requester_qq INTEGER NOT NULL,
        source_message_id INTEGER NOT NULL,
        remind_text TEXT NOT NULL,
        trigger_at_ts INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at_ts INTEGER NOT NULL
    )
    """)

    cur.execute("""
    CREATE INDEX IF NOT EXISTS idx_reminders_status_trigger
    ON reminders(status, trigger_at_ts)
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS remind_cooldowns (
        target_qq INTEGER PRIMARY KEY,
        cooldown_until_ts INTEGER NOT NULL
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS last_triggered (
        chat_key TEXT NOT NULL,
        target_qq INTEGER NOT NULL,
        requester_qq INTEGER NOT NULL,
        remind_text TEXT NOT NULL,
        source_message_id INTEGER NOT NULL,
        triggered_at_ts INTEGER NOT NULL,
        PRIMARY KEY (chat_key, target_qq)
    )
    """)

    cur.execute("""
    CREATE INDEX IF NOT EXISTS idx_last_triggered_time
    ON last_triggered(triggered_at_ts)
    """)

    conn.commit()

    # 老版本表结构兼容迁移
    try:
        cur.execute("PRAGMA table_info(last_triggered)")
        cols = [row["name"] for row in cur.fetchall()]
        needs_migrate = "target_qq" not in cols or "requester_qq" not in cols
        if needs_migrate:
            raise RuntimeError("need migrate")
    except Exception:
        cur.execute("ALTER TABLE last_triggered RENAME TO last_triggered_old")
        cur.execute("""
        CREATE TABLE IF NOT EXISTS last_triggered (
            chat_key TEXT NOT NULL,
            target_qq INTEGER NOT NULL,
            requester_qq INTEGER NOT NULL,
            remind_text TEXT NOT NULL,
            source_message_id INTEGER NOT NULL,
            triggered_at_ts INTEGER NOT NULL,
            PRIMARY KEY (chat_key, target_qq)
        )
        """)
        try:
            cur.execute("""
            INSERT OR REPLACE INTO last_triggered (
                chat_key, target_qq, requester_qq, remind_text, source_message_id, triggered_at_ts
            )
            SELECT chat_key, target_qq, requester_qq, remind_text, source_message_id, triggered_at_ts
            FROM last_triggered_old
            """)
        except Exception:
            pass
        cur.execute("DROP TABLE IF EXISTS last_triggered_old")
        conn.commit()

    cleanup_expired_last_triggered(conn)
    conn.commit()
    conn.close()


def cleanup_expired_last_triggered(conn: Optional[sqlite3.Connection] = None):
    own_conn = False
    if conn is None:
        conn = get_conn()
        own_conn = True

    cutoff_ts = now_ts() - LAST_TRIGGERED_EXPIRE_SECONDS
    cur = conn.cursor()
    cur.execute(
        "DELETE FROM last_triggered WHERE triggered_at_ts < ?",
        (cutoff_ts,),
    )

    if own_conn:
        conn.commit()
        conn.close()


def insert_reminder(
    chat_type: str,
    group_id: Optional[int],
    target_qq: int,
    requester_qq: int,
    source_message_id: int,
    remind_text: str,
    trigger_at_ts: int,
) -> int:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO reminders (
            chat_type, group_id, target_qq, requester_qq,
            source_message_id, remind_text, trigger_at_ts, status, created_at_ts
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
        """,
        (
            chat_type,
            group_id,
            target_qq,
            requester_qq,
            source_message_id,
            remind_text,
            trigger_at_ts,
            int(datetime.now(CN_TZ).timestamp()),
        ),
    )
    reminder_id = cur.lastrowid
    conn.commit()
    conn.close()
    return reminder_id


def get_reminder(reminder_id: int) -> Optional[ReminderData]:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,))
    row = cur.fetchone()
    conn.close()

    if not row:
        return None

    return ReminderData(
        id=row["id"],
        chat_type=row["chat_type"],
        group_id=row["group_id"],
        target_qq=row["target_qq"],
        requester_qq=row["requester_qq"],
        source_message_id=row["source_message_id"],
        remind_text=row["remind_text"],
        trigger_at_ts=row["trigger_at_ts"],
        status=row["status"],
    )


def mark_reminder_done(reminder_id: int):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("UPDATE reminders SET status = 'done' WHERE id = ?", (reminder_id,))
    conn.commit()
    conn.close()


def mark_reminder_expired(reminder_id: int):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("UPDATE reminders SET status = 'expired' WHERE id = ?", (reminder_id,))
    conn.commit()
    conn.close()


def get_pending_reminders():
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "SELECT * FROM reminders WHERE status = 'pending' ORDER BY trigger_at_ts ASC"
    )
    rows = cur.fetchall()
    conn.close()

    result = []
    for row in rows:
        result.append(
            ReminderData(
                id=row["id"],
                chat_type=row["chat_type"],
                group_id=row["group_id"],
                target_qq=row["target_qq"],
                requester_qq=row["requester_qq"],
                source_message_id=row["source_message_id"],
                remind_text=row["remind_text"],
                trigger_at_ts=row["trigger_at_ts"],
                status=row["status"],
            )
        )
    return result


def set_cooldown(target_qq: int, cooldown_until_ts: int):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO remind_cooldowns (target_qq, cooldown_until_ts)
        VALUES (?, ?)
        ON CONFLICT(target_qq) DO UPDATE SET cooldown_until_ts = excluded.cooldown_until_ts
        """,
        (target_qq, cooldown_until_ts),
    )
    conn.commit()
    conn.close()


def get_cooldown_until(target_qq: int) -> Optional[int]:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "SELECT cooldown_until_ts FROM remind_cooldowns WHERE target_qq = ?",
        (target_qq,),
    )
    row = cur.fetchone()
    conn.close()
    return row["cooldown_until_ts"] if row else None


def save_last_triggered(
    chat_key: str,
    target_qq: int,
    requester_qq: int,
    remind_text: str,
    source_message_id: int,
    triggered_at_ts: int,
):
    conn = get_conn()
    cur = conn.cursor()
    cleanup_expired_last_triggered(conn)
    cur.execute(
        """
        INSERT INTO last_triggered (
            chat_key, target_qq, requester_qq, remind_text, source_message_id, triggered_at_ts
        ) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(chat_key, target_qq) DO UPDATE SET
            requester_qq = excluded.requester_qq,
            remind_text = excluded.remind_text,
            source_message_id = excluded.source_message_id,
            triggered_at_ts = excluded.triggered_at_ts
        """,
        (chat_key, target_qq, requester_qq, remind_text, source_message_id, triggered_at_ts),
    )
    conn.commit()
    conn.close()


def get_last_triggered(chat_key: str, target_qq: int):
    conn = get_conn()
    cur = conn.cursor()
    cleanup_expired_last_triggered(conn)
    cur.execute(
        """
        SELECT * FROM last_triggered
        WHERE chat_key = ? AND target_qq = ?
        """,
        (chat_key, target_qq),
    )
    row = cur.fetchone()
    conn.commit()
    conn.close()
    return row


def delete_last_triggered(chat_key: str, target_qq: int):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """
        DELETE FROM last_triggered
        WHERE chat_key = ? AND target_qq = ?
        """,
        (chat_key, target_qq),
    )
    conn.commit()
    conn.close()


# =========================================================
# ▼▼▼ 基础工具 ▼▼▼
# =========================================================

def now_cn() -> datetime:
    return datetime.now(CN_TZ)


def now_ts() -> int:
    return int(now_cn().timestamp())


def ts_to_dt(ts: int) -> datetime:
    return datetime.fromtimestamp(ts, CN_TZ)


def format_dt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def normalize_simple_text(text: str) -> str:
    return re.sub(r"[，,。.!！?？~～\s]+", "", text)


def chat_key_from_event(event: MessageEvent) -> str:
    if isinstance(event, GroupMessageEvent):
        return f"group:{event.group_id}"
    return f"private:{event.user_id}"


def chinese_to_int(text: str) -> int:
    text = text.strip()
    if not text:
        raise ValueError("空数字")

    if text.isdigit():
        return int(text)

    text = text.replace("兩", "二").replace("两", "二").replace("〇", "零")

    if text in _CN_NUM:
        return _CN_NUM[text]

    if "十" in text:
        left, _, right = text.partition("十")
        tens = 1 if left == "" else chinese_to_int(left)
        ones = 0 if right == "" else chinese_to_int(right)
        return tens * 10 + ones

    if all(ch in _CN_NUM for ch in text):
        return int("".join(str(_CN_NUM[ch]) for ch in text))

    raise ValueError(f"无法识别数字：{text}")


def parse_duration_to_seconds(num_text: str, unit_text: str) -> int:
    num = chinese_to_int(num_text)
    unit = unit_text.lower()

    if unit in {"s", "sec", "secs", "second", "seconds", "秒"}:
        return num
    if unit in {"m", "min", "mins", "minute", "minutes", "分钟", "分"}:
        return num * 60
    if unit in {"h", "hr", "hrs", "hour", "hours", "小时"}:
        return num * 60 * 60
    if unit in {"d", "day", "days", "天"}:
        return num * 24 * 60 * 60

    raise ValueError(f"不支持的时间单位：{unit_text}")


def apply_ampm(hour: int, ampm: Optional[str]) -> int:
    if ampm is None:
        if 0 <= hour <= 23:
            return hour
        raise ValueError("24小时制的小时数必须在 0~23 之间")

    if ampm in {"早上", "上午"}:
        if 1 <= hour <= 12:
            return 0 if hour == 12 else hour
        raise ValueError("上午时间不合法")

    if ampm == "凌晨":
        if 0 <= hour <= 12:
            return 0 if hour == 12 else hour
        raise ValueError("凌晨时间不合法")

    if ampm == "中午":
        if 1 <= hour <= 12:
            return 12 if hour == 12 else hour + 12
        raise ValueError("中午时间不合法")

    if ampm in {"下午", "晚上"}:
        if 1 <= hour <= 12:
            return 12 if hour == 12 else hour + 12
        raise ValueError("下午/晚上时间不合法")

    raise ValueError("无法识别时间前缀")


def parse_day_offset(text: str) -> int:
    if text == "明天":
        return 1
    if text == "后天":
        return 2
    if text.endswith("天后"):
        return chinese_to_int(text[:-2])
    raise ValueError("无法识别天数偏移")


def validate_seconds(seconds: float):
    if seconds < MIN_SECONDS:
        raise ValueError("最短只能设置 1 秒后提醒")
    if seconds > MAX_SECONDS:
        raise ValueError("最长只能设置到 7 天内，防止溢出报错")


def check_target_cooldown(target_qq: int) -> Optional[int]:
    cooldown_until = get_cooldown_until(target_qq)
    if cooldown_until is None:
        return None
    remain = cooldown_until - now_ts()
    return remain if remain > 0 else None


# =========================================================
# ▼▼▼ 昵称解析 ▼▼▼
# =========================================================

async def resolve_target_name(
    bot: Bot,
    chat_type: str,
    group_id: Optional[int],
    user_id: int,
) -> str:
    if chat_type == "group" and group_id:
        try:
            info = await bot.get_group_member_info(
                group_id=group_id,
                user_id=user_id,
                no_cache=True,
            )
            return info.get("card") or info.get("nickname") or str(user_id)
        except Exception as e:
            logger.warning(
                f"[reminder] 获取群成员昵称失败: group={group_id}, user={user_id}, err={e}"
            )
            return str(user_id)

    try:
        info = await bot.get_stranger_info(user_id=user_id, no_cache=True)
        return info.get("nickname") or str(user_id)
    except Exception:
        return str(user_id)


# =========================================================
# ▼▼▼ 时间解析 ▼▼▼
# =========================================================

def parse_relative_command(content: str) -> Optional[Tuple[datetime, str]]:
    patterns = [
        re.compile(
            r"^\s*(?P<num>\d+|[零〇一二两三四五六七八九十]+)\s*"
            r"(?P<unit>[A-Za-z]+|秒|分钟|分|小时|天)\s*(?:后|之后)\s*提醒我\s*(?P<action>.+?)\s*$",
            re.IGNORECASE | re.DOTALL,
        ),
        re.compile(
            r"^\s*(?P<num>\d+|[零〇一二两三四五六七八九十]+)\s*"
            r"(?P<unit>[A-Za-z]+|秒|分钟|分|小时|天)\s*(?:后|之后)\s*(?P<action>.+?)\s*$",
            re.IGNORECASE | re.DOTALL,
        ),
    ]

    for pattern in patterns:
        m = pattern.match(content)
        if not m:
            continue

        seconds = parse_duration_to_seconds(m.group("num"), m.group("unit"))
        validate_seconds(seconds)

        action = m.group("action").strip()
        if not action:
            raise ValueError("提醒内容不能为空")

        trigger_at = now_cn() + timedelta(seconds=seconds)
        return trigger_at, action

    return None


def parse_absolute_command(content: str) -> Optional[Tuple[datetime, str]]:
    src = content.strip()
    if not src:
        return None

    day_offset = 0
    day_match = re.match(
        r"^(明天|后天|(?:\d+|[零〇一二两三四五六七八九十]+)天后)\s*",
        src,
    )
    if day_match:
        day_offset = parse_day_offset(day_match.group(1))
        src = src[day_match.end():].lstrip()

    ampm = None
    ampm_match = re.match(r"^(凌晨|早上|上午|中午|下午|晚上)\s*", src)
    if ampm_match:
        ampm = ampm_match.group(1)
        src = src[ampm_match.end():].lstrip()

    hour = None
    minute = None
    rest = ""

    colon_match = re.match(
        r"^(?P<hour>\d{1,2}|[零〇一二两三四五六七八九十]{1,3})\s*[:：]\s*(?P<minute>\d{1,2})\s*(?P<rest>.*)$",
        src,
        re.DOTALL,
    )
    if colon_match:
        hour = chinese_to_int(colon_match.group("hour"))
        minute = int(colon_match.group("minute"))
        rest = colon_match.group("rest").strip()
    else:
        half_match = re.match(
            r"^(?P<hour>\d{1,2}|[零〇一二两三四五六七八九十]{1,3})\s*点\s*半\s*(?P<rest>.*)$",
            src,
            re.DOTALL,
        )
        if half_match:
            hour = chinese_to_int(half_match.group("hour"))
            minute = 30
            rest = half_match.group("rest").strip()
        else:
            dot_match = re.match(
                r"^(?P<hour>\d{1,2}|[零〇一二两三四五六七八九十]{1,3})\s*点"
                r"(?:\s*(?P<minute>\d{1,2}|[零〇一二两三四五六七八九十]{1,3})\s*分?)?"
                r"\s*(?P<rest>.*)$",
                src,
                re.DOTALL,
            )
            if dot_match:
                hour = chinese_to_int(dot_match.group("hour"))
                minute = (
                    chinese_to_int(dot_match.group("minute"))
                    if dot_match.group("minute")
                    else 0
                )
                rest = dot_match.group("rest").strip()
            else:
                return None

    if minute is None:
        minute = 0

    if not (0 <= minute <= 59):
        raise ValueError("分钟必须在 0~59 之间")

    hour = apply_ampm(hour, ampm)

    if rest == "":
        raise ValueError("提醒内容不能为空")

    now = now_cn()
    trigger_at = now.replace(
        hour=hour,
        minute=minute,
        second=0,
        microsecond=0,
    ) + timedelta(days=day_offset)

    if day_offset == 0 and trigger_at <= now:
        raise ValueError("这个时间今天已经过了，默认按当天算，换个更晚的时间或写明天/后天/几天后吧")

    validate_seconds((trigger_at - now).total_seconds())
    return trigger_at, rest


def parse_reminder_content(content: str) -> Tuple[datetime, str]:
    rel = parse_relative_command(content)
    if rel:
        return rel

    abs_ = parse_absolute_command(content)
    if abs_:
        return abs_

    raise ValueError("时间格式没看懂。示例：10min后喝水 / 晚上8点洗澡 / 10秒之后提醒我看这个片子")


def parse_snooze_seconds(text: str) -> Optional[int]:
    stripped = text.strip().rstrip("。.!！?？~～")
    simple = normalize_simple_text(stripped)

    if simple in {"再提醒我一下", "再提醒我下"}:
        return DEFAULT_SNOOZE_SECONDS

    m = re.match(
        r"^\s*(?P<num>\d+|[零〇一二两三四五六七八九十]+)\s*"
        r"(?P<unit>[A-Za-z]+|秒|分钟|分|小时|天)\s*(?:后|之后)(?:再)?提醒我(?:一下|下)?\s*$",
        stripped,
        re.IGNORECASE,
    )
    if not m:
        return None

    seconds = parse_duration_to_seconds(m.group("num"), m.group("unit"))
    validate_seconds(seconds)
    return seconds


# =========================================================
# ▼▼▼ 调度 ▼▼▼
# =========================================================

async def run_reminder_job(reminder_id: int):
    data = get_reminder(reminder_id)
    if not data or data.status != "pending":
        return

    if ts_to_dt(data.trigger_at_ts) > now_cn():
        return

    try:
        bot = get_bot()
    except Exception as e:
        logger.warning(f"[reminder] 获取 bot 失败：{e}")
        return

    display_name = await resolve_target_name(
        bot=bot,
        chat_type=data.chat_type,
        group_id=data.group_id,
        user_id=data.target_qq,
    )

    msg = Message()
    msg += MessageSegment.reply(data.source_message_id)
    msg += MessageSegment.text("喂！")

    if data.chat_type == "group":
        msg += MessageSegment.at(data.target_qq)
    else:
        msg += MessageSegment.text(f"@{display_name}")

    msg += MessageSegment.text(
        f"，小爱莉提醒你要去{data.remind_text}啦！😋\n"
        f'发送“再提醒我一下”半个小时之后我再来叫你呦，或者你来指定时间也可以！'
    )

    try:
        if data.chat_type == "group":
            await bot.send_group_msg(group_id=data.group_id, message=msg)
        else:
            await bot.send_private_msg(user_id=data.target_qq, message=msg)
    except Exception as e:
        logger.exception(f"[reminder] 发送提醒失败：{e}")
        return

    mark_reminder_done(data.id)
    set_cooldown(data.target_qq, now_ts() + COOLDOWN_SECONDS)

    chat_key = (
        f"group:{data.group_id}"
        if data.chat_type == "group"
        else f"private:{data.target_qq}"
    )
    save_last_triggered(
        chat_key=chat_key,
        target_qq=data.target_qq,
        requester_qq=data.requester_qq,
        remind_text=data.remind_text,
        source_message_id=data.source_message_id,
        triggered_at_ts=now_ts(),
    )


def schedule_reminder(reminder_id: int, trigger_at: datetime):
    scheduler.add_job(
        run_reminder_job,
        trigger=DateTrigger(run_date=trigger_at, timezone=CN_TZ),
        args=[reminder_id],
        id=f"reminder_{reminder_id}",
        replace_existing=True,
        misfire_grace_time=7 * 24 * 60 * 60,
        coalesce=True,
    )


def restore_pending_reminders():
    current = now_cn()
    current_ts = now_ts()

    for item in get_pending_reminders():
        # 超过 7 天就不补发，直接标记过期
        if current_ts - item.trigger_at_ts > LAST_TRIGGERED_EXPIRE_SECONDS:
            mark_reminder_expired(item.id)
            continue

        trigger_at = ts_to_dt(item.trigger_at_ts)
        if trigger_at <= current:
            schedule_reminder(item.id, current + timedelta(seconds=1))
        else:
            schedule_reminder(item.id, trigger_at)


def ensure_scheduler_started():
    global _scheduler_started
    if _scheduler_started:
        return

    init_db()

    if not scheduler.running:
        scheduler.start()

    restore_pending_reminders()
    _scheduler_started = True
    logger.info("[reminder] APScheduler + SQLite reminder 已启动")


driver = get_driver()


@driver.on_startup
async def _startup_reminder_scheduler():
    ensure_scheduler_started()


# =========================================================
# ▼▼▼ 指令识别 ▼▼▼
# =========================================================

async def reminder_rule(event: MessageEvent) -> bool:
    plain = event.get_plaintext().strip()
    simple = normalize_simple_text(plain)

    if plain.startswith("提醒"):
        return True

    if simple in {"再提醒我一下", "再提醒我下"}:
        return True

    if re.match(
        r"^(?:\d+|[零〇一二两三四五六七八九十]+)"
        r"(?:[A-Za-z]+|秒|分钟|分|小时|天)(?:后|之后)提醒我(?:一下|下)?.*$",
        simple,
        re.IGNORECASE,
    ):
        return True

    return False


reminder_matcher = on_message(rule=Rule(reminder_rule), priority=1, block=True)


def extract_target_and_content(
    event: MessageEvent,
    bot_self_id: int,
) -> Optional[Tuple[int, str]]:
    segs = list(event.get_message())
    plain = event.get_plaintext().strip()

    if plain.startswith("提醒我"):
        return event.user_id, plain[len("提醒我"):].strip()

    if parse_relative_command(plain) is not None:
        return event.user_id, plain

    if isinstance(event, GroupMessageEvent):
        has_remind_text = any(
            seg.type == "text" and "提醒" in seg.data.get("text", "")
            for seg in segs
        )

        if has_remind_text:
            target_idx = None
            target_qq = None

            for idx, seg in enumerate(segs):
                if seg.type != "at":
                    continue
                qq = int(seg.data.get("qq"))
                if str(qq) == str(bot_self_id):
                    continue
                target_idx = idx
                target_qq = qq
                break

            if target_idx is not None and target_qq is not None:
                trailing_text = "".join(
                    seg.data.get("text", "")
                    for seg in segs[target_idx + 1:]
                    if seg.type == "text"
                ).strip()
                if trailing_text:
                    return target_qq, trailing_text

    m = re.match(r"^提醒\s*@?(\d+)\s+(.+)$", plain, re.DOTALL)
    if m:
        return int(m.group(1)), m.group(2).strip()

    return None


# =========================================================
# ▼▼▼ 创建提醒 ▼▼▼
# =========================================================

def create_reminder_record(
    event: MessageEvent,
    target_qq: int,
    trigger_at: datetime,
    remind_text: str,
    source_message_id: int,
) -> int:
    reminder_id = insert_reminder(
        chat_type="group" if isinstance(event, GroupMessageEvent) else "private",
        group_id=event.group_id if isinstance(event, GroupMessageEvent) else None,
        target_qq=target_qq,
        requester_qq=event.user_id,
        source_message_id=source_message_id,
        remind_text=remind_text,
        trigger_at_ts=int(trigger_at.timestamp()),
    )
    schedule_reminder(reminder_id, trigger_at)
    return reminder_id


# =========================================================
# ▼▼▼ 主处理器 ▼▼▼
# =========================================================

@reminder_matcher.handle()
async def _(bot: Bot, event: MessageEvent):
    ensure_scheduler_started()

    plain = event.get_plaintext().strip()

    # 1. 再提醒
    snooze_seconds = parse_snooze_seconds(plain)
    if snooze_seconds is not None:
        chat_key = chat_key_from_event(event)
        last_data = get_last_triggered(chat_key, event.user_id)

        if not last_data:
            await reminder_matcher.finish("现在还没有可以续杯的提醒哦，得先等小爱莉至少提醒过你一次才行～")

        target_qq = int(last_data["target_qq"])
        remind_text = str(last_data["remind_text"])

        if target_qq != event.user_id:
            await reminder_matcher.finish("这个提醒不是发给你的，所以你不能帮别人续上哦～")

        remain = check_target_cooldown(target_qq)
        if remain is not None:
            await reminder_matcher.finish(
                f"这个用户刚被提醒过啦，还在冷却中～请 {remain} 秒后再设置提醒"
            )

        trigger_at = now_cn() + timedelta(seconds=snooze_seconds)
        validate_seconds((trigger_at - now_cn()).total_seconds())

        reminder_id = create_reminder_record(
            event=event,
            target_qq=target_qq,
            trigger_at=trigger_at,
            remind_text=remind_text,
            source_message_id=event.message_id,
        )

        # 关键修复：成功续上后立刻消费掉这次“再提醒”资格
        delete_last_triggered(chat_key, target_qq)

        display_name = await resolve_target_name(
            bot=bot,
            chat_type="group" if isinstance(event, GroupMessageEvent) else "private",
            group_id=event.group_id if isinstance(event, GroupMessageEvent) else None,
            user_id=target_qq,
        )

        await reminder_matcher.finish(
            f"好哦～已经帮你续上啦！\n"
            f"我会在 {format_dt(trigger_at)} 再提醒{display_name}去{remind_text}！"
        )

    # 2. 新提醒
    parsed = extract_target_and_content(event, int(bot.self_id))
    if not parsed:
        await reminder_matcher.finish(
            "格式示例：\n"
            "提醒我10min后喝水\n"
            "提醒我晚上8点洗澡\n"
            "提醒@123456下午8点30上线打歌"
        )

    target_qq, content = parsed

    if isinstance(event, PrivateMessageEvent) and target_qq != event.user_id:
        await reminder_matcher.finish("私聊里只支持提醒自己哦，提醒别人请在群里 @ 对方发送～")

    remain = check_target_cooldown(target_qq)
    if remain is not None:
        await reminder_matcher.finish(
            f"这个用户刚被提醒过啦，还在冷却中～请 {remain} 秒后再设置提醒"
        )

    try:
        trigger_at, action = parse_reminder_content(content)
    except ValueError as e:
        await reminder_matcher.finish(f"这个提醒我没看懂：{e}")

    reminder_id = create_reminder_record(
        event=event,
        target_qq=target_qq,
        trigger_at=trigger_at,
        remind_text=action,
        source_message_id=event.message_id,
    )

    display_name = await resolve_target_name(
        bot=bot,
        chat_type="group" if isinstance(event, GroupMessageEvent) else "private",
        group_id=event.group_id if isinstance(event, GroupMessageEvent) else None,
        user_id=target_qq,
    )

    await reminder_matcher.finish(
        f"记住啦～\n"
        f"我会在 {format_dt(trigger_at)}提醒 {display_name} 去{action}！"
    )
