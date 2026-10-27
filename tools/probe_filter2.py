"""第二轮探测：把「价格」「综合」两个下拉真正展开，看里面的选项结构。

第一轮发现：
  - 「价格」「综合」是 div.search-select-container，外层 cursor 不是 pointer，直接 click 无效
  - 「区域」一点就出浮层（z=1000），说明点击机制本身没问题
  - URL 参数（priceRange/startPrice/minPrice/price）全部无效
所以必须找到下拉内部真正可点的节点，并读出选项文案。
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

# 列出所有可见浮层（排除页面骨架），带文本
POPUPS_JS = """() => {
  const out = [];
  for (const el of document.querySelectorAll('div,ul,section')) {
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden') continue;
    const z = parseInt(cs.zIndex || '0', 10);
    const abs = cs.position === 'absolute' || cs.position === 'fixed';
    const r = el.getBoundingClientRect();
    if (r.width < 60 || r.height < 20) continue;
    if (r.top > 900 || r.left < 0) continue;
    // 浮层判据：绝对定位 + z 高；或者带明显的 popup/dropdown/panel 类名
    const cls = (el.className || '').toString();
    const looksPopup = /popup|dropdown|panel|menu|select-option|popper/i.test(cls);
    if (!(abs && z >= 100) && !looksPopup) continue;
    const txt = (el.innerText || '').trim();
    if (!txt || txt.length > 400) continue;
    out.push({
      cls: cls.slice(0, 100), z,
      top: Math.round(r.top), left: Math.round(r.left),
      w: Math.round(r.width), h: Math.round(r.height),
      text: txt.replace(/\\n/g, ' | ').slice(0, 220),
      nInput: el.querySelectorAll('input').length,
      inputInfo: Array.from(el.querySelectorAll('input')).slice(0, 4).map(i => ({
        type: i.type, ph: i.placeholder || '', cls: (i.className || '').toString().slice(0, 60)
      })),
      nBtn: el.querySelectorAll('button,li,[class*="option"],[class*="item"]').length,
    });
  }
  // 去重：同一文本只留最大的
  const best = {};
  for (const o of out) {
    const k = o.text.slice(0, 40);
    if (!best[k] || o.w * o.h > best[k].w * best[k].h) best[k] = o;
  }
  return Object.values(best).slice(0, 10);
}"""

SELECTORS_HTML_JS = """() => {
  return Array.from(document.querySelectorAll("[class*='search-select'],[class*='select-container']"))
    .map(el => {
      const r = el.getBoundingClientRect();
      return {
        cls: (el.className || '').toString().slice(0, 120),
        text: (el.innerText || '').trim().replace(/\\n/g, ' | ').slice(0, 120),
        top: Math.round(r.top), left: Math.round(r.left),
        w: Math.round(r.width), h: Math.round(r.height),
        html: el.outerHTML.replace(/\\s+/g, ' ').slice(0, 900),
      };
    });
}"""


def close_popups(page):
    for _ in range(2):
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        page.wait_for_timeout(300)
    try:
        page.mouse.click(5, 400)   # 点最左侧空白，避开内容区
    except Exception:
        pass
    page.wait_for_timeout(400)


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
        p.mouse.wheel(0, -4000)
        p.wait_for_timeout(1500)

        nodes = p.evaluate(SELECTORS_HTML_JS)
        print(f"search-select 类节点 {len(nodes)} 个：")
        for n in nodes:
            print(f"  「{n['text']}」@{n['left']},{n['top']} {n['w']}x{n['h']}  cls={n['cls'][:60]}")
        steps.append({"tag": "select-nodes", "nodes": nodes})

        print("\n--- select 节点内部结构（截断 outerHTML）---")
        for n in nodes[:3]:
            print(f"\n  「{n['text']}」\n    {n['html'][:600]}")

        # 逐个尝试展开：hover -> 点内部 span -> 点文本
        for idx, n in enumerate(nodes[:2]):
            name = n["text"] or f"node{idx}"
            print(f"\n=== 展开「{name}」 ===")
            close_popups(p)
            got = None

            box = p.locator("[class*='search-select']").nth(idx)
            for how in ("hover", "click-inner", "click-force"):
                try:
                    if how == "hover":
                        box.hover(timeout=4000)
                    elif how == "click-inner":
                        inner = box.locator("span, div").first
                        inner.click(timeout=3000)
                    else:
                        box.click(force=True, timeout=3000)
                except Exception as e:  # noqa: BLE001
                    print(f"  {how}: 失败 {type(e).__name__}")
                    continue
                p.wait_for_timeout(1200)
                pops = p.evaluate(POPUPS_JS)
                if pops:
                    got = {"how": how, "popups": pops, "url": p.url}
                    print(f"  {how}: ✓ 出现 {len(pops)} 个浮层，URL={p.url}")
                    for q in pops:
                        print(f"     z={q['z']} {q['w']}x{q['h']} inputs={q['nInput']}{q['inputInfo']}")
                        print(f"     文本: {q['text'][:160]}")
                    break
                print(f"  {how}: 无浮层")
            steps.append({"tag": f"expand-{name}", "result": got})
            if got:
                shot = cfg.out_dir / f"probe_filter_{name}.png"
                p.screenshot(path=str(shot), clip={"x": 0, "y": 0, "width": 1280, "height": 620})
                print(f"  截图: {shot.name}")

        # 干净状态下的排序下拉（综合）单独再试一次
        print("\n=== 「综合」下拉（排序选项）===")
        close_popups(p)
        try:
            box = p.locator("[class*='search-select']").nth(0)
            box.hover(timeout=4000)
            p.wait_for_timeout(1500)
            pops = p.evaluate(POPUPS_JS)
            for q in pops:
                print(f"  z={q['z']} 文本: {q['text'][:200]}")
            steps.append({"tag": "sort-dropdown", "popups": pops})
        except Exception as e:  # noqa: BLE001
            print(f"  失败 {type(e).__name__}")

        stamp = int(time.time())
        out = cfg.out_dir / f"probe_filter2_{stamp}.json"
        out.write_text(json.dumps({"keyword": kw, "steps": steps}, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        print(f"\n已保存 {out.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
