"""验证「外层 modifyTime 能否区分空会话」：真聊过 vs 只点开没发。

会话对象里没有消息内容/条数（只有 createAt），所以只能看外层 modifyTime
（推测是最后更新时间）。若 modifyTime == createAt 或相差极小 → 建完就没动静。
"""
import json
import sqlite3
import sys
from datetime import datetime
sys.path.insert(0, ".")
from xianyu.browser import Session
from xianyu.config import load
from xianyu.logger import setup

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
                    cid = str(sc.get("cid") or "")
                    if not cid or cid in rows:
                        continue
                    a = str(sc.get("pairFirst") or "").split("@")[0]
                    b = str(sc.get("pairSecond") or "").split("@")[0]
                    peer = b if a == me else a
                    if not peer or peer == me or len(peer) < 6:
                        continue
                    rows[cid] = {
                        "peer": peer,
                        "create": int(sc.get("createAt") or 0),
                        "modify": int(node.get("modifyTime") or 0),
                        "red": node.get("redPoint"),
                        "vis": node.get("visible"),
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
            if rows and stable >= 8:
                break
        else:
            stable, last = 0, len(rows)

c = sqlite3.connect(".state/xianyu.db")
c.row_factory = sqlite3.Row
sent = {r[0] for r in c.execute(
    "select distinct seller_key from actions where ok=1 and action in ('auto_sent','confirmed')")}
cnt = {r["seller_key"]: r["contact_cnt"] for r in c.execute("select seller_key,contact_cnt from sellers")}

def fmt(ms):
    return datetime.fromtimestamp(ms / 1000).strftime("%m-%d %H:%M:%S") if ms else "-"

print(f"me={me}  会话={len(rows)}\n")
print(f"{'peer':<15} {'create':<15} {'modify':<15} {'差(秒)':>7} {'red':>4} {'真发过':>6} {'cnt':>4}")
print("-" * 76)
stat = {"空会话(差<=5)": 0, "有动静": 0}
for r in sorted(rows.values(), key=lambda x: x["create"]):
    d = (r["modify"] - r["create"]) / 1000 if r["modify"] else -1
    flag = "空" if 0 <= d <= 5 else "有"
    stat["空会话(差<=5)" if flag == "空" else "有动静"] += 1
    print(f"{r['peer']:<15} {fmt(r['create']):<15} {fmt(r['modify']):<15} {d:7.0f} "
          f"{str(r['red']):>4} {'YES' if r['peer'] in sent else '-':>6} {cnt.get(r['peer'], 0):>4}  [{flag}]")
print("\n汇总:", stat)

# 关键核对：真发过的卖家，modify-create 是多少？
print("\n--- 真发过的卖家 ---")
for r in rows.values():
    if r["peer"] in sent:
        d = (r["modify"] - r["create"]) / 1000 if r["modify"] else -1
        print(f"  {r['peer']} 差 {d:.0f}s  cnt={cnt.get(r['peer'])}")
