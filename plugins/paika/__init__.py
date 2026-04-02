from nonebot import on_message, get_driver, logger
from nonebot.adapters.onebot.v11 import GroupMessageEvent
from nonebot.rule import Rule
from nonebot.plugin import PluginMetadata
from nonebot.params import EventPlainText
from nonebot.exception import FinishedException

from nonebot_plugin_apscheduler import scheduler

from pathlib import Path
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo
import json
import re
from typing import Dict, Any, Optional

__plugin_meta__ = PluginMetadata(
    name="paika",
    description="机厅排卡功能",
    usage=(
        "查询：j / hbj / hfj / tkj / jcj / 61j / 51j\n"
        "增加：tk+1 / tkmai+2 / tkchu+3 / hb10 / tkmai3 / tkchu3 / tkmai3chu3\n"
        "减少：tk-1 / tkmai-1 / tkchu-1"
    ),
)

CN_TZ = ZoneInfo("Asia/Shanghai")
DATA_DIR = Path("data/paika")
DATA_DIR.mkdir(parents=True, exist_ok=True)
DATA_FILE = DATA_DIR / "paika_data.json"

HALLS: Dict[str, Dict[str, Any]] = {
    "hb": {"name": "弘阳宝诺瓦", "has_chu": False},
    "hf": {"name": "弘阳风云再起", "has_chu": False},
    "tk": {"name": "龙湖天空之城", "has_chu": True},
    "61": {"name": "六合第e玩家", "has_chu": False},
    "51": {"name": "天悦城51超级乐园", "has_chu": True},
    "jc": {"name": "金象城潮玩魔都", "has_chu": False},
}

DEFAULT_STATE = {
    code: {
        "mai": 0,
        "chu": 0,
        "updated_by": "暂未更新",
        "updated_at": "09:00",
    }
    for code in HALLS
}


def now_cn() -> datetime:
    return datetime.now(CN_TZ)


def now_hm() -> str:
    return now_cn().strftime("%H:%M")


def is_open_time(dt: Optional[datetime] = None) -> bool:
    dt = dt or now_cn()
    current = dt.time()
    return dtime(10, 0) <= current < dtime(23, 0)


def clamp_0_30(value: int) -> int:
    return max(0, min(30, value))


def get_user_display_name(event: GroupMessageEvent) -> str:
    return (event.sender.card or event.sender.nickname or str(event.user_id)).strip()


def load_data() -> Dict[str, Any]:
    if not DATA_FILE.exists():
        save_data(DEFAULT_STATE.copy())
        return json.loads(json.dumps(DEFAULT_STATE, ensure_ascii=False))
    try:
        return json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning(f"[paika] 读取数据失败，重置默认数据: {e}")
        save_data(DEFAULT_STATE.copy())
        return json.loads(json.dumps(DEFAULT_STATE, ensure_ascii=False))


def save_data(data: Dict[str, Any]) -> None:
    DATA_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def reset_all(updated_by: str = "暂未更新") -> None:
    data = load_data()
    ts = now_hm()
    for code in HALLS:
        data[code]["mai"] = 0
        data[code]["chu"] = 0
        data[code]["updated_by"] = updated_by
        data[code]["updated_at"] = ts
    save_data(data)
    logger.info(f"[paika] 全机厅人数已清零，by={updated_by}, at={ts}")


def ensure_data_integrity() -> None:
    data = load_data()
    changed = False
    for code in HALLS:
        if code not in data:
            data[code] = {
                "mai": 0,
                "chu": 0,
                "updated_by": "暂未更新",
                "updated_at": "09:00",
            }
            changed = True
            continue

        hall = data[code]
        for key, default_value in {
            "mai": 0,
            "chu": 0,
            "updated_by": "暂未更新",
            "updated_at": "09:00",
        }.items():
            if key not in hall:
                hall[key] = default_value
                changed = True

        hall["mai"] = clamp_0_30(int(hall.get("mai", 0)))
        hall["chu"] = clamp_0_30(int(hall.get("chu", 0)))

    if changed:
        save_data(data)


def format_one_hall(code: str, hall_data: Dict[str, Any]) -> str:
    hall_info = HALLS[code]
    hall_name = hall_info["name"]
    mai = int(hall_data.get("mai", 0))
    chu = int(hall_data.get("chu", 0))
    updated_by = hall_data.get("updated_by", "暂未更新")
    updated_at = hall_data.get("updated_at", "09:00")

    if hall_info["has_chu"]:
        middle = f"chu {chu}"
    else:
        middle = "无chu"

    if updated_by == "暂未更新":
        update_text = "暂未更新"
    else:
        update_text = f"由用户{updated_by}于{updated_at}更新"

    return f"{hall_name}({code})：当前mai {mai}；{middle}\n{update_text}"


def reply_all_halls() -> str:
    data = load_data()
    lines = [
        format_one_hall(code, data[code])
        for code in ["hb", "hf", "tk", "61", "51", "jc"]
    ]
    return "\n\n".join(lines)


def reply_single_hall(code: str) -> str:
    data = load_data()
    return format_one_hall(code, data[code])


def update_hall(
    code: str,
    *,
    mai: Optional[int] = None,
    chu: Optional[int] = None,
    add_mai: Optional[int] = None,
    add_chu: Optional[int] = None,
    user_name: str,
) -> str:
    data = load_data()
    hall = data[code]
    has_chu = HALLS[code]["has_chu"]

    current_mai = int(hall.get("mai", 0))
    current_chu = int(hall.get("chu", 0))

    if mai is not None:
        current_mai = clamp_0_30(mai)
    if add_mai is not None:
        current_mai = clamp_0_30(current_mai + add_mai)

    if has_chu:
        if chu is not None:
            current_chu = clamp_0_30(chu)
        if add_chu is not None:
            current_chu = clamp_0_30(current_chu + add_chu)
    else:
        current_chu = 0

    hall["mai"] = current_mai
    hall["chu"] = current_chu
    hall["updated_by"] = user_name
    hall["updated_at"] = now_hm()
    save_data(data)

    return format_one_hall(code, hall)


def parse_update_command(text: str) -> Optional[Dict[str, Any]]:
    """
    支持：
    hb+1
    tk+1
    tkmai+2
    tkchu+3

    hb-1
    tk-2
    tkmai-1
    tkchu-2

    hb10
    tk10 -> 特殊提示
    tkmai3
    tkchu3
    tkmai3chu3
    tkchu3mai3
    """
    text = text.strip().lower()

    hall_match = re.match(r"^(hb|hf|tk|jc|61|51)(.+)$", text)
    if not hall_match:
        return None

    code = hall_match.group(1)
    rest = hall_match.group(2).strip()
    has_chu = HALLS[code]["has_chu"]

    # 1) 默认 +n，加到 mai
    m = re.fullmatch(r"\+([0-9]|[1-2][0-9]|30)", rest)
    if m:
        return {"code": code, "type": "add_mai", "value": int(m.group(1))}

    # 2) 默认 -n，从 mai 减少
    m = re.fullmatch(r"-([0-9]|[1-2][0-9]|30)", rest)
    if m:
        return {"code": code, "type": "sub_mai", "value": int(m.group(1))}

    # 3) mai+N / chu+N
    m = re.fullmatch(r"(mai|chu)\+([0-9]|[1-2][0-9]|30)", rest)
    if m:
        target = m.group(1)
        value = int(m.group(2))
        return {"code": code, "type": f"add_{target}", "value": value}

    # 4) mai-N / chu-N
    m = re.fullmatch(r"(mai|chu)-([0-9]|[1-2][0-9]|30)", rest)
    if m:
        target = m.group(1)
        value = int(m.group(2))
        return {"code": code, "type": f"sub_{target}", "value": value}

    # 5) 纯数字覆写：hb10
    m = re.fullmatch(r"([0-9]|[1-2][0-9]|30)", rest)
    if m:
        value = int(m.group(1))
        if has_chu:
            return {"code": code, "type": "need_split", "value": value}
        return {"code": code, "type": "set_mai", "value": value}

    # 6) mai3 / chu3
    m = re.fullmatch(r"(mai|chu)([0-9]|[1-2][0-9]|30)", rest)
    if m:
        target = m.group(1)
        value = int(m.group(2))
        return {"code": code, "type": f"set_{target}", "value": value}

    # 7) mai3chu3 或 chu3mai3
    m = re.fullmatch(
        r"(mai|chu)([0-9]|[1-2][0-9]|30)(mai|chu)([0-9]|[1-2][0-9]|30)",
        rest,
    )
    if m:
        first_target = m.group(1)
        first_value = int(m.group(2))
        second_target = m.group(3)
        second_value = int(m.group(4))

        if first_target == second_target:
            return None

        payload = {"code": code, "type": "set_both"}
        payload[first_target] = first_value
        payload[second_target] = second_value
        return payload

    return None


async def is_paika_message(event: GroupMessageEvent) -> bool:
    return True


paika = on_message(priority=12, block=False, rule=Rule(is_paika_message))


@paika.handle()
async def _(event: GroupMessageEvent, text: str = EventPlainText()):
    try:
        raw_text = text.strip()
        if not raw_text:
            return

        text_cmd = raw_text.lower()
        user_name = get_user_display_name(event)

        # 查询全部：j
        if text_cmd == "j":
            if not is_open_time():
                await paika.finish("当前不在机厅营业时间内")
            await paika.finish(reply_all_halls())

        # 查询单个：hbj / hfj / tkj / jcj / 61j / 51j
        m = re.fullmatch(r"(hb|hf|tk|jc|61|51)j", text_cmd)
        if m:
            if not is_open_time():
                await paika.finish("当前不在机厅营业时间内")
            code = m.group(1)
            await paika.finish(reply_single_hall(code))

        update_info = parse_update_command(text_cmd)
        if update_info:
            if not is_open_time():
                await paika.finish("当前不在机厅营业时间内")

            code = update_info["code"]
            action_type = update_info["type"]
            has_chu = HALLS[code]["has_chu"]

            if action_type == "need_split":
                await paika.finish(f"{code}有chu，请用{code}mai几{code}chu几的形式引导用户排卡")

            if action_type == "add_mai":
                result = update_hall(
                    code,
                    add_mai=update_info["value"],
                    user_name=user_name,
                )
                await paika.finish(result)

            if action_type == "sub_mai":
                result = update_hall(
                    code,
                    add_mai=-update_info["value"],
                    user_name=user_name,
                )
                await paika.finish(result)

            if action_type == "add_chu":
                if not has_chu:
                    await paika.finish(f"{code}机厅没有chu")
                result = update_hall(
                    code,
                    add_chu=update_info["value"],
                    user_name=user_name,
                )
                await paika.finish(result)

            if action_type == "sub_chu":
                if not has_chu:
                    await paika.finish(f"{code}机厅没有chu")
                result = update_hall(
                    code,
                    add_chu=-update_info["value"],
                    user_name=user_name,
                )
                await paika.finish(result)

            if action_type == "set_mai":
                result = update_hall(
                    code,
                    mai=update_info["value"],
                    user_name=user_name,
                )
                await paika.finish(result)

            if action_type == "set_chu":
                if not has_chu:
                    await paika.finish(f"{code}机厅没有chu")
                result = update_hall(
                    code,
                    chu=update_info["value"],
                    user_name=user_name,
                )
                await paika.finish(result)

            if action_type == "set_both":
                if not has_chu:
                    await paika.finish(f"{code}机厅没有chu")
                result = update_hall(
                    code,
                    mai=update_info["mai"],
                    chu=update_info["chu"],
                    user_name=user_name,
                )
                await paika.finish(result)

    except FinishedException:
        raise
    except Exception as e:
        logger.error(f"[paika] 处理异常: {e}")
        await paika.finish("排卡功能处理失败")


driver = get_driver()


@driver.on_startup
async def _():
    ensure_data_integrity()
    logger.info("[paika] 插件已启动")


@scheduler.scheduled_job(
    trigger="cron",
    hour=9,
    minute=0,
    second=0,
    timezone="Asia/Shanghai",
    id="paika_reset_open",
)
def _reset_at_open():
    reset_all(updated_by="暂未更新")


@scheduler.scheduled_job(
    trigger="cron",
    hour=23,
    minute=0,
    second=0,
    timezone="Asia/Shanghai",
    id="paika_reset_close",
)
def _reset_at_close():
    reset_all(updated_by="暂未更新")
