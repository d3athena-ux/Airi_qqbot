from __future__ import annotations

import asyncio
import os
import smtplib
import subprocess
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Optional

from nonebot import get_driver, logger, on_message, on_notice
from nonebot.adapters.onebot.v11 import Bot, Event
from nonebot.adapters.onebot.v11.exception import ActionFailed
from nonebot.rule import Rule

# =========================
# 基本配置
# =========================
TARGET_GROUP_ID = 1077782560
PING_INTERVAL_SECONDS = 10 * 60
PING_MESSAGE_TEMPLATE = "{ts}（北京时间），机器人状态：在线"

NAPCAT_QUICK_BAT = r"F:\download\NapCat.Shell.Windows.OneKey\NapCat.41785.Shell\napcat.quick.bat"
NAPCAT_WORKDIR = r"F:\download\NapCat.Shell.Windows.OneKey\NapCat.41785.Shell"
NAPCAT_KILL_CMD = ["taskkill", "/F", "/T", "/IM", "NapCatWinBootMain.exe"]
NAPCAT_START_CMD = ["cmd", "/c", "start", "", "/D", NAPCAT_WORKDIR, NAPCAT_QUICK_BAT]

QRCODE_PNG = Path(
    r"F:\download\NapCat.Shell.Windows.OneKey\NapCat.41785.Shell\versions\9.9.23-41785\resources\app\napcat\cache\qrcode.png"
)
ENV_FILE = Path(r"F:\download\mypjskbot\pjskbot\.env.prod")


# =========================
# 邮箱配置（QQ邮箱 SMTP）
# =========================
SMTP_HOST = "smtp.qq.com"
SMTP_PORT = 465
MAIL_FROM = "1336212145@qq.com"
MAIL_TO = "1336212145@qq.com"
MAIL_SUBJECT_PREFIX = "[NapCat] 新二维码"

MAIL_COOLDOWN = timedelta(seconds=30)
RESTART_COOLDOWN = timedelta(minutes=2)

# 心跳失败阈值
MAX_CONSECUTIVE_PING_FAILS = 2

# 等待二维码刷新
WAIT_QRCODE_TIMEOUT_SEC = 180
WAIT_QRCODE_POLL_SEC = 2

# 10分钟内没连接上（没扫码）就再来一次（重启+发邮件）
LOGIN_RETRY_INTERVAL = timedelta(minutes=10)
LOGIN_WATCH_POLL_SEC = 10


# =========================
# 睡觉窗口：00:30 ~ 08:45
# =========================
SLEEP_WINDOW_START = time(0, 30, 0)
SLEEP_WINDOW_END = time(8, 45, 0)
DEFERRED_TRIGGER_TIME = time(8, 45, 0)
DEFERRED_LOOP_INTERVAL_SEC = 10


# =========================
# 状态
# =========================
@dataclass
class State:
    ping_task: Optional[asyncio.Task] = None
    deferred_task: Optional[asyncio.Task] = None
    login_watch_task: Optional[asyncio.Task] = None

    last_ping_at: Optional[datetime] = None
    consecutive_ping_fails: int = 0

    last_restart_at: Optional[datetime] = None
    last_mail_at: Optional[datetime] = None

    # 睡觉窗口延后
    deferred_needed: bool = False
    deferred_reason: str = ""
    deferred_mark_at: Optional[datetime] = None
    last_deferred_run_date: Optional[str] = None  # "YYYY-MM-DD"

    # 登录等待（循环刷新二维码）
    waiting_login: bool = False
    waiting_reason: str = ""
    waiting_since: Optional[datetime] = None
    last_recover_attempt_at: Optional[datetime] = None


STATE = State()
driver = get_driver()


# =========================
# 工具
# =========================
def now_beijing() -> datetime:
    return datetime.now()


def in_sleep_window(dt: datetime) -> bool:
    t = dt.time()
    return SLEEP_WINDOW_START <= t < SLEEP_WINDOW_END


def today_str(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d")


def _get_plain_text(event: Event) -> str:
    try:
        return (event.get_plaintext() or "").strip()
    except Exception:
        return ""


def _in_test_group(event: Event) -> bool:
    return getattr(event, "group_id", None) == TARGET_GROUP_ID


def load_env_file(env_path: Path) -> None:
    try:
        if not env_path.exists():
            logger.warning(f"[healthcheck] env file not found: {env_path}")
            return
        text = env_path.read_text(encoding="utf-8", errors="ignore")
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            os.environ.setdefault(k, v)
    except Exception as e:
        logger.warning(f"[healthcheck] load env failed: {e}")


async def run_cmd(cmd: list[str]) -> None:
    await asyncio.to_thread(subprocess.run, cmd, check=False)


def _send_mail_sync(subject: str, content: str, attach_path: Path) -> None:
    auth = os.environ.get("QQ_MAIL_AUTH_CODE", "").strip()
    if not auth:
        raise RuntimeError("缺少 QQ_MAIL_AUTH_CODE，请在 .env.prod 添加 QQ_MAIL_AUTH_CODE=你的授权码")

    if not attach_path.exists():
        raise FileNotFoundError(f"二维码文件不存在：{attach_path}")

    msg = EmailMessage()
    msg["From"] = MAIL_FROM
    msg["To"] = MAIL_TO
    msg["Subject"] = subject
    msg.set_content(content)

    data = attach_path.read_bytes()
    msg.add_attachment(data, maintype="image", subtype="png", filename="qrcode.png")

    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT) as s:
        s.login(MAIL_FROM, auth)
        s.send_message(msg)


async def send_qrcode_email_if_allowed(reason: str) -> None:
    now = now_beijing()
    if STATE.last_mail_at and (now - STATE.last_mail_at) < MAIL_COOLDOWN:
        logger.warning("[healthcheck] mail suppressed by cooldown.")
        return

    ts_str = now.strftime("%Y-%m-%d %H:%M:%S")
    try:
        if QRCODE_PNG.exists():
            mtime = datetime.fromtimestamp(QRCODE_PNG.stat().st_mtime)
            ts_str = mtime.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        pass

    subject = f"{MAIL_SUBJECT_PREFIX} {ts_str}"
    content = (
        f"检测到 NapCat 需要重新登录（{reason}）。\n"
        f"本次邮件发送的是【最新生成】的二维码文件。\n"
        f"二维码时间：{ts_str}\n\n"
        f"文件：{str(QRCODE_PNG)}\n"
        f"提示：若 10 分钟内未扫码，系统会自动重启 NapCat 并再次发送新二维码。\n"
    )

    STATE.last_mail_at = now
    logger.warning(f"[healthcheck] sending qrcode email... reason={reason}")

    try:
        await asyncio.to_thread(_send_mail_sync, subject, content, QRCODE_PNG)
        logger.warning("[healthcheck] qrcode email sent.")
    except Exception as e:
        logger.exception(f"[healthcheck] send mail failed: {e}")


async def wait_for_new_qrcode(old_mtime: float | None) -> bool:
    # 修复：用 asyncio.get_running_loop() 替代已弃用的 get_event_loop()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + WAIT_QRCODE_TIMEOUT_SEC
    while loop.time() < deadline:
        try:
            if QRCODE_PNG.exists():
                mtime = QRCODE_PNG.stat().st_mtime
                if old_mtime is None or mtime > old_mtime + 0.5:
                    return True
        except Exception:
            pass
        await asyncio.sleep(WAIT_QRCODE_POLL_SEC)
    return False


async def restart_napcat_if_allowed(reason: str) -> bool:
    now = now_beijing()
    if STATE.last_restart_at and (now - STATE.last_restart_at) < RESTART_COOLDOWN:
        logger.warning("[healthcheck] Restart NapCat suppressed by cooldown.")
        return False

    STATE.last_restart_at = now
    logger.warning(f"[healthcheck] Restarting NapCat... reason={reason}")

    try:
        logger.warning(f"[healthcheck] Killing NapCat via: {NAPCAT_KILL_CMD}")
        await run_cmd(NAPCAT_KILL_CMD)
    except Exception as e:
        logger.exception(f"[healthcheck] Kill NapCat failed: {e}")

    await asyncio.sleep(1.5)

    try:
        logger.warning(f"[healthcheck] Starting NapCat via: {NAPCAT_START_CMD}")
        await run_cmd(NAPCAT_START_CMD)
    except Exception as e:
        logger.exception(f"[healthcheck] Start NapCat failed: {e}")

    return True


def _mark_waiting_login(reason: str) -> None:
    now = now_beijing()
    if not STATE.waiting_login:
        STATE.waiting_login = True
        STATE.waiting_since = now
    STATE.waiting_reason = reason
    logger.warning(
        f"[healthcheck] waiting_login=TRUE reason={reason} since={STATE.waiting_since:%Y-%m-%d %H:%M:%S}"
    )


def _clear_waiting_login() -> None:
    if STATE.waiting_login:
        logger.warning("[healthcheck] waiting_login cleared (bot connected).")
    STATE.waiting_login = False
    STATE.waiting_reason = ""
    STATE.waiting_since = None
    STATE.last_recover_attempt_at = None


async def do_recover_flow(reason: str) -> None:
    logger.error(f"[healthcheck] RECOVER_FLOW: {reason}")

    # 标记"需要扫码"，这样 watchdog 会开始每10分钟刷新一次
    _mark_waiting_login(reason)

    # 重启前二维码时间
    try:
        old_mtime = QRCODE_PNG.stat().st_mtime if QRCODE_PNG.exists() else None
    except Exception:
        old_mtime = None

    STATE.last_recover_attempt_at = now_beijing()

    restarted = await restart_napcat_if_allowed(reason)
    if not restarted:
        logger.warning("[healthcheck] restart not executed (cooldown), still waiting qrcode refresh...")

    ok = await wait_for_new_qrcode(old_mtime)
    if not ok:
        logger.error("[healthcheck] wait qrcode timeout, will try send current file anyway.")

    await send_qrcode_email_if_allowed(reason)


# =========================
# 睡觉窗口延后
# =========================
def mark_deferred(reason: str) -> None:
    now = now_beijing()
    STATE.deferred_needed = True
    STATE.deferred_reason = reason
    STATE.deferred_mark_at = now
    logger.warning(f"[healthcheck] deferred marked: reason={reason}, at={now:%Y-%m-%d %H:%M:%S}")


async def deferred_loop() -> None:
    while True:
        try:
            now = now_beijing()
            trigger_dt = now.replace(
                hour=DEFERRED_TRIGGER_TIME.hour,
                minute=DEFERRED_TRIGGER_TIME.minute,
                second=DEFERRED_TRIGGER_TIME.second,
                microsecond=0,
            )
            if now >= trigger_dt:
                today = today_str(now)
                if STATE.deferred_needed and STATE.last_deferred_run_date != today:
                    STATE.last_deferred_run_date = today
                    reason = STATE.deferred_reason or "睡觉窗口内异常（延后处理）"
                    mark_at = (
                        STATE.deferred_mark_at.strftime("%Y-%m-%d %H:%M:%S")
                        if STATE.deferred_mark_at
                        else "未知时间"
                    )
                    STATE.deferred_needed = False
                    STATE.deferred_reason = ""
                    STATE.deferred_mark_at = None

                    await do_recover_flow(f"{reason}；异常记录时间：{mark_at}；08:45 触发")

        except Exception as e:
            logger.exception(f"[healthcheck] deferred loop error: {e}")

        await asyncio.sleep(DEFERRED_LOOP_INTERVAL_SEC)


# =========================
# 登录等待 watchdog
# 逻辑：
# - 如果 waiting_login=True 且 driver.bots 仍为空
# - 并且距上次 recover attempt >= 10分钟
#   -> 再重启一次 NapCat 并发新二维码邮件
# - 一旦 bot 连接成功 -> 清空 waiting_login，停止循环
#
# 修复：睡觉窗口（00:30~08:45）内不发邮件/重启，改为 mark_deferred
# =========================
async def login_watch_loop() -> None:
    await asyncio.sleep(5)
    while True:
        try:
            if STATE.waiting_login:
                # bot 已连接，清除等待状态
                if driver.bots:
                    _clear_waiting_login()
                else:
                    now = now_beijing()
                    last = STATE.last_recover_attempt_at or STATE.waiting_since or now
                    if now - last >= LOGIN_RETRY_INTERVAL:
                        # ✅ 核心修复：睡觉窗口内不发邮件，改为 deferred 延后处理
                        if in_sleep_window(now):
                            reason = STATE.waiting_reason or "等待扫码超时（10分钟未连接）"
                            logger.warning(
                                f"[healthcheck] login retry suppressed (sleep window): {reason}"
                            )
                            mark_deferred(f"{reason}（睡觉窗口内登录超时，延后处理）")
                            # 更新 last_recover_attempt_at，避免下一个10分钟又反复触发
                            STATE.last_recover_attempt_at = now
                        else:
                            reason = STATE.waiting_reason or "等待扫码超时（10分钟未连接）"
                            logger.warning(f"[healthcheck] login retry triggered: {reason}")
                            await do_recover_flow(f"{reason}；10分钟未连接，自动刷新二维码")
        except Exception as e:
            logger.exception(f"[healthcheck] login watch loop error: {e}")

        await asyncio.sleep(LOGIN_WATCH_POLL_SEC)


# =========================
# 心跳任务（只发测试群）
# =========================
async def ping_loop() -> None:
    await asyncio.sleep(5)

    while True:
        try:
            bots = driver.bots
            if not bots:
                logger.warning("[healthcheck] No bot available yet, skip ping.")
            else:
                bot: Bot = next(iter(bots.values()))
                dt = now_beijing()
                STATE.last_ping_at = dt
                msg = PING_MESSAGE_TEMPLATE.format(ts=dt.strftime("%Y-%m-%d %H:%M:%S"))
                await bot.send_group_msg(group_id=TARGET_GROUP_ID, message=msg)
                STATE.consecutive_ping_fails = 0
                logger.info(f"[healthcheck] Ping sent to group {TARGET_GROUP_ID}")

        except ActionFailed as e:
            STATE.consecutive_ping_fails += 1
            logger.error(
                f"[healthcheck] ping failed (ActionFailed): {e}. "
                f"consecutive={STATE.consecutive_ping_fails}/{MAX_CONSECUTIVE_PING_FAILS}"
            )
            if STATE.consecutive_ping_fails >= MAX_CONSECUTIVE_PING_FAILS:
                STATE.consecutive_ping_fails = 0
                if in_sleep_window(now_beijing()):
                    mark_deferred("连续心跳发送失败（睡觉窗口延后处理）")
                else:
                    await do_recover_flow("连续心跳发送失败（疑似 NapCat 网络异常/接口不可用）")

        except Exception as e:
            STATE.consecutive_ping_fails += 1
            logger.exception(
                f"[healthcheck] ping failed (Unknown): {e}. "
                f"consecutive={STATE.consecutive_ping_fails}/{MAX_CONSECUTIVE_PING_FAILS}"
            )
            if STATE.consecutive_ping_fails >= MAX_CONSECUTIVE_PING_FAILS:
                STATE.consecutive_ping_fails = 0
                if in_sleep_window(now_beijing()):
                    mark_deferred("连续心跳失败（未知错误，睡觉窗口延后处理）")
                else:
                    await do_recover_flow("连续心跳失败（未知错误）")

        await asyncio.sleep(PING_INTERVAL_SECONDS)


# =========================
# 启动 & 连接事件
# =========================
@driver.on_startup
async def _startup() -> None:
    load_env_file(ENV_FILE)
    auth_ok = "YES" if os.environ.get("QQ_MAIL_AUTH_CODE", "").strip() else "NO"
    logger.info(f"[healthcheck] QQ_MAIL_AUTH_CODE loaded: {auth_ok}")

    if not STATE.ping_task or STATE.ping_task.done():
        STATE.ping_task = asyncio.create_task(ping_loop())
        logger.info("[healthcheck] ping loop started")

    if not STATE.deferred_task or STATE.deferred_task.done():
        STATE.deferred_task = asyncio.create_task(deferred_loop())
        logger.info("[healthcheck] deferred loop started (08:45 trigger)")

    if not STATE.login_watch_task or STATE.login_watch_task.done():
        STATE.login_watch_task = asyncio.create_task(login_watch_loop())
        logger.info("[healthcheck] login watch loop started (10min retry)")


@driver.on_bot_connect
async def _on_connect(bot: Bot) -> None:
    logger.warning(f"[healthcheck] Bot connected: {bot.self_id}")
    _clear_waiting_login()


# =========================
# 严格匹配命令：检测 / healthcheck（只在测试群）
# =========================
hc_msg = on_message(
    Rule(lambda bot, event, state: _in_test_group(event) and _get_plain_text(event) in {"检测", "healthcheck"}),
    priority=5,
    block=True,
)

@hc_msg.handle()
async def _hc_status(bot: Bot, event: Event) -> None:
    dt = now_beijing()
    running = bool(STATE.ping_task and not STATE.ping_task.done())
    last_ping = STATE.last_ping_at.strftime("%Y-%m-%d %H:%M:%S") if STATE.last_ping_at else "无"
    last_rs = STATE.last_restart_at.strftime("%Y-%m-%d %H:%M:%S") if STATE.last_restart_at else "无"
    last_mail = STATE.last_mail_at.strftime("%Y-%m-%d %H:%M:%S") if STATE.last_mail_at else "无"
    auth_ok = "YES" if os.environ.get("QQ_MAIL_AUTH_CODE", "").strip() else "NO"

    deferred = "是" if STATE.deferred_needed else "否"
    deferred_at = STATE.deferred_mark_at.strftime("%Y-%m-%d %H:%M:%S") if STATE.deferred_mark_at else "无"
    deferred_reason = STATE.deferred_reason or "无"

    waiting = "是" if STATE.waiting_login else "否"
    waiting_since = STATE.waiting_since.strftime("%Y-%m-%d %H:%M:%S") if STATE.waiting_since else "无"
    waiting_reason = STATE.waiting_reason or "无"

    sleep_now = "是" if in_sleep_window(dt) else "否"

    await hc_msg.finish(
        f"{dt:%Y-%m-%d %H:%M:%S}（北京时间）\n"
        f"检测任务：{'运行中' if running else '未运行'}\n"
        f"当前连接：{'在线' if driver.bots else '离线/未连接'}\n"
        f"上次心跳：{last_ping}\n"
        f"连续失败：{STATE.consecutive_ping_fails}/{MAX_CONSECUTIVE_PING_FAILS}\n"
        f"上次发邮件：{last_mail}\n"
        f"上次重启NapCat：{last_rs}\n"
        f"授权码加载：{auth_ok}\n"
        f"睡觉窗口：{SLEEP_WINDOW_START.strftime('%H:%M')}~{SLEEP_WINDOW_END.strftime('%H:%M')} | 当前：{sleep_now}\n"
        f"延后标记：{deferred} | {deferred_at} | {deferred_reason}\n"
        f"等待扫码：{waiting} | {waiting_since} | {waiting_reason}\n"
        f"重试策略：10分钟未连接则自动刷新二维码邮件（睡觉窗口内延后至08:45）"
    )


# =========================
# 严格匹配命令：掉线检测 / 重连测试（只在测试群）
# =========================
reconnect_msg = on_message(
    Rule(lambda bot, event, state: _in_test_group(event) and _get_plain_text(event) in {"掉线检测", "重连测试"}),
    priority=5,
    block=True,
)

@reconnect_msg.handle()
async def _reconnect_test(bot: Bot, event: Event) -> None:
    try:
        dt = now_beijing()
        await bot.send_group_msg(
            group_id=TARGET_GROUP_ID,
            message=f'{dt:%Y-%m-%d %H:%M:%S}（北京时间）开始"掉线检测"：将立即重启 NapCat 并发送最新二维码到邮箱。'
        )
    except Exception:
        pass

    await do_recover_flow("手动掉线检测（强制立即执行）")

    try:
        await reconnect_msg.finish("已执行：重启 NapCat -> 等新二维码 -> 发邮件（后续10分钟未连接会自动再发）。")
    except Exception:
        return


# =========================
# 监听 bot_offline
# =========================
offline_notice = on_notice(priority=1, block=False)

@offline_notice.handle()
async def _offline_guard(bot: Bot, event: Event) -> None:
    if getattr(event, "notice_type", None) != "bot_offline":
        return

    reason = getattr(event, "message", "") or "你的帐号当前登录已失效，请重新登录。"
    logger.error(f"[healthcheck] BOT OFFLINE EVENT: {reason}")

    if in_sleep_window(now_beijing()):
        mark_deferred(f"bot_offline：{reason}（睡觉窗口延后处理）")
        return

    await do_recover_flow(f"bot_offline：{reason}")


if __name__ == "__main__":
    print("这是 NoneBot 插件文件，不要直接 python 运行。请在项目根目录使用：nb run")