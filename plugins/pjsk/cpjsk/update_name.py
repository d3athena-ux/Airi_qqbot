from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import requests


# ===== 你要覆盖写入的目标文件 =====
OUT_FILE = Path(r"F:\download\mypjskbot\cpjsk\name_list.txt")

# ===== Clash 代理（你说端口是 7890）=====
# 如果你 Clash 用的是 socks5，请改成： "socks5h://127.0.0.1:7890"
CLASH_PROXY = "http://127.0.0.1:7890"
PROXIES = {"http": CLASH_PROXY, "https": CLASH_PROXY}

# ===== 用“锚点”自动选择正确的 region 数据源 =====
# 你已经确认：sekai.best/card/1314 显示是 日野森志步 => characterId=10
ANCHOR_EXPECT: Dict[int, int] = {
    1314: 10,
    # 你也可以再加更多锚点来更稳，比如：
    # 1310: 12,  # 例：如果你确定 1310 是谁就填
}

# ===== 角色信息（按你给的规则 + 我补齐罗马音全名）=====
# characterId -> (cn_name, short, jp_full, romaji_full)
CHAR_INFO: Dict[int, Tuple[str, str, str, str]] = {
    21: ("初音未来", "miku", "初音ミク", "Hatsune Miku"),
    22: ("镜音铃", "rin", "鏡音リン", "Kagamine Rin"),
    23: ("镜音连", "len", "鏡音レン", "Kagamine Len"),
    24: ("巡音流歌", "luka", "巡音ルカ", "Megurine Luka"),
    25: ("MEIKO", "meiko", "MEIKO", "MEIKO"),
    26: ("KAITO", "kaito", "KAITO", "KAITO"),
    1: ("星乃一歌", "ick", "星乃一歌", "Hoshino Ichika"),
    2: ("天马咲希", "saki", "天馬咲希", "Tenma Saki"),
    3: ("望月穗波", "hnm", "望月穂波", "Mochizuki Honami"),
    4: ("日野森志步", "shiho", "日野森志歩", "Hinomori Shiho"),
    5: ("花里实乃理", "mnr", "花里みのり", "Hanazato Minori"),
    6: ("桐谷遥", "hrk", "桐谷遥", "Kiritani Haruka"),
    7: ("桃井爱莉", "airi", "桃井愛莉", "Momoi Airi"),
    8: ("日野森雫", "szk", "日野森雫", "Hinomori Shizuku"),
    9: ("小豆泽心羽", "Khn", "小豆沢こはね", "Azusawa Kohane"),
    10: ("白石杏", "an", "白石杏", "Shiraishi An"),
    11: ("东云彰人", "akt", "東雲彰人", "Shinonome Akito"),
    12: ("青柳冬弥", "toya", "青柳冬弥", "Aoyagi Toya"),
    13: ("天马司", "tks", "天馬司", "Tenma Tsukasa"),
    14: ("凤笑梦", "emu", "鳳えむ", "Otori Emu"),
    15: ("草薙宁宁", "nene", "草薙寧々", "Kusanagi Nene"),
    16: ("神代类", "rui", "神代類", "Kamishiro Rui"),
    17: ("宵崎奏", "knd", "宵崎奏", "Yoisaki Kanade"),
    18: ("朝比奈真冬", "mfy", "朝比奈まふゆ", "Asahina Mafuyu"),
    19: ("东云绘名", "ena", "東雲絵名", "Shinonome Ena"),
    20: ("晓山瑞希", "mzk", "暁山瑞希", "Akiyama Mizuki"),
}

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0 Safari/537.36"
)

# 各区对应的 repo
REGION_TO_REPO = {
    "jp": "sekai-master-db-diff",
    "en": "sekai-master-db-en-diff",
    "tc": "sekai-master-db-tc-diff",
    "kr": "sekai-master-db-kr-diff",
    "cn": "sekai-master-db-cn-diff",
}

def cards_urls_for_region(region: str) -> List[str]:
    repo = REGION_TO_REPO[region]
    return [
        # 1) jsDelivr（通常更稳）
        f"https://cdn.jsdelivr.net/gh/Sekai-World/{repo}@main/cards.json",
        # 2) ghproxy（某些网络环境更稳）
        f"https://ghproxy.com/https://raw.githubusercontent.com/Sekai-World/{repo}/main/cards.json",
        # 3) GitHub raw（直连可用时最快）
        f"https://raw.githubusercontent.com/Sekai-World/{repo}/main/cards.json",
        # 4) GitHub Pages（Sekai World 自己也用它当 json 域名的一部分）
        f"https://sekai-world.github.io/{repo}/cards.json",
    ]

def fetch_json_with_fallback(
    urls: Iterable[str],
    session: requests.Session,
    retries_per_url: int = 4,
    timeout: int = 40,
) -> Tuple[object, str]:
    last_err: Optional[Exception] = None
    for url in urls:
        for i in range(retries_per_url):
            try:
                r = session.get(url, timeout=timeout)
                r.raise_for_status()
                return r.json(), url
            except Exception as e:
                last_err = e
                time.sleep(1.0 + 0.7 * i)
    raise RuntimeError(f"All sources failed. Last error: {last_err}")

def build_cardid_to_charid(cards: List[dict]) -> Dict[int, int]:
    out: Dict[int, int] = {}
    for c in cards:
        try:
            cid = int(c.get("id"))
        except Exception:
            continue
        # cards.json 里通常是 characterId；少数实现可能是 gameCharacterId
        raw_char = c.get("characterId")
        if raw_char is None:
            raw_char = c.get("gameCharacterId")
        try:
            char_id = int(raw_char) if raw_char is not None else 0
        except Exception:
            char_id = 0
        out[cid] = char_id
    return out

def pick_region_by_anchor(session: requests.Session) -> Tuple[str, List[dict], str]:
    """
    依次尝试 jp/en/tc/kr/cn，找出能满足 ANCHOR_EXPECT 的 region。
    """
    candidates = ["jp", "en", "tc", "kr", "cn"]
    best: Optional[Tuple[str, List[dict], str]] = None

    for region in candidates:
        urls = cards_urls_for_region(region)
        try:
            cards_obj, used_url = fetch_json_with_fallback(urls, session=session)
            if not isinstance(cards_obj, list):
                continue
            cards: List[dict] = cards_obj  # type: ignore
            m = build_cardid_to_charid(cards)

            ok = True
            for card_id, expected_char_id in ANCHOR_EXPECT.items():
                got = m.get(card_id, None)
                if got != expected_char_id:
                    ok = False
                    break

            print(f"[DEBUG] try REGION={region} source={used_url} "
                  + " ".join([f"anchor({k})={m.get(k)}" for k in ANCHOR_EXPECT.keys()]))

            if ok:
                return region, cards, used_url

            # 保底：记录第一个可用的
            if best is None:
                best = (region, cards, used_url)

        except Exception as e:
            print(f"[DEBUG] try REGION={region} failed: {e}")

    if best is None:
        raise RuntimeError("All regions failed to fetch cards.json (even with proxy).")

    print("[WARN] No region matched anchors; fallback to first available:", best[0])
    return best

def main() -> None:
    session = requests.Session()
    session.headers.update({"User-Agent": UA})
    # 强制走 Clash；如果你想“能直连就直连”，可以把下面这行注释掉
    session.proxies.update(PROXIES)

    region, cards, used_url = pick_region_by_anchor(session)
    card_map = build_cardid_to_charid(cards)
    max_id = max(card_map.keys()) if card_map else 0

    # 全覆盖写入 1..max_id
    lines: List[str] = []
    missing_cards = 0
    for card_id in range(1, max_id + 1):
        char_id = card_map.get(card_id)
        if char_id is None:
            missing_cards += 1
            lines.append(f"{card_id}\t\t\t\t")
            continue

        cn, short, jp, romaji = CHAR_INFO.get(char_id, ("", "", "", ""))
        lines.append(f"{card_id}\t{cn}\t{short}\t{jp}\t{romaji}")

    OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    OUT_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(f"OK: rewrote {OUT_FILE}")
    print(f"REGION={region} range: 1..{max_id} lines={len(lines)} missing_cards={missing_cards}")
    print(f"source=net:{used_url}")

    # 你想现场验证 1314 的话
    if 1314 <= max_id:
        print(f"[CHECK] card 1314 charId={card_map.get(1314)} row={lines[1313]}")

if __name__ == "__main__":
    main()
