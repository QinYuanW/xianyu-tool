"""第四轮：用「能证伪的区间」验证价格筛选是否真的生效。

修正两处探测错误：
  1. 价格不能用 `a.innerText` 里的 ¥ 去匹配 —— 卡片里价格是单独一行纯数字，
     要复用 browser.EXTRACT_JS（含纯数字兜底）。
  2. `[class*='search-price-input']` 会命中 4 个节点（2 个容器 + 2 个 input），
     value 为 None 的是容器。必须写 `input[class*='search-price-input']`。

验证思路：先采全量价格，再填一个明显收窄的区间，再看 after 是否全部落在区间内。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from xianyu.browser import EXTRACT_JS, Session  # noqa: E402
from xianyu.config import load  # noqa: E402
from xianyu.logger import setup  # noqa: E402

STATE_JS = """() => {
  const box = document.querySelector("[class*='search-filter-select-container']");
  const ins = Array.from(document.querySelectorAll("input[class*='search-price-input']"));
  const btn = document.querySelector("button[class*='search-price-confirm-button']");
  return {
    inputs: ins.map(i => i.value),
    btnText: btn ? btn.innerText.trim() : '',
    filterText: box ? (box.innerText || '').replace(/\\n/g, '|').trim() : '',
    cards: document.querySelectorAll("a[href*='item?id=']").length,
    scrollY: Math.round(window.scrollY),
  };
}"""


def prices(p, cfg) -> list[float]:
    rows = p.evaluate(EXTRACT_JS, cfg.browser["selectors"])
    return sorted(float(r["price"]) for r in rows if r.get("price") is not None)


def harvest(p, cfg, rounds: int = 8) -> list[float]:
    """边滚边采，直到价格条数不再增长。"""
    best: list[float] = []
    for _ in range(rounds):
        cur = prices(p, cfg)
        if len(cur) > len(best):
            best = cur
        p.mouse.wheel(0, 900)
        p.wait_for_timeout(1100)
    cur = prices(p, cfg)
    return sorted(cur if len(cur) > len(best) else best)


def main() -> int:
    kw = sys.argv[1] if len(sys.argv) > 1 else "iPhone 13 128G"
    lo = sys.argv[2] if len(sys.argv) > 2 else "1200"
    hi = sys.argv[3] if len(sys.argv) > 3 else "1400"
    cfg = load("config.yaml")
    log, _ = setup(cfg.log_dir, verbose=False)
    steps: list[dict] = []

    with Session(cfg, log) as s:
        p = s.page
        p.goto(cfg.search_url(kw, 1), wait_until="domcontentloaded")
        p.wait_for_timeout(3500)

        print("=== 1. 筛选前 ===")
        before = harvest(p, cfg)
        print(f"  卡片 {len(before)} 个，区间 {before[0] if before else '-'} ~ {before[-1] if before else '-'}")
        print(f"  明细 {before[:25]}")
        steps.append({"tag": "before", "prices": before})

        print(f"\n=== 2. 回顶填 {lo}-{hi} ===")
        p.mouse.wheel(0, -8000)
        p.wait_for_timeout(1800)
        box = p.locator("[class*='search-filter-select-container']").first
        ins = box.locator("input[class*='search-price-input']")
        print(f"  定位到 input 数：{ins.count()}")
        ins.nth(0).click()
        p.wait_for_timeout(200)
        ins.nth(0).fill(lo)
        p.wait_for_timeout(300)
        ins.nth(1).click()
        p.wait_for_timeout(200)
        ins.nth(1).fill(hi)
        p.wait_for_timeout(400)
        print(f"  填后：{p.evaluate(STATE_JS)}")

        box.locator("button[class*='search-price-confirm-button']").first.click()
        print("  已点确定，等待列表刷新")
        p.wait_for_timeout(5000)
        st = p.evaluate(STATE_JS)
        print(f"  确定后：{st}")
        print(f"  URL: {p.url}")

        print(f"\n=== 3. 筛选后 ===")
        after = harvest(p, cfg)
        print(f"  卡片 {len(after)} 个，区间 {after[0] if after else '-'} ~ {after[-1] if after else '-'}")
        print(f"  明细 {after[:25]}")

        print("\n=== 4. 判定 ===")
        in_range = [x for x in after if float(lo) <= x <= float(hi)]
        print(f"  落在 [{lo},{hi}] 内：{len(in_range)}/{len(after)}")
        if after:
            ok = len(in_range) == len(after)
            print(f"  结论：{'✓ 价格筛选生效' if ok else '✗ 仍有越界价格'}")
            if not ok:
                print(f"  越界样本：{sorted(set(after) - set(in_range))[:12]}")
        else:
            print("  ✗ 筛选后一条都没抓到，可能区间过窄或列表未刷新")
        steps.append({"tag": "after", "prices": after, "inRange": len(in_range),
                      "url": p.url, "state": st})

        stamp = int(time.time())
        out = cfg.out_dir / f"probe_filter4_{stamp}.json"
        out.write_text(json.dumps({"keyword": kw, "range": [lo, hi], "steps": steps},
                                  ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n已保存 {out.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
