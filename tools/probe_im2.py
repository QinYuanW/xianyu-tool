"""深挖消息页：会话项 DOM 细节 + 背后的接口响应。

第一层探测（probe_im.py）已经确认：`[class*="conversation"]` 能命中 13 个会话，
但页面上 `userId=` 出现 0 次——会话项只有「昵称 | 最后一条消息 | 时间」。

那就往下挖两手：
  1. 会话项的 outerHTML 里有没有 data-* / 内联 JSON 之类的隐藏线索
  2. 会话列表是接口来的，监听 response 把含会话数据的 JSON 捞出来

    .venv/Scripts/python.exe tools/probe_im2.py
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from xianyu.browser import Session  # noqa: E402
from xianyu.config import load  # noqa: E402
from xianyu.logger import setup  # noqa: E402

# 只关心可能承载会话列表的接口
URL_HINT = re.compile(r"(conversation|session|im|message|chat|list|relation)", re.I)
# JSON 里出现这些键，说明大概率是会话数据
KEY_HINT = re.compile(r'"(userId|peerUserId|conversationId|nick|sessionId)"\s*:')


def main() -> int:
    cfg = load("config.yaml")
    log, _ = setup(cfg.log_dir, verbose=False)
    hits: list[dict] = []

    with Session(cfg, log) as s:
        p = s.page

        def on_resp(resp):
            try:
                u = resp.url
                if not URL_HINT.search(u):
                    return
                ct = (resp.headers or {}).get("content-type", "")
                if "json" not in ct.lower() and "text" not in ct.lower():
                    return
                body = resp.text()
                if not body or not KEY_HINT.search(body):
                    return
                hits.append({"url": u[:180], "status": resp.status, "len": len(body),
                             "body": body[:1200]})
            except Exception:
                pass  # 响应体可能已被消费/编码异常，跳过即可

        p.on("response", on_resp)
        print("打开 https://www.goofish.com/im（同时监听接口）")
        p.goto("https://www.goofish.com/im", wait_until="domcontentloaded")
        for i in range(5):
            p.wait_for_timeout(2000)
            n = p.locator("[class*='conversation']").count()
            print(f"  第 {i+1} 轮：会话项 {n} 个，已捕获接口 {len(hits)} 条")

        # ---------- 1. 会话项 DOM 细节 ----------
        detail = p.evaluate(r"""
        () => {
          const items = Array.from(document.querySelectorAll("[class*='conversation']"));
          if (!items.length) return { error: 'no conversation' };
          const el = items[0];
          // 所有属性名都列出来，专找 data-* 这类隐藏线索
          const attrs = {};
          for (const a of el.attributes || []) attrs[a.name] = (a.value || '').slice(0, 120);
          const kids = Array.from(el.querySelectorAll('*')).slice(0, 25).map(n => ({
            tag: n.tagName.toLowerCase(),
            cls: (n.getAttribute('class') || '').slice(0, 50),
            href: n.getAttribute('href') || '',
            txt: (n.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 40),
          }));
          return {
            attrNames: Object.keys(attrs),
            attrs,
            outerHTML: el.outerHTML.slice(0, 2500),
            allHrefs: Array.from(el.querySelectorAll('a')).map(a => a.getAttribute('href')),
            kids,
            hasUid: /userId|peerUserId/.test(el.outerHTML),
          };
        }
        """)
        print("\n--- 会话项 DOM ---")
        if detail.get("error"):
            print(" ", detail["error"])
        else:
            print(f"  属性名: {detail['attrNames']}")
            print(f"  href  : {detail['allHrefs']}")
            print(f"  含 userId: {detail['hasUid']}")
            for k in detail["kids"][:8]:
                print(f"    <{k['tag']} class={k['cls'][:30]}> {k['txt'][:30]}  href={k['href'][:40]}")

        # ---------- 2. 接口命中 ----------
        print(f"\n--- 捕获到 {len(hits)} 条疑似会话接口 ---")
        uniq = {}
        for h in hits:
            key = h["url"].split("?")[0]
            uniq.setdefault(key, h)
        for u, h in list(uniq.items())[:8]:
            print(f"\n  {h['status']} {u}")
            print(f"  len={h['len']}")
            print(f"  {h['body'][:500]}")

        stamp = int(time.time())
        out = cfg.out_dir / f"probe_im2_{stamp}.json"
        out.write_text(json.dumps({"dom": detail, "apis": list(uniq.values())},
                                  ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n现场已保存: {out.name}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
