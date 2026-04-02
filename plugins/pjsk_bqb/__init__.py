from nonebot import on_command
from nonebot.adapters.onebot.v11 import MessageSegment
from nonebot.params import CommandArg
from nonebot.matcher import Matcher
from pathlib import Path
import json
import random
from PIL import Image, ImageDraw, ImageFont
from io import BytesIO
from nonebot.adapters.onebot.v11 import Message

# =========================================================
# 资源路径配置
# =========================================================
ASSETS_DIR = Path(__file__).parent / "assets"
IMG_DIR = ASSETS_DIR / "img"
LIST_DIR = ASSETS_DIR / "list"
FONTS_DIR = ASSETS_DIR / "fonts"
FONT_1 = FONTS_DIR / "ShangShouFangTangTi.woff2"
FONT_2 = FONTS_DIR / "YurukaStd.woff2"
CHARACTERS_JSON = ASSETS_DIR / "characters.json"

# 当前使用的字体
current_font_index = {
    "default": 0  # 0: ShangShouFangTangTi, 1: YurukaStd
}

FONTS = [FONT_1, FONT_2]
FONT_NAMES = ["ShangShouFangTangTi", "YurukaStd"]


# =========================================================
# 加载角色数据
# =========================================================
def load_characters():
    """加载角色数据"""
    if CHARACTERS_JSON.exists():
        with open(CHARACTERS_JSON, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


characters = load_characters()


def get_character_by_id(char_id: int):
    """根据ID获取角色数据"""
    for char in characters:
        if char.get("id") == str(char_id):
            return char
    return None


# =========================================================
# 工具函数 - 必须在handler之前定义
# =========================================================
def compress_image(img_path: Path, max_size_mb: float = 4) -> bytes:
    """压缩图片到指定大小以下"""
    img = Image.open(img_path)

    # 转换为RGB（如果是RGBA）
    if img.mode == "RGBA":
        img = img.convert("RGB")

    # 初始质量
    quality = 85
    bio = BytesIO()

    while quality > 10:
        bio.seek(0)
        bio.truncate()
        img.save(bio, format="JPEG", quality=quality)

        # 检查文件大小
        size_mb = bio.tell() / (1024 * 1024)
        if size_mb <= max_size_mb:
            break

        quality -= 5

    return bio.getvalue()


def _draw_normal_text(draw: ImageDraw.ImageDraw, lines: list, x: int, y: int, font: ImageFont.FreeTypeFont, color: str,
                      rotation: float):
    """绘制普通文本"""
    line_height = 35

    for i, line in enumerate(lines):
        line_y = y + i * line_height

        # 描边效果
        stroke_width = 3
        for offset_x in range(-stroke_width, stroke_width + 1):
            for offset_y in range(-stroke_width, stroke_width + 1):
                if offset_x != 0 or offset_y != 0:
                    draw.text(
                        (x + offset_x, line_y + offset_y),
                        line,
                        font=font,
                        fill="#000000",
                        anchor="mm"
                    )

        # 主文本
        draw.text((x, line_y), line, font=font, fill=color, anchor="mm")


def draw_emoji(img_path: Path, text: str, color: str, default_text: dict) -> bytes:
    """绘制表情包图片"""
    img = Image.open(img_path).convert("RGBA")
    draw = ImageDraw.Draw(img)

    # 加载字体
    font_size = default_text.get("s", 47)
    current_font = FONTS[current_font_index["default"]]

    try:
        font = ImageFont.truetype(str(current_font), size=font_size)
    except Exception:
        font = ImageFont.load_default()

    # 文本位置和旋转角度
    x = default_text.get("x", 148)
    y = default_text.get("y", 58)
    rotation = default_text.get("r", 0)

    # 绘制文本
    lines = text.split("\n")
    _draw_normal_text(draw, lines, x, y, font, color, rotation)

    # 转换为字节流
    bio = BytesIO()
    img.save(bio, format="PNG")
    return bio.getvalue()


# =========================================================
# 1. PJSK 主指令 - 帮助信息
# =========================================================
pjsk_main = on_command("pjsk", priority=10, block=True)


@pjsk_main.handle()
async def handle_pjsk_main(args: Message = CommandArg()):
    """显示 PJSK 帮助信息"""
    raw_text = args.extract_plain_text().strip()

    if not raw_text:
        help_text = """🌸 初音未来表情包生成器 🌸

📋 可用指令：
• pjsk 列表 - 查看所有表情包
• pjsk 列表 [角色名] - 查看指定角色列表
• pjsk 绘制 [文本] - 随机绘制表情包
• pjsk 绘制 [ID] [文本] - 指定ID绘制
• pjsk 换字体 - 切换字体

💡 示例：
• pjsk 绘制 你好呀
• pjsk 绘制 62 Wonderhoy!
• pjsk 绘制 今天/天气真好
• pjsk 列表 miku

📝 提示：使用 / 可以换行
""".format(len(characters), FONT_NAMES[current_font_index["default"]])

        await pjsk_main.finish(help_text)


# =========================================================
# 2. 列表指令 - 查看所有表情包
# =========================================================
pjsk_list = on_command("pjsk 列表", aliases={"pjsk列表"}, priority=10, block=True)


@pjsk_list.handle()
async def handle_pjsk_list(args: Message = CommandArg()):
    """查看表情包列表"""
    if not characters:
        await pjsk_list.finish("❌ 角色数据未加载，请检查 characters.json 文件！")

    # 获取参数（角色名）
    char_name = args.extract_plain_text().strip()

    if char_name:
        # 查询指定角色列表
        matched_files = []
        for img_file in LIST_DIR.glob("*.jpeg"):
            if char_name.lower() in img_file.stem.lower():
                matched_files.append(img_file)

        if not matched_files:
            await pjsk_list.finish(f"❌ 没有找到 {char_name} 的列表呦~")

        # 发送匹配到的列表（压缩后发送）
        for img_path in matched_files:
            compressed_img = compress_image(img_path, max_size_mb=4)
            await pjsk_list.send(MessageSegment.image(compressed_img))

        await pjsk_list.finish()

    else:
        # 默认返回 characterListAll.jpeg
        all_list_path = LIST_DIR / "characterListAll.jpeg"

        if all_list_path.exists():
            # 压缩图片后发送
            compressed_img = compress_image(all_list_path, max_size_mb=4)
            await pjsk_list.finish(MessageSegment.image(compressed_img))
        else:
            # 如果没有总列表，显示文字列表
            char_groups = {}
            for char in characters:
                char_name_temp = char.get("character", "Unknown")
                if char_name_temp not in char_groups:
                    char_groups[char_name_temp] = []
                char_groups[char_name_temp].append(char.get("id"))

            msg = f"📋 共有 {len(characters)} 个表情包\n\n"
            msg += "🎭 按角色分类：\n"
            for char_name_temp, ids in sorted(char_groups.items()):
                msg += f"  {char_name_temp}: {len(ids)} 个\n"

            msg += f"\n💡 使用方法：pjsk 绘制 [ID] [文本]"
            await pjsk_list.finish(msg)


# =========================================================
# 3. 换字体指令
# =========================================================
pjsk_font = on_command("pjsk 换字体", aliases={"pjsk切换字体"}, priority=10, block=True)


@pjsk_font.handle()
async def handle_pjsk_font():
    """切换字体"""
    current_font_index["default"] = (current_font_index["default"] + 1) % len(FONTS)
    current_font_name = FONT_NAMES[current_font_index["default"]]
    await pjsk_font.finish(f"✅ 已切换字体为：{current_font_name}")


# =========================================================
# 4. 绘制指令 - 核心功能
# =========================================================
pjsk_draw = on_command("pjsk 绘制", aliases={"pjsk绘制"}, priority=10, block=True)


@pjsk_draw.handle()
async def handle_pjsk_draw(args: Message = CommandArg()):
    """绘制表情包"""
    raw_text = args.extract_plain_text().strip()

    if not raw_text:
        await pjsk_draw.finish("❌ 请输入要绘制的文本！\n示例：pjsk 绘制 你好")

    if not characters:
        await pjsk_draw.finish("❌ 角色数据未加载，请检查 characters.json 文件！")

    # 解析参数
    parts = raw_text.split(maxsplit=1)
    character_id = None
    text_content = raw_text

    # 检查第一个参数是否为数字ID
    if len(parts) >= 1:
        try:
            character_id = int(parts[0])
            if len(parts) >= 2:
                text_content = parts[1]
            else:
                await pjsk_draw.finish("❌ 请输入要绘制的文本！\n示例：pjsk 绘制 62 Wonderhoy!")
        except ValueError:
            text_content = raw_text
            character_id = None

    # 支持换行
    text_content = text_content.replace("/", "\n")

    if not text_content:
        await pjsk_draw.finish("❌ 请输入要绘制的文本！")

    # 选择角色
    if character_id is None:
        character = random.choice(characters)
    else:
        character = get_character_by_id(character_id)
        if not character:
            await pjsk_draw.finish(f"❌ 找不到ID为 {character_id} 的表情包！\n提示：使用 pjsk 列表 查看所有可用ID")

    # 获取角色信息
    img_name = character.get("img", "")
    color = character.get("color", "#000000")
    default_text = character.get("defaultText", {})

    # 图片路径
    img_path = IMG_DIR / img_name
    if not img_path.exists():
        await pjsk_draw.finish(f"❌ 找不到图片：{img_name}")

    try:
        # 绘制表情包
        result_image = draw_emoji(img_path, text_content, color, default_text)

        # 发送图片（不使用finish，直接send后return）
        await pjsk_draw.send(MessageSegment.image(result_image))

    except Exception as e:
        await pjsk_draw.finish(f"❌ 绘制失败：{str(e)}")
