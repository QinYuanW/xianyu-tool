"""第三轮：破解价格区间输入框 + 验证筛选真的生效。

第二轮发现筛选栏是一个 search-filter-select-container，内部按顺序是：
  [综合▾ 排序] [最新▾ 时间] [价格▾ 排序方向] [ 输入 - 输入 确定 ] [其他复选框]
所以价格区间来自那两个输入框，必须搞清楚它们是 input 还是 contenteditable，
以及点「确定」之后靠什么生效（URL？XHR？还是前端过滤？）。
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

INSPECT_JS = """() => {
  const box = document.querySelector("[class*='search-filter-select-container']");
  if (!box) return {error: 'filter container not found'};
  const r = box.getBoundingClientRect();
  const kids = Array.from(box.children).map((el, i) => {
    const b = el.getBoundingClientRect();
    return {
      i, tag: el.tagName, cls: (el.className || '').toString().slice(0, 90),
      text: (el.innerText || '').trim().replace(/\\n/g, ' | ').slice(0, 60),
      left: Math.round(b.left), top: Math.round(b.top), w: Math.round(b.width), h: Math.round(b.height),
    };
  });
  const inputs = Array.from(box.querySelectorAll('input')).map((el, i) => {
    const b = el.getBoundingClientRect();
    return {
      i, type: el.type, ph: el.placeholder || '', cls: (el.className || '').toString().slice(0, 90),
      value: el.value, maxlength: el.maxLength,
      left: Math.round(b.left), top: Math.round(b.top), w: Math.round(b.width), h: Math.round(b.height),
    };
  });
  const editables = Array.from(box.querySelectorAll("[contenteditable='true'],[contenteditable='']"))
    .map(el => ({tag: el.tagName, cls: (el.className || '').toString().slice(0, 90)}));
  const confirms = Array.from(box.querySelectorAll('*'))
    .filter(el => (el.innerText || '').trim() === '确定' && el.children.length === 0)
    .map(el => ({tag: el.tagName, cls: (el.className || '').toString().slice(0, 90)}));
  return {
    boxCls: (box.className || '').toString(),
    boxRect: {left: Math.round(r.left), top: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height)},
    children: kids, inputs, editables, confirms,
    html: box.outerHTML.replace(/\\s+/g, ' ').slice(0, 6000),
  };
}"""

# 抓卡片价格，用来验证筛选
PRICES_JS = """() => Array.from(document.querySelectorAll("a[href*='item?id=']"))
  .slice(0, 60)
  .map(a => {
    const t = (a.innerText || '').replace(/\\n/g, '|');
    const m = t.match(/[¥￥]\\s*(\\d+(?:\\.\\d+)?)/);
    return m ? parseFloat(m[1]) : null;
  })
  .filter(x => x !== null)"""


def prices(page):
    p = page.evaluate(PRICES_JS)
    if not p:
        return []
    return sorted(p)


def main() -> int:
    kw = sys.argv[1] if len(sys.argv) > 1 else "iPhone 13 128G"
    lo = sys.argv[2] if len(sys.argv) > 2 else "900"
    hi = sys.argv[3] if len(sys.argv) > 3 else "1700"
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

        info = p.evaluate(INSPECT_JS)
        print("=== 筛选栏结构 ===")
        print(f"  容器 class: {info.get('boxCls', '')[:90]}")
        print(f"  区域: {info.get('boxRect')}")
        print("\n  子节点：")
        for k in info.get("children", []):
            print(f"    [{k['i']}] {k['tag']:<6} 「{k['text']}」 @{k['left']},{k['top']} "
                  f"{k['w']}x{k['h']}  {k['cls'][:50]}")
        print("\n  input：")
        for i in info.get("inputs", []):
            print(f"    [{i['i']}] type={i['type']} ph=「{i['ph']}」 value=「{i['value']}」 "
                  f"@{i['left']},{i['top']} {i['w']}x{i['h']}  {i['cls'][:50]}")
        print("\n  contenteditable：", info.get("editables"))
        print("  「确定」节点：", info.get("confirms"))
        steps.append({"tag": "inspect", "info": {k: v for k, v in info.items() if k != "html"}})

        before = prices(p)
        print(f"\n筛选前：卡片价 {len(before)} 个，范围 {before[0] if before else '-'} ~ {before[-1] if before else '-'}")
        print(f"  明细 {before[:20]}")

        # ---- 试填价格区间 ----
        print(f"\n=== 试填 {lo} - {hi} ===")
        box = p.locator("[class*='search-filter-select-container']").first
        ins = box.locator("input")
        n = ins.count()
        print(f"  可填 input 数：{n}")
        filled = False
        if n >= 2:
            try:
                ins.nth(0).click()
                p.wait_for_timeout(300)
                ins.nth(0).fill(lo)
                p.wait_for_timeout(400)
                ins.nth(1).click()
                p.wait_for_timeout(300)
                ins.nth(1).fill(hi)
                p.wait_for_timeout(400)
                filled = True
                vals = [ins.nth(i).input_value() for i in range(min(n, 3))]
                print(f"  填后值：{vals}")
            except Exception as e:  # noqa: BLE001
                print(f"  fill 失败：{type(e).__name__}: {str(e)[:150]}")
        if not filled:
            print("  input 不可填，中止本步")
        else:
            # 点确定
            clicked = False
            for sel in ("text=确定", "button:has-text('确定')", "[class*='confirm']"):
                try:
                    loc = box.locator(sel).first
                    if loc.count():
                        loc.click(timeout=4000)
                        clicked = True
                        print(f"  点「确定」成功（{sel}）")
                        break
                except Exception as e:  # noqa: BLE001
                    print(f"  {sel} 不行：{type(e).__name__}")
            if not clicked:
                print("  没找到「确定」，试回车")
                p.keyboard.press("Enter")
            p.wait_for_timeout(5000)
            print(f"  填后 URL: {p.url}")
            after = prices(p)
            print(f"  筛选后：卡片价 {len(after)} 个，范围 {after[0] if after else '-'} ~ {after[-1] if after else '-'}")
            print(f"  明细 {after[:20]}")
            in_range = [x for x in after if float(lo) <= x <= float(hi)]
            print(f"  落在 [{lo},{hi}] 内：{len(in_range)}/{len(after)}")
            # 再看一眼筛选栏文案是否变了
            info2 = p.evaluate(INSPECT_JS)
            print(f"  筛选栏文案：{[c['text'] for c in info2.get('children', [])]}")
            steps.append({"tag": "apply_price", "url": p.url, "before": before,
                          "after": after, "in_range": len(in_range),
                          "filterText": [c["text"] for c in info2.get("children", [])]})

        stamp = int(time.time())
        (cfg.out_dir / f"probe_filter_html_{stamp}.html").write_text(
            info.get("html", ""), encoding="utf-8")
        out = cfg.out_dir / f"probe_filter3_{stamp}.json"
        out.write_text(json.dumps({"keyword": kw, "steps": steps}, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        print(f"\n已保存 {out.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
