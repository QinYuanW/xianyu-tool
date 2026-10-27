"""第五轮：探排序下拉 / 复选框 / 地区浮层的可操作结构。

已知：
  - 价格区间 = 2 个 input.search-price-input + button.search-price-confirm-button，
    填值后点确定，前端 XHR 刷新，URL 不变（已实测生效，30/30 落在区间内）
  - 筛选栏容器 search-filter-select-container 的子节点顺序固定：
    [0] 综合(排序) [1] 新降价 [2] 新发布 [3] 价格(升降序) [4] 价格区间输入
本脚本要解决：
  1. 排序下拉菜单怎么展开（hover 还是 click），选项文案是什么
  2. 「个人闲置 / 验货宝 / 包邮」复选框的可点节点与生效方式
  3. 「区域」浮层的省份/城市怎么点
全过程只读 + 最多点一个可撤销的选项，不碰聊天。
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

# 读某个 select-container 的下拉是否展开、里面有哪些选项
DROPDOWN_JS = """(idx) => {
  const boxes = document.querySelectorAll("[class*='search-select-container']");
  const box = boxes[idx];
  if (!box) return {error: 'no box ' + idx};
  const items = box.querySelector("[class*='search-select-items-container']");
  const title = box.querySelector("[class*='search-select-title']");
  let opts = [];
  let visible = false;
  let rect = null;
  if (items) {
    const r = items.getBoundingClientRect();
    const cs = getComputedStyle(items);
    visible = r.width > 10 && r.height > 10 && cs.display !== 'none'
              && cs.visibility !== 'hidden' && parseFloat(cs.opacity || '1') > 0.1;
    rect = {w: Math.round(r.width), h: Math.round(r.height),
            top: Math.round(r.top), left: Math.round(r.left)};
    opts = Array.from(items.children).map(el => {
      const b = el.getBoundingClientRect();
      return {text: (el.innerText || '').trim(), cls: (el.className || '').toString().slice(0, 70),
              w: Math.round(b.width), h: Math.round(b.height)};
    });
  }
  return {title: title ? title.innerText.trim() : '', hasItems: !!items,
          visible, rect, opts, cls: (box.className || '').toString().slice(0, 80)};
}"""

# 复选框区
CHECKS_JS = """() => Array.from(document.querySelectorAll("[class*='search-checkbox']"))
  .map(el => {
    const r = el.getBoundingClientRect();
    const box = el.querySelector("input[type=checkbox], [class*='checkbox']");
    return {
      tag: el.tagName, cls: (el.className || '').toString().slice(0, 90),
      text: (el.innerText || '').trim().slice(0, 20),
      checked: box ? (box.checked !== undefined ? box.checked : null) : null,
      left: Math.round(r.left), top: Math.round(r.top),
      w: Math.round(r.width), h: Math.round(r.height),
    };
  })
  .filter(o => o.w > 0)"""

# 地区浮层内部的候选节点
REGION_JS = """() => {
  const out = [];
  for (const el of document.querySelectorAll('div,span,li,button,a')) {
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden') continue;
    const r = el.getBoundingClientRect();
    if (r.width < 20 || r.height < 12) continue;
    if (r.left < 800) continue;             // 地区浮层在右侧
    const t = (el.innerText || '').trim();
    if (!t || t.length > 12 || t.includes('\\n')) continue;
    out.push({tag: el.tagName, text: t, cls: (el.className || '').toString().slice(0, 70),
              left: Math.round(r.left), top: Math.round(r.top),
              w: Math.round(r.width), h: Math.round(r.height)});
  }
  return out.slice(0, 60);
}"""


def prices(p, cfg):
    rows = p.evaluate(EXTRACT_JS, cfg.browser["selectors"])
    return [(r.get("price"), (r.get("title") or "")[:22]) for r in rows]


def main() -> int:
    kw = sys.argv[1] if len(sys.argv) > 1 else "iPhone 13 128G"
    cfg = load("config.yaml")
    log, _ = setup(cfg.log_dir, verbose=False)
    rec: dict = {}

    with Session(cfg, log) as s:
        p = s.page
        p.goto(cfg.search_url(kw, 1), wait_until="domcontentloaded")
        p.wait_for_timeout(4000)

        # ---------- 1. 排序下拉：先 hover，再 click，看哪个能展开 ----------
        print("=== 1. 排序/时间/价格方向 三个下拉 ===")
        drops = []
        for idx in range(4):
            p.mouse.move(30, 300)      # 挪开，清掉上一个 hover
            p.wait_for_timeout(400)
            box = p.locator("[class*='search-select-container']").nth(idx)
            state = p.evaluate(DROPDOWN_JS, idx)
            print(f"\n  [id　ex={idx}] title=「{state.get('title')}」 hasItems={state.get('hasItems')} "
                  f"visible={state.get('visible')}")
            if state.get("opts"):
                print(f"     选项: {[o['text'] for o in state['opts']]}")
            if not state.get("visible"):
                for how in ("hover", "click"):
                    try:
                        getattr(box, how)(timeout=3000)
                    except Exception as e:  # noqa: BLE001
                        print(f"     {how} 失败 {type(e).__name__}")
                        continue
                    p.wait_for_timeout(900)
                    st = p.evaluate(DROPDOWN_JS, idx)
                    print(f"     {how} 后 visible={st.get('visible')} rect={st.get('rect')}")
                    if st.get("visible"):
                        print(f"       选项: {[o['text'] for o in st['opts']]}")
                        drops.append({"idx": idx, "how": how, "state": st})
                        break
        rec["dropdowns"] = drops

        # 试选「最新」/「新发布」里的第一项，验证排序真的变
        if drops:
            d = drops[0]
            before = prices(p, cfg)
            print(f"\n  排序前首条：{before[0] if before else '-'}")
            try:
                items = p.locator("[class*='search-select-container']").nth(d["idx"]) \
                         .locator("[class*='search-select-items-container']").first
                items.locator("[class*='search-select-item']").nth(1).click(timeout=3000)
                p.wait_for_timeout(4000)
                after = prices(p, cfg)
                print(f"  选第 2 项后首条：{after[0] if after else '-'}")
                print(f"  条数 {len(before)} → {len(after)}")
                rec["sort_try"] = {"before": before[:3], "after": after[:3]}
            except Exception as e:  # noqa: BLE001
                print(f"  选项点击失败：{type(e).__name__}")

        # ---------- 2. 复选框 ----------
        print("\n=== 2. 复选框 ===")
        p.mouse.move(30, 300)
        p.wait_for_timeout(500)
        checks = p.evaluate(CHECKS_JS)
        print(f"  找到 {len(checks)} 个：")
        for c in checks:
            print(f"    「{c['text']}」checked={c['checked']} @{c['left']},{c['top']} "
                  f"{c['w']}x{c['h']} cls={c['cls'][:50]}")
        rec["checkboxes"] = checks

        if checks:
            target = next((c for c in checks if c["text"] == "个人闲置"), checks[0])
            n_before = len(prices(p, cfg))
            print(f"\n  试点「{target['text']}」")
            try:
                p.get_by_text(target["text"], exact=True).first.click(timeout=3000)
                p.wait_for_timeout(4500)
                n_after = len(prices(p, cfg))
                after_state = p.evaluate(CHECKS_JS)
                print(f"  卡片 {n_before} → {n_after}；勾选态："
                      f"{[(c['text'], c['checked']) for c in after_state]}")
                print(f"  URL: {p.url}")
                rec["check_try"] = {"text": target["text"], "before": n_before, "after": n_after}
            except Exception as e:  # noqa: BLE001
                print(f"  点击失败：{type(e).__name__}: {str(e)[:100]}")

        # ---------- 3. 地区浮层 ----------
        print("\n=== 3. 区域浮层 ===")
        p.mouse.move(30, 300)
        p.wait_for_timeout(400)
        try:
            p.get_by_text("区域", exact=True).first.click(timeout=4000)
            p.wait_for_timeout(2000)
            nodes = p.evaluate(REGION_JS)
            print(f"  浮层内节点 {len(nodes)} 个（右侧区域）：")
            for n in nodes[:35]:
                print(f"    「{n['text']}」{n['tag']} @{n['left']},{n['top']} {n['w']}x{n['h']}")
            rec["region_nodes"] = nodes

            # 试输入「南昌」看有没有搜索联想
            try:
                inp = p.locator("input[placeholder*='搜索地点']").first
                if inp.count():
                    inp.click()
                    inp.fill("南昌")
                    p.wait_for_timeout(2000)
                    nodes2 = p.evaluate(REGION_JS)
                    print(f"\n  搜「南昌」后节点 {len(nodes2)} 个：")
                    for n in nodes2[:20]:
                        print(f"    「{n['text']}」@{n['left']},{n['top']}")
                    rec["region_search"] = nodes2
            except Exception as e:  # noqa: BLE001
                print(f"  地点搜索失败：{type(e).__name__}")
            p.keyboard.press("Escape")
        except Exception as e:  # noqa: BLE001
            print(f"  区域入口点击失败：{type(e).__name__}: {str(e)[:120]}")

        stamp = int(time.time())
        out = cfg.out_dir / f"probe_filter5_{stamp}.json"
        out.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n已保存 {out.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
