"""抓 WebSocket 完整帧，解析 userConvs 里的「对方 userId + 昵称」。

probe_im4 的结论：消息页的会话列表不在任何 HTTP 接口里，而是走 WebSocket
（wss://wss-goofish.dingtalk.com/），帧格式是 JSON，会话数组在 body.userConvs，
元素形如 {"singleChatUserConversation":{...}}。

之前只存了帧的前 300 字符，看不到内部字段。这个脚本把含 userConvs 的帧
完整落盘并递归列出所有字段路径，一次定位「对方 ID 叫什么」。

    .venv/Scripts/python.exe tools/probe_im5.py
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


def walk_keys(o, path="", acc=None):
    acc = acc if acc is not None else {}
    if isinstance(o, dict):
        for k, v in o.items():
            p = f"{path}.{k}" if path else k
            acc[p] = acc.get(p, 0) + 1
            walk_keys(v, p, acc)
    elif isinstance(o, list):
        for x in o[:3]:
            walk_keys(x, path + "[]", acc)
    return acc


def main() -> int:
    cfg = load("config.yaml")
    log, _ = setup(cfg.log_dir, verbose=False)
    conv_frames: list[str] = []

    with Session(cfg, log) as s:
        p = s.page

        def on_ws(ws):
            def on_frame(payload):
                try:
                    text = payload if isinstance(payload, str) else payload.decode("utf-8", "ignore")
                    if "userConvs" in text or "singleChatUserConversation" in text:
                        conv_frames.append(text)
                except Exception:
                    pass
            try:
                ws.on("framereceived", on_frame)
            except Exception:
                pass

        p.on("websocket", on_ws)
        print("打开 https://www.goofish.com/im")
        p.goto("https://www.goofish.com/im", wait_until="domcontentloaded")
        for i in range(6):
            p.wait_for_timeout(2000)
            if conv_frames:
                print(f"  第 {i+1} 轮：已捕获 {len(conv_frames)} 个会话帧")
                if len(conv_frames) >= 2:
                    break
        print(f"  会话项 DOM: {p.locator('[class*=\"conversation\"]').count()} 个")

    if not conv_frames:
        print("没抓到含 userConvs 的帧")
        return 1

    stamp = int(time.time())
    # 存最大的那个帧（通常就是全量列表）
    biggest = max(conv_frames, key=len)
    out = cfg.out_dir / f"ws_conv_{stamp}.json"
    out.write_text(biggest, encoding="utf-8")
    print(f"\n最大帧 {len(biggest)} 字符 → {out.name}")

    try:
        frame = json.loads(biggest)
    except json.JSONDecodeError:
        print("帧不是纯 JSON，截断预览：")
        print(biggest[:1500])
        return 0

    body = frame.get("body")
    convs = []
    if isinstance(body, dict):
        convs = body.get("userConvs") or []
    elif isinstance(body, list):
        convs = body

    print(f"\nuserConvs 数量: {len(convs)}")
    if convs:
        print("\n===== 第 1 个会话完整结构 =====")
        print(json.dumps(convs[0], ensure_ascii=False, indent=2)[:3000])

        keys = walk_keys(convs)
        print("\n===== 与身份/会话相关的字段路径 =====")
        for k in sorted(keys):
            kl = k.lower()
            if any(w in kl for w in ("user", "nick", "conv", "session", "id", "name")):
                print(f"  {k}  ×{keys[k]}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
