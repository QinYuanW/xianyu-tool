"""看单聊会话对象里有没有能直接表示「发过消息 / 聊过」的字段。

动机：当前去重靠卖家 ID 的本地标记，无法区分「真聊过」和「只点开没发」。
如果会话对象里带最后一条消息或消息数，就能把判定改成看真实消息。
"""
import json
import sys
sys.path.insert(0, ".")
from xianyu.browser import Session
from xianyu.config import load
from xianyu.logger import setup

cfg = load("config.yaml")
log, _ = setup(cfg.log_dir, verbose=False)
rows: dict[str, dict] = {}

with Session(cfg, log) as s:
    p = s.page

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
                    cid = str(sc.get("cid") or "")
                    if cid and cid not in rows:
                        rows[cid] = {"sc": sc, "outer": list(node.keys())}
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
            if rows and stable >= 8:
                break
        else:
            stable, last = 0, len(rows)

print(f"会话数 {len(rows)}")
if rows:
    first = next(iter(rows.values()))
    print("\n外层 node 字段:", first["outer"])
    print("\nsingleChatConversation 字段:")
    print(json.dumps({k: (str(v)[:40] if not isinstance(v, (dict, list)) else type(v).__name__)
                      for k, v in first["sc"].items()}, ensure_ascii=False, indent=2))
    # 找出所有会话里出现过的字段名并集
    allk = set()
    for r in rows.values():
        allk |= set(r["sc"].keys())
    print("\n全部会话出现过的字段名:", sorted(allk))
