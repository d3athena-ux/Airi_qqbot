from nonebot import on_regex
from nonebot.adapters.onebot.v11 import GroupMessageEvent, MessageSegment
from nonebot.params import RegexGroup
from nonebot.log import logger
import httpx
import random
from PIL import Image
import io
import base64

INDEX_URL = "https://koishi.js.org/QFace/assets/qq_emoji/_index.json"
BASE_URL = "https://koishi.js.org/QFace/"

MANUAL_DESCRIBE_MAP = {
    "424": "续标识",
    "425": "求放过",
    "426": "玩火",
    "427": "偷感",
    "428": "收到",
    "458": "我吗",
    "459": "优雅",
    "460": "硬撑",
    "461": "宕机",
    "462": "无语",
}

_EMOJI_DATA_MAP = {}
_DESCRIBE_TO_NUM = {}
_LOADED = False


def _to_b64file(data: bytes) -> str:
    return "base64://" + base64.b64encode(data).decode("ascii")


async def _load_index_once():
    global _LOADED
    if _LOADED:
        return

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(INDEX_URL)
            resp.raise_for_status()
            items = resp.json()

        for item in items:
            eid = str(item.get("emojiId", ""))
            if not eid:
                continue

            describe = item.get("describe", "").strip()
            assets = item.get("assets", [])

            apng = next((a for a in assets if a.get("type") == 2), None)
            png = next((a for a in assets if a.get("type") == 0), None)

            chosen = apng or png
            if chosen and chosen.get("path"):
                url = BASE_URL + chosen["path"]

                if not describe and eid in MANUAL_DESCRIBE_MAP:
                    describe = MANUAL_DESCRIBE_MAP[eid]

                if describe:
                    _EMOJI_DATA_MAP[eid] = (url, describe)
                    clean_describe = describe.lstrip('/')
                    _DESCRIBE_TO_NUM[clean_describe] = eid

        _LOADED = True
        logger.success(f"[emoji] 加载成功！共 {len(_EMOJI_DATA_MAP)} 个表情")

    except Exception as e:
        logger.error(f"[emoji] 加载失败: {type(e).__name__}: {e}")


async def _download_and_convert(url: str) -> bytes:
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        img_bytes = resp.content

    img = Image.open(io.BytesIO(img_bytes))

    if getattr(img, "is_animated", False):
        frames = []
        durations = []

        for i in range(img.n_frames):
            img.seek(i)
            frame = img.convert("RGBA")
            frames.append(frame)
            durations.append(img.info.get("duration", 100))

        output = io.BytesIO()
        frames[0].save(
            output,
            format="GIF",
            save_all=True,
            append_images=frames[1:],
            duration=durations,
            loop=img.info.get("loop", 0),
            disposal=2,
            optimize=False
        )
        return output.getvalue()
    else:
        return img_bytes


random_emoji = on_regex(r"^随机表情$", priority=5, block=True)


@random_emoji.handle()
async def handle_random_emoji(event: GroupMessageEvent):
    logger.success(
        f"OneBot V11 {event.self_id} | [message.group.normal]: "
        f"Message {event.message_id} from {event.user_id}@[群:{event.group_id}] "
        f"'随机表情'"
    )

    await _load_index_once()

    if not _EMOJI_DATA_MAP:
        return

    random_eid = random.choice(list(_EMOJI_DATA_MAP.keys()))
    url, describe = _EMOJI_DATA_MAP[random_eid]

    logger.info(f"[emoji] 随机选中: emojiId={random_eid} {describe}")

    img_data = await _download_and_convert(url)
    await random_emoji.finish(MessageSegment.image(_to_b64file(img_data)))


describe_emoji = on_regex(r"^表情(.+)$", priority=5, block=True)


@describe_emoji.handle()
async def handle_describe_emoji(event: GroupMessageEvent, groups: tuple = RegexGroup()):
    describe_input = groups[0].strip()

    logger.success(
        f"OneBot V11 {event.self_id} | [message.group.normal]: "
        f"Message {event.message_id} from {event.user_id}@[群:{event.group_id}] "
        f"'表情{describe_input}'"
    )

    await _load_index_once()

    if not _DESCRIBE_TO_NUM:
        return

    emojiId = _DESCRIBE_TO_NUM.get(describe_input)

    if not emojiId:
        logger.warning(f"[emoji] 未找到描述: {describe_input}")
        await describe_emoji.finish(f"❌ 未找到表情「{describe_input}」")
        return

    url, describe = _EMOJI_DATA_MAP[emojiId]

    logger.info(f"[emoji] 找到表情: emojiId={emojiId} {describe}")

    img_data = await _download_and_convert(url)
    await describe_emoji.finish(MessageSegment.image(_to_b64file(img_data)))
