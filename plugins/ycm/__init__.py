from nonebot import on_regex, logger, get_driver
from nonebot.adapters.onebot.v11 import GroupMessageEvent
from nonebot.rule import Rule
from typing import Dict, List, Optional, Any
from datetime import datetime, timedelta
import asyncio
import json
import os
import re
import time

try:
    import websockets
except ImportError:
    websockets = None


# =========================================================
# 原有群内房间数据
# =========================================================
rooms: Dict[int, List[Dict[str, Any]]] = {}

# 与你网站逻辑保持一致：可选从 raw_message 尾部提取 / 昵称
_RE_TRAILING_NAME = re.compile(r"\s*/\s*(?P<name>[^/]+)\s*$")

# 从环境变量读取，和你网站一致
PJSK_WS_URL = os.getenv("PJSK_WS_URL", "").strip()
if not PJSK_WS_URL:
    # 兜底，防止你忘了配环境变量
    PJSK_WS_URL = "wss://api-pjsekai-zhcn.mid.red/station"


# =========================================================
# 国服实时车站缓存（照你网站的思路）
# =========================================================
CN_LIVE_CACHE: List[Dict[str, Any]] = []
CN_LIVE_LOCK = asyncio.Lock()

station_last_recv_ts: int = 0
station_connected: bool = False
station_task: Optional[asyncio.Task] = None


# =========================================================
# 群内本地房间工具函数（尽量不改原逻辑）
# =========================================================
def clean_expired_rooms(group_id: int):
    if group_id not in rooms:
        return
    now = datetime.now()
    rooms[group_id] = [
        r for r in rooms[group_id]
        if now - r["create_time"] <= timedelta(hours=1)
    ]
    if not rooms[group_id]:
        del rooms[group_id]


def find_user_room(group_id: int, user_id: str) -> Optional[Dict[str, Any]]:
    if group_id not in rooms:
        return None
    for room in rooms[group_id]:
        if user_id in room.get("members", []):
            return room
    return None


# =========================================================
# 借鉴你网站 app.py 的站点解析逻辑
# =========================================================
def _normalize_cn_item(x: Dict[str, Any]) -> Dict[str, Any]:
    """
    与你网站 app.py 的 _normalize_cn_item 保持一致思路：
    number -> room_id
    raw_message -> desc
    time(ms) -> created_ts(s)
    """
    room_id = str(x.get("number") or "").strip()
    raw = str(x.get("raw_message") or "").strip()

    ts_ms = 0
    try:
        ts_ms = int(x.get("time") or 0)
    except Exception:
        ts_ms = 0

    created_ts = ts_ms // 1000 if ts_ms else int(time.time())

    # 去掉 raw_message 前面重复房号
    desc = raw
    if room_id and desc.startswith(room_id):
        desc = desc[len(room_id):].lstrip()

    leader_name = ""
    m = _RE_TRAILING_NAME.search(raw)
    if m:
        leader_name = m.group("name").strip()

    return {
        "source": "cn_live",
        "room_id": room_id,
        "created_ts": created_ts,
        "leader_name": leader_name,
        "leader_qq": "",
        "desc": desc or raw or "（无描述）",
    }


async def _update_cn_cache(new_items: List[Dict[str, Any]]) -> None:
    """
    与你网站逻辑一致：按 room_id 合并/去重，以最新时间为准
    """
    async with CN_LIVE_LOCK:
        existing = {i["room_id"]: i for i in CN_LIVE_CACHE if i.get("room_id")}
        for it in new_items:
            rid = it.get("room_id")
            if not rid:
                continue
            old = existing.get(rid)
            if (not old) or it.get("created_ts", 0) >= old.get("created_ts", 0):
                existing[rid] = it

        merged = list(existing.values())
        merged.sort(key=lambda x: x.get("created_ts", 0), reverse=True)

        CN_LIVE_CACHE.clear()
        CN_LIVE_CACHE.extend(merged[:300])


async def _cn_ws_loop():
    """
    完全按照你网站成功版本的思路：
    - 常驻连接
    - 只认 action == sendRoomNumberList
    - 从 response 里取列表
    """
    global station_last_recv_ts, station_connected

    if websockets is None:
        logger.warning("[YCM] 未安装 websockets，无法监听国服车站")
        return

    if not PJSK_WS_URL:
        logger.warning("[YCM] PJSK_WS_URL 为空，跳过车站监听")
        return

    logger.info(f"[YCM] 国服车站监听启动，URL={PJSK_WS_URL}")

    while True:
        try:
            async with websockets.connect(
                PJSK_WS_URL,
                ping_interval=20,
                ping_timeout=20,
                origin="https://pjsk-zh.mid.red",
                additional_headers={"User-Agent": "Mozilla/5.0"},
            ) as ws:
                station_connected = True
                logger.info("[YCM] 国服车站 WS 已连接")

                async for msg in ws:
                    station_last_recv_ts = int(time.time())

                    if isinstance(msg, (bytes, bytearray)):
                        try:
                            msg = msg.decode("utf-8", errors="ignore")
                        except Exception:
                            continue

                    try:
                        data = json.loads(msg)
                    except Exception:
                        logger.debug(f"[YCM] 收到非 JSON 消息: {str(msg)[:120]}")
                        continue

                    action = data.get("action")
                    if action != "sendRoomNumberList":
                        logger.debug(f"[YCM] 忽略 action={action}")
                        continue

                    resp = data.get("response") or []
                    if not isinstance(resp, list):
                        logger.debug(f"[YCM] response 不是 list: {type(resp)}")
                        continue

                    items = []
                    for x in resp:
                        if isinstance(x, dict):
                            item = _normalize_cn_item(x)
                            if item.get("room_id"):
                                items.append(item)

                    logger.info(f"[YCM] 收到 sendRoomNumberList，房间数={len(items)}")

                    if items:
                        await _update_cn_cache(items)

        except Exception as e:
            station_connected = False
            logger.warning(f"[YCM] 国服车站 WS 断开/重连: {repr(e)}")

        await asyncio.sleep(2)


def ensure_station_task():
    global station_task
    if station_task is None or station_task.done():
        station_task = asyncio.create_task(_cn_ws_loop())
        logger.info("[YCM] 已启动国服车站后台任务")


def format_ago(secs: int) -> str:
    if secs < 60:
        return f"{secs}秒前"
    if secs < 3600:
        return f"{secs // 60}分钟前"
    return f"{secs // 3600}小时前"


async def get_cn_station_text(limit: int = 4) -> str:
    now = int(time.time())

    if websockets is None:
        return "（未安装 websockets，请先 pip install websockets）"

    async with CN_LIVE_LOCK:
        items = list(CN_LIVE_CACHE[:limit])

    if not station_connected and not items:
        return "（国服车站连接中，暂未获取到实时数据）"

    if not items:
        return "（国服车站已连接，但暂时没有车站列表推送）"

    lines = ["—— 国服车站最新车队 ——"]
    for idx, item in enumerate(items, 1):
        room_id = item.get("room_id") or "?????"
        desc = item.get("desc") or "（无描述）"
        leader = item.get("leader_name") or "CN 实时"
        created_ts = int(item.get("created_ts") or now)
        ago = format_ago(max(0, now - created_ts))
        lines.append(f"{idx}. {room_id} | {leader} | {desc} | {ago}")

    if station_last_recv_ts:
        lines.append(f"最近推送：{format_ago(max(0, now - station_last_recv_ts))}")
    return "\n".join(lines)


# =========================================================
# 启动时自动拉起后台监听
# =========================================================
driver = get_driver()


@driver.on_startup
async def _startup_ycm_station():
    ensure_station_task()


# =========================================================
# 1. 开车
# =========================================================
create_matcher = on_regex(
    r"^(?:"
    r"\[CQ:at,qq=all\]\s*(?:kc|开车)?\s*(\d{5})"
    r"|(?:kc|开车)\s*(\d{5})"
    r")$",
    priority=10,
    block=True,
)


@create_matcher.handle()
async def handle_create(event: GroupMessageEvent):
    group_id = event.group_id
    user_id = str(event.user_id)
    plain = event.get_plaintext().strip()

    match = re.search(r"(\d{5})", plain)
    if not match:
        return
    room_id = match.group(1)

    clean_expired_rooms(group_id)

    if find_user_room(group_id, user_id):
        await create_matcher.finish("❌ 你已经在某辆车上了，一人只能一辆车哦~")

    if group_id not in rooms:
        rooms[group_id] = []

    if any(r["room_id"] == room_id for r in rooms[group_id]):
        await create_matcher.finish(f"❌ 房间号 {room_id} 已存在！")

    rooms[group_id].append({
        "room_id": room_id,
        "owner": user_id,
        "owner_name": event.sender.card or event.sender.nickname or user_id,
        "count": 1,
        "members": [user_id],
        "create_time": datetime.now(),
        "is_full": False,
    })
    await create_matcher.finish(f"✅ 开车成功！房间号 {room_id}（当前 1/5 人）")


# =========================================================
# 2. 查询房间 ycm / 有车没
# =========================================================
query_matcher = on_regex(r"^(ycm|有车没)$", priority=10, block=True)


@query_matcher.handle()
async def handle_query(event: GroupMessageEvent):
    group_id = event.group_id
    clean_expired_rooms(group_id)

    ensure_station_task()

    if group_id in rooms and rooms[group_id]:
        lines = []
        for i, r in enumerate(rooms[group_id], 1):
            status = "【已满员】" if r.get("is_full") else ""
            lines.append(
                f"{i}. 房间 {r['room_id']} —— {r['count']}/5 人 {status}（车主：{r.get('owner_name', '未知')}）"
            )
        local_text = "🚗 当前群内车况：\n" + "\n".join(lines)
    else:
        local_text = "目前群内没有车！快来开车吧~"

    station_text = await get_cn_station_text(limit=4)
    await query_matcher.finish(f"{local_text}\n\n{station_text}")


# =========================================================
# 3. 上车
# =========================================================
board_matcher = on_regex(r"^(车\+\+|wscl|车\+1|sc|上车)(\s+\d{5})?$", priority=10, block=True)


@board_matcher.handle()
async def handle_board(event: GroupMessageEvent):
    group_id = event.group_id
    user_id = str(event.user_id)
    plain = event.get_plaintext().strip()

    clean_expired_rooms(group_id)
    if group_id not in rooms or not rooms[group_id]:
        await board_matcher.finish("当前没有房间，请先开车！")

    if find_user_room(group_id, user_id):
        await board_matcher.finish("你已经在车上了，不能重复上车！")

    match = re.search(r"(\d{5})", plain)
    target_id = match.group(1) if match else None

    target_room = None
    if len(rooms[group_id]) == 1 and not target_id:
        target_room = rooms[group_id][0]
    elif target_id:
        target_room = next((r for r in rooms[group_id] if r["room_id"] == target_id), None)
        if not target_room:
            await board_matcher.finish(f"房间号 {target_id} 不存在！")
    else:
        await board_matcher.finish("当前有多辆车，请指定房间号，例如：上车 12345")

    if target_room["is_full"]:
        await board_matcher.finish(f"房间 {target_room['room_id']} 已满员，无法上车！")

    if target_room["count"] >= 5:
        target_room["is_full"] = True
        await board_matcher.finish(f"房间 {target_room['room_id']} 已满员（5/5）！")

    target_room["count"] += 1
    target_room["members"].append(user_id)
    if target_room["count"] >= 5:
        target_room["is_full"] = True

    await board_matcher.finish(
        f"✅ 上车成功！房间 {target_room['room_id']} 当前 {target_room['count']}/5 人"
        + ("【已满员】" if target_room["is_full"] else "")
    )


# =========================================================
# 4. 下车
# =========================================================
leave_matcher = on_regex(r"^(车--|wxcl|车-1|xc|下车)(\s+\d{5})?$", priority=10, block=True)


@leave_matcher.handle()
async def handle_leave(event: GroupMessageEvent):
    group_id = event.group_id
    user_id = str(event.user_id)
    plain = event.get_plaintext().strip()

    clean_expired_rooms(group_id)
    if group_id not in rooms or not rooms[group_id]:
        await leave_matcher.finish("当前没有房间！")

    match = re.search(r"(\d{5})", plain)
    target_id = match.group(1) if match else None

    target_room = None
    if len(rooms[group_id]) == 1 and not target_id:
        target_room = rooms[group_id][0]
    elif target_id:
        target_room = next((r for r in rooms[group_id] if r["room_id"] == target_id), None)
        if not target_room:
            await leave_matcher.finish(f"房间号 {target_id} 不存在！")
    else:
        await leave_matcher.finish("请指定房间号，例如：下车 12345")

    if target_room["owner"] == user_id:
        await leave_matcher.finish("车主不能下车！请使用「砸车」指令解散房间。")

    if user_id not in target_room["members"]:
        await leave_matcher.finish("你不在该房间，无法下车！")

    target_room["count"] -= 1
    target_room["members"].remove(user_id)
    if target_room["count"] < 5:
        target_room["is_full"] = False

    await leave_matcher.finish(f"✅ 下车成功！房间 {target_room['room_id']} 当前 {target_room['count']}/5 人")


# =========================================================
# 5. 砸车
# =========================================================
cancel_matcher = on_regex(r"^(砸车所有|zcsy|没车|mc)$|^(砸车|zc)(\s+\d{5})?$", priority=10, block=True)


@cancel_matcher.handle()
async def handle_cancel(event: GroupMessageEvent):
    group_id = event.group_id
    user_id = str(event.user_id)
    plain = event.get_plaintext().strip()

    clean_expired_rooms(group_id)
    if group_id not in rooms or not rooms[group_id]:
        await cancel_matcher.finish("当前没有房间！")

    if plain in ["砸车所有", "zcsy", "没车", "mc"]:
        count = len(rooms[group_id])
        del rooms[group_id]
        await cancel_matcher.finish(f"已砸掉群内所有车（共 {count} 辆）")

    match = re.search(r"(\d{5})", plain)
    target_id = match.group(1) if match else None

    if target_id:
        target_room = next((r for r in rooms[group_id] if r["room_id"] == target_id), None)
        if not target_room:
            await cancel_matcher.finish(f"房间号 {target_id} 不存在！")
        if target_room["owner"] != user_id:
            await cancel_matcher.finish("只有车主才能砸车！")
        rooms[group_id].remove(target_room)
        if not rooms[group_id]:
            del rooms[group_id]
        await cancel_matcher.finish(f"✅ 房间 {target_id} 已砸车")
    else:
        user_rooms = [r for r in rooms[group_id] if r["owner"] == user_id]
        if not user_rooms:
            await cancel_matcher.finish("你没有开车，无法砸车！")
        target = user_rooms[0]
        rooms[group_id].remove(target)
        if not rooms[group_id]:
            del rooms[group_id]
        await cancel_matcher.finish(f"✅ 你的房间 {target['room_id']} 已砸车")


# =========================================================
# 6. 换车
# =========================================================
change_matcher = on_regex(r"^(hc|换车)\s*(\d{5})$", priority=10, block=True)


@change_matcher.handle()
async def handle_change(event: GroupMessageEvent):
    group_id = event.group_id
    user_id = str(event.user_id)
    match = re.search(r"(\d{5})", event.get_plaintext())
    if not match:
        return
    new_id = match.group(1)

    clean_expired_rooms(group_id)

    if group_id not in rooms:
        rooms[group_id] = []

    if any(r["room_id"] == new_id for r in rooms[group_id]):
        await change_matcher.finish(f"❌ 房间号 {new_id} 已存在！")

    user_rooms = [r for r in rooms[group_id] if r["owner"] == user_id]
    if user_rooms:
        old = user_rooms[0]
        old_id = old["room_id"]
        old["room_id"] = new_id
        await change_matcher.finish(f"✅ 换车成功！{old_id} → {new_id}")
    else:
        rooms[group_id].append({
            "room_id": new_id,
            "owner": user_id,
            "owner_name": event.sender.card or event.sender.nickname or user_id,
            "count": 1,
            "members": [user_id],
            "create_time": datetime.now(),
            "is_full": False,
        })
        await change_matcher.finish(f"✅ 已创建新房间 {new_id}（当前 1/5 人）")
