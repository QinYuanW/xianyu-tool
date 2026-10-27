"""筛选与数量控制。

设计要点：所有拒绝都要留下 reason，最终写进报告。
这样"为什么这个词只出了 3 条"是可回答的，不用靠猜。
"""
from __future__ import annotations

from .config import Config, KeywordSpec

# 广告 / 非个人卖家 / 与服务无关的常见噪音词
NOISE_PATTERNS = [
    "回收", "验机", "维修", "租赁", "租机", "分期", "免押",
    "招聘", "兼职", "刷单", "代理", "加盟", "批发",
    "同城闪送", "顺丰包邮秒发", "全新未拆封现货", "店铺",
]

# 明确的商家/广告标记，出现在标题里直接排除
MERCHANT_MARKERS = ["旗舰店", "官方店", "专营店", "实体店"]


# 否定前缀：出现在关键词前一个字时，说明这是卖点而不是问题。
# 二手标题里「无维修」「非商家」「不回收」很常见，直接当噪音词命中会误杀好货。
NEG_PREFIX = "无没不非未零免"
# 长一点的否定说法，「没有维修过」这种前一字是「有」，只看单字不够
NEG_WORDS = ("没有", "不含", "不带", "未曾", "从未", "绝不", "不曾", "无任何")

# 赠品 / 附带 / 使用状态标记：出现在关键词前面时，说明它不是商品主体。
# 「爽快的送手机壳」「如图所示套壳无视」「带壳使用」都用它放过。
# 这是实测踩出来的：不加这一层，30 条里 8 条正常手机会因为「壳」被拦。
GIFT_WORDS = ("送", "赠", "带", "含", "附", "加送", "套", "配", "自带", "原装", "附赠")


def _hit(
    text: str,
    words: list[str],
    negation_aware: bool = False,
    gift_aware: bool = False,
) -> str | None:
    """在文本里找命中词。两个可选开关处理两类完全不同的误伤：

    - negation_aware：跳过「无维修」「没有维修过」——否定词把风险变成了卖点。
    - gift_aware：跳过「送手机壳」「套壳无视」——那边说的是赠品或使用状态，
      商品主体还是手机本身。

    注意两个开关要分开用：
      NOISE_PATTERNS（维修/回收）要开 negation_aware，否则「无维修」被误杀；
      但 must_exclude（配件）**不能**开，因为「无配件」是真的缺配件，该排除。
    """
    low = text.lower()
    for w in words:
        if not w:
            continue
        wl = w.lower()
        start = 0
        while True:
            i = low.find(wl, start)
            if i < 0:
                break
            if not negation_aware and not gift_aware:
                return w
            window = low[max(0, i - 8):i]
            if negation_aware:
                neg = (i > 0 and low[i - 1] in NEG_PREFIX) or any(n in window for n in NEG_WORDS)
                if neg:
                    start = i + len(wl)
                    continue
            if gift_aware and any(g in window for g in GIFT_WORDS):
                start = i + len(wl)
                continue
            return w
    return None


def judge(item: dict, spec: KeywordSpec, cfg: Config, seller_counts: dict[str, int]) -> tuple[bool, str]:
    """返回 (是否通过, 原因码)。原因码会写进报告，便于调参。

    判定顺序是有讲究的，从「最能说明问题」到「最笼统」：
      排除词 → 回收/租赁等噪音 → 旗舰店等商家标记 → 必含词 → 价格
    反例：一条「iPhone 13 手机壳 液态硅胶 ¥19」如果先判必含词，
    会记成 missing_include(国行)；真正该告诉你的是「它是个壳」。
    同理「专业回收 iPhone 高价上门」若先判价格，会记成 price_below，
    照着这个原因调价格区间就永远调不对。
    """
    title = (item.get("title") or "").strip()
    if not title:
        return False, "no_title"

    # 排除词开 gift_aware 但不开 negation_aware：
    # 「送手机壳」「套壳无视」放过（说的是赠品/使用状态），
    # 而「无配件」照旧排除（那是真的缺配件）。
    bad = _hit(title, spec.must_exclude, gift_aware=True)
    if bad:
        return False, f"excluded_word({bad})"

    noise = _hit(title, NOISE_PATTERNS, negation_aware=True, gift_aware=True)
    if noise:
        return False, f"noise({noise})"

    merchant = _hit(title, MERCHANT_MARKERS, negation_aware=True)
    if merchant:
        return False, f"merchant({merchant})"

    if spec.must_include and not all(w.lower() in title.lower() for w in spec.must_include):
        found = [w for w in spec.must_include if w.lower() not in title.lower()]
        return False, f"missing_include({','.join(found)})"

    price = item.get("price")
    if price is None:
        return False, "no_price"
    if price < spec.price_min:
        return False, f"price_below({price:g}<{spec.price_min:g})"
    if price > spec.price_max:
        return False, f"price_above({price:g}>{spec.price_max:g})"

    # 地区白名单：关键词级优先，其次全局
    allow = spec.region_allow or cfg.glob.get("region_allow") or []
    region = item.get("region") or ""
    if allow and region and not any(a in region for a in allow):
        return False, f"region_deny({region})"
    deny = cfg.glob.get("region_deny") or []
    if deny and region and any(d in region for d in deny):
        return False, f"region_blocked({region})"

    # 同一个卖家本次最多取 N 条，避免一个卖家刷屏占满结果
    sk = item.get("seller_key") or ""
    if sk and seller_counts.get(sk, 0) >= int(cfg.glob["max_per_seller"]):
        return False, f"seller_quota({sk})"

    return True, "ok"


def select(
    candidates: list[dict],
    spec: KeywordSpec,
    cfg: Config,
    blocked: dict[str, str],
    contacted_sellers: set[str],
) -> tuple[list[dict], list[dict]]:
    """按顺序筛选，同时对数量做三重截断：关键词级、卖家级、全局级（全局在上层做）。

    blocked: {item_id: 原因码}
      已经处理过的商品（contacted / skipped）→ 'already_handled'
      本次运行前面关键词已经选中的商品      → 'duplicate_seen'
    这样把「跨次增量」和「本次内去重」分开，原因码不会混在一起。

    返回 (通过的列表, 被拒的列表[含 reason])。
    """
    accepted: list[dict] = []
    rejected: list[dict] = []
    seller_counts: dict[str, int] = {}
    seen: set[str] = set()

    for it in candidates:
        iid = it.get("item_id")
        if not iid:
            rejected.append({**it, "reason": "no_item_id"})
            continue
        if iid in seen:  # 同一页/多页重复出现
            rejected.append({**it, "reason": "duplicate_seen"})
            continue
        seen.add(iid)

        if iid in blocked:
            rejected.append({**it, "reason": blocked[iid]})
            continue

        sk = it.get("seller_key") or ""
        # 已触达过的卖家不再二次打扰 —— 这是防"骚扰"最重要的一道闸
        if sk and sk in contacted_sellers:
            rejected.append({**it, "reason": "seller_already_contacted"})
            continue

        ok, reason = judge(it, spec, cfg, seller_counts)
        if not ok:
            rejected.append({**it, "reason": reason})
            continue

        accepted.append(it)
        if sk:
            seller_counts[sk] = seller_counts.get(sk, 0) + 1

        if len(accepted) >= spec.max_items:
            break

    return accepted, rejected
