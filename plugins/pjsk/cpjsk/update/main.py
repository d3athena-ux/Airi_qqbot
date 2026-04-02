import os
import re
import json
import asyncio
from pathlib import Path
from typing import Iterable, Callable, List, Dict, Optional, Tuple, Any

import httpx
import aiofiles
from tqdm.asyncio import tqdm

# ===================== 你自己的路径配置 =====================
CARDS_DIR = Path(r"F:\download\mypjskbot\cpjsk\cards")
CHARTS_DIR = Path(r"F:\download\mypjskbot\cpjsk\music_charts")
EVENTS_DIR = Path(r"F:\download\mypjskbot\cpjsk\events")
JACKETS_DIR = Path(r"F:\download\mypjskbot\cpjsk\music_jackets")
CARDS_JSON_URL = "https://sekai-world.github.io/sekai-master-db-diff/cards.json"

WEBP_RIFF = b"RIFF"
WEBP_FOURCC = b"WEBP"

async def is_valid_webp(path: Path) -> bool:
    try:
        if not path.exists():
            return False
        if path.stat().st_size < 128:
            return False

        async with aiofiles.open(path, "rb") as f:
            head = await f.read(32)

        # 防止 HTML/错误页写进来
        low = head.lower()
        if b"<html" in low or b"<!doctype" in low:
            return False

        # WEBP: RIFF....WEBP
        if head[:4] != WEBP_RIFF:
            return False
        if len(head) < 12 or head[8:12] != WEBP_FOURCC:
            return False

        return True
    except Exception:
        return False

# name_list 输出到 cpjsk 根目录
OUTPUT_NAME_LIST_TXT = CARDS_DIR.parent / "name_list.txt"

# 歌曲名称输出：输出到 cpjsk 根目录
OUTPUT_MUSIC_NAME_TXT = CARDS_DIR.parent / "music_name.txt"

# ===================== 代理（Clash） =====================
# 不想走代理就改成 ""（空字符串）
PROXY_PORT = "7890"
if PROXY_PORT:
    os.environ["http_proxy"] = f"http://127.0.0.1:{PROXY_PORT}"
    os.environ["https_proxy"] = f"http://127.0.0.1:{PROXY_PORT}"
    os.environ["HTTP_PROXY"] = f"http://127.0.0.1:{PROXY_PORT}"
    os.environ["HTTPS_PROXY"] = f"http://127.0.0.1:{PROXY_PORT}"

CONCURRENCY = 16

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Referer": "https://sekai.best/",
    "Accept": "*/*",
}

# ===================== ✅ 统一 master db JSON 来源 =====================
MASTER_DB_BASE_CANDIDATES = [
    # 1) 优先：完整 master db（更适合做“卡号->元数据”一致性）
    "https://ghproxy.net/https://raw.githubusercontent.com/kotori8823/sekai-master-db/master",
    "https://cdn.jsdelivr.net/gh/kotori8823/sekai-master-db@master",
    "https://raw.githubusercontent.com/kotori8823/sekai-master-db/master",

    # 2) fallback：Sekai-World diff
    "https://ghproxy.net/https://raw.githubusercontent.com/Sekai-World/sekai-master-db-diff/main",
    "https://cdn.jsdelivr.net/gh/Sekai-World/sekai-master-db-diff@main",
    "https://sekai-world.github.io/sekai-master-db-diff",
]

_SELECTED_MASTER_DB_BASE: Optional[str] = None

def _join(base: str, filename: str) -> str:
    return f"{base.rstrip('/')}/{filename.lstrip('/')}"

async def _try_fetch_json_list(client: httpx.AsyncClient, url: str) -> list:
    r = await client.get(url, timeout=60.0)
    r.raise_for_status()
    j = r.json()
    if not isinstance(j, list):
        raise ValueError(f"JSON is not a list: {url}")
    return j

async def select_master_db_base(client: httpx.AsyncClient) -> str:
    global _SELECTED_MASTER_DB_BASE
    if _SELECTED_MASTER_DB_BASE:
        return _SELECTED_MASTER_DB_BASE

    last_err: Optional[Exception] = None
    for base in MASTER_DB_BASE_CANDIDATES:
        try:
            url = _join(base, "cards.json")
            cards = await _try_fetch_json_list(client, url)

            anchor_id = 1314
            anchor = next((c for c in cards if int(c.get("id", -1)) == anchor_id), None)
            anchor_char = anchor.get("characterId") if anchor else None
            print(f"[DEBUG] try MASTER_DB_BASE={base} anchor({anchor_id})={anchor_char}")

            _SELECTED_MASTER_DB_BASE = base
            print(f"[INFO] MASTER_DB_BASE selected: {base}")
            return base
        except Exception as e:
            last_err = e
            continue

    raise RuntimeError(f"All MASTER_DB_BASE candidates failed. Last error: {last_err}")

async def fetch_master_json(client: httpx.AsyncClient, filename: str) -> list:
    base = await select_master_db_base(client)
    url = _join(base, filename)
    return await _try_fetch_json_list(client, url)

async def fetch_json_any_base(client: httpx.AsyncClient, filename: str) -> Tuple[list, str]:
    """
    用于像 gameCharacters.json 这种：某些 base 可能没有文件。
    cards.json 必须用 fetch_master_json 保证一致，这里只给“辅助表”兜底用。
    """
    last_err: Optional[Exception] = None
    for base in MASTER_DB_BASE_CANDIDATES:
        try:
            url = _join(base, filename)
            data = await _try_fetch_json_list(client, url)
            return data, base
        except Exception as e:
            last_err = e
            continue
    raise RuntimeError(f"All bases failed for {filename}. Last error: {last_err}")

# ===================== ✅ 角色名字映射（按你给的表） =====================
# characterId -> (cn, abbr, romaji)
CHAR_CN_ABBR_ROMAJI: Dict[int, Tuple[str, str, str]] = {
    21: ("初音未来", "miku", "Hatsune Miku"),
    22: ("镜音铃", "rin", "Kagamine Rin"),
    23: ("镜音连", "len", "Kagamine Len"),
    24: ("巡音流歌", "luka", "Megurine Luka"),
    25: ("MEIKO", "meiko", "MEIKO"),
    26: ("KAITO", "kaito", "KAITO"),
    1: ("星乃一歌", "ick", "Hoshino Ichika"),
    2: ("天马咲希", "saki", "Tenma Saki"),
    3: ("望月穗波", "hnm", "Mochizuki Honami"),
    4: ("日野森志步", "shiho", "Hinomori Shiho"),
    5: ("花里实乃理", "mnr", "Hanasato Minori"),
    6: ("桐谷遥", "hrk", "Kiritani Haruka"),
    7: ("桃井爱莉", "airi", "Momoi Airi"),
    8: ("日野森雫", "szk", "Hinomori Shizuku"),
    9: ("小豆泽心羽", "Khn", "Azusawa Kohane"),
    10: ("白石杏", "an", "Shiraishi An"),
    11: ("东云彰人", "akt", "Shinonome Akito"),
    12: ("青柳冬弥", "toya", "Aoyagi Toya"),
    13: ("天马司", "tks", "Tenma Tsukasa"),
    14: ("凤笑梦", "emu", "Otori Emu"),
    15: ("草薙宁宁", "nene", "Kusanagi Nene"),
    16: ("神代类", "rui", "Kamishiro Rui"),
    17: ("宵崎奏", "knd", "Yoisaki Kanade"),
    18: ("朝比奈真冬", "mfy", "Asahina Mafuyu"),
    19: ("东云绘名", "ena", "Shinonome Ena"),
    20: ("晓山瑞希", "mzk", "Akiyama Mizuki"),
}

def jp_full_name(ch: dict) -> str:
    """
    gameCharacters.json 里通常是 firstName/givenName（日本语），也可能是 name（VS）
    """
    fn = (ch.get("firstName") or "").strip()
    gn = (ch.get("givenName") or "").strip()
    nm = (ch.get("name") or "").strip()
    if fn or gn:
        return f"{fn}{gn}"
    return nm

async def export_name_list(client: httpx.AsyncClient) -> Dict[str, int]:
    """
    生成 name_list.txt（不写表头，固定 5 列）
    每行：card_id\t中文名\t缩写名\t日语全名\t罗马音全名
    """
    cards = await fetch_master_json(client, "cards.json")

    # 角色日文全名来自 gameCharacters.json（如果当前 base 没有，就用其它 base 兜底）
    try:
        chars = await fetch_master_json(client, "gameCharacters.json")
        chars_source = "selected_base"
    except Exception:
        chars, base_used = await fetch_json_any_base(client, "gameCharacters.json")
        chars_source = f"fallback_base:{base_used}"

    jp_map: Dict[int, str] = {}
    for ch in chars:
        try:
            cid = int(ch.get("id"))
        except Exception:
            continue
        jp_map[cid] = jp_full_name(ch)

    card_to_char: Dict[int, int] = {}
    max_id = 0
    for c in cards:
        try:
            card_id = int(c.get("id"))
        except Exception:
            continue
        max_id = max(max_id, card_id)

        raw_char = c.get("characterId")
        if raw_char is None:
            raw_char = c.get("gameCharacterId")
        try:
            char_id = int(raw_char) if raw_char is not None else 0
        except Exception:
            char_id = 0

        card_to_char[card_id] = char_id

    missing_cards = 0
    missing_chars = 0

    lines: List[str] = []
    for card_id in range(1, max_id + 1):
        char_id = card_to_char.get(card_id)
        if char_id is None:
            missing_cards += 1
            lines.append(f"{card_id}\t\t\t\t")
            continue

        cn, abbr, romaji = CHAR_CN_ABBR_ROMAJI.get(char_id, ("", "", ""))
        jp = jp_map.get(char_id, "")

        if not (cn or abbr or jp or romaji):
            missing_chars += 1

        # ✅ 永远 5 列：不会再出现只有 “8” 的残缺行
        lines.append(f"{card_id}\t{cn}\t{abbr}\t{jp}\t{romaji}")

    OUTPUT_NAME_LIST_TXT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUTPUT_NAME_LIST_TXT.with_suffix(".tmp")
    async with aiofiles.open(tmp, "w", encoding="utf-8", newline="\n") as f:
        await f.write("\n".join(lines) + "\n")
    tmp.replace(OUTPUT_NAME_LIST_TXT)

    print(f"[INFO] name_list written: {OUTPUT_NAME_LIST_TXT} (chars_source={chars_source})")
    return {
        "max_card_id": max_id,
        "lines": len(lines),
        "missing_cards": missing_cards,
        "missing_char_rows": missing_chars,
    }

# ===================== 下载源策略 =====================

DOWNLOAD_STRATEGIES_GENERAL = [
    ("https://storage.sekai.best/sekai-jp-assets", False),
    ("https://storage.sekai.best/sekai-assets", True),
    ("https://assets.pjsek.ai/file/pjsekai-assets", True),
]

DOWNLOAD_STRATEGIES_CHARTS = [
    ("https://asset3.pjsekai.moe", False),
    *DOWNLOAD_STRATEGIES_GENERAL,
]

# ===================== 校验 =====================
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

async def is_valid_png(path: Path) -> bool:
    try:
        if not path.exists():
            return False
        st = path.stat()
        if st.st_size < 64:
            return False

        async with aiofiles.open(path, "rb") as f:
            head = await f.read(8)
            if head != PNG_MAGIC:
                return False

            await f.seek(max(st.st_size - 12, 0))
            tail = await f.read(12)
            if len(tail) == 12 and tail[4:8] != b"IEND":
                return False

        return True
    except Exception:
        return False

async def is_valid_text(path: Path) -> bool:
    try:
        if not path.exists():
            return False
        if path.stat().st_size < 200:
            return False
        async with aiofiles.open(path, "rb") as f:
            head = await f.read(512)
        s = head.decode("utf-8", errors="ignore").lower()
        if "<html" in s or "<!doctype" in s:
            return False
        return True
    except Exception:
        return False

# ===================== 下载核心（多 URL 候选 + 流式写入 + 校验） =====================
async def stream_download(
    client: httpx.AsyncClient,
    url: str,
    save_path: Path,
    *,
    validator: Callable[[Path], "asyncio.Future[bool]"],
    timeout: float = 120.0,
) -> bool:
    save_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = save_path.with_suffix(save_path.suffix + ".part")

    try:
        async with client.stream("GET", url, timeout=timeout) as resp:
            if resp.status_code != 200:
                return False

            async with aiofiles.open(tmp_path, "wb") as f:
                async for chunk in resp.aiter_bytes():
                    if chunk:
                        await f.write(chunk)

        tmp_path.replace(save_path)
        ok = await validator(save_path)
        if not ok:
            try:
                save_path.unlink(missing_ok=True)
            except Exception:
                pass
        return ok

    except (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.ConnectError, httpx.RemoteProtocolError):
        return False
    except Exception:
        return False
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass


def _validator_by_suffix(save_path: Path) -> Callable[[Path], "asyncio.Future[bool]"]:
    suf = save_path.suffix.lower()
    if suf == ".png":
        return is_valid_png
    if suf == ".webp":
        return is_valid_webp
    # 兜底：当成图片，至少不允许 html
    return is_valid_webp

async def download_first_ok_autoext(
    client: httpx.AsyncClient,
    urls: Iterable[str],
    save_stem: Path,
) -> Tuple[str, Optional[Path]]:
    """
    urls 里可能同时有 .webp / .png
    - save_stem 形如 CARDS_DIR / f"{id}_normal"（没有后缀）
    返回 (status, saved_path)
    """
    # 如果已经存在任意一种格式且有效，直接跳过
    for ext, validator in ((".webp", is_valid_webp), (".png", is_valid_png)):
        p = save_stem.with_suffix(ext)
        if await validator(p):
            return "skipped", p

    for url in urls:
        ext = ".webp" if url.lower().endswith(".webp") else ".png" if url.lower().endswith(".png") else ""
        if not ext:
            # 默认按 webp 尝试落盘
            ext = ".webp"

        save_path = save_stem.with_suffix(ext)
        validator = _validator_by_suffix(save_path)

        ok = await stream_download(client, url, save_path, validator=validator)
        if ok:
            return "success", save_path

    return "fail", None


def _with_rip_suffix(filename: str) -> str:
    if "_rip" in filename:
        return filename
    if "." not in filename:
        return filename + "_rip"
    base, ext = filename.rsplit(".", 1)
    return f"{base}_rip.{ext}"

def candidate_urls_for_asset(rel_dir: str, filename: str, *, strategies=None) -> List[str]:
    if strategies is None:
        strategies = DOWNLOAD_STRATEGIES_GENERAL

    urls = []
    for host, need_rip in strategies:
        fn = _with_rip_suffix(filename) if need_rip else filename
        urls.append(f"{host}/{rel_dir}/{fn}")

    for host, _ in strategies:
        urls.append(f"{host}/{rel_dir}/{_with_rip_suffix(filename)}")

    seen = set()
    out = []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out

async def download_first_ok(
    client: httpx.AsyncClient,
    urls: Iterable[str],
    save_path: Path,
    *,
    validator: Callable[[Path], "asyncio.Future[bool]"],
) -> str:
    if await validator(save_path):
        return "skipped"
    for url in urls:
        ok = await stream_download(client, url, save_path, validator=validator)
        if ok:
            return "success"
    return "fail"

# ===================== BPM：不落盘，从内存解析 =====================
def _safe_decode(b: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp932", "shift_jis"):
        try:
            return b.decode(enc)
        except Exception:
            pass
    return b.decode("utf-8", errors="ignore")

async def fetch_bytes_first_ok(
    client: httpx.AsyncClient,
    urls: Iterable[str],
    *,
    timeout: float = 30.0,
) -> Optional[bytes]:
    for url in urls:
        try:
            r = await client.get(url, timeout=timeout)
            if r.status_code == 200 and r.content:
                return r.content
        except Exception:
            continue
    return None

def chart_candidate_urls(music_id: int, difficulty: str, ext: str, *, strategies=None) -> List[str]:
    if strategies is None:
        strategies = DOWNLOAD_STRATEGIES_CHARTS

    pad4 = str(music_id).zfill(4)
    rel_rip = f"music/music_score/{pad4}_01_rip"
    rel_norip = f"music/music_score/{pad4}_01"
    fn = f"{difficulty}.{ext}"

    urls = []
    for host, _ in strategies:
        urls.append(f"{host}/{rel_rip}/{fn}")
    for host, _ in strategies:
        urls.append(f"{host}/{rel_norip}/{fn}")

    seen = set()
    out = []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out

def parse_bpm_from_chart_text(text: str) -> Optional[float]:
    patterns = [
        r"(?im)^\s*#BPM(?:\w+)?\s*[:\t ]\s*([0-9]+(?:\.[0-9]+)?)\s*$",
        r"(?im)^\s*BPM\s*[:=]\s*([0-9]+(?:\.[0-9]+)?)\s*$",
        r"(?im)\bBPM\b\s*[:=]\s*([0-9]+(?:\.[0-9]+)?)",
        r"(?im)\bbpm\b\s*[:= ]\s*([0-9]+(?:\.[0-9]+)?)",
        r"(?im)\btempo\b\s*[:= ]\s*([0-9]+(?:\.[0-9]+)?)",
    ]

    candidates: List[float] = []
    for pat in patterns:
        for m in re.finditer(pat, text):
            try:
                v = float(m.group(1))
                if 30.0 <= v <= 400.0:
                    candidates.append(v)
            except Exception:
                pass

    if candidates:
        return candidates[0]

    for m in re.finditer(r"([0-9]{2,3}(?:\.[0-9]+)?)", text):
        try:
            v = float(m.group(1))
            if 30.0 <= v <= 400.0:
                return v
        except Exception:
            continue
    return None

def _format_bpm(bpm: Optional[float]) -> str:
    if bpm is None:
        return ""
    if abs(bpm - round(bpm)) < 1e-6:
        return str(int(round(bpm)))
    return f"{bpm:.3f}".rstrip("0").rstrip(".")

def _extract_bpm_from_music_json(m: dict) -> Optional[float]:
    for key in ("bpm", "musicBpm", "beatPerMinute", "defaultBpm", "baseBpm"):
        if key in m and m.get(key) is not None:
            try:
                v = float(m[key])
                if 30.0 <= v <= 400.0:
                    return v
            except Exception:
                pass
    return None

async def build_bpm_map(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    musics: List[dict],
    existing_bpm_by_id: Dict[int, str],
) -> Tuple[Dict[int, str], Dict[str, int]]:
    bpm_str_by_id: Dict[int, str] = {}
    need_fetch_ids: List[int] = []

    for m in musics:
        mid = m.get("id")
        if mid is None:
            continue
        try:
            mid_int = int(mid)
        except Exception:
            continue

        bpm0 = _extract_bpm_from_music_json(m)
        if bpm0 is not None:
            bpm_str_by_id[mid_int] = _format_bpm(bpm0)
        else:
            if mid_int in existing_bpm_by_id and existing_bpm_by_id[mid_int].strip():
                bpm_str_by_id[mid_int] = existing_bpm_by_id[mid_int].strip()
            else:
                need_fetch_ids.append(mid_int)

    stat = {
        "from_musics_json": sum(1 for _ in bpm_str_by_id.values() if _),
        "need_chart_probe": len(need_fetch_ids),
        "chart_found": 0,
        "still_empty": 0,
    }

    diffs = ["master", "expert", "hard", "normal", "easy", "append"]
    exts = ["txt", "sus"]

    async def one(mid: int) -> Tuple[int, str]:
        if mid in bpm_str_by_id and bpm_str_by_id[mid].strip():
            return mid, bpm_str_by_id[mid].strip()

        for diff in diffs:
            for ext in exts:
                urls = chart_candidate_urls(mid, diff, ext, strategies=DOWNLOAD_STRATEGIES_CHARTS)
                async with sem:
                    b = await fetch_bytes_first_ok(client, urls, timeout=25.0)
                if not b:
                    continue
                text = _safe_decode(b)
                bpm = parse_bpm_from_chart_text(text)
                if bpm is not None:
                    return mid, _format_bpm(bpm)
        return mid, ""

    jobs = [one(mid) for mid in need_fetch_ids]
    results: List[Tuple[int, str]] = []

    for f in tqdm(asyncio.as_completed(jobs), total=len(jobs), unit="bpm", ncols=90, desc="BPM"):
        results.append(await f)

    for mid, bpm_str in results:
        if bpm_str.strip():
            bpm_str_by_id[mid] = bpm_str.strip()
            stat["chart_found"] += 1
        else:
            if mid in existing_bpm_by_id and existing_bpm_by_id[mid].strip():
                bpm_str_by_id[mid] = existing_bpm_by_id[mid].strip()
            else:
                bpm_str_by_id[mid] = ""
                stat["still_empty"] += 1

    return bpm_str_by_id, stat

# ===================== 卡面/活动/封面 =====================
def parse_rarity(card: dict) -> int:
    v = str(card.get("cardRarityType", ""))
    m = re.search(r"(\d+)", v)
    return int(m.group(1)) if m else 1

def parse_rarity(card: dict) -> int:
    v = str(card.get("cardRarityType", "") or card.get("rarity", ""))
    m = re.search(r"(\d+)", v)
    return int(m.group(1)) if m else 1

def _card_candidate_urls(asset: str, filename: str) -> List[str]:
    """
    优先 storage.sekai.best，其次 pjsek.ai（有时需要 _rip）
    """
    # 你提供的主站
    base1 = "https://storage.sekai.best/sekai-jp-assets"
    base2 = "https://storage.sekai.best/sekai-assets"
    base3 = "https://assets.pjsek.ai/file/pjsekai-assets"

    rel1 = f"character/member/{asset}/{filename}"
    rel2 = f"character/member/{asset}_rip/{filename}"  # pjsek.ai 经常需要 _rip

    urls = [
        f"{base1}/{rel1}",
        f"{base2}/{rel1}",
        f"{base3}/{rel2}",
        f"{base3}/{rel1}",
    ]

    # 去重
    seen = set()
    out = []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out

async def update_cards(client: httpx.AsyncClient, sem: asyncio.Semaphore) -> Dict[str, Any]:
    """
    从 sekai-world diff 的 cards.json 拉元数据，然后下载：
    - normal: card_normal.webp（失败再试 card_normal.png）
    - after : card_after_training.webp（失败再试 card_after_training.png）
    下载失败会记录 card_id，最后输出/写文件，方便你手动补。
    """
    r = await client.get(CARDS_JSON_URL, timeout=60.0)
    r.raise_for_status()
    cards = r.json()
    if not isinstance(cards, list):
        raise RuntimeError("cards.json is not a list")

    # 文件名候选：优先 webp，兜底 png
    NORMAL_NAMES = ["card_normal.webp", "card_normal.png"]
    AFTER_NAMES  = ["card_after_training.webp", "card_after_training.png"]

    fail_normal: List[int] = []
    fail_after: List[int] = []
    partial: List[int] = []

    async def one(card: dict) -> str:
        cid = card.get("id")
        asset = card.get("assetbundleName")
        if cid is None or not asset:
            return "skip_meta"

        try:
            card_id = int(cid)
        except Exception:
            return "skip_meta"

        rarity = parse_rarity(card)

        normal_stem = CARDS_DIR / f"{card_id}_normal"
        after_stem  = CARDS_DIR / f"{card_id}_after"

        # normal
        normal_urls = []
        for fn in NORMAL_NAMES:
            normal_urls += _card_candidate_urls(asset, fn)

        # after（稀有度>=3 才需要）
        after_urls = []
        if rarity >= 3:
            for fn in AFTER_NAMES:
                after_urls += _card_candidate_urls(asset, fn)

        async with sem:
            st1, _p1 = await download_first_ok_autoext(client, normal_urls, normal_stem)

        st2 = "skip"
        if after_urls:
            async with sem:
                st2, _p2 = await download_first_ok_autoext(client, after_urls, after_stem)

        # 统计失败编号
        if st1 == "fail" and not after_urls:
            fail_normal.append(card_id)
            return "fail_normal"

        if after_urls:
            if st1 == "fail" and st2 == "fail":
                fail_normal.append(card_id)
                fail_after.append(card_id)
                return "fail_both"
            if st1 == "fail":
                fail_normal.append(card_id)
                partial.append(card_id)
                return "partial"
            if st2 == "fail":
                fail_after.append(card_id)
                partial.append(card_id)
                return "partial"

        return "success" if (st1 == "success" or st2 == "success") else "skipped"

    jobs = [one(c) for c in cards]
    results: List[str] = []
    for f in tqdm(asyncio.as_completed(jobs), total=len(jobs), unit="card", ncols=90, desc="Cards"):
        results.append(await f)

    # 输出失败列表（你要手动补）
    fail_all = sorted(set(fail_normal) | set(fail_after))
    if fail_all:
        out_path = CARDS_DIR.parent / "failed_cards.txt"
        out_path.write_text("\n".join(map(str, fail_all)) + "\n", encoding="utf-8")
        print(f"[WARN] failed cards count={len(fail_all)} written -> {out_path}")
        print(f"[WARN] failed ids (first 50): {fail_all[:50]}")

    return {
        "summary": {k: results.count(k) for k in set(results)},
        "fail_normal": sorted(set(fail_normal)),
        "fail_after": sorted(set(fail_after)),
        "partial": sorted(set(partial)),
        "failed_file": str((CARDS_DIR.parent / "failed_cards.txt")) if fail_all else "",
    }

async def update_events(client: httpx.AsyncClient, sem: asyncio.Semaphore) -> Dict[str, int]:
    events = await fetch_master_json(client, "events.json")
    jobs = []

    async def one(ev: dict) -> str:
        eid = ev.get("id")
        asset = ev.get("assetbundleName")
        if not eid or not asset:
            return "skip_meta"

        urls = [
            f"https://storage.sekai.best/sekai-jp-assets/home/banner/{asset}/logo.png",
            f"https://assets.pjsek.ai/file/pjsekai-assets/home/banner/{asset}_rip/logo.png",
        ]
        urls += candidate_urls_for_asset(f"home/banner/{asset}", "logo.png", strategies=DOWNLOAD_STRATEGIES_GENERAL)

        out = EVENTS_DIR / f"{eid}_{asset}.png"
        async with sem:
            return await download_first_ok(client, urls, out, validator=is_valid_png)

    for e in events:
        jobs.append(one(e))

    results = []
    for f in tqdm(asyncio.as_completed(jobs), total=len(jobs), unit="evt", ncols=90, desc="Events"):
        results.append(await f)

    return {k: results.count(k) for k in set(results)}

async def update_jackets(client: httpx.AsyncClient, sem: asyncio.Semaphore) -> Dict[str, int]:
    musics = await fetch_master_json(client, "musics.json")
    jobs = []

    async def one(m: dict) -> str:
        mid = m.get("id")
        if not mid:
            return "skip_meta"

        asset = f"jacket_s_{str(mid).zfill(3)}"
        urls = [
            f"https://storage.sekai.best/sekai-jp-assets/music/jacket/{asset}/{asset}.png",
            f"https://assets.pjsek.ai/file/pjsekai-assets/music/jacket/{asset}_rip/{asset}.png",
        ]
        urls += candidate_urls_for_asset(f"music/jacket/{asset}", f"{asset}.png", strategies=DOWNLOAD_STRATEGIES_CHARTS)

        out = JACKETS_DIR / f"{mid}.png"
        async with sem:
            return await download_first_ok(client, urls, out, validator=is_valid_png)

    for m in musics:
        jobs.append(one(m))

    results = []
    for f in tqdm(asyncio.as_completed(jobs), total=len(jobs), unit="jkt", ncols=90, desc="Jackets"):
        results.append(await f)

    return {k: results.count(k) for k in set(results)}

# ===================== 谱面落盘更新（SUS） =====================
async def update_music_charts(client: httpx.AsyncClient, sem: asyncio.Semaphore) -> Dict[str, int]:
    music_diffs = await fetch_master_json(client, "musicDifficulties.json")
    jobs = []

    async def one(md: dict) -> str:
        mid = md.get("musicId")
        diff = md.get("musicDifficulty")
        if not mid or not diff:
            return "skip_meta"

        out = CHARTS_DIR / f"{mid}_{diff}.sus"
        urls = chart_candidate_urls(int(mid), str(diff), "sus", strategies=DOWNLOAD_STRATEGIES_CHARTS)

        async with sem:
            return await download_first_ok(client, urls, out, validator=is_valid_text)

    for md in music_diffs:
        jobs.append(one(md))

    results = []
    for f in tqdm(asyncio.as_completed(jobs), total=len(jobs), unit="chart", ncols=90, desc="Charts(SUS)"):
        results.append(await f)

    return {k: results.count(k) for k in set(results)}

# ===================== music_name.txt：不清空，保留旧值并补 BPM =====================
async def read_existing_music_txt(path: Path) -> Tuple[List[int], Dict[int, str], Dict[int, str], Dict[int, str]]:
    if not path.exists():
        return [], {}, {}, {}

    existing_order: List[int] = []
    existing_name_by_id: Dict[int, str] = {}
    existing_bpm_by_id: Dict[int, str] = {}
    existing_alias_by_id: Dict[int, str] = {}

    seen = set()
    try:
        async with aiofiles.open(path, "r", encoding="utf-8", errors="ignore") as f:
            async for line in f:
                line = line.rstrip("\n")
                if not line.strip():
                    continue

                if line.lower().startswith("id\t") or line.lower().startswith("id,"):
                    continue

                parts = line.split("\t")
                if len(parts) < 1:
                    continue

                try:
                    mid = int(parts[0])
                except Exception:
                    continue

                if mid not in seen:
                    seen.add(mid)
                    existing_order.append(mid)

                if len(parts) >= 2:
                    existing_name_by_id[mid] = parts[1]
                if len(parts) >= 3:
                    bpm_str = parts[2].strip()
                    if bpm_str:
                        existing_bpm_by_id[mid] = bpm_str
                if len(parts) >= 4:
                    aliases = "\t".join(parts[3:]).strip()
                    if aliases:
                        existing_alias_by_id[mid] = aliases

    except Exception:
        return [], {}, {}, {}

    return existing_order, existing_name_by_id, existing_bpm_by_id, existing_alias_by_id

async def export_music_names_with_bpm(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
) -> Tuple[str, Dict[str, int]]:
    musics = await fetch_master_json(client, "musics.json")

    existing_order, existing_name_by_id, existing_bpm_by_id, existing_alias_by_id = await read_existing_music_txt(OUTPUT_MUSIC_NAME_TXT)
    bpm_map, bpm_stat = await build_bpm_map(client, sem, musics, existing_bpm_by_id)

    musics_map: Dict[int, str] = {}
    for m in musics:
        if m.get("id") is None or m.get("title") is None:
            continue
        try:
            mid = int(m["id"])
        except Exception:
            continue
        musics_map[mid] = str(m["title"])

    lines: List[str] = []
    lines.append("id\tname\tbpm\taliases")
    written = set()

    def make_line(mid: int, name: str, bpm_str: str, aliases: str) -> str:
        return f"{mid}\t{name}\t{bpm_str}\t{aliases}"

    for mid in existing_order:
        aliases = existing_alias_by_id.get(mid, "")
        if mid in musics_map:
            name = musics_map[mid]
            bpm_str = bpm_map.get(mid, "")
            lines.append(make_line(mid, name, bpm_str, aliases))
            written.add(mid)
        else:
            name = existing_name_by_id.get(mid, "")
            bpm_str = existing_bpm_by_id.get(mid, "")
            lines.append(make_line(mid, name, bpm_str, aliases))
            written.add(mid)

    for mid in sorted(musics_map.keys()):
        if mid in written:
            continue
        name = musics_map[mid]
        bpm_str = bpm_map.get(mid, "")
        aliases = existing_alias_by_id.get(mid, "")
        lines.append(make_line(mid, name, bpm_str, aliases))

    OUTPUT_MUSIC_NAME_TXT.parent.mkdir(parents=True, exist_ok=True)

    tmp_path = OUTPUT_MUSIC_NAME_TXT.with_suffix(OUTPUT_MUSIC_NAME_TXT.suffix + ".tmp")
    async with aiofiles.open(tmp_path, "w", encoding="utf-8") as f:
        await f.write("\n".join(lines) + "\n")
    tmp_path.replace(OUTPUT_MUSIC_NAME_TXT)

    return str(OUTPUT_MUSIC_NAME_TXT), bpm_stat

# ===================== 主入口：一键更新 =====================
async def update_all(
    do_cards: bool = True,
    do_events: bool = True,
    do_jackets: bool = True,
    do_charts: bool = True,
    do_names_bpm: bool = True,
    do_name_list: bool = True,   # ✅ 新增：一键生成 name_list.txt
):
    for d in [CARDS_DIR, EVENTS_DIR, JACKETS_DIR, CHARTS_DIR]:
        d.mkdir(parents=True, exist_ok=True)

    limits = httpx.Limits(max_keepalive_connections=CONCURRENCY, max_connections=CONCURRENCY)
    timeout = httpx.Timeout(connect=15.0, read=180.0, write=60.0, pool=60.0)
    sem = asyncio.Semaphore(CONCURRENCY)

    async with httpx.AsyncClient(
        headers=HEADERS,
        limits=limits,
        timeout=timeout,
        follow_redirects=True,
        trust_env=True,
        verify=False,
        http2=False,
    ) as client:
        summary = {}

        # ✅ 只选一次 master db base，保证全程一致
        await select_master_db_base(client)

        if do_name_list:
            summary["name_list"] = await export_name_list(client)

        if do_cards:
            summary["cards"] = await update_cards(client, sem)
        if do_events:
            summary["events"] = await update_events(client, sem)
        if do_jackets:
            summary["jackets"] = await update_jackets(client, sem)
        if do_charts:
            summary["charts"] = await update_music_charts(client, sem)
        if do_names_bpm:
            out, bpm_stat = await export_music_names_with_bpm(client, sem)
            summary["music_name_txt"] = out
            summary["bpm_stat"] = bpm_stat

        print("\n========== UPDATE SUMMARY ==========")
        print(json.dumps(summary, ensure_ascii=False, indent=2))

if __name__ == "__main__":
    if os.name == "nt":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(update_all())
