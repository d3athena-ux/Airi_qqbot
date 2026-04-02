# NoneBot 点歌插件（NapCat WS / OneBot v11）

## 功能
- 触发：`点歌 xxx` / `点播 xxx`
- 返回 3 个候选项
- 用户发送 `点 1` / `点 2` / `点 3` 选择播放
- 优先发送自定义音乐卡片
- 卡片失败时可自动降级为 record 段
- 新增 `cache/` 目录，使用 `music_cache.json` 缓存已选歌曲
- 支持多音源、多音质顺序兜底

## 安装
把 `music` 文件夹放到你的 NoneBot 插件目录，确保项目已安装：

```bash
pip install httpx
```

然后在 `.enbv.prod` 或插件加载配置里启用该插件。

## 可选配置（.env / .env.prod）
```env
MUSIC_SEARCH_URL=https://music.163.com/api/search/get/web
MUSIC_LX_API_URL=https://88.lxmusic.xn--fiqs8s
MUSIC_LX_API_KEY=lxmusic
MUSIC_LX_SECRET_KEY=JaJ?a7Nwk_Fgj?2o:znAkst
MUSIC_LX_SCRIPT_MD5=1888f9865338afe6d5534b35171c61a4

# 默认候选来源（目前候选搜索仍基于网易云）
MUSIC_DEFAULT_SOURCE=wy
MUSIC_DEFAULT_QUALITY=128k

# 多音源兜底顺序，按顺序尝试
MUSIC_SOURCE_PRIORITY=wy,kw,tx,mg,kg

# 多音质兜底顺序，按顺序尝试
MUSIC_QUALITY_PRIORITY=320k,128k

# card 或 record
MUSIC_SEND_MODE=card
MUSIC_ENABLE_RECORD_FALLBACK=true
MUSIC_SEARCH_LIMIT=3
MUSIC_HTTP_TIMEOUT=15
```

## 说明
1. 当前实现使用网易云搜索拿候选歌曲，再通过落雪接口按 `音源 -> 音质` 顺序兜底拿播放链接。
2. `cache/music_cache.json` 保存的是“点歌关键词 -> 最后一次成功播放结果”的映射，下次同关键词会直接播放。
3. 缓存里会记录最终命中的 `source` 和 `quality`，所以下次同关键词通常会更快。
4. 后续可以继续扩展：
   - 增加封面图本地缓存
   - 增加 pending 选择超时清理
   - 增加歌词、专辑信息展示
