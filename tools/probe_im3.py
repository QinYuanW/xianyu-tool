"""抓 session.sync 接口的完整结构，确认「对方 userId」到底叫什么字段。

probe_im2 已经确认接口是 `mtop.taobao.idlemessage.pc.session.sync`，
返回 {data:{hasMore, sessions:[{session:{ownerInfo:{userId...}, sessionId...}}]}}。
但 ownerInfo.userId 是**自己**的 ID（等于登录 unb），对方的 ID 必然在另一个字段里。

这个脚本把第一个 session 的完整 JSON 打印出来，一次看全，不再猜。

    .venv/Scripts/python.exe tools/probe_im3.py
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

TARGET = "session.sync"


def main() -> int:
    cfg = load("config.yaml")
    log, _ = setup(cfg.log_dir, verbose=False)
    captured: dict = {}

    with Session(cfg, log) as s:
        p = s.page

        def on_resp(resp):
            try:
                if TARGET not in resp.url:
                    return
                captured["url"] = resp.url
                captured["raw"] = resp.text()
            except Exception:
                pass

        p.on("response", on_resp)
        print("打开 https://www.goofish.com/im")
        p.goto("https://www.goofish.com/im", wait_until="domcontentloaded")
        for _ in range(5):
            p.wait_for_timeout(2000)
            if captured.get("raw"):
                break
        print(f"  会话项: {p.locator('[class*=\"conversation\"]').count()} 个")

    raw = captured.get("raw")
    if not raw:
        print("没抓到 session.sync 响应")
        return 1

    data = json.loads(raw)
    sessions = (data.get("data") or {}).get("sessions") or []
    print(f"\n抓到 {len(sessions)} 个会话，hasMore={(data.get('data') or {}).get('hasMore')}")

    # 完整打印第 1 个会话，所有字段一次看全
    if sessions:
        print("\n===== 第 1 个会话完整结构 =====")
        print(json.dumps(sessions[0], ensure_ascii=False, indent=2)[:4000])

        # 把所有出现过的 key 归集，避免漏掉藏在深层的对方 ID
        keys: dict[str, int] = {}

        def walk(o, path=""):
            if isinstance(o, dict):
                for k, v in o.items():
                    keys[f"{path}.{k}" if path else k] = keys.get(f"{path}.{k}" if path else k, 0) + 1
                    walk(v, f"{path}.{k}" if path else k)
            elif isinstance(o, list):
                for x in o[:3]:
                    walk(x, path + "[]")

        walk(sessions)
        print("\n===== 所有字段路径（含出现次数）=====")
        for k in sorted(keys):
            if any(w in k.lower() for w in ("user", "nick", "peer", "session", "id")):
                print(f"  {k}  ×{keys[k]}")

    stamp = int(time.time())
    out = cfg.out_dir / f"session_sync_{stamp}.json"
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n完整响应已保存: {out.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
