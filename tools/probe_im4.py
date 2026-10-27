"""不预设 URL 特征，记录消息页加载期间的**全部**响应，找出会话全量列表的真实来源。

probe_im3 的结论：`session.sync` 是增量接口（hasMore=false 但只回 1 条），
而 DOM 上实际渲染了 13 个会话。说明全量数据来自别处——可能是另一个 mtop 接口，
也可能是 WebSocket 推送。前两次探测用 URL 关键词过滤，可能把真正的接口挡掉了。

这次不过滤，把每个响应的 URL、content-type、正文里是否有 "userId" 全记下来。

    .venv/Scripts/python.exe tools/probe_im4.py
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


def main() -> int:
    cfg = load("config.yaml")
    log, _ = setup(cfg.log_dir, verbose=False)
    seen: list[dict] = []
    ws_urls: list[str] = []

    with Session(cfg, log) as s:
        p = s.page

        def on_resp(resp):
            try:
                u = resp.url
                if u.startswith("data:") or u.endswith((".png", ".jpg", ".webp", ".css", ".woff2", ".svg", ".ico")):
                    return
                ct = (resp.headers or {}).get("content-type", "")
                body = ""
                has_uid = False
                if any(x in ct.lower() for x in ("json", "text", "javascript")):
                    try:
                        body = resp.text()
                        has_uid = '"userId"' in body or "userId=" in body
                    except Exception:
                        pass
                seen.append({
                    "url": u[:200],
                    "status": resp.status,
                    "ct": ct.split(";")[0][:30],
                    "len": len(body),
                    "has_uid": has_uid,
                    "body": body[:400] if has_uid else "",
                })
            except Exception:
                pass

        # WebSocket 帧里也可能带会话列表
        def on_ws(ws):
            ws_urls.append(ws.url[:160])
            try:
                ws.on("framereceived",
                      lambda payload: ws_urls.append("FRAME:" + str(payload)[:300]))
            except Exception:
                pass

        p.on("response", on_resp)
        p.on("websocket", on_ws)

        print("打开 https://www.goofish.com/im")
        p.goto("https://www.goofish.com/im", wait_until="domcontentloaded")
        for i in range(5):
            p.wait_for_timeout(2000)
            print(f"  第 {i+1} 轮：会话项 {p.locator('[class*=\"conversation\"]').count()} 个，"
                  f"响应 {len(seen)} 条")

    print(f"\n===== 全部响应 {len(seen)} 条 =====")
    for r in seen:
        flag = " ★含userId" if r["has_uid"] else ""
        print(f"  {r['status']} {r['ct']:<12} len={r['len']:<7} {r['url'][:110]}{flag}")

    print(f"\n===== WebSocket {len(ws_urls)} 条 =====")
    for w in ws_urls[:20]:
        print(f"  {w[:200]}")

    stamp = int(time.time())
    out = cfg.out_dir / f"probe_im4_{stamp}.json"
    out.write_text(json.dumps({"responses": seen, "websockets": ws_urls},
                              ensure_ascii=False, indent=2)[:400000], encoding="utf-8")
    print(f"\n现场已保存: {out.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
