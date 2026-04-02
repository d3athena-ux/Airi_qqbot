from __future__ import annotations

import asyncio
import hashlib
import html
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from nonebot import get_driver, logger, on_regex
from nonebot.adapters.onebot.v11 import Bot, Event, Message, MessageSegment
from nonebot.exception import ActionFailed
from nonebot.params import RegexGroup


plugin_root = Path(__file__).resolve().parent
cache_dir = plugin_root / "cache"
cache_dir.mkdir(parents=True, exist_ok=True)
cache_file = cache_dir / "music_cache.json"


def _get_config(name: str, default: Any) -> Any:
    return getattr(get_driver().config, name, default)


NETEASE_SEARCH_URL = _get_config("music_search_url", "https://music.163.com/api/search/get/web")
LX_API_URL = _get_config("music_lx_api_url", "https://88.lxmusic.xn--fiqs8s")
LX_API_KEY = _get_config("music_lx_api_key", "lxmusic")
LX_SECRET_KEY = _get_config("music_lx_secret_key", "JaJ?a7Nwk_Fgj?2o:znAkst")
LX_SCRIPT_MD5 = _get_config("music_lx_script_md5", "1888f9865338afe6d5534b35171c61a4")

DEFAULT_SOURCE = _get_config("music_default_source", "wy")
DEFAULT_QUALITY = _get_config("music_default_quality", "128k")
SOURCE_PRIORITY_RAW = _get_config("music_source_priority", "wy,kw,tx,mg,kg")
SEARCH_SOURCES_RAW = _get_config("music_search_sources", SOURCE_PRIORITY_RAW)
QUALITY_PRIORITY_RAW = _get_config("music_quality_priority", "320k,128k")

SEND_MODE = _get_config("music_send_mode", "card")
CARD_MODE = _get_config("music_card_mode", "platform163")
ENABLE_RECORD_FALLBACK = str(_get_config("music_enable_record_fallback", "true")).lower() == "true"
APPEND_RECORD_AFTER_CARD = str(_get_config("music_append_record_after_card", "true")).lower() == "true"

SEARCH_LIMIT = int(_get_config("music_search_limit", 3))
SEARCH_PER_SOURCE = int(_get_config("music_search_per_source", 8))
SEARCH_FETCH_LIMIT = int(_get_config("music_search_fetch_limit", 12))
HTTP_TIMEOUT = float(_get_config("music_http_timeout", 15))

SEARCH_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer": "https://music.163.com/",
    "Content-Type": "application/x-www-form-urlencoded",
}
LX_HEADERS = {
    "accept": "application/json",
    "x-request-key": LX_API_KEY,
    "user-agent": "lx-music-mobile/2.0.0",
}

BAD_TITLE_KEYWORDS = (
    "伴奏",
    "dj",
    "cover",
    "翻唱",
    "纯音乐",
    "铃声",
    "片段",
    "剪辑",
    "remix",
    "live",
    "现场",
    "版",
    "温柔女声",
    "男声版",
    "女声版",
    "童声",
    "加速",
    "降速",
    "钢琴版",
    "吉他版",
    "片段版",
    "纯享版",
    "伴唱",
)

SOURCE_LABELS = {
    "wy": "网易云",
    "tx": "QQ音乐",
    "kw": "酷我",
    "kg": "酷狗",
    "mg": "咪咕",
}


@dataclass
class SongCandidate:
    query: str
    source: str
    songmid: str
    title: str
    artist: str
    album: str = ""
    image: str = ""
    page_url: str = ""
    quality: str = DEFAULT_QUALITY
    audio_url: str = ""
    duration_ms: int = 0
    aliases: dict[str, dict[str, str]] = field(default_factory=dict)
    from_cache: bool = False


pending_choices: dict[str, list[SongCandidate]] = {}

song_matcher = on_regex(r"^(?:点歌|点播)\s+(.+)$", priority=5, block=True)
choice_matcher = on_regex(r"^(?:点\s*)?([123])$", priority=5, block=True)


def normalize_query(text: str) -> str:
    text = html.unescape(text or "")
    return re.sub(r"\s+", " ", text.strip()).lower()


def normalize_compare_text(text: str) -> str:
    text = normalize_query(text)
    return re.sub(r"[\s'\"`~!！@#￥$%^&*()（）_\-+=\[\]{}|\\/:;；,.，<>?、·]+", "", text)


def session_key(event: Event) -> str:
    user_id = getattr(event, "user_id", "unknown")
    group_id = getattr(event, "group_id", None)
    return f"group:{group_id}:user:{user_id}" if group_id else f"private:{user_id}"


def load_cache() -> dict[str, Any]:
    if not cache_file.exists():
        return {}
    try:
        return json.loads(cache_file.read_text("utf-8"))
    except Exception as exc:
        logger.warning(f"[music] 读取缓存失败: {exc}")
        return {}


def save_cache(data: dict[str, Any]) -> None:
    cache_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")


def get_cached_song(query: str) -> SongCandidate | None:
    cache = load_cache()
    item = cache.get(normalize_query(query))
    if not item:
        return None
    try:
        return SongCandidate(**item, from_cache=True)
    except TypeError:
        logger.warning("[music] 缓存字段与当前版本不兼容，已忽略旧缓存")
        return None


def put_cached_song(song: SongCandidate) -> None:
    cache = load_cache()
    data = asdict(song)
    data.pop("from_cache", None)
    data["updated_at"] = datetime.now().isoformat(timespec="seconds")
    cache[normalize_query(song.query)] = data
    save_cache(cache)


def build_lx_sign(request_path: str) -> str:
    raw = f"{request_path}{LX_SCRIPT_MD5}{LX_SECRET_KEY}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _split_csv_config(value: str | list[str] | tuple[str, ...], default: list[str]) -> list[str]:
    if isinstance(value, (list, tuple)):
        items = [str(v).strip() for v in value if str(v).strip()]
    else:
        items = [v.strip() for v in str(value).split(",") if v.strip()]
    return items or default


def get_source_priority(song: SongCandidate | None = None) -> list[str]:
    base = _split_csv_config(SOURCE_PRIORITY_RAW, [DEFAULT_SOURCE, "kw", "tx", "mg", "kg"])
    if song and song.source:
        return [song.source] + [x for x in base if x != song.source]
    return base


def get_search_sources() -> list[str]:
    return _split_csv_config(SEARCH_SOURCES_RAW, get_source_priority())


def get_quality_priority(song: SongCandidate | None = None) -> list[str]:
    base = _split_csv_config(QUALITY_PRIORITY_RAW, [DEFAULT_QUALITY, "128k"])
    if song and song.quality:
        return [song.quality] + [x for x in base if x != song.quality]
    return base


def format_play_time(seconds: int | float | str | None) -> str:
    try:
        seconds = int(float(seconds or 0))
    except Exception:
        seconds = 0
    if seconds < 0:
        seconds = 0
    m, s = divmod(seconds, 60)
    return f"{m}:{s:02d}"


def duration_to_ms(value: Any) -> int:
    if value is None:
        return 0
    try:
        if isinstance(value, str):
            value = value.strip()
            if ":" in value:
                parts = [int(p) for p in value.split(":")]
                total = 0
                unit = 1
                while parts:
                    total += parts.pop() * unit
                    unit *= 60
                return total * 1000
            value = int(float(value))
        else:
            value = int(float(value))
    except Exception:
        return 0
    if value <= 0:
        return 0
    if value < 1000:
        return value * 1000
    return value


def _source_rank(source: str) -> int:
    try:
        return get_search_sources().index(source)
    except ValueError:
        return 999


def _join_artist(value: Any) -> str:
    if isinstance(value, str):
        return html.unescape(value).strip()
    if isinstance(value, list):
        names: list[str] = []
        for item in value:
            if isinstance(item, str) and item.strip():
                names.append(html.unescape(item).strip())
            elif isinstance(item, dict):
                name = item.get("name") or item.get("artist") or item.get("singerName")
                if name:
                    names.append(html.unescape(str(name)).strip())
        return "/".join([x for x in names if x])
    return ""


def _build_page_url(source: str, songmid: str, extra: dict[str, str] | None = None) -> str:
    extra = extra or {}
    if source == "wy":
        return f"https://music.163.com/#/song?id={songmid}"
    if source == "tx":
        return f"https://y.qq.com/n/ryqq/songDetail/{songmid}"
    if source == "kw":
        return f"https://www.kuwo.cn/play_detail/{songmid}"
    if source == "kg":
        hash_value = extra.get("hash") or songmid
        return f"https://www.kugou.com/song/#hash={hash_value}"
    if source == "mg":
        return f"https://music.migu.cn/v3/music/song/{songmid}"
    return ""


def _make_candidate(
    *,
    query: str,
    source: str,
    songmid: str,
    title: str,
    artist: str,
    album: str = "",
    image: str = "",
    duration_ms: int = 0,
    hash_id: str = "",
    copyright_id: str = "",
) -> SongCandidate:
    source = source.strip()
    songmid = str(songmid).strip()
    title = html.unescape(str(title or "").strip())
    artist = html.unescape(str(artist or "").strip()) or "未知歌手"
    album = html.unescape(str(album or "").strip())
    image = str(image or "").strip()
    alias = {
        "songmid": songmid,
        "hash": str(hash_id or "").strip(),
        "copyright_id": str(copyright_id or "").strip(),
        "page_url": _build_page_url(source, songmid, {"hash": str(hash_id or "").strip()}),
        "image": image,
    }
    return SongCandidate(
        query=query,
        source=source,
        songmid=songmid,
        title=title,
        artist=artist,
        album=album,
        image=image,
        page_url=alias["page_url"],
        quality=DEFAULT_QUALITY,
        duration_ms=duration_ms,
        aliases={source: alias},
    )


def _candidate_score(song: SongCandidate) -> int:
    q = normalize_compare_text(song.query)
    t = normalize_compare_text(song.title)
    a = normalize_compare_text(song.artist)
    album = normalize_compare_text(song.album)

    score = 0
    if t == q:
        score += 10000
    elif q and q in t:
        score += 3200

    extra_len = max(0, len(t) - len(q))
    score -= extra_len * 3

    if q and q in album:
        score += 280

    if any(bad in normalize_query(song.title) for bad in BAD_TITLE_KEYWORDS):
        score -= 4200
    if any(bad in normalize_query(song.artist) for bad in ("cover", "翻唱", "dj", "现场", "live")):
        score -= 1800

    if 150000 <= song.duration_ms <= 330000:
        score += 600
    elif 90000 <= song.duration_ms < 150000:
        score += 120
    elif 0 < song.duration_ms < 60000:
        score -= 3500
    elif 60000 <= song.duration_ms < 120000:
        score -= 1500

    if "周杰伦" in song.artist:
        score += 2600
    if "jay" in a:
        score += 1800

    score -= _source_rank(song.source) * 25
    score += len(song.aliases) * 80
    return score


def _merge_candidates(candidates: list[SongCandidate]) -> list[SongCandidate]:
    merged: dict[str, SongCandidate] = {}
    for item in candidates:
        key = f"{normalize_compare_text(item.title)}|{normalize_compare_text(item.artist)}"
        old = merged.get(key)
        if old is None:
            merged[key] = item
            continue

        old.aliases.update(item.aliases)
        if not old.image and item.image:
            old.image = item.image
        if not old.page_url and item.page_url:
            old.page_url = item.page_url
        if not old.album and item.album:
            old.album = item.album
        if not old.duration_ms and item.duration_ms:
            old.duration_ms = item.duration_ms

        if _candidate_score(item) > _candidate_score(old):
            item.aliases = {**old.aliases, **item.aliases}
            if not item.image:
                item.image = old.image
            if not item.page_url:
                item.page_url = old.page_url
            if not item.album:
                item.album = old.album
            if not item.duration_ms:
                item.duration_ms = old.duration_ms
            merged[key] = item

    ranked = sorted(merged.values(), key=_candidate_score, reverse=True)
    return ranked[:SEARCH_LIMIT]


async def _search_wy(client: httpx.AsyncClient, query: str) -> list[SongCandidate]:
    payload = {
        "s": query,
        "type": "1",
        "offset": "0",
        "limit": str(max(SEARCH_PER_SOURCE, SEARCH_FETCH_LIMIT)),
    }
    resp = await client.post(NETEASE_SEARCH_URL, data=payload, headers=SEARCH_HEADERS)
    resp.raise_for_status()
    data = resp.json()
    songs = (data.get("result") or {}).get("songs") or []
    results: list[SongCandidate] = []
    for song in songs[:SEARCH_PER_SOURCE]:
        song_id = str(song.get("id") or "").strip()
        if not song_id:
            continue
        album = (song.get("album") or song.get("al") or {}).get("name", "")
        image = (song.get("album") or song.get("al") or {}).get("picUrl", "")
        artist = _join_artist(song.get("artists") or song.get("ar") or [])
        results.append(
            _make_candidate(
                query=query,
                source="wy",
                songmid=song_id,
                title=song.get("name", "未知歌曲"),
                artist=artist,
                album=album,
                image=image,
                duration_ms=duration_to_ms(song.get("dt") or song.get("duration")),
            )
        )
    return results


async def _search_tx(client: httpx.AsyncClient, query: str) -> list[SongCandidate]:
    body = {
        "comm": {
            "ct": "11",
            "cv": "14090508",
            "v": "14090508",
            "tmeAppID": "qqmusic",
            "phonetype": "EBG-AN10",
            "deviceScore": "553.47",
            "devicelevel": "50",
            "newdevicelevel": "20",
            "rom": "HuaWei/EMOTION/EmotionUI_14.2.0",
            "os_ver": "12",
            "OpenUDID": "0",
            "OpenUDID2": "0",
            "QIMEI36": "0",
            "udid": "0",
            "chid": "0",
            "aid": "0",
            "oaid": "0",
            "taid": "0",
            "tid": "0",
            "wid": "0",
            "uid": "0",
            "sid": "0",
            "modeSwitch": "6",
            "teenMode": "0",
            "ui_mode": "2",
            "nettype": "1020",
            "v4ip": "",
        },
        "req": {
            "module": "music.search.SearchCgiService",
            "method": "DoSearchForQQMusicMobile",
            "param": {
                "search_type": 0,
                "query": query,
                "page_num": 1,
                "num_per_page": SEARCH_PER_SOURCE,
                "highlight": 0,
                "nqc_flag": 0,
                "multi_zhida": 0,
                "cat": 2,
                "grp": 1,
                "sin": 0,
                "sem": 0,
            },
        },
    }
    resp = await client.post(
        "https://u.y.qq.com/cgi-bin/musicu.fcg",
        json=body,
        headers={"User-Agent": "QQMusic 14090508(android 12)"},
    )
    resp.raise_for_status()
    data = resp.json()
    items = ((((data.get("req") or {}).get("data") or {}).get("body") or {}).get("item_song")) or []
    results: list[SongCandidate] = []
    for item in items[:SEARCH_PER_SOURCE]:
        file_info = item.get("file") or {}
        if not file_info.get("media_mid"):
            continue
        album = item.get("album") or {}
        singer = _join_artist(item.get("singer") or [])
        image = ""
        album_mid = album.get("mid") or ""
        if album_mid and album_mid != "空":
            image = f"https://y.gtimg.cn/music/photo_new/T002R500x500M000{album_mid}.jpg"
        elif item.get("singer"):
            first_mid = (item.get("singer") or [{}])[0].get("mid", "")
            if first_mid:
                image = f"https://y.gtimg.cn/music/photo_new/T001R500x500M000{first_mid}.jpg"
        title = f"{item.get('name', '')}{item.get('title_extra') or ''}".strip()
        results.append(
            _make_candidate(
                query=query,
                source="tx",
                songmid=str(item.get("mid") or ""),
                title=title,
                artist=singer,
                album=album.get("name", ""),
                image=image,
                duration_ms=duration_to_ms(item.get("interval")),
            )
        )
    return results


async def _search_kw(client: httpx.AsyncClient, query: str) -> list[SongCandidate]:
    url = (
        "http://search.kuwo.cn/r.s"
        f"?client=kt&all={quote(query)}&pn=0&rn={SEARCH_PER_SOURCE}"
        "&uid=794762570&ver=kwplayer_ar_9.2.2.1&vipver=1&show_copyright_off=1"
        "&newver=1&ft=music&cluster=0&strategy=2012&encoding=utf8&rformat=json"
        "&vermerge=1&mobi=1&issubtitle=1"
    )
    resp = await client.get(url)
    resp.raise_for_status()
    data = resp.json()
    items = data.get("abslist") or []
    results: list[SongCandidate] = []
    for item in items[:SEARCH_PER_SOURCE]:
        musicrid = str(item.get("MUSICRID") or "")
        songmid = musicrid.replace("MUSIC_", "").strip()
        if not songmid:
            continue
        results.append(
            _make_candidate(
                query=query,
                source="kw",
                songmid=songmid,
                title=item.get("SONGNAME", ""),
                artist=item.get("ARTIST", ""),
                album=item.get("ALBUM", ""),
                image="",
                duration_ms=duration_to_ms(item.get("DURATION")),
            )
        )
    return results


async def _search_kg(client: httpx.AsyncClient, query: str) -> list[SongCandidate]:
    url = (
        "https://songsearch.kugou.com/song_search_v2"
        f"?keyword={quote(query)}&page=1&pagesize={SEARCH_PER_SOURCE}"
        "&userid=0&clientver=&platform=WebFilter&filter=2&iscorrection=1"
        "&privilege_filter=0&area_code=1"
    )
    resp = await client.get(url)
    resp.raise_for_status()
    data = resp.json()
    items = (((data.get("data") or {}).get("lists")) or [])
    results: list[SongCandidate] = []
    seen: set[str] = set()

    def handle_one(raw: dict[str, Any]) -> None:
        key = f"{raw.get('Audioid')}|{raw.get('FileHash')}"
        if key in seen:
            return
        seen.add(key)
        songmid = str(raw.get("Audioid") or "").strip()
        hash_id = str(raw.get("FileHash") or "").strip()
        if not songmid and not hash_id:
            return
        singer = _join_artist(raw.get("Singers") or raw.get("SingerName") or "")
        title = raw.get("SongName") or ""
        album = raw.get("AlbumName") or ""
        duration_ms = duration_to_ms(raw.get("Duration"))
        results.append(
            _make_candidate(
                query=query,
                source="kg",
                songmid=songmid or hash_id,
                hash_id=hash_id,
                title=title,
                artist=singer,
                album=album,
                image="",
                duration_ms=duration_ms,
            )
        )

    for item in items[:SEARCH_PER_SOURCE]:
        handle_one(item)
        for child in item.get("Grp") or []:
            handle_one(child)
    return results[:SEARCH_PER_SOURCE]


def _migu_sign(timestamp: str, text: str) -> tuple[str, str]:
    device_id = "963B7AA0D21511ED807EE5846EC87D20"
    signature_md5 = "6cdc72a439cef99a3418d2a78aa28c73"
    raw = f"{text}{signature_md5}yyapp2d16148780a1dcc7408e06336b98cfd50{device_id}{timestamp}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest(), device_id


async def _search_mg(client: httpx.AsyncClient, query: str) -> list[SongCandidate]:
    timestamp = str(int(datetime.now().timestamp() * 1000))
    sign, device_id = _migu_sign(timestamp, query)
    url = (
        "https://jadeite.migu.cn/music_search/v3/search/searchAll"
        "?isCorrect=0&isCopyright=1"
        "&searchSwitch=%7B%22song%22%3A1%2C%22album%22%3A0%2C%22singer%22%3A0%2C%22tagSong%22%3A1%2C%22mvSong%22%3A0%2C%22bestShow%22%3A1%2C%22songlist%22%3A0%2C%22lyricSong%22%3A0%7D"
        f"&pageSize={SEARCH_PER_SOURCE}&text={quote(query)}&pageNo=1&sort=0&sid=USS"
    )
    headers = {
        "uiVersion": "A_music_3.6.1",
        "deviceId": device_id,
        "timestamp": timestamp,
        "sign": sign,
        "channel": "0146921",
        "User-Agent": "Mozilla/5.0 (Linux; Android 11) AppleWebKit/534.30 (KHTML, like Gecko) Version/4.0 Mobile Safari/534.30",
    }
    resp = await client.get(url, headers=headers)
    resp.raise_for_status()
    data = resp.json()
    if str(data.get("code")) != "000000":
        raise RuntimeError(data.get("info") or "咪咕搜索失败")
    song_result = data.get("songResultData") or {}
    result_list = song_result.get("resultList") or []
    results: list[SongCandidate] = []
    seen: set[str] = set()
    for block in result_list:
        if not isinstance(block, list):
            continue
        for song in block:
            copyright_id = str(song.get("copyrightId") or "").strip()
            songmid = str(song.get("songId") or "").strip()
            if not copyright_id or not songmid or copyright_id in seen:
                continue
            seen.add(copyright_id)
            image = song.get("img3") or song.get("img2") or song.get("img1") or ""
            if image and not str(image).startswith(("http://", "https://")):
                image = "http://d.musicapp.migu.cn" + str(image)
            results.append(
                _make_candidate(
                    query=query,
                    source="mg",
                    songmid=songmid,
                    copyright_id=copyright_id,
                    title=song.get("name", ""),
                    artist=_join_artist(song.get("singerList") or []),
                    album=song.get("album", ""),
                    image=str(image),
                    duration_ms=duration_to_ms(song.get("duration")),
                )
            )
            if len(results) >= SEARCH_PER_SOURCE:
                return results
    return results


SEARCH_HANDLERS = {
    "wy": _search_wy,
    "tx": _search_tx,
    "kw": _search_kw,
    "kg": _search_kg,
    "mg": _search_mg,
}


async def search_songs(query: str) -> list[SongCandidate]:
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=True) as client:
        tasks = []
        sources = [s for s in get_search_sources() if s in SEARCH_HANDLERS]
        for source in sources:
            tasks.append(SEARCH_HANDLERS[source](client, query))
        results = await asyncio.gather(*tasks, return_exceptions=True)

    all_candidates: list[SongCandidate] = []
    for source, result in zip(sources, results):
        if isinstance(result, Exception):
            logger.warning(f"[music] 搜索失败 source={source} err={result}")
            continue
        logger.info(f"[music] 搜索成功 source={source} count={len(result)}")
        all_candidates.extend(result)

    if not all_candidates:
        return []

    merged = _merge_candidates(all_candidates)
    return merged


def _identifier_for_source(song: SongCandidate, source: str) -> tuple[str, dict[str, str]]:
    alias = (song.aliases or {}).get(source, {})
    if source == "kg":
        identifier = alias.get("hash") or alias.get("songmid") or song.songmid
    elif source == "mg":
        identifier = alias.get("copyright_id") or alias.get("songmid") or song.songmid
    else:
        identifier = alias.get("songmid") or song.songmid
    return str(identifier), alias


async def _request_audio_url(identifier: str, source: str, quality: str) -> str:
    request_path = f"/lxmusicv4/url/{source}/{identifier}/{quality}"
    sign = build_lx_sign(request_path)
    url = f"{LX_API_URL}{request_path}?sign={quote(sign)}"
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=True) as client:
        resp = await client.get(url, headers=LX_HEADERS)
        resp.raise_for_status()
        data = resp.json()

    code = int(data.get("code", -1))
    if code not in (0, 200):
        msg = data.get("msg") or data.get("message") or "未知错误"
        raise RuntimeError(msg)

    audio_url = data.get("data") or data.get("url")
    if not audio_url:
        raise RuntimeError("未返回播放链接")
    return audio_url


async def resolve_audio_url(song: SongCandidate) -> str:
    if song.audio_url:
        return song.audio_url

    errors: list[str] = []
    aliases = song.aliases or {}
    try_sources = [s for s in get_source_priority(song) if s in aliases] or [song.source]
    for source in try_sources:
        identifier, alias = _identifier_for_source(song, source)
        if not identifier:
            continue
        for quality in get_quality_priority(song):
            try:
                audio_url = await _request_audio_url(identifier, source, quality)
                song.audio_url = audio_url
                song.source = source
                song.songmid = alias.get("songmid") or song.songmid
                song.quality = quality
                song.page_url = alias.get("page_url") or song.page_url
                song.image = alias.get("image") or song.image
                logger.info(f"[music] 解析成功 source={source} quality={quality} title={song.title}")
                return audio_url
            except Exception as exc:
                errors.append(f"{source}/{quality}: {exc}")
                logger.warning(f"[music] 音源尝试失败 source={source} quality={quality} title={song.title} err={exc}")

    raise RuntimeError("音源解析失败，已尝试: " + " | ".join(errors[:8]))


def _build_custom_share_message(song: SongCandidate, audio_url: str) -> Message:
    jump_url = song.page_url or audio_url
    return Message(
        MessageSegment(
            "music",
            {
                "type": "custom",
                "url": jump_url,
                "image": song.image,
                "singer": song.artist,
                "title": song.title,
                "content": song.album or song.artist,
            },
        )
    )


async def build_music_message(song: SongCandidate) -> Message:
    audio_url = await resolve_audio_url(song)

    if SEND_MODE == "record":
        return Message(MessageSegment.record(file=audio_url))

    if CARD_MODE == "platform163" and song.source == "wy" and str(song.songmid).isdigit():
        return Message(
            MessageSegment(
                "music",
                {
                    "type": "163",
                    "id": song.songmid,
                },
            )
        )

    return _build_custom_share_message(song, audio_url)


def format_candidates(candidates: list[SongCandidate]) -> str:
    lines = ["猜你想听下列三首歌"]
    for i, song in enumerate(candidates[:3], start=1):
        source_text = SOURCE_LABELS.get(song.source, song.source)
        lines.append(f"{i}.{song.title}-----{song.artist} [{source_text}]")
    lines.append('发送"1/2/3"进行播放')
    return "\n".join(lines)


async def try_send_song(bot: Bot, event: Event, song: SongCandidate) -> None:
    audio_url = song.audio_url or await resolve_audio_url(song)

    if SEND_MODE == "record":
        await bot.send(event, MessageSegment.record(file=audio_url))
        return

    msg = await build_music_message(song)
    try:
        await bot.send(event, msg)
    except ActionFailed as exc:
        logger.warning(f"[music] 音乐卡片发送失败: {exc}")
        if ENABLE_RECORD_FALLBACK:
            await bot.send(event, MessageSegment.record(file=audio_url))
            return
        raise

    if APPEND_RECORD_AFTER_CARD:
        await bot.send(event, MessageSegment.record(file=audio_url))


@song_matcher.handle()
async def _(bot: Bot, event: Event, regex_group: tuple[str | Any, ...] = RegexGroup()):
    query = str(regex_group[0]).strip()
    if not query:
        await song_matcher.finish("请输入要点播的歌名，例如：点歌 晴天")

    cached = get_cached_song(query)
    if cached:
        try:
            await try_send_song(bot, event, cached)
            await song_matcher.finish()
        except Exception as exc:
            logger.warning(f"[music] 缓存播放失败，改为重新搜索: {exc}")

    try:
        candidates = await search_songs(query)
    except Exception as exc:
        logger.exception("[music] 搜歌失败")
        await song_matcher.finish(f"搜歌失败：{exc}")

    if not candidates:
        await song_matcher.finish("没有找到匹配的歌曲，换个关键词试试吧。")

    pending_choices[session_key(event)] = candidates
    await song_matcher.finish(format_candidates(candidates))


@choice_matcher.handle()
async def _(bot: Bot, event: Event, regex_group: tuple[str | Any, ...] = RegexGroup()):
    idx = int(str(regex_group[0])) - 1
    key = session_key(event)
    candidates = pending_choices.get(key)
    if not candidates:
        await choice_matcher.finish("你还没有点歌候选列表，请先发送“点歌 歌名”或“点播 歌名”，然后回复 1/2/3 进行选择。")
    if idx < 0 or idx >= len(candidates):
        await choice_matcher.finish("只能选择 1 / 2 / 3 哦。")

    song = candidates[idx]
    try:
        await try_send_song(bot, event, song)
    except Exception as exc:
        logger.exception("[music] 播放失败")
        await choice_matcher.finish(f"播放失败：{exc}")

    put_cached_song(song)
    pending_choices.pop(key, None)
    await choice_matcher.finish()
