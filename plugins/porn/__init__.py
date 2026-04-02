import asyncio
import os
import random
import re
import time
import urllib.parse
from pathlib import Path
from typing import Optional

import httpx
import yt_dlp
from nonebot import on_command, get_driver
from nonebot.adapters.onebot.v11 import (
    Bot, MessageEvent, GroupMessageEvent,
    MessageSegment, Message
)
from nonebot.log import logger
from nonebot.params import CommandArg

driver = get_driver()
config = driver.config

# ========== 配置 ==========
ALLOWED_GROUPS = {1077782560, 1087469261}
ADMIN_QQ = 1336212145
DOWNLOAD_DIR = Path(r"F:\download\mypjskbot\pjskbot\src\plugins\porn\videos")
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
MAX_CACHE = 5

_auto_task: Optional[asyncio.Task] = None
_auto_running = False

# ========== 偏好搜索词池==========
# 地区词
REGION_TAGS = ["japanese", "chinese", "korean", "asian", "taiwan", "jav"]

# 风格词
STYLE_TAGS = [
    "cosplay", "schoolgirl", "jk", "thigh highs", "knee socks",
    "milf", "housewife", "mature", "bondage", "Anime Lolita", "hentai",
    "train groping", "multiple", "light leg", "short hair"
]

# 推荐主播
PREFERRED_MODELS = [
    "CosplayBUNchan", "nonon12891", "AliceHolic1", "Mayu jp",
    "Miss Yui", "77bandage", "JiJiaoLian", "MasukuChan",
    "rina_vlog", "SashaCosplay", "798DS", "kelepangci", "jiojingzhutv",
]

# 搜索策略权重：30% 概率搜主播，40% 风格+地区组合，30% 纯地区
def build_random_search_url() -> str:
    """构造偏好向的随机搜索 URL"""
    roll = random.random()
    if roll < 0.30:
        # 搜推荐主播
        model = random.choice(PREFERRED_MODELS)
        keyword = model
        print(f"[search] 主播搜索: {keyword}")
    elif roll < 0.70:
        # 风格 + 地区组合
        style = random.choice(STYLE_TAGS)
        region = random.choice(REGION_TAGS)
        keyword = f"{region} {style}"
        print(f"[search] 风格+地区搜索: {keyword}")
    else:
        # 纯地区
        keyword = random.choice(REGION_TAGS)
        print(f"[search] 地区搜索: {keyword}")

    encoded = urllib.parse.quote(keyword)
    # 使用中文语言界面，排序：最多观看
    return f"https://www.pornhub.com/video/search?search={encoded}&o=mv", keyword


# ========== 代理配置 ==========
def normalize_proxy(proxy: Optional[str]) -> Optional[str]:
    if not proxy:
        return None
    proxy = proxy.strip()
    if not proxy.startswith(("http://", "https://", "socks5://", "socks4://")):
        proxy = f"http://{proxy}"
    return proxy


PROXY = normalize_proxy(
    getattr(config, "http_proxy", None)
    or getattr(config, "https_proxy", None)
    or os.environ.get("HTTP_PROXY")
    or os.environ.get("HTTPS_PROXY")
    or os.environ.get("http_proxy")
)

if PROXY:
    logger.info(f"[porn] 代理已加载: {PROXY}")


def make_httpx_client(**kwargs) -> httpx.AsyncClient:
    if PROXY:
        try:
            return httpx.AsyncClient(proxy=PROXY, **kwargs)
        except TypeError:
            return httpx.AsyncClient(
                proxies={"http://": PROXY, "https://": PROXY}, **kwargs
            )
    return httpx.AsyncClient(**kwargs)


# ========== Cookie ==========
PH_COOKIES_RAW = (
    "ua=91e1a2a41c0741f7f47615ab9de2fb8a; "
    "platform=pc; "
    "ss=113299379622342740; "
    "sessid=964785491760419690; "
    "comp_detect-cookies=85052.100000; "
    "fg_afaf12e314c5419a855ddc0bf120670f=45567.100000; "
    "fg_55e3b6f0afd46366d6fa797544b15af2=29651.100000; "
    "fg_7d31324eedb583147b6dcbea0051c868=36685.100000; "
    "__s=69C50BAF-42FE722901BBF2983-4D6030B; "
    "__l=69C50BAF-42FE722901BBF2983-4D6030B; "
    "d_fs=1; "
    "cookieConsent=3; "
    "accessAgeDisclaimerPH=2; "
    "bs=3cfe5f65c1220af40caeb7664de2b28c; "
    "bsdd=3cfe5f65c1220af40caeb7664de2b28c; "
    "d_uid=383e16f1-b650-a03f-03b9-e94cbb6f2b67; "
    "d_uidb=383e16f1-b650-a03f-03b9-e94cbb6f2b67; "
    # ★ 中文界面语言 Cookie
    "lang=cn"
)

_COOKIE_FILE: Optional[Path] = None


def get_cookie_file() -> Path:
    global _COOKIE_FILE
    if _COOKIE_FILE and _COOKIE_FILE.exists():
        return _COOKIE_FILE
    cookie_file = DOWNLOAD_DIR / "ph_cookies.txt"
    lines = ["# Netscape HTTP Cookie File\n"]
    for cookie in PH_COOKIES_RAW.split("; "):
        cookie = cookie.strip()
        if "=" in cookie:
            name, value = cookie.split("=", 1)
            lines.append(f".pornhub.com\tTRUE\t/\tFALSE\t0\t{name}\t{value}\n")
    cookie_file.write_text("".join(lines), encoding="utf-8")
    _COOKIE_FILE = cookie_file
    return cookie_file


BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/146.0.0.0 Safari/537.36"
    ),
    "Cookie": PH_COOKIES_RAW,
    "Referer": "https://www.pornhub.com/",
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;"
        "q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,ja;q=0.8,en;q=0.7",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-User": "?1",
    "Cache-Control": "max-age=0",
}


# ========== yt-dlp（★ 4路并发下载）==========
def get_ydl_opts(stem: str) -> dict:
    opts = {
        "quiet": False,
        "no_warnings": False,
        "format": "best[height<=480][ext=mp4]/best[height<=480]/best[ext=mp4]/best",
        "outtmpl": f"{stem}.%(ext)s",
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "no_check_certificates": True,
        "cookiefile": str(get_cookie_file()),
        "http_headers": {
            "User-Agent": BROWSER_HEADERS["User-Agent"],
            "Referer": BROWSER_HEADERS["Referer"],
        },
        "merge_output_format": "mp4",
        "overwrites": True,
        # ★ 4路并发下载 HLS 片段，速度约提升 3-4 倍
        "concurrent_fragment_downloads": 4,
    }
    if PROXY:
        opts["proxy"] = PROXY
    return opts


def _download_video_sync(video_url: str, stem: str) -> Optional[Path]:
    try:
        print(f"[download] 开始下载（4路并发）: {video_url}")
        with yt_dlp.YoutubeDL(get_ydl_opts(stem)) as ydl:
            ydl.download([video_url])

        stem_name = Path(stem).name
        candidates = [
            f for f in DOWNLOAD_DIR.glob(f"{stem_name}.*")
            if f.stat().st_size > 0
        ]
        if not candidates:
            print("[download] 未找到下载文件")
            return None

        mp4_files = [f for f in candidates if f.suffix.lower() == ".mp4"]
        result = mp4_files[0] if mp4_files else candidates[0]
        print(f"[download] 完成: {result.name} ({result.stat().st_size / 1024 / 1024:.1f} MB)")
        return result

    except Exception as e:
        logger.error(f"[download] yt-dlp 失败: {e}")
        return None


async def download_video(video_url: str, prefix: str = "video") -> Optional[Path]:
    timestamp = int(time.time() * 1000)
    stem = str(DOWNLOAD_DIR / f"{prefix}_{timestamp}")
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _download_video_sync, video_url, stem)


# ========== 获取视频页面链接 ==========
async def look_video(search_url: str) -> Optional[str]:
    """从指定搜索 URL 中随机提取一个视频链接"""
    print(f"[look_video] try_url={search_url}")
    try:
        async with make_httpx_client(
            headers=BROWSER_HEADERS,
            follow_redirects=True,
            timeout=20,
        ) as client:
            resp = await client.get(search_url)
            print(f"[look_video] status={resp.status_code}, final_url={resp.url}")
            html = resp.text
            print(f"[look_video] html_length={len(html)}")

            links = list(set(re.findall(r'href="(/view_video\.php\?viewkey=[\w]+)"', html)))
            random.shuffle(links)
            print(f"[look_video] extracted_links={len(links)}")
            if not links:
                return None

            return f"https://www.pornhub.com{links[0]}"

    except Exception as e:
        logger.error(f"[look_video] 失败: {e}")
    return None


# ========== 缓存管理 ==========
def get_cached_videos() -> list[Path]:
    return sorted(
        [f for f in DOWNLOAD_DIR.glob("cache_*.mp4") if f.stat().st_size > 0],
        key=lambda f: f.stat().st_mtime,
    )


def pop_cached_video() -> Optional[Path]:
    videos = get_cached_videos()
    return videos[0] if videos else None


async def cache_one_video():
    if len(get_cached_videos()) >= MAX_CACHE:
        print(f"[cache] 缓存已满（{MAX_CACHE}个），跳过")
        return
    search_url, keyword = build_random_search_url()
    video_url = await look_video(search_url)
    if not video_url:
        print("[cache] 未找到视频")
        return
    timestamp = int(time.time() * 1000)
    stem = str(DOWNLOAD_DIR / f"cache_{timestamp}")
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, _download_video_sync, video_url, stem)
    if result:
        print(f"[cache] 缓存成功: {result.name} (关键词={keyword})")
    else:
        print("[cache] 缓存失败")


# ========== 自动下载循环 ==========
async def _auto_download_loop():
    global _auto_running
    print("[auto] 自动下载任务启动")
    while _auto_running:
        try:
            await cache_one_video()
        except Exception as e:
            logger.error(f"[auto] 出错: {e}")
        for _ in range(30 * 60):
            if not _auto_running:
                break
            await asyncio.sleep(1)
    print("[auto] 自动下载任务已停止")


# ========== Rule ==========
def in_whitelist(event: MessageEvent) -> bool:
    return isinstance(event, GroupMessageEvent) and event.group_id in ALLOWED_GROUPS


def not_in_whitelist(event: MessageEvent) -> bool:
    return isinstance(event, GroupMessageEvent) and event.group_id not in ALLOWED_GROUPS


def is_admin(event: MessageEvent) -> bool:
    return event.user_id == ADMIN_QQ


# ========== 白名单群：看片指令 ==========
porn_matcher = on_command(
    "看片",
    aliases={"看片", "来一发", "porn"},
    priority=5,
    block=True,
    rule=in_whitelist,
)


@porn_matcher.handle()
async def handle_porn(bot: Bot, event: GroupMessageEvent, args: Message = CommandArg()):
    keyword = args.extract_plain_text().strip()

    if keyword:
        # ★ 有关键词：跳过缓存，直接按关键词搜索
        encoded = urllib.parse.quote(keyword)
        search_url = f"https://www.pornhub.com/video/search?search={encoded}&o=mv"
        print(f"[porn] 关键词搜索: {keyword}")

        # ★ 引用原消息，表明是在回应这条搜索
        await bot.send(
            event,
            MessageSegment.reply(event.message_id) + f"正在搜索「{keyword}」，请稍候..."
        )

        video_url = await look_video(search_url)
        if not video_url:
            await bot.send(
                event,
                MessageSegment.reply(event.message_id) + "❌ 未找到相关视频。"
            )
            return

        video_path = await download_video(video_url, prefix="search")
        if not video_path:
            await bot.send(
                event,
                MessageSegment.reply(event.message_id) + "❌ 视频下载失败。"
            )
            return

    else:
        # ★ 无关键词：优先用缓存，缓存空了用偏好随机搜索
        cached = pop_cached_video()
        if cached:
            print(f"[porn] 使用缓存视频: {cached.name}")
            video_path = cached
        else:
            print("[porn] 缓存为空，按偏好随机下载")
            search_url, kw = build_random_search_url()
            await bot.send(
                event,
                MessageSegment.reply(event.message_id) + f"正在随机下载（{kw}），请稍候..."
            )
            video_url = await look_video(search_url)
            if not video_url:
                await porn_matcher.finish("❌ 获取失败，未找到可用视频。")
                return
            video_path = await download_video(video_url, prefix="video")
            if not video_path:
                await porn_matcher.finish("❌ 视频下载失败。")
                return

    try:
        # ★ 引用原消息发送视频，用户能清楚知道是哪次搜索的结果
        await bot.send(
            event,
            MessageSegment.video(f"file:///{video_path.resolve()}")
        )
    except Exception as e:
        if "timeout" in str(e).lower():
            logger.info(f"[porn] 发送成功但 API 超时（正常）: {e}")
        else:
            logger.error(f"[porn] 发送失败: {e}")
            await bot.send(event, f"❌ 发送失败: {e}")
    finally:
        await asyncio.sleep(3)
        video_path.unlink(missing_ok=True)


# ========== 非白名单群：拒绝并提示 ==========
porn_rejected = on_command(
    "看片",
    aliases={"看片", "来一发", "porn"},
    priority=6,
    block=True,
    rule=not_in_whitelist,
)


@porn_rejected.handle()
async def handle_rejected():
    await porn_rejected.finish("这个群不能涩涩喵，请联系1336212145使用这个功能！")


# ========== 管理员：开始/停止自动下载 ==========
start_download = on_command("开始下载", priority=1, block=True, rule=is_admin)
stop_download = on_command("停止下载", priority=1, block=True, rule=is_admin)


@start_download.handle()
async def handle_start():
    global _auto_task, _auto_running
    if _auto_running:
        await start_download.finish("⚠️ 自动下载已经在运行中。")
        return
    _auto_running = True
    _auto_task = asyncio.create_task(_auto_download_loop())
    cached_count = len(get_cached_videos())
    await start_download.finish(
        f"✅ 自动下载已启动，每 30 分钟缓存一个视频（东亚偏好）。\n当前缓存: {cached_count}/{MAX_CACHE} 个"
    )


@stop_download.handle()
async def handle_stop():
    global _auto_task, _auto_running
    if not _auto_running:
        await stop_download.finish("⚠️ 自动下载未在运行。")
        return
    _auto_running = False
    if _auto_task:
        _auto_task.cancel()
        _auto_task = None
    cached_count = len(get_cached_videos())
    await stop_download.finish(
        f"✅ 自动下载已停止。\n当前缓存: {cached_count} 个视频"
    )
