"""dump 每个历史会话的 pairFirst / pairSecond / cid / 昵称，定位 ID 格式问题。

背景：两次 sync-im 把同一批会话存成了不同位数的 seller_key（13 位 vs 9-10 位），
幂等性失效、累计计数翻倍。要么闲鱼混用两套 ID，要么解析取错了字段。
这个脚本把原始值全打出来，一次看死。

    .venv/Scripts/python.exe tools/probe_im_ids.py
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from xianyu.browser import Session  # noqa: E402
from xianyu.config import load  # noqa: E402
from xianyu.logger import setup  # noqa: E402


def main() -> int:
    cfg = load("config.yaml")
    log, _ = setup(cfg.log_dir, verbose=False)
    rows: dict[str, dict] = {}

    with Session(cfg, log) as s:
        p = s.page
        me = str(s.cookie_value(s.LOGIN_COOKIE) or "")

        def on_ws(ws):
            def on_frame(payload):
                try:
                    text = payload if isinstance(payload, str) else payload.decode("utf-8", "ignore")
                    if "singleChatUserConversation" not in text:
                        return
                    obj = json.loads(text)
                    body = obj.get("body")
                    convs = body.get("userConvs") if isinstance(body, dict) else body
                    if not isinstance(convs, list):
                        return
                    for c in convs:
                        node = (c or {}).get("singleChatUserConversation") or {}
                        sc = node.get("singleChatConversation") or {}
                        if not sc:
                            continue
                        cid = str(sc.get("cid") or "")
                        if cid in rows:
                            continue
                        rows[cid] = {
                            "cid": cid,
                            "pairFirst": sc.get("pairFirst"),
                            "pairSecond": sc.get("pairSecond"),
                            "ext_owner": (sc.get("extension") or {}).get("ownerUserId"),
                            # 顺手把可能藏 ID 的其它字段全捞出来
                            "top_keys": sorted(sc.keys()),
                        }
                except Exception:
                    pass

            try:
                ws.on("framereceived", on_frame)
            except Exception:
                pass

        p.on("websocket", on_ws)
        p.goto(s.IM_URL, wait_until="domcontentloaded")
        last, stable = -1, 0
        for _ in range(30):
            p.wait_for_timeout(1000)
            if len(rows) == last:
                stable += 1
                if rows and stable >= 5:
                    break
            else:
                stable, last = 0, len(rows)

    print(f"\nme（cookie unb）= {me}")
    print(f"会话数 = {len(rows)}\n")

    fmt = Counter()
    print(f"{'pairFirst':<24} {'pairSecond':<24} {'owner':<16} 对方ID")
    print("-" * 96)
    for r in list(rows.values())[:50]:
        a = str(r["pairFirst"] or "").split("@")[0]
        b = str(r["pairSecond"] or "").split("@")[0]
        who = me or ""
        peer = b if a == who else a
        fmt[len(peer)] += 1
        print(f"{str(r['pairFirst']):<24} {str(r['pairSecond']):<24} {str(r['ext_owner']):<16} {peer}")

    print("\n对方 ID 位数分布：", dict(fmt))
    if rows:
        print("\n单聊会话对象的字段名：", list(rows.values())[0]["top_keys"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
