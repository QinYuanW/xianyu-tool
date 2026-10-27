"""探测闲鱼搜索页的「筛选栏」结构：价格 / 区域 / 排序 / 成色。

目的：前端页面要让用户选筛选条件，RPA 去点闲鱼的筛选控件。所以必须先搞清：
  1. 筛选栏长什么样、文案是什么、点得动的是哪个节点
  2. 价格区间是输入框还是预设档位
  3. 能不能用 URL 参数直接落地（比点 UI 稳得多）

    .venv/Scripts/python.exe tools/probe_filter.py "iPhone 13 128G"

产出 out/probe_filter_*.json，含每一步的 DOM 快照和 URL 变化。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from xianyu.browser import Session  # noqa: E402
from xianyu.config import load  # noqa: E402
from xianyu.logger import setup  # noqa: E402

# 在页面里找出「筛选栏」：文案短、可点击、位于页面上半部分的节点
FIND_BAR_JS = """() => {
  const words = ['综合','最新','价格','区域','地区','成色','筛选','个人闲置','验货宝','包邮','发货'];
  const out = [];
  const all = document.querySelectorAll('div,span,button,a,li');
  for (const el of all) {
    const t = (el.innerText || '').trim();
    if (!t || t.length > 6) continue;
    if (!words.some(w => t === w || t.startsWith(w))) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) continue;
    if (r.top > 700) continue;              // 只在首屏上半部分找
    out.push({
      text: t,
      tag: el.tagName,
      cls: (el.className || '').toString().slice(0, 90),
      top: Math.round(r.top), left: Math.round(r.left),
      w: Math.round(r.width), h: Math.round(r.height),
      clickable: el.tagName === 'BUTTON' || el.tagName === 'A' || !!el.onclick
                 || getComputedStyle(el).cursor === 'pointer',
      parentCls: (el.parentElement && el.parentElement.className || '').toString().slice(0, 90),
    });
  }
  // 同一文案去重，保留面积最大的那个（通常是最外层的可点区域）
  const best = {};
  for (const o of out) {
    const k = o.text;
    if (!best[k] || o.w * o.h > best[k].w * best[k].h) best[k] = o;
  }
  return Object.values(best);
}"""

# 点开某个筛选后，把新出现的浮层结构打出来
POPUP_JS = """() => {
  const out = [];
  // 常见浮层：绝对定位、z-index 高、含输入框或选项列表
  for (const el of document.querySelectorAll('div')) {
    const cs = getComputedStyle(el);
    if (cs.position !== 'absolute' && cs.position !== 'fixed') continue;
    const z = parseInt(cs.zIndex || '0', 10);
    if (z < 10) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 80 || r.height < 30 || r.top > 900) continue;
    const txt = (el.innerText || '').trim().replace(/\\n/g, ' | ').slice(0, 160);
    if (!txt) continue;
    out.push({
      cls: (el.className || '').toString().slice(0, 90),
      z, top: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height),
      text: txt,
      inputs: el.querySelectorAll('input').length,
      inputPh: Array.from(el.querySelectorAll('input')).map(i => i.placeholder || i.type).slice(0, 6),
    });
  }
  return out.slice(0, 12);
}"""

# URL 里可能承载筛选的 query 参数名
URL_KEYS = ("price", "priceRange", "startPrice", "endPrice", "minPrice", "maxPrice",
            "area", "region", "city", "sort", "sortField", "sortOrder", "filter", "q")


def dump(page, tag, log_list):
    info = {"tag": tag, "url": page.url, "title": page.title()}
    log_list.append(info)
    print(f"\n[{tag}]")
    print(f"  URL  : {page.url}")
    return info


def main() -> int:
    kw = sys.argv[1] if len(sys.argv) > 1 else "iPhone 13 128G"
    cfg = load("config.yaml")
    log, _ = setup(cfg.log_dir, verbose=False)

    steps: list[dict] = []
    with Session(cfg, log) as s:
        p = s.page
        p.goto(cfg.search_url(kw, 1), wait_until="domcontentloaded")
        for _ in range(4):
            p.wait_for_timeout(2200)
            p.mouse.wheel(0, 900)
        p.mouse.wheel(0, -3000)   # 回到顶部，筛选栏才在视口里
        p.wait_for_timeout(1200)

        base = dump(p, "初始页面", steps)
        cards = p.locator("a[href*='item?id=']").count()
        print(f"  商品卡片 : {cards}")
        base["cards"] = cards

        bar = p.evaluate(FIND_BAR_JS)
        base["bar"] = bar
        print(f"  筛选栏候选节点 {len(bar)} 个：")
        for b in bar:
            print(f"    「{b['text']}」{b['tag']} cls={b['cls'][:50]} "
                  f"@({b['left']},{b['top']}) {b['w']}x{b['h']} clickable={b['clickable']}")

        # 逐个点开，看浮层
        for word in ("价格", "区域", "成色", "综合", "最新"):
            node = next((b for b in bar if b["text"].startswith(word)), None)
            if not node:
                print(f"\n  「{word}」不在筛选栏里，跳过")
                continue
            try:
                loc = p.locator(f"text={node['text']}").first
                loc.click(timeout=4000)
            except Exception as e:  # noqa: BLE001
                print(f"\n  点「{node['text']}」失败：{type(e).__name__}")
                continue
            p.wait_for_timeout(1500)
            st = dump(p, f"点击「{node['text']}」后", steps)
            pops = p.evaluate(POPUP_JS)
            st["popups"] = pops
            print(f"  浮层 {len(pops)} 个：")
            for q in pops:
                print(f"    z={q['z']:<4} {q['w']}x{q['h']} inputs={q['inputs']}{q['inputPh']} "
                      f"| {q['text'][:90]}")
            p.keyboard.press("Escape")
            p.wait_for_timeout(600)

        # 试 URL 参数：能不能直接落地价格区间
        print("\n--- 试 URL 参数 ---")
        tried = {}
        for qs in ("&priceRange=900,1700", "&startPrice=900&endPrice=1700",
                   "&minPrice=900&maxPrice=1700", "&price=900-1700"):
            url = cfg.search_url(kw, 1) + qs
            try:
                p.goto(url, wait_until="domcontentloaded")
                p.wait_for_timeout(3500)
                stayed = p.url
                n = p.locator("a[href*='item?id=']").count()
                bar2 = p.evaluate(FIND_BAR_JS)
                price_node = next((b for b in bar2 if b["text"].startswith("价格")), None)
                tried[qs] = {"url": stayed, "cards": n, "price_text": price_node}
                print(f"  {qs:<32} cards={n:<3} 价格节点={price_node['text'] if price_node else '-'}")
            except Exception as e:  # noqa: BLE001
                tried[qs] = {"error": f"{type(e).__name__}"}
                print(f"  {qs:<32} 失败 {type(e).__name__}")

        stamp = int(time.time())
        out = cfg.out_dir / f"probe_filter_{stamp}.json"
        out.write_text(json.dumps({"keyword": kw, "steps": steps, "url_params": tried},
                                  ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n现场已保存: {out.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
