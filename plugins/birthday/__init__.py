from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import os
import random
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from nonebot import get_bots, get_driver, logger, on_command, require
from nonebot.adapters.onebot.v11 import Bot, Message, MessageEvent, MessageSegment
from nonebot.params import CommandArg
from nonebot.plugin import PluginMetadata

require("nonebot_plugin_apscheduler")
from nonebot_plugin_apscheduler import scheduler

try:
    from PIL import Image, ImageDraw, ImageFilter, ImageFont
except ImportError as e:
    raise RuntimeError("birthday plugin requires pillow. Please install: pip install pillow") from e

try:
    from openai import AsyncOpenAI
except Exception:
    AsyncOpenAI = None


__plugin_meta__ = PluginMetadata(
    name="Birthday Card Plugin",
    description="为 Project Sekai 26 位角色生成生日贺卡，并在固定群定时发送。",
    usage="命令：生日 列表 / 生日 airi",
)

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data" / "birthday_cards"
AVATAR_DIR = DATA_DIR / "avatars"
LOGO_DIR = DATA_DIR / "logo_mini"
CACHE_DIR = DATA_DIR / "cache"
STATE_DIR = DATA_DIR / "state"
AI_CACHE_FILE = STATE_DIR / "ai_blessings.json"
SENT_RECORD_FILE = STATE_DIR / "sent_records.json"

for path in (DATA_DIR, AVATAR_DIR, LOGO_DIR, CACHE_DIR, STATE_DIR):
    path.mkdir(parents=True, exist_ok=True)

CACHE_VERSION = "v20260316_force_ai_preview_logo_fixed_01"
AI_PROMPT_VERSION = "v20260316_no_same_imagery_01"

TARGET_GROUPS = [
    1077782560,
    172947643,
    1025487087,
    1022858719,
    232947193,
    673833232,
]

UNIT_LOGO_MAP = {
    "leo_need": "unit_ts_1_penlight.png",
    "mmj": "unit_ts_2_penlight.png",
    "vbs": "unit_ts_3_penlight.png",
    "wxs": "unit_ts_4_penlight.png",
    "niigo": "unit_ts_5_penlight.png",
    "virtual_singer": "unit_ts_6_penlight.png",
}

STYLE_HINTS = [
    "尽量使用和其他角色不同的意象，避免重复“樱花、星光、舞台、温柔发光”这些套话。",
    "尽量从角色性格、歌声、行动方式出发，不要写成空泛抒情句。",
    "尽量让这句祝福一眼看出是写给这个角色的，不要像通用模板。",
    "尽量换一种句式，不要总是“愿你……”开头，也不要重复前面角色的结构。",
]

_FONT_CACHE: Dict[Tuple[int, bool], ImageFont.ImageFont] = {}
_FONT_PATH_CACHE: Optional[Path] = None
_OPENAI_CLIENT: Optional["AsyncOpenAI"] = None
_STATE_LOCK = asyncio.Lock()


def _cfg(name: str, default=None):
    cfg = get_driver().config
    value = getattr(cfg, name, None)
    if value is not None:
        return value
    return os.getenv(name.upper(), default)


def _parse_bool(value: object, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


TIMEZONE_NAME = str(_cfg("birthday_timezone", "Asia/Shanghai"))
DEEPSEEK_MODEL = str(_cfg("deepseek_model", "deepseek-chat"))
DEEPSEEK_BASE_URL = str(_cfg("deepseek_base_url", "https://api.deepseek.com"))
USE_AI_BLESSING = _parse_bool(_cfg("birthday_use_ai_blessing", True), True)
PREVIEW_FORCE_NEW_AI = _parse_bool(_cfg("birthday_preview_force_new_ai", True), True)
CARD_SIGN = str(_cfg("birthday_card_sign", "愿今天的灯光与掌声，都为你而亮。"))
CARD_WIDTH = int(_cfg("birthday_card_width", 1280))
CARD_HEIGHT = int(_cfg("birthday_card_height", 720))


def _get_zoneinfo() -> ZoneInfo:
    try:
        return ZoneInfo(TIMEZONE_NAME)
    except Exception:
        logger.warning("[birthday] birthday_timezone 无效，已回退到 Asia/Shanghai")
        return ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class CharacterBirthday:
    char_id: int
    alias: str
    name_cn: str
    name_jp: str
    name_en: str
    month: int
    day: int
    unit_key: str
    unit_display: str
    color: str
    fallback_blessing: str

    @property
    def birthday_text(self) -> str:
        return f"{self.month}月{self.day}日"


CHARACTERS: List[CharacterBirthday] = [
    CharacterBirthday(1, "ick", "星乃一歌", "星乃一歌", "Hoshino Ichika", 8, 11, "leo_need", "Leo/need", "#33aaee", "愿你把心里的晴空唱成远方，也愿并肩的约定一直发亮。"),
    CharacterBirthday(2, "saki", "天马咲希", "天馬咲希", "Tenma Saki", 5, 9, "leo_need", "Leo/need", "#ffdd44", "愿你的笑声一直像太阳一样热烈，把勇气带给身边每个人。"),
    CharacterBirthday(3, "hnm", "望月穗波", "望月穂波", "Mochizuki Honami", 10, 27, "leo_need", "Leo/need", "#ee6666", "愿你的温柔永远有回响，悄悄守护的心意都被珍惜看见。"),
    CharacterBirthday(4, "shiho", "日野森志步", "日野森志歩", "Hinomori Shiho", 1, 8, "leo_need", "Leo/need", "#bbdd22", "愿你把坚定与喜欢都唱得更响，也愿倔强背后一直有人懂你。"),
    CharacterBirthday(5, "mnr", "花里实乃理", "花里みのり", "Hanazato Minori", 4, 14, "mmj", "MORE MORE JUMP!", "#ffccaa", "愿你的努力都开成闪闪发光的奇迹，今天也被满满应援包围。"),
    CharacterBirthday(6, "hrk", "桐谷遥", "桐谷遥", "Kiritani Haruka", 10, 5, "mmj", "MORE MORE JUMP!", "#99ccff", "愿你安静的温柔始终坚定，向前迈出的每一步都更接近梦想。"),
    CharacterBirthday(7, "airi", "桃井爱莉", "桃井愛莉", "Momoi Airi", 3, 19, "mmj", "MORE MORE JUMP!", "#ffaacc", "愿你今天收下最热烈的喜欢，笑起来时整片舞台都跟着发亮。"),
    CharacterBirthday(8, "szk", "日野森雫", "日野森雫", "Hinomori Shizuku", 12, 6, "mmj", "MORE MORE JUMP!", "#99eedd", "愿你的优雅与真心一直被温柔回应，也愿每次登台都更加耀眼。"),
    CharacterBirthday(9, "khn", "小豆泽心羽", "小豆沢こはね", "Azusawa Kohane", 3, 2, "vbs", "Vivid BAD SQUAD", "#ff6699", "愿你的勇气在歌声里慢慢盛开，所有紧张都化成直达心底的力量。"),
    CharacterBirthday(10, "an", "白石杏", "白石杏", "Shiraishi An", 7, 26, "vbs", "Vivid BAD SQUAD", "#00bbdd", "愿你自由又明亮地唱向更远的街头，把热爱变成最痛快的答案。"),
    CharacterBirthday(11, "akt", "东云彰人", "東雲彰人", "Shinonome Akito", 11, 12, "vbs", "Vivid BAD SQUAD", "#ff7722", "愿你的锋芒始终炽热耀眼，所有不甘都终会成为登顶的底气。"),
    CharacterBirthday(12, "toya", "青柳冬弥", "青柳冬弥", "Aoyagi Toya", 5, 25, "vbs", "Vivid BAD SQUAD", "#0077dd", "愿你把心中的答案唱得越来越清晰，也愿前路总有值得相信的同伴。"),
    CharacterBirthday(13, "tks", "天马司", "天馬司", "Tenma Tsukasa", 5, 17, "wxs", "Wonderlands×Showtime", "#ffbb00", "愿你的每个登场都像主角宣言一样闪亮，世界因你而更加热闹。"),
    CharacterBirthday(14, "emu", "凤笑梦", "鳳えむ", "Otori Emu", 9, 9, "wxs", "Wonderlands×Showtime", "#ff66bb", "愿你的笑容把今天也变成惊喜舞台，让快乐像烟花一样到处绽放。"),
    CharacterBirthday(15, "nene", "草薙宁宁", "草薙寧々", "Kusanagi Nene", 7, 20, "wxs", "Wonderlands×Showtime", "#33dd99", "愿你的认真与可爱都被好好接住，悄悄努力的心意终会站上中央。"),
    CharacterBirthday(16, "rui", "神代类", "神代類", "Kamishiro Rui", 6, 24, "wxs", "Wonderlands×Showtime", "#bb88ee", "愿你的奇想永远自由生长，把不可思议的光景一次次带到眼前。"),
    CharacterBirthday(17, "knd", "宵崎奏", "宵崎奏", "Yoisaki Kanade", 2, 10, "niigo", "25时，Nightcord见。", "#bb6688", "愿你写下的旋律继续温柔拥抱他人，也别忘了好好照顾自己。"),
    CharacterBirthday(18, "mfy", "朝比奈真冬", "朝比奈まふゆ", "Asahina Mafuyu", 1, 27, "niigo", "25时，Nightcord见。", "#8888cc", "愿你在安静的夜里慢慢找回真实心声，也愿迷惘终能迎来出口。"),
    CharacterBirthday(19, "ena", "东云绘名", "東雲絵名", "Shinonome Ena", 4, 30, "niigo", "25时，Nightcord见。", "#ccaa88", "愿你的执着与才华都被认真看见，想表达的一切都能抵达他人心里。"),
    CharacterBirthday(20, "mzk", "晓山瑞希", "暁山瑞希", "Akiyama Mizuki", 8, 27, "niigo", "25时，Nightcord见。", "#ddaacc", "愿你一直按照喜欢的样子闪闪发光，把温柔和勇敢都留给自己。"),
    CharacterBirthday(21, "miku", "初音未来", "初音ミク", "Hatsune Miku", 8, 31, "virtual_singer", "Virtual Singer", "#33ccbb", "愿你的歌声继续连接无数心意，让每份喜欢都找到回应与归处。"),
    CharacterBirthday(22, "rin", "镜音铃", "鏡音リン", "Kagamine Rin", 12, 27, "virtual_singer", "Virtual Singer", "#ffcc11", "愿你把元气和灿烂全都唱进今天，让快乐一出现就停不下来。"),
    CharacterBirthday(23, "len", "镜音连", "鏡音レン", "Kagamine Len", 12, 27, "virtual_singer", "Virtual Singer", "#ffee11", "愿你的少年感和锋利旋律一同闪耀，把热血心意唱给整个世界。"),
    CharacterBirthday(24, "luka", "巡音流歌", "巡音ルカ", "Megurine Luka", 1, 30, "virtual_singer", "Virtual Singer", "#ffbbcc", "愿你的从容与温柔一直带着光泽，把浪漫旋律轻轻留在每个人心里。"),
    CharacterBirthday(25, "meiko", "MEIKO", "MEIKO", "MEIKO", 11, 5, "virtual_singer", "Virtual Singer", "#dd4444", "愿你的成熟与热烈始终同样耀眼，把舞台点成最有温度的颜色。"),
    CharacterBirthday(26, "kaito", "KAITO", "KAITO", "KAITO", 2, 17, "virtual_singer", "Virtual Singer", "#3366cc", "愿你的歌声始终澄澈坚定，把所有等待都唱成值得相信的回音。"),
]

CHARACTER_INDEX: Dict[str, CharacterBirthday] = {}
for character in CHARACTERS:
    for key in {
        str(character.char_id),
        character.alias.lower(),
        character.name_cn.lower(),
        character.name_jp.lower(),
        character.name_en.lower(),
        character.name_en.replace(" ", "").lower(),
        character.name_en.split(" ")[0].lower(),
    }:
        CHARACTER_INDEX[key] = character


def _normalize_keyword(text: str) -> str:
    return text.strip().lower().replace("　", "").replace(" ", "")


def find_character(text: str) -> Optional[CharacterBirthday]:
    key = _normalize_keyword(text)
    if not key:
        return None
    if key in CHARACTER_INDEX:
        return CHARACTER_INDEX[key]
    for character in CHARACTERS:
        if key in _normalize_keyword(character.name_cn):
            return character
        if key in _normalize_keyword(character.name_jp):
            return character
        if key in _normalize_keyword(character.name_en):
            return character
    return None


def list_today_characters(today: date) -> List[CharacterBirthday]:
    return [character for character in CHARACTERS if character.month == today.month and character.day == today.day]


def _pick_font_path() -> Optional[Path]:
    global _FONT_PATH_CACHE
    if _FONT_PATH_CACHE is not None:
        return _FONT_PATH_CACHE

    candidates = [
        _cfg("birthday_font_path", None),
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/msyhbd.ttc",
        "C:/Windows/Fonts/simhei.ttf",
        "C:/Windows/Fonts/simsun.ttc",
    ]
    for item in candidates:
        if not item:
            continue
        path = Path(str(item))
        if path.exists():
            _FONT_PATH_CACHE = path
            return path
    _FONT_PATH_CACHE = None
    return None


def _font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    key = (size, bold)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    font_path = _pick_font_path()
    try:
        font = ImageFont.truetype(str(font_path), size=size) if font_path else ImageFont.load_default()
    except Exception:
        font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font


def _hex_to_rgb(value: str) -> Tuple[int, int, int]:
    value = value.strip().lstrip("#")
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))


def _mix(color: Tuple[int, int, int], target: Tuple[int, int, int], amount: float) -> Tuple[int, int, int]:
    return tuple(int(color[i] * (1 - amount) + target[i] * amount) for i in range(3))


def _safe_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont) -> Tuple[int, int]:
    bbox = draw.textbbox((0, 0), text, font=font)
    return bbox[2] - bbox[0], bbox[3] - bbox[1]


def _center_text(draw: ImageDraw.ImageDraw, center: Tuple[int, int], text: str, font: ImageFont.ImageFont, fill) -> None:
    width, height = _safe_text(draw, text, font)
    draw.text((center[0] - width / 2, center[1] - height / 2), text, font=font, fill=fill)


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_width: int) -> List[str]:
    lines: List[str] = []
    current = ""
    for char in text:
        if char == "\n":
            if current:
                lines.append(current)
                current = ""
            continue
        test = current + char
        width, _ = _safe_text(draw, test, font)
        if width <= max_width or not current:
            current = test
        else:
            lines.append(current)
            current = char
    if current:
        lines.append(current)
    return lines


def _fit_body_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    max_width: int,
    max_height: int,
    max_lines: int = 4,
    start_size: int = 30,
    min_size: int = 20,
) -> Tuple[ImageFont.ImageFont, List[str], int]:
    cleaned = re.sub(r"\s+", "", text or "")
    if not cleaned:
        font = _font(start_size)
        return font, [""], 32

    for size in range(start_size, min_size - 1, -1):
        font = _font(size)
        lines = _wrap_text(draw, cleaned, font, max_width=max_width)
        line_height = _safe_text(draw, "测试", font)[1] + max(7, int(size * 0.18))
        if len(lines) <= max_lines and len(lines) * line_height <= max_height:
            return font, lines, line_height

    font = _font(min_size)
    lines = _wrap_text(draw, cleaned, font, max_width=max_width)
    clipped = lines[:max_lines] or [""]
    last = clipped[-1]
    while last:
        candidate = last + "…"
        if _safe_text(draw, candidate, font)[0] <= max_width:
            clipped[-1] = candidate
            break
        last = last[:-1]
    if not last:
        clipped[-1] = "…"
    line_height = _safe_text(draw, "测试", font)[1] + max(7, int(min_size * 0.18))
    return font, clipped, line_height


def _draw_grid(draw: ImageDraw.ImageDraw, width: int, height: int, step: int = 34) -> None:
    line_color = (255, 255, 255, 48)
    for x in range(0, width, step):
        draw.line((x, 0, x, height), fill=line_color, width=1)
    for y in range(0, height, step):
        draw.line((0, y, width, y), fill=line_color, width=1)


def _draw_star(draw: ImageDraw.ImageDraw, cx: int, cy: int, radius: int, fill) -> None:
    points = []
    inner = radius * 0.45
    for index in range(10):
        angle = math.pi / 2 + index * math.pi / 5
        r = radius if index % 2 == 0 else inner
        x = cx + math.cos(angle) * r
        y = cy - math.sin(angle) * r
        points.append((x, y))
    draw.polygon(points, fill=fill)


def _draw_confetti(draw: ImageDraw.ImageDraw, width: int, height: int, seed: str, accent_color: Tuple[int, int, int]) -> None:
    rng = random.Random(seed)
    for _ in range(40):
        x = rng.randint(30, width - 30)
        y = rng.randint(30, height - 30)
        radius = rng.randint(5, 13)
        alpha = rng.randint(70, 130)
        draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=(*accent_color, alpha))
    for _ in range(12):
        x = rng.randint(40, width - 40)
        y = rng.randint(40, height - 40)
        _draw_star(draw, x, y, rng.randint(8, 14), (*accent_color, 110))


def _avatar_initials(character: CharacterBirthday) -> str:
    if character.name_en.isupper():
        return character.name_en[:2]
    parts = character.name_en.split()
    if len(parts) >= 2:
        return (parts[0][0] + parts[1][0]).upper()
    return character.name_en[:2].upper()


def _find_avatar(character: CharacterBirthday) -> Optional[Path]:
    names = [
        character.alias,
        str(character.char_id),
        character.name_en.replace(" ", "_"),
        character.name_cn,
        character.name_jp,
    ]
    for name in names:
        for suffix in (".png", ".jpg", ".jpeg", ".webp"):
            candidate = AVATAR_DIR / f"{name}{suffix}"
            if candidate.exists():
                return candidate
    return None


def _find_unit_logo(character: CharacterBirthday) -> Optional[Path]:
    filename = UNIT_LOGO_MAP.get(character.unit_key)
    if not filename:
        return None
    path = LOGO_DIR / filename
    return path if path.exists() else None


def _sanitize_blessing(text: str, fallback: str) -> str:
    text = (text or "").strip()
    if not text:
        return fallback
    text = text.replace("\r", " ").replace("\n", " ")
    text = re.sub(r"\s+", "", text)
    text = text.strip("“”\"'`「」『』[]【】")
    text = re.sub(r"^(祝福语|文案|答案|输出)[:：]?", "", text).strip()
    if not text:
        return fallback
    if len(text) > 44:
        text = text[:43] + "…"
    return text


def _load_json_file(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text("utf-8"))
    except Exception:
        return default


def _save_json_file(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")


def _get_deepseek_client() -> Optional["AsyncOpenAI"]:
    global _OPENAI_CLIENT
    if AsyncOpenAI is None:
        return None
    if _OPENAI_CLIENT is not None:
        return _OPENAI_CLIENT

    api_key = _cfg("deepseek_api_key")
    if not api_key:
        return None

    try:
        _OPENAI_CLIENT = AsyncOpenAI(api_key=api_key, base_url=DEEPSEEK_BASE_URL)
    except Exception as e:
        logger.warning(f"[birthday] 初始化 DeepSeek 客户端失败: {e}")
        _OPENAI_CLIENT = None
    return _OPENAI_CLIENT


def _build_prompt(character: CharacterBirthday) -> str:
    style_hint = random.choice(STYLE_HINTS)
    return (
        f"角色：{character.name_cn} / {character.name_jp} / {character.name_en}\n"
        f"组合：{character.unit_display}\n"
        f"生日：{character.month}月{character.day}日\n"
        f"已有备用祝福：{character.fallback_blessing}\n"
        "任务：写 1 句中文生日祝福，用于聊天消息和生日贺卡。\n"
        "硬性要求：\n"
        "1. 只输出一句成品中文，不要解释，不要分点，不要引号，不要 emoji，不要换行。\n"
        "2. 控制在 16 到 30 个汉字内，句子自然、好读、适合直接印在卡片上。\n"
        "3. 必须贴合该角色的性格、声线、处事方式或常见印象。\n"
        "4. 不同角色不要复用同一种意象和句式，禁止套用同一类模板。\n"
        "5. 不要总写“樱花、星光、舞台、发光、温柔绽放”这类高频套话，除非该角色确实非常贴合且写法明显不同。\n"
        "6. 不要总用“愿你……”开头，尽量更自然，避免和其他角色撞句式。\n"
        f"额外提醒：{style_hint}"
    )


async def _resolve_blessing(character: CharacterBirthday, day: date, *, force_refresh: bool = False) -> str:
    cache = _load_json_file(AI_CACHE_FILE, {"items": {}})
    items = cache.setdefault("items", {})
    cache_key = f"{day.isoformat()}|{DEEPSEEK_MODEL}|{AI_PROMPT_VERSION}|{character.alias}"

    if not force_refresh:
        cached = str(items.get(cache_key, "")).strip()
        if cached:
            return _sanitize_blessing(cached, character.fallback_blessing)

    fallback = character.fallback_blessing
    if not USE_AI_BLESSING:
        items[cache_key] = fallback
        _save_json_file(AI_CACHE_FILE, cache)
        return fallback

    client = _get_deepseek_client()
    if client is None:
        items[cache_key] = fallback
        _save_json_file(AI_CACHE_FILE, cache)
        return fallback

    try:
        response = await client.chat.completions.create(
            model=DEEPSEEK_MODEL,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "你是音游角色生日贺卡文案助手。"
                        "你只输出一句成品中文祝福。"
                        "不同角色之间禁止复用同一种意象和句式。"
                    ),
                },
                {"role": "user", "content": _build_prompt(character)},
            ],
            stream=False,
            temperature=1.25,
        )
        text = (response.choices[0].message.content or "").strip()
    except Exception as e:
        logger.warning(f"[birthday] 调用 DeepSeek 生成祝福失败: {e}")
        text = fallback

    text = _sanitize_blessing(text, fallback)
    items[cache_key] = text
    _save_json_file(AI_CACHE_FILE, cache)
    return text


def build_birthday_message(character: CharacterBirthday, blessing: str, slot_hour: Optional[int] = None) -> str:
    prefix_map = {
        0: "零点的第一句生日祝福送达啦",
        12: "中午的生日应援继续加满",
        20: "晚上八点的生日灯牌时间到",
    }
    prefix = prefix_map.get(slot_hour)
    if prefix:
        return f"🎂 {prefix}！\n今天是 {character.name_cn}（{character.name_jp}）的生日。\n{blessing}\n{CARD_SIGN}"
    return f"🎂 今天是 {character.name_cn}（{character.name_jp}）的生日，生日快乐！\n{blessing}\n{CARD_SIGN}"


def render_birthday_card(character: CharacterBirthday, blessing: str, year: Optional[int] = None, *, force_refresh: bool = False) -> Path:
    year = year or datetime.now(_get_zoneinfo()).year
    blessing = _sanitize_blessing(blessing, character.fallback_blessing)
    blessing_hash = hashlib.md5(blessing.encode("utf-8")).hexdigest()[:10]
    cache_path = CACHE_DIR / f"{CACHE_VERSION}_{character.alias}_{year}_{character.month:02d}{character.day:02d}_{blessing_hash}.png"
    if cache_path.exists() and not force_refresh:
        return cache_path

    width, height = CARD_WIDTH, CARD_HEIGHT
    base_color = _hex_to_rgb(character.color)
    light_color = _mix(base_color, (255, 255, 255), 0.78)
    mid_color = _mix(base_color, (255, 255, 255), 0.50)
    deep_color = _mix(base_color, (35, 40, 70), 0.25)

    image = Image.new("RGBA", (width, height), (255, 255, 255, 255))
    background = Image.new("RGBA", (width, height), (255, 255, 255, 255))
    bg_draw = ImageDraw.Draw(background, "RGBA")

    for y in range(height):
        t = y / max(1, height - 1)
        color = tuple(int(light_color[i] * (1 - t) + mid_color[i] * t) for i in range(3))
        bg_draw.line((0, y, width, y), fill=(*color, 255), width=1)

    _draw_grid(bg_draw, width, height)
    _draw_confetti(bg_draw, width, height, f"{character.alias}-{year}-{CACHE_VERSION}", _mix(base_color, (255, 255, 255), 0.15))

    glow_layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    glow_draw = ImageDraw.Draw(glow_layer, "RGBA")
    glow_draw.ellipse((40, 30, 420, 410), fill=(*_mix(base_color, (255, 255, 255), 0.25), 110))
    glow_draw.ellipse((940, 32, 1255, 318), fill=(*_mix(base_color, (255, 255, 255), 0.18), 80))
    glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(radius=35))
    background.alpha_composite(glow_layer)

    shadow_layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    shadow_draw = ImageDraw.Draw(shadow_layer, "RGBA")
    shadow_draw.rounded_rectangle((96, 96, 1184, 624), radius=40, fill=(0, 0, 0, 26))
    shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=16))
    background.alpha_composite(shadow_layer)

    draw = ImageDraw.Draw(background, "RGBA")
    draw.rounded_rectangle((82, 82, 1198, 638), radius=40, fill=(255, 255, 255, 232), outline=(*base_color, 150), width=3)
    draw.rounded_rectangle((118, 110, 408, 610), radius=34, fill=(*_mix(base_color, (255, 255, 255), 0.82), 255))
    draw.rounded_rectangle((448, 110, 1140, 610), radius=34, fill=(248, 249, 253, 228))

    draw.rounded_rectangle((118, 110, 520, 178), radius=24, fill=(*base_color, 245))
    _center_text(draw, (319, 145), "HAPPY BIRTHDAY", _font(34, True), (255, 255, 255, 255))

    logo_path = _find_unit_logo(character)
    if logo_path:
        try:
            logo = Image.open(logo_path).convert("RGBA")
            bbox = logo.getbbox()
            if bbox:
                logo = logo.crop(bbox)
            max_w, max_h = 155, 110
            ratio = min(max_w / max(1, logo.width), max_h / max(1, logo.height), 1.0)
            logo = logo.resize((max(1, int(logo.width * ratio)), max(1, int(logo.height * ratio))), Image.Resampling.LANCZOS)
            anchor_x, anchor_y = 963, 108
            slot_w, slot_h = 165, 112
            background.alpha_composite(logo, (anchor_x + (slot_w - logo.width) // 2, anchor_y + (slot_h - logo.height) // 2))
            draw = ImageDraw.Draw(background, "RGBA")
        except Exception as e:
            logger.warning(f"[birthday] 组合图标加载失败: {logo_path} - {e}")

    avatar_center = (263, 340)
    avatar_radius = 120
    draw.ellipse((avatar_center[0] - 132, avatar_center[1] - 132, avatar_center[0] + 132, avatar_center[1] + 132), fill=(*mid_color, 130))
    draw.ellipse((avatar_center[0] - 120, avatar_center[1] - 120, avatar_center[0] + 120, avatar_center[1] + 120), fill=(255, 255, 255, 255), outline=(*base_color, 210), width=6)

    avatar_path = _find_avatar(character)
    if avatar_path:
        try:
            avatar = Image.open(avatar_path).convert("RGBA")
            side = min(avatar.size)
            left = (avatar.width - side) // 2
            top = (avatar.height - side) // 2
            avatar = avatar.crop((left, top, left + side, top + side)).resize((avatar_radius * 2, avatar_radius * 2), Image.Resampling.LANCZOS)
            mask = Image.new("L", (avatar_radius * 2, avatar_radius * 2), 0)
            mask_draw = ImageDraw.Draw(mask)
            mask_draw.ellipse((0, 0, avatar_radius * 2, avatar_radius * 2), fill=255)
            background.paste(avatar, (avatar_center[0] - avatar_radius, avatar_center[1] - avatar_radius), mask)
            draw = ImageDraw.Draw(background, "RGBA")
        except Exception as e:
            logger.warning(f"[birthday] 头像加载失败: {avatar_path} - {e}")
            _center_text(draw, avatar_center, _avatar_initials(character), _font(68), (*base_color, 255))
    else:
        _center_text(draw, avatar_center, _avatar_initials(character), _font(68), (*base_color, 255))

    draw.text((500, 212), character.name_cn, font=_font(54, True), fill=(43, 50, 75, 255))
    draw.text((504, 282), character.name_jp, font=_font(26), fill=(99, 106, 138, 255))
    draw.text((504, 322), character.name_en, font=_font(28), fill=(99, 106, 138, 255))
    draw.text((504, 364), character.unit_display, font=_font(24), fill=(*deep_color, 255))

    draw.rounded_rectangle((500, 416, 760, 492), radius=22, fill=(*base_color, 235))
    _center_text(draw, (630, 454), f"{year}.{character.month:02d}.{character.day:02d}", _font(38, True), (255, 255, 255, 255))
    draw.text((812, 424), "BIRTHDAY", font=_font(22), fill=(*base_color, 255))
    draw.text((812, 456), character.birthday_text, font=_font(28), fill=(43, 50, 75, 255))

    body_font, body_lines, line_height = _fit_body_text(
        draw,
        blessing,
        max_width=565,
        max_height=120,
        max_lines=4,
        start_size=30,
        min_size=20,
    )
    start_y = 530
    for index, line in enumerate(body_lines):
        draw.text((500, start_y + index * line_height), line, font=body_font, fill=(60, 66, 90, 255))

    for index in range(5):
        _draw_star(draw, 952 + index * 32, 584, 10, (*base_color, 170))

    final_image = Image.alpha_composite(image, background)
    final_image.save(cache_path, "PNG")
    return cache_path


def _image_segment(path: Path) -> MessageSegment:
    return MessageSegment.image(f"base64://{base64.b64encode(path.read_bytes()).decode()}")


def _load_sent_records_unlocked() -> set[str]:
    payload = _load_json_file(SENT_RECORD_FILE, {"records": []})
    records = payload.get("records", [])
    return {str(x) for x in records}


async def _already_sent(record_key: str) -> bool:
    async with _STATE_LOCK:
        return record_key in _load_sent_records_unlocked()


async def _mark_sent(record_key: str) -> None:
    async with _STATE_LOCK:
        records = _load_sent_records_unlocked()
        records.add(record_key)
        _save_json_file(SENT_RECORD_FILE, {"records": sorted(records)[-10000:]})


async def _send_card_to_group(group_id: int, character: CharacterBirthday, year: Optional[int] = None, slot_hour: Optional[int] = None) -> bool:
    bots = [bot for bot in get_bots().values() if isinstance(bot, Bot)]
    if not bots:
        logger.warning("[birthday] 没有可用 Bot，无法发送生日贺卡")
        return False

    today = datetime.now(_get_zoneinfo()).date()
    blessing = await _resolve_blessing(character, today, force_refresh=False)
    card_path = render_birthday_card(character, blessing=blessing, year=year, force_refresh=False)

    message = Message()
    message += MessageSegment.text(build_birthday_message(character, blessing, slot_hour=slot_hour) + "\n")
    message += _image_segment(card_path)

    for bot in bots:
        try:
            await bot.send_group_msg(group_id=group_id, message=message)
            return True
        except Exception as e:
            logger.warning(f"[birthday] Bot {getattr(bot, 'self_id', '?')} 发送群 {group_id} 失败: {e}")
    return False


birthday_cmd = on_command("生日", priority=5, block=True)


@birthday_cmd.handle()
async def _(event: MessageEvent, args: Message = CommandArg()):
    keyword = args.extract_plain_text().strip()
    if not keyword:
        await birthday_cmd.finish("用法：生日 列表\n或：生日 airi")
        return

    if keyword.lower() in {"列表", "list"}:
        lines = ["当前生日祝福固定发送到以下群号："]
        lines.extend(str(group_id) for group_id in TARGET_GROUPS)
        await birthday_cmd.finish("\n".join(lines))
        return

    character = find_character(keyword)
    if not character:
        await birthday_cmd.finish("没有找到这个角色。请输入角色罗马名缩写，例如：生日 airi")
        return

    today = datetime.now(_get_zoneinfo()).date()
    blessing = await _resolve_blessing(character, today, force_refresh=PREVIEW_FORCE_NEW_AI)
    message = Message()
    message += MessageSegment.text(build_birthday_message(character, blessing) + "\n")
    message += _image_segment(render_birthday_card(character, blessing=blessing, year=today.year, force_refresh=True))
    await birthday_cmd.finish(message)


@scheduler.scheduled_job(
    "cron",
    hour="0,12,20",
    minute=0,
    second=0,
    id="birthday_card_auto_push_fixed_groups",
    timezone=TIMEZONE_NAME,
    misfire_grace_time=300,
)
async def _birthday_schedule_job():
    now = datetime.now(_get_zoneinfo())
    today_characters = list_today_characters(now.date())
    if not today_characters:
        return

    for character in today_characters:
        for group_id in TARGET_GROUPS:
            record_key = f"{now:%Y-%m-%d}|{now.hour}|{group_id}|{character.alias}"
            if await _already_sent(record_key):
                continue
            ok = await _send_card_to_group(group_id, character, year=now.year, slot_hour=now.hour)
            if ok:
                await _mark_sent(record_key)
                logger.info(f"[birthday] 已向群 {group_id} 发送 {character.name_cn} 的生日贺卡")
            else:
                logger.warning(f"[birthday] 向群 {group_id} 发送 {character.name_cn} 的生日贺卡失败")
