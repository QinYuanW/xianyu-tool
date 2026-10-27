"""探测闲鱼消息页（/im）能否拉到「历史会话 → 卖家 ID」的映射。

背景：Boss 直聘靠按钮文案（立即沟通 / 继续沟通）就能判断是否聊过，闲鱼没有这个信号，
同一件商品反复打开永远是「聊一聊」。所以闲鱼只能靠卖家身份去重，而卖家身份的正确
来源不是逐个商品翻详情页，是**消息列表**——那里天然就是「我聊过谁」的全集。

只要能从 /im 拿到 userId，就能在 collect 之前把历史会话写进 sellers 表，
冷启动基线立刻就有了，而不是只记得「工具自己发过的那几条」。

    .venv/Scripts/python.exe tools/probe_im.py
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


PROBE_JS = r"""
() => {
  const out = {
    url: location.href,
    title: document.title,
    iframes: [],
    byUserId: [],
    bySelector: {},
    itemTexts: [],
  };

  // 1) 消息页是不是 iframe 承载（闲鱼 IM 有嵌入式的历史）
  document.querySelectorAll('iframe').forEach(f => {
    out.iframes.push((f.getAttribute('src') || '').slice(0, 120));
  });

  // 2) 最理想：会话项本身就带 userId
  document.querySelectorAll("a[href*='userId='], [data-userid], [data-user-id]").forEach(n => {
    const href = n.getAttribute('href') || '';
    const m = href.match(/userId=([^&]+)/) || [null, n.getAttribute('data-userid') || n.getAttribute('data-user-id')];
    if (m && m[1]) {
      out.byUserId.push({
        uid: decodeURIComponent(m[1]),
        text: (n.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 80),
        cls: (n.getAttribute('class') || '').slice(0, 60),
      });
    }
  });

  // 3) 常见会话容器，逐个试命中最多的那个
  const cands = [
    '[class*="conversation"]', '[class*="session"]', '[class*="chat-item"]',
    '[class*="list-item"]', '[class*="im-item"]', '[class*="contact"]',
    'li[role="listitem"]', '[class*="msg-item"]', '[class*="dialogue"]'
  ];
  for (const s of cands) {
    const n = document.querySelectorAll(s);
    if (n.length) out.bySelector[s] = n.length;
  }

  // 4) 正文前若干行，人工判断会话列表长什么样
  const lines = (document.body.innerText || '').split('\n')
    .map(s => s.trim()).filter(Boolean).slice(0, 40);
  out.itemTexts = lines;

  return out;
}
"""


def main() -> int:
    cfg = load("config.yaml")
    log, _ = setup(cfg.log_dir, verbose=False)

    with Session(cfg, log) as s:
        p = s.page
        url = "https://www.goofish.com/im"
        print(f"打开 {url}")
        p.goto(url, wait_until="domcontentloaded")
        # 会话列表是异步拉的，给足时间
        for i in range(4):
            p.wait_for_timeout(2000)
            n = p.locator("[class*='conversation'], [class*='session'], li[role='listitem']").count()
            print(f"  第 {i+1} 轮：疑似会话项 {n} 个")

        info = p.evaluate(PROBE_JS)

        print(f"\n标题      : {info['title']}")
        print(f"最终 URL  : {info['url']}")
        print(f"\niframe    : {info['iframes'] or '（无）'}")
        print(f"\n带 userId 的节点：{len(info['byUserId'])} 个")
        for x in info["byUserId"][:8]:
            print(f"  · {x['uid']}  {x['text']}")
        print(f"\n候选容器命中：")
        for k, v in sorted(info["bySelector"].items(), key=lambda kv: -kv[1]):
            print(f"  {k:<28} {v}")
        print(f"\n正文前 40 行：")
        for ln in info["itemTexts"]:
            print(f"  | {ln[:80]}")

        stamp = int(time.time())
        f = cfg.out_dir / f"probe_im_{stamp}.json"
        f.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n现场已保存: {f.name}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
