from __future__ import annotations

import base64
import json
import random
import time
import re
from pathlib import Path
import httpx
from nonebot import on_regex, on_message
from nonebot.rule import Rule
from nonebot.adapters.onebot.v11 import MessageEvent, MessageSegment
from typing import Any,Dict, Optional, Tuple
from playwright.async_api import async_playwright

import mimetypes
from dataclasses import dataclass

from jinja2 import Environment, FileSystemLoader, select_autoescape
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, MessageSegment
from nonebot.params import RegexGroup

import asyncio
import html as ihtml
from string import Template

from nonebot.matcher import Matcher
import os
from nonebot.log import logger


# =========================
# “在吗” -> 回复 pjsk（更稳：忽略前后空格/CQ段）
# =========================
async def is_zaima(event: MessageEvent) -> bool:
    return event.get_plaintext().strip() == "在吗"

ping_pjsk = on_message(rule=Rule(is_zaima), priority=1, block=True)

@ping_pjsk.handle()
async def _():
    await ping_pjsk.finish("pjsk")


# =========================
# 看漫画：固定使用「中文漫画资源」
# =========================
DEFAULT_COMIC_BASE = "http://127.0.0.1:3000/minio/sekai-cn-assets/comic/one_frame"
COMIC_EXT = "png"  # cn 是 png

CACHE_DIR = Path("data/sekai")
CACHE_DIR.mkdir(parents=True, exist_ok=True)
CACHE_FILE = CACHE_DIR / "comic_max_cn.json"
CACHE_TTL_SECONDS = 24 * 3600  # 24 小时刷新一次

# 触发：看漫画 / 看漫画 12
comic_matcher = on_regex(r"^看漫画(?:\s+(\d+))?\s*$", priority=10, block=True)
COMIC_RE = re.compile(r"^看漫画(?:\s+(\d+))?\s*$")


def comic_url(comic_id: int) -> str:
    return f"{DEFAULT_COMIC_BASE}/comic_{comic_id:04d}.{COMIC_EXT}"


def load_cached_max() -> Optional[int]:
    try:
        data = json.loads(CACHE_FILE.read_text("utf-8"))
        max_id = int(data["max_id"])
        ts = float(data["ts"])
        if time.time() - ts < CACHE_TTL_SECONDS and max_id > 0:
            return max_id
    except Exception:
        return None
    return None


def save_cached_max(max_id: int) -> None:
    CACHE_FILE.write_text(json.dumps({"max_id": max_id, "ts": time.time()}), "utf-8")


async def url_exists(client: httpx.AsyncClient, url: str) -> bool:
    # 本地地址 127.0.0.1 一律不走环境代理（trust_env=False），避免 Clash 干扰
    try:
        r = await client.head(url, follow_redirects=True, timeout=10)
        if r.status_code < 400:
            return True
        if r.status_code in (405, 501):
            raise RuntimeError("HEAD not supported")
        return False
    except Exception:
        try:
            r = await client.get(url, headers={"Range": "bytes=0-0"}, follow_redirects=True, timeout=10)
            return r.status_code in (200, 206)
        except Exception:
            return False


async def find_max_id() -> int:
    # 通过“指数扩张 + 二分”找最大编号（不写死 68）
    async with httpx.AsyncClient(trust_env=False) as client:
        lo, hi = 1, 1
        while await url_exists(client, comic_url(hi)):
            lo = hi
            hi *= 2
            if hi > 5000:
                break

        left, right = lo, hi
        while left < right:
            mid = (left + right + 1) // 2
            if await url_exists(client, comic_url(mid)):
                left = mid
            else:
                right = mid - 1

        return max(1, left)


async def get_max_id() -> int:
    cached = load_cached_max()
    if cached is not None:
        return cached
    max_id = await find_max_id()
    save_cached_max(max_id)
    return max_id


async def fetch_image_base64(url: str) -> str:
    async with httpx.AsyncClient(trust_env=False) as client:
        r = await client.get(url, follow_redirects=True, timeout=20)
        if r.status_code == 404:
            raise FileNotFoundError("not found")
        r.raise_for_status()
        return base64.b64encode(r.content).decode("ascii")


@comic_matcher.handle()
async def _(event: MessageEvent):
    text = event.get_plaintext().strip()
    m = COMIC_RE.fullmatch(text)
    num_text = m.group(1) if m else None

    # 指定编号：看漫画 12
    if num_text:
        comic_id = int(num_text)
        if comic_id <= 0:
            await comic_matcher.finish("编号要从 1 开始哦~")

        url = comic_url(comic_id)
        try:
            b64 = await fetch_image_base64(url)
            await comic_matcher.finish(MessageSegment.image(f"base64://{b64}"))
        except FileNotFoundError:
            max_id = await get_max_id()
            await comic_matcher.finish(f"没有找到编号 {comic_id} 的中文漫画（当前最大大约是 {max_id}）")
        except Exception as e:
            await comic_matcher.finish(f"取图失败：{type(e).__name__}")

    # 随机：看漫画
    max_id = await get_max_id()

    # 可能存在缺号：随机失败就多试几次
    for _ in range(10):
        comic_id = random.randint(1, max_id)
        url = comic_url(comic_id)
        try:
            b64 = await fetch_image_base64(url)
            await comic_matcher.finish(MessageSegment.image(f"base64://{b64}"))
        except FileNotFoundError:
            continue

    # 连续失败 -> 刷新一次上限再试
    new_max = await find_max_id()
    save_cached_max(new_max)
    comic_id = random.randint(1, new_max)
    url = comic_url(comic_id)
    try:
        b64 = await fetch_image_base64(url)
        await comic_matcher.finish(MessageSegment.image(f"base64://{b64}"))
    except Exception:
        await comic_matcher.finish("随机取图失败：请确认 sekai-viewer 正在运行且 cn-assets 漫画资源可访问。")

# =========================
# 0) Ping：发“在吗”回复 pjsk（更稳，不怕 CQ 段/空格）
# =========================
async def is_zaima(event: MessageEvent) -> bool:
    return event.get_plaintext().strip() == "在吗"

ping_pjsk = on_message(rule=Rule(is_zaima), priority=1, block=True)

@ping_pjsk.handle()
async def _():
    await ping_pjsk.finish("pjsk")

# =========================
# 查角色 - 配置路径/常量
# =========================

PLUGIN_DIR = Path(__file__).parent

# 角色对照表
CHAR_MAP_PATH = PLUGIN_DIR / "character_id.json"

# 本地资源
SEKAI_VIEWER_ASSETS = PLUGIN_DIR / "sekai-viewer" / "src" / "assets"
CHARA_ICON_DIR = SEKAI_VIEWER_ASSETS / "chara_icons"   # chr_ts_{id}.png
CHIBI_DIR = SEKAI_VIEWER_ASSETS / "chibi"              # {id}.webp（VS 走 27+ 随机）
UNIT_CARD_DIR = PLUGIN_DIR / "html" / "unit_card"      # 你下载的团 logo

# 角色大图（trim）从本地服务拿
SEKAI_VIEWER_BASE = "http://127.0.0.1:3000"
TRIM_URL_TPL = f"{SEKAI_VIEWER_BASE}/minio/sekai-jp-assets/character/character_trim/chr_trim_{{cid}}.webp"

# profile：优先 CN，失败回退 JP
PROFILE_CN_URL = "https://sekai-world.github.io/sekai-master-db-cn-diff/characterProfiles.json"
PROFILE_JP_URL = "https://sekai-world.github.io/sekai-master-db-diff/characterProfiles.json"

# Clash 代理（可用环境变量覆盖）
CLASH_PROXY = os.getenv("PJSK_PROXY", "http://127.0.0.1:7890")
DISABLE_PROXY = os.getenv("PJSK_NO_PROXY") == "1"


def make_httpx_client() -> httpx.AsyncClient:
    """
    ✅ 兼容所有 httpx 版本的代理方案：trust_env + 环境变量
    - 不用 proxy/proxies 参数（避免你遇到的 TypeError）
    """
    if not DISABLE_PROXY:
        os.environ["HTTP_PROXY"] = CLASH_PROXY
        os.environ["HTTPS_PROXY"] = CLASH_PROXY
        os.environ["ALL_PROXY"] = CLASH_PROXY
        # 本地服务不要走代理（否则影响 127.0.0.1:3000）
        os.environ["NO_PROXY"] = os.getenv("NO_PROXY", "") + ",127.0.0.1,localhost"
        trust_env = True
    else:
        trust_env = False

    return httpx.AsyncClient(
        trust_env=trust_env,
        follow_redirects=True,
        headers={"User-Agent": "pjskbot/1.0"},
        timeout=25.0,
    )


# Profile 字段中文化（标签）
PROFILE_LABEL_ZH = {
    "characterVoice": "声优",
    "birthday": "生日",
    "height": "身高",
    "school": "学校",
    "schoolYear": "年级",
    "hobby": "爱好",
    "specialSkill": "特技",
    "favoriteFood": "喜欢的食物",
    "hatedFood": "讨厌的食物",
    "weak": "弱点",
    "introduction": "简介",
}


def _unit_key_by_cid(cid: int) -> str:
    if 1 <= cid <= 4:
        return "ln"
    if 5 <= cid <= 8:
        return "mmj"
    if 9 <= cid <= 12:
        return "vbs"
    if 13 <= cid <= 16:
        return "wxs"
    if 17 <= cid <= 20:
        return "n25"
    return "vs"


UNIT_NAME = {
    "ln": "Leo/need",
    "mmj": "MORE MORE JUMP!",
    "vbs": "Vivid BAD SQUAD",
    "wxs": "ワンダーランズ×ショウタイム",
    "n25": "25時、ナイトコードで。",
    "vs": "VIRTUAL SINGER",
}

UNIT_LOGO_FILE = {
    "vs": "logo_piapro.png",          # 21-26
    "ln": "logo_light_sound.png",     # 1-4
    "mmj": "logo_idol.png",           # 5-8
    "vbs": "logo_street.png",         # 9-12
    "wxs": "logo_theme_park.png",     # 13-16
    "n25": "logo_school_refusal.png", # 17-20
}

VS_CHIBI_RANGES = {
    21: (27, 31),  # miku
    22: (32, 36),  # rin
    23: (37, 41),  # len
    24: (42, 46),  # luka
    25: (47, 51),  # meiko
    26: (52, 56),  # kaito
}

# -------------------------
# 内嵌 HTML 模板
# -------------------------
CHARACTER_CARD_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <style>
    :root {
      --bg: #f6f7fb;
      --card: #ffffff;
      --border: #e6e8f0;
      --text: #0f172a;
      --muted: #64748b;
      --shadow: 0 10px 30px rgba(15, 23, 42, 0.08);
      --radius: 22px;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--bg);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB",
                   "Microsoft YaHei", "Noto Sans CJK SC", Arial, sans-serif;
      color: var(--text);
    }
    .wrap {
      width: 900px;
      margin: 24px auto;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      box-shadow: var(--shadow);
      overflow: hidden;
    }
    .hero {
      display: grid;
      grid-template-columns: 360px 1fr;
      border-bottom: 1px solid var(--border);
    }
    .hero-left { height: 280px; padding: 14px; }
    .img-frame {
      width: 100%;
      height: 100%;
      border-radius: 18px;
      border: 1px solid var(--border);
      background: #fbfcff;
      overflow: hidden;
      position: relative;
    }
    .trim {
      position: absolute;
      inset: 0;
      width: 100%;
      height: 100%;
      object-fit: contain;
      transform: scale(1.28);
      transform-origin: center center;
      display: block;
    }
    .hero-right { padding: 18px 22px; position: relative; min-height: 280px; }
    .mini {
      position: absolute;
      right: 18px;
      top: 18px;
      display: flex;
      align-items: flex-end;
      gap: 14px;
    }
    .icon {
      width: 76px; height: 76px;
      border-radius: 16px;
      border: 1px solid var(--border);
      background: #fff;
      object-fit: cover;
      box-shadow: 0 6px 18px rgba(15, 23, 42, 0.10);
      display: block;
    }
    .chibi {
      width: 118px; height: 118px;
      object-fit: contain;
      filter: drop-shadow(0 10px 18px rgba(15, 23, 42, 0.18));
      display: block;
    }
    .title { padding-right: 250px; }
    .name-line { display: flex; align-items: baseline; gap: 12px; margin: 6px 0 8px 0; }
    .name { font-size: 38px; font-weight: 900; letter-spacing: 1px; }
    .id {
      font-size: 13px;
      color: var(--muted);
      border: 1px solid var(--border);
      padding: 5px 10px;
      border-radius: 999px;
      background: #fff;
      font-weight: 700;
    }
    .unit-line { display: flex; align-items: center; gap: 10px; margin-top: 8px; font-weight: 700; }
    .unit-logo { height: 32px; width: 168px; object-fit: contain; display: block; }
    .unit-text { font-size: 14px; color: var(--muted); font-weight: 800; letter-spacing: .3px; }
    .section { padding: 16px 18px 20px 18px; }
    .block {
      border: 1px solid var(--border);
      border-radius: 18px;
      overflow: hidden;
      background: #fff;
      margin-bottom: 16px;
    }
    .block-title {
      padding: 12px 14px;
      font-weight: 900;
      border-bottom: 1px solid var(--border);
      background: #fbfcff;
    }
    table { width: 100%; border-collapse: collapse; table-layout: fixed; }
    td {
      border-bottom: 1px solid var(--border);
      padding: 12px 14px;
      vertical-align: top;
      font-size: 15px;
      line-height: 1.55;
    }
    tr:last-child td { border-bottom: none; }
    td.k { width: 220px; color: var(--muted); font-weight: 800; }
    td.v { white-space: pre-wrap; word-break: break-word; }
    td.empty { color: var(--muted); text-align: center; padding: 18px 14px; }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="hero">
      <div class="hero-left">
        <div class="img-frame">$trim_img</div>
      </div>
      <div class="hero-right">
        <div class="mini">$icon_img $chibi_img</div>
        <div class="title">
          <div class="name-line">
            <div class="name">$name</div>
            <div class="id">ID $cid</div>
          </div>
          <div class="unit-line">
            $unit_logo_img
            <div class="unit-text">$unit_text</div>
          </div>
        </div>
      </div>
    </div>

    <div class="section">
      <div class="block">
        <table>
          <tbody>
            <tr><td class="k">name</td><td class="v">$name</td></tr>
            <tr><td class="k">hiragana</td><td class="v">$hiragana</td></tr>
            <tr><td class="k">unit</td><td class="v">$unit_text</td></tr>
          </tbody>
        </table>
      </div>

      <div class="block">
        <div class="block-title">profile</div>
        <table><tbody>$profile_rows</tbody></table>
      </div>
    </div>
  </div>
</body>
</html>
"""

# -------------------------
# data uri / escape
# -------------------------
def _mime_from_suffix(name: str) -> str:
    s = name.lower()
    if s.endswith(".png"):
        return "image/png"
    if s.endswith(".webp"):
        return "image/webp"
    if s.endswith(".jpg") or s.endswith(".jpeg"):
        return "image/jpeg"
    return "application/octet-stream"


def _file_to_data_uri(path: Optional[Path]) -> Optional[str]:
    if not path or not path.exists():
        return None
    mime = _mime_from_suffix(path.name)
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


async def _url_to_data_uri(url: str, client: httpx.AsyncClient) -> Optional[str]:
    try:
        r = await client.get(url)
        if r.status_code != 200 or not r.content:
            return None
        ctype = r.headers.get("content-type") or "application/octet-stream"
        b64 = base64.b64encode(r.content).decode("ascii")
        return f"data:{ctype};base64,{b64}"
    except Exception:
        return None


def _esc(v: Any) -> str:
    s = "" if v is None else str(v)
    return ihtml.escape(s)


def _nl2br(s: str) -> str:
    return _esc(s).replace("\r\n", "\n").replace("\n", "<br>")


def _img_tag(data_uri: Optional[str], cls: str, alt: str) -> str:
    if not data_uri:
        return ""
    return f'<img class="{cls}" src="{data_uri}" alt="{_esc(alt)}" />'


# -------------------------
# 角色表加载/解析
# -------------------------
def _load_character_map() -> Dict[int, Dict[str, str]]:
    raw = json.loads(CHAR_MAP_PATH.read_text(encoding="utf-8"))
    return {int(k): v for k, v in raw.items()}


def _resolve_character(query: str, cmap: Dict[int, Dict[str, str]]) -> Tuple[int, Dict[str, str]]:
    q = query.strip()
    if not q:
        raise ValueError("empty")

    if q.isdigit():
        cid = int(q)
        if cid in cmap:
            return cid, cmap[cid]
        raise ValueError("cid not found")

    q_low = q.lower()
    for cid, info in cmap.items():
        abbr = (info.get("abbr") or "").lower()
        if q_low == abbr:
            return cid, info
        if q == info.get("cn") or q == info.get("jp") or q == info.get("en"):
            return cid, info

    raise ValueError("not found")


def _pick_vs_chibi_id(cid: int) -> int:
    rng = VS_CHIBI_RANGES.get(cid)
    if not rng:
        return cid
    a, b = rng
    return random.randint(a, b)


def _unit_logo_path(cid: int) -> Optional[Path]:
    key = _unit_key_by_cid(cid)
    fn = UNIT_LOGO_FILE.get(key)
    if not fn:
        return None
    p = UNIT_CARD_DIR / fn
    return p if p.exists() else None


def _profile_id_candidates(cid: int) -> list[int]:
    """
    兼容两套 id：
    - 你的：VS=21-26
    - 另一套常见：VS=1-6，其它角色整体 +6
    """
    cands = [cid]
    if 1 <= cid <= 20:
        cands.append(cid + 6)
    if 21 <= cid <= 26:
        cands.append(cid - 20)

    out: list[int] = []
    seen = set()
    for x in cands:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


# -------------------------
# profile 缓存（避免每次拉远端 json）
# -------------------------
_PROFILE_CACHE: Optional[Dict[int, Dict[str, Any]]] = None
_PROFILE_CACHE_LOCK = asyncio.Lock()

PROFILE_LOCAL_CACHE = PLUGIN_DIR / "cache" / "characterProfiles.json"
PROFILE_LOCAL_CACHE.parent.mkdir(parents=True, exist_ok=True)


def _normalize_profile_payload(payload: Any) -> Optional[list]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("data", "items", "characterProfiles"):
            v = payload.get(key)
            if isinstance(v, list):
                return v
    return None


async def _get_profile_map(client: httpx.AsyncClient) -> Dict[int, Dict[str, Any]]:
    global _PROFILE_CACHE

    if _PROFILE_CACHE is not None and _PROFILE_CACHE:
        return _PROFILE_CACHE

    async with _PROFILE_CACHE_LOCK:
        if _PROFILE_CACHE is not None and _PROFILE_CACHE:
            return _PROFILE_CACHE

        async def fetch(url: str) -> Optional[list]:
            for i in range(3):
                try:
                    r = await client.get(url)
                    r.raise_for_status()
                    payload = r.json()
                    data = _normalize_profile_payload(payload)
                    if data:
                        try:
                            PROFILE_LOCAL_CACHE.write_text(
                                json.dumps(data, ensure_ascii=False),
                                encoding="utf-8",
                            )
                        except Exception:
                            pass
                        return data
                    return None
                except Exception as e:
                    logger.warning(f"[profile] fetch failed (try {i+1}/3): {url} -> {e!r}")
                    await asyncio.sleep(0.8 * (i + 1))
            return None

        data = await fetch(PROFILE_CN_URL)
        if not data:
            data = await fetch(PROFILE_JP_URL)

        if not data and PROFILE_LOCAL_CACHE.exists():
            try:
                payload = json.loads(PROFILE_LOCAL_CACHE.read_text(encoding="utf-8"))
                data = _normalize_profile_payload(payload)
            except Exception:
                data = None

        if not data:
            return {}

        mp: Dict[int, Dict[str, Any]] = {}
        for obj in data:
            if isinstance(obj, dict):
                pid = obj.get("characterId", obj.get("id"))
                if pid is None:
                    continue
                try:
                    mp[int(pid)] = obj
                except Exception:
                    continue

        if mp:
            _PROFILE_CACHE = mp
            return _PROFILE_CACHE
        return {}


# -------------------------
# 渲染 HTML -> PNG
# -------------------------
async def _render_character_html(
    cid: int,
    info: Dict[str, str],
    profile: Dict[str, Any],
    client: httpx.AsyncClient,
) -> str:
    name = info.get("cn") or info.get("jp") or info.get("en") or f"ID {cid}"
    hiragana = info.get("jp") or info.get("cn") or name

    trim_uri = await _url_to_data_uri(TRIM_URL_TPL.format(cid=cid), client)
    icon_uri = _file_to_data_uri(CHARA_ICON_DIR / f"chr_ts_{cid}.png")

    chibi_id = _pick_vs_chibi_id(cid)
    chibi_uri = _file_to_data_uri(CHIBI_DIR / f"{chibi_id}.webp")

    unit_key = _unit_key_by_cid(cid)
    unit_text = UNIT_NAME.get(unit_key, "Unknown")
    unit_logo_uri = _file_to_data_uri(_unit_logo_path(cid))

    wanted_keys = [
        "characterVoice", "birthday", "height", "school", "schoolYear",
        "hobby", "specialSkill", "favoriteFood", "hatedFood", "weak", "introduction"
    ]
    rows = []
    for k in wanted_keys:
        v = profile.get(k)
        if not v:
            continue
        label = PROFILE_LABEL_ZH.get(k, k)
        rows.append(f"<tr><td class='k'>{_esc(label)}</td><td class='v'>{_nl2br(str(v))}</td></tr>")

    profile_rows_html = "\n".join(rows) if rows else "<tr><td class='empty' colspan='2'>(未找到 profile)</td></tr>"

    tpl = Template(CHARACTER_CARD_HTML)
    return tpl.safe_substitute(
        cid=str(cid),
        name=_esc(name),
        hiragana=_esc(hiragana),
        unit_text=_esc(unit_text),
        trim_img=_img_tag(trim_uri, "trim", "character"),
        icon_img=_img_tag(icon_uri, "icon", "icon"),
        chibi_img=_img_tag(chibi_uri, "chibi", "chibi"),
        unit_logo_img=_img_tag(unit_logo_uri, "unit-logo", "unit-logo"),
        profile_rows=profile_rows_html,
    )


async def _html_to_png_bytes(html: str, width: int = 900) -> bytes:
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=["--no-sandbox"])
        try:
            page = await browser.new_page(
                viewport={"width": width, "height": 10},
                device_scale_factor=2,
            )
            await page.set_content(html, wait_until="load")
            await page.wait_for_function(
                "Array.from(document.images).every(img => img.complete)",
                timeout=20000,
            )
            await page.wait_for_timeout(80)
            return await page.screenshot(full_page=True, type="png")
        finally:
            await browser.close()


# =========================
# 查角色 Matcher
# =========================
_CHARA_RE = re.compile(r"^查角色\s+(.+)$")
chara_query = on_regex(_CHARA_RE, priority=10, block=True)


@chara_query.handle()
async def _(matcher: Matcher, event, bot):
    text = event.get_plaintext().strip()
    m = _CHARA_RE.match(text)
    if not m:
        await matcher.finish()

    q = m.group(1).strip()

    if not CHAR_MAP_PATH.exists():
        await matcher.finish(f"未找到 character_id.json：{CHAR_MAP_PATH}")

    cmap = _load_character_map()
    try:
        cid, info = _resolve_character(q, cmap)
    except ValueError:
        await matcher.finish("没找到角色，请输入缩写/中文名/日文名/英文名/数字ID")

    async with make_httpx_client() as client:
        profiles = await _get_profile_map(client)

        # 用多候选 ID 去找 profile（避免数据源 id 不一致）
        profile = {}
        for pid in _profile_id_candidates(cid):
            if pid in profiles:
                profile = profiles[pid]
                break

        html = await _render_character_html(cid, info, profile, client)
        png = await _html_to_png_bytes(html)

    await matcher.finish(MessageSegment.image(png))
