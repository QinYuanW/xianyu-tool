"""探测聊天页的「发送按钮」—— 全自动发送的最后一道未知。

选消息页而不是商品页，是因为点「聊一聊」会给真人卖家凭空建一个会话；
在消息页点已有会话则零副作用。

只读不填不发：本脚本不会输入任何文字，也不会点任何发送按钮。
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

# 聊天页里所有可见按钮 + 疑似发送节点
BTN_JS = """() => {
  const out = [];
  const seen = new Set();
  const push = (el, why) => {
    const r = el.getBoundingClientRect();
    if (r.width < 8 || r.height < 8) return;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden') return;
    const key = Math.round(r.left) + ',' + Math.round(r.top) + el.tagName;
    if (seen.has(key)) return;
    seen.add(key);
    out.push({
      why, tag: el.tagName,
      cls: (el.className || '').toString().slice(0, 100),
      text: (el.innerText || '').trim().slice(0, 30),
      left: Math.round(r.left), top: Math.round(r.top),
      w: Math.round(r.width), h: Math.round(r.height),
      disabled: el.disabled === true,
      bg: cs.backgroundColor,
    });
  };
  for (const el of document.querySelectorAll('button')) push(el, 'button');
  for (const el of document.querySelectorAll("[class*='send'],[class*='Send']")) push(el, 'class~send');
  for (const el of document.querySelectorAll('div,span,a')) {
    const t = (el.innerText || '').trim();
    if (t === '发送' || t === '发 送') push(el, 'text=发送');
  }
  return out;
}"""

# 输入框附近的结构：谁和输入框是兄弟
AROUND_JS = """() => {
  const eds = [];
  for (const sel of ['textarea', "[contenteditable='true']", "div[role='textbox']"]) {
    for (const el of document.querySelectorAll(sel)) {
      const r = el.getBoundingClientRect();
      const cs = getComputedStyle(el);
      eds.push({
        sel, tag: el.tagName,
        cls: (el.className || '').toString().slice(0, 100),
        visible: r.width > 20 && r.height > 10 && cs.display !== 'none',
        editable: el.isContentEditable || el.tagName === 'TEXTAREA',
        left: Math.round(r.left), top: Math.round(r.top),
        w: Math.round(r.width), h: Math.round(r.height),
        parentCls: (el.parentElement && el.parentElement.className || '').toString().slice(0, 100),
        grandCls: (el.parentElement && el.parentElement.parentElement
                   && el.parentElement.parentElement.className || '').toString().slice(0, 100),
        siblings: el.parentElement
          ? Array.from(el.parentElement.children).map(c => ({
              tag: c.tagName,
              cls: (c.className || '').toString().slice(0, 80),
              text: (c.innerText || '').trim().slice(0, 20),
            }))
          : [],
      });
    }
  }
  return eds;
}"""


def main() -> int:
    cfg = load("config.yaml")
    log, _ = setup(cfg.log_dir, verbose=False)
    rec: dict = {}

    with Session(cfg, log) as s:
        p = s.page
        p.goto("https://www.goofish.com/im", wait_until="domcontentloaded")
        p.wait_for_timeout(5000)

        # 会话列表：点第一个真人会话（跳过系统通知）
        conv_sel = "[class*='conversation']"
        n = p.locator(conv_sel).count()
        print(f"消息页会话节点 {n} 个")
        clicked = False
        for i in range(min(n, 6)):
            try:
                loc = p.locator(conv_sel).nth(i)
                txt = (loc.inner_text() or "").strip().replace("\n", " ")[:40]
                print(f"  [{i}] {txt}")
                if i < 2:   # 前两个最有可能是真人
                    loc.click(timeout=4000)
                    p.wait_for_timeout(3500)
                    clicked = True
                    print(f"      → 已点击，URL={p.url}")
                    break
            except Exception as e:  # noqa: BLE001
                print(f"  [{i}] 点击失败 {type(e).__name__}")

        if not clicked:
            print("没点到会话，后面的探测无法进行")
            return 1

        # 聊天页可能在新标签
        target = p
        if len(s.ctx.pages) > 1:
            target = s.ctx.pages[-1]
            target.wait_for_timeout(2000)
            print(f"切换到新标签：{target.url}")

        print(f"\n当前页：{target.url}")
        try:
            print(f"标题  ：{target.title()}")
        except Exception:
            pass

        eds = target.evaluate(AROUND_JS)
        print(f"\n=== 输入框候选 {len(eds)} 个 ===")
        for e in eds:
            print(f"  {e['tag']:<12} visible={e['visible']} editable={e['editable']} "
                  f"@{e['left']},{e['top']} {e['w']}x{e['h']}")
            print(f"     cls={e['cls'][:70]}")
            print(f"     parent={e['parentCls'][:60]}  grand={e['grandCls'][:60]}")
            if e["siblings"]:
                print(f"     兄弟: {[(x['tag'], x['text'] or x['cls'][:24]) for x in e['siblings']]}")
        rec["editors"] = eds

        btns = target.evaluate(BTN_JS)
        print(f"\n=== 按钮/发送节点 {len(btns)} 个 ===")
        for b in btns:
            print(f"  [{b['why']:<12}] {b['tag']:<7}「{b['text']}」 @{b['left']},{b['top']} "
                  f"{b['w']}x{b['h']} disabled={b['disabled']} bg={b['bg']}")
            print(f"       cls={b['cls'][:80]}")
        rec["buttons"] = btns

        # 存一份聊天页 DOM，方便后续改选择器
        html = target.content()
        out_html = cfg.out_dir / f"probe_chat_{int(time.time())}.html"
        out_html.write_text(html, encoding="utf-8")
        print(f"\n聊天页 DOM 已存 {out_html.name}（{len(html)} 字符）")

        out = cfg.out_dir / f"probe_send_{int(time.time())}.json"
        out.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"结构已存 {out.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
