"""读取闲鱼聊天输入框的 DOM 结构，用来定稿 chat_editor 选择器。

只读：不输入文字、不点发送、不点任何会话，只把「当前已打开页面里像输入框的元素」
的标签/属性/祖先类名打出来。**不读取聊天内容。**

配合人工操作使用：
  1. python tools/open_chrome.py --profile playwright   # 真实 Chrome + 已登录态
  2. python tools/sniff_editor.py --open-im            # 打开消息列表
  3. 你手动点开任意一个会话
  4. python tools/sniff_editor.py --timeout 180        # 读到输入框就立刻打印

    python tools/sniff_editor.py --cdp http://127.0.0.1:9222
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from xianyu.browser import Session            # noqa: E402
from xianyu.config import load                # noqa: E402
from xianyu.logger import setup               # noqa: E402

# 只看结构，不取文本：innerText 一律不读，避免把聊天内容带出来
PROBE_JS = r"""
() => {
  const sels = [
    "textarea",
    "[contenteditable='true']",
    "div[role='textbox']",
    "[class*='editor']",
    "[class*='input']",
    "[class*='textarea']",
  ];
  const describe = (el, sel) => {
    const attrs = {};
    for (const a of el.attributes) {
      if (["class", "id", "role", "placeholder", "contenteditable", "maxlength", "type", "data-placeholder"].includes(a.name)) {
        attrs[a.name] = a.value.slice(0, 120);
      }
    }
    // 往上走三层，把祖先的 class 也带上——定位输入框通常要靠祖先
    const chain = [];
    let p = el.parentElement;
    for (let i = 0; i < 3 && p; i++, p = p.parentElement) {
      chain.push({ tag: p.tagName.toLowerCase(), class: (p.className || "").toString().slice(0, 100) });
    }
    return {
      selector: sel,
      tag: el.tagName.toLowerCase(),
      attrs,
      visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length),
      ancestors: chain,
    };
  };
  const out = [];
  for (const sel of sels) {
    const el = document.querySelector(sel);
    if (el) out.push(describe(el, sel));
  }
  return { url: location.href, count: out.length, items: out };
}
"""


def main() -> int:
    ap = argparse.ArgumentParser(description="读取聊天输入框 DOM 结构（只读）")
    ap.add_argument("--cdp", default="http://127.0.0.1:9222")
    ap.add_argument("--open-im", action="store_true", help="先把页面开到消息列表 /im")
    ap.add_argument("--timeout", type=int, default=15, help="等待输入框出现的秒数")
    args = ap.parse_args()

    cfg = load(ROOT / "config.yaml")
    log, _ = setup(cfg.log_dir, verbose=False)
    cfg.browser["cdp_url"] = args.cdp

    with Session(cfg, log) as s:
        p = s.page
        if args.open_im:
            p.goto("https://www.goofish.com/im", wait_until="domcontentloaded")
            p.wait_for_timeout(2500)
            print(f"已打开消息列表：{p.url}")
            # 只统计会话条目数量，不读内容
            print(f"页面标题：{p.title()}")
            print("请在浏览器里手动点开任意一个会话，然后告诉我「好了」。")
            if args.timeout <= 0:
                return 0

        deadline = time.time() + args.timeout
        last = None
        while time.time() < deadline:
            last = p.evaluate(PROBE_JS)
            if last and last.get("count"):
                break
            p.wait_for_timeout(1000)

        if not last:
            print("页面不可用，没读到任何东西")
            return 1

        print(f"\n当前页面：{last.get('url')}")
        if not last.get("count"):
            print("没有找到像输入框的元素。如果会话已经点开，说明输入框不在主文档里（可能在 iframe），")
            print("把这个输出发我，我改成遍历 frame。")
            return 2

        for i, it in enumerate(last["items"], 1):
            print(f"\n[{i}] 命中选择器 {it['selector']}  可见={it['visible']}")
            print(f"    标签 <{it['tag']}>")
            for k, v in it["attrs"].items():
                print(f"    {k} = {v!r}")
            print("    祖先链：")
            for a in it["ancestors"]:
                print(f"      <{a['tag']}> .{a['class']}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
