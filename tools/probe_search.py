"""探测闲鱼搜索结果页的真实 DOM 结构。

用途：当 `python -m xianyu debug` 显示 cards 异常（0 或个位数）时，
用它把「等足够久、滚动到底」之后的真实页面结构打出来，据此修正 config.yaml 的选择器。

    .venv/Scripts/python.exe tools/probe_search.py "iPhone 13 128G"

输出：
  1. 实际停留的 URL、页面标题
  2. 各候选选择器的命中数（含几种更严格的 item 链接写法）
  3. 前若干个商品锚点的 href 与文本片段
  4. 是否落到登录页 / 验证页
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

CANDIDATE_SELECTORS = [
    "a[href*='item']",                    # 当前配置，过于宽松（会命中 sitemap）
    "a[href*='item?id=']",                # 更严格：只认商品详情
    "a[href*='/item?id=']",
    "[class*='feeds-item']",
    "[class*='cardWrap']",
    "[class*='item-wrap']",
    "[class*='itemWrap']",
    "div[class*='feed'] a",
    "a[class*='item']",
]


def main() -> int:
    kw = sys.argv[1] if len(sys.argv) > 1 else "iPhone 13 128G"
    cfg = load("config.yaml")
    log, _ = setup(cfg.log_dir, verbose=False)

    with Session(cfg, log) as s:
        p = s.page
        url = cfg.search_url(kw, 1)
        print(f"打开 {url}")
        p.goto(url, wait_until="domcontentloaded")

        # 关键：闲鱼搜索结果是客户端渲染，2.5 秒只是骨架屏。
        # 这里给足时间并持续滚动，让懒加载把首屏以后的卡片也吐出来。
        for i in range(4):
            p.wait_for_timeout(2500)
            p.mouse.wheel(0, 1400)
            n = p.locator("a[href*='item?id=']").count()
            print(f"  第 {i + 1} 轮滚动后，a[href*='item?id='] 命中 {n}")
            if n >= 20:
                break

        print(f"\n最终 URL : {p.url}")
        print(f"标题     : {p.title()}")

        body = p.locator("body").inner_text()[:600].replace("\n", " | ")
        print(f"正文片段 : {body[:400]}")

        print("\n--- 候选选择器命中数 ---")
        counts = {}
        for sel in CANDIDATE_SELECTORS:
            try:
                c = p.locator(sel).count()
            except Exception as e:  # noqa: BLE001
                c = f"err:{type(e).__name__}"
            counts[sel] = c
            print(f"  {sel:<28} {c}")

        print("\n--- 前 8 个商品锚点 ---")
        rows = p.evaluate(
            """() => Array.from(document.querySelectorAll("a[href*='item?id=']"))
                 .slice(0, 8)
                 .map(a => ({href: a.getAttribute('href'), text: (a.innerText||'').replace(/\\n/g,' | ').slice(0,120)}))"""
        )
        for r in rows:
            print(f"  {r['href']}\n      {r['text']}")

        stamp = int(time.time())
        out_html = cfg.out_dir / f"probe_{stamp}.html"
        out_html.write_text(p.content(), encoding="utf-8")
        out_json = cfg.out_dir / f"probe_{stamp}.json"
        out_json.write_text(
            json.dumps({"url": p.url, "title": p.title(), "counts": counts, "samples": rows},
                       ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"\n现场已保存: {out_html.name} / {out_json.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
