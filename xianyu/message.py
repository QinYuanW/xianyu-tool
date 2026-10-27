"""话术生成：模板 + 每条商品的个性化填充。

原则：不做纯模板广播。同一段文字发给 30 个人，对方一眼就能看出来，
被举报「骚扰」的概率比回复率还高。所以这里强制带上商品标题和价格，
并且留给人工在确认环节改一句「针对这台机器的具体问题」。
"""
from __future__ import annotations

import re

PRICE_FMT = re.compile(r"(\d+(?:\.\d+)?)")
# 闲鱼的「标题」其实是一整段商品描述（动辄 80 字 + 一堆 ✅）。
# 原样塞进话术会变成「看到你在出「iPhone13 128G 粉色国行双卡，95新。功能全正常 无暗病，面容灵敏，」」，
# 又长又难看，对方一眼就知道是机器拼接的。所以先切出一句能读的短语。
SEG_SPLIT = re.compile(r"[，,。.！!？?；;、|｜/\\\n]+")
EMOJI = re.compile(r"[✅✔✓❌✖🌟✨🔥💯📱🎁]+")


def short_title(title: str, limit: int = 20) -> str:
    """从长描述里切出一个 8–20 字、可直接嵌进话术的商品短语。"""
    t = (title or "").strip()
    if not t:
        return ""
    t = EMOJI.sub(" ", t)
    parts = [p.strip() for p in SEG_SPLIT.split(t) if p.strip()]
    out = ""
    for p in parts:
        candidate = f"{out} {p}".strip() if out else p
        if out and len(candidate) > limit:
            break
        out = candidate
        if len(out) >= 8:
            break
    if not out:
        out = t
    out = re.sub(r"\s+", " ", out).strip()
    if len(out) > limit:
        cut = out[:limit]
        # 别在词中间截断（"手机各项功…"很难看），能退回上一个空格就退
        if " " in cut:
            head = cut.rsplit(" ", 1)[0]
            if len(head) >= 12:
                cut = head
        return cut.rstrip() + "…"
    return out


def fmt_price(price: float | None) -> str:
    if price is None:
        return "这个价"
    if price >= 10000:
        return f"¥{price/10000:.2f}万".replace(".00万", "万")
    return f"¥{price:g}"


def render(template: str, item: dict, signature: str = "") -> str:
    text = template.format(
        title=short_title(item.get("title") or ""),
        price=fmt_price(item.get("price")),
        keyword=item.get("keyword", ""),
        seller=item.get("seller_name", "") or "你好",
    )
    if signature:
        text = f"{text}\n{signature}"
    return text


def sanity_check(text: str) -> list[str]:
    """发送前的最低质量检查。宁可拦住一条，也不要发出去一条像机器人的。"""
    warns: list[str] = []
    if len(text) < 8:
        warns.append("内容过短，容易被视为无效骚扰")
    if len(text) > 300:
        warns.append("内容过长，首条消息建议 60 字内")
    if text.count("http") or "微信" in text or "vx" in text.lower():
        warns.append("含站外引流/联系方式，闲鱼会直接判违规")
    if re.search(r"(.)\1{4,}", text):
        warns.append("疑似重复字符刷屏")
    return warns
