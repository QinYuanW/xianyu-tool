"""前端页面的本地服务：一个表单 + 一条实时日志流 + 一个结果表。

为什么用标准库 http.server 而不是 Flask/FastAPI：
这个工具的依赖已经够多了（Playwright 一个就够重），为了一个本地单页再装一个
Web 框架不值当。标准库的 ThreadingHTTPServer 足够跑「一个页面、四个接口」。

为什么 RPA 放后台线程：
Playwright 的 sync API 不能在 asyncio 事件循环里跑，用普通线程最省事。
同时只允许一个任务——两个浏览器进程抢同一个 profile 会直接崩。

启动：  run.bat web        （或 python -m xianyu.web.server）
访问：  http://127.0.0.1:8777
"""
from __future__ import annotations

import json
import logging
import sys
import threading
import time
import traceback
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

STATE = {
    "running": False,
    "started_at": 0.0,
    "logs": deque(maxlen=600),
    "progress": {},
    "result": None,
    "error": "",
    "params": {},
}
_LOCK = threading.Lock()
_STOP = None          # auto.Stopper
_THREAD: threading.Thread | None = None


class WebLogHandler(logging.Handler):
    """把日志同时塞进内存环形缓冲，供 /api/status 轮询。

    没用 SSE：轮询 1 秒一次，十行代码，不需要维护长连接和心跳，
    页面崩了也不会把服务端的连接拖死。
    """

    def __init__(self):
        super().__init__()
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record):
        try:
            with _LOCK:
                STATE["logs"].append({
                    "t": time.strftime("%H:%M:%S"),
                    "lv": record.levelname,
                    "msg": record.getMessage(),
                })
        except Exception:
            pass


def _merge_filters(p: dict) -> dict:
    """把表单字段翻译成 uifilter.apply 认识的结构。"""
    price = []
    for k in ("price_min", "price_max"):
        v = str(p.get(k) or "").strip()
        price.append(int(float(v)) if v else None)
    return {
        "sort": (p.get("sort") or "综合").strip(),
        "time": (p.get("time") or "最新").strip(),
        "order": (p.get("order") or "").strip(),
        "price": price,
        "checks": [c for c in (p.get("checks") or []) if c],
        "region": (p.get("region") or "").strip(),
    }


def _num(p: dict, key: str) -> float | None:
    """表单里的数字，空串/非法值一律当「没填」。"""
    raw = str(p.get(key) or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _worker(p: dict):
    """后台任务：一个完整的 auto 运行。异常一律捕获，不能让线程静默死掉。"""
    global _STOP
    from xianyu import auto
    from xianyu.browser import BlockedError, Session
    from xianyu.config import load
    from xianyu.logger import setup
    from xianyu.store import Store

    log = None
    try:
        cfg = load(ROOT / "config.yaml")
        filters = _merge_filters(p)

        log, _log_path = setup(cfg.log_dir, verbose=False)
        log.addHandler(WebLogHandler())
        log.info(f"任务启动：关键词「{p.get('keyword')}」")

        task = auto.Task(
            keyword=str(p.get("keyword") or "").strip(),
            filters=filters,
            max_send=int(p.get("max_send") or 6),
            max_scan=int(p.get("max_scan") or 30),
            max_pages=int(p.get("max_pages") or 1),
            template=str(p.get("template") or ""),
            dry_run=bool(p.get("dry_run")),
            # 表单里是个开关，不传时按 config 的默认值来。
            # 注意不能写 p.get("dedupe_seller", True)：前端明确传 false 时也得尊重。
            dedupe_seller=bool(p["dedupe_seller"]) if "dedupe_seller" in p
            else bool(cfg.auto.get("dedupe_seller", True)),
            # 控制台的「发送间隔」：留空就走 config 的 auto.min/max_interval_sec。
            # 只影响真发，试跑仍然用 preview_* 那组快节奏。
            interval_sec=_num(p, "interval_sec"),
        )
        if not task.keyword:
            raise ValueError("关键词不能为空")
        if not task.dry_run and not cfg.outreach.get("auto_send_ack"):
            raise ValueError("config.yaml 里 outreach.auto_send_ack 不是 true，"
                             "全自动发送未授权。可先勾「只填不发」试跑。")

        _STOP = auto.Stopper()
        store = Store(cfg.db_path)
        rows: list[dict] = []

        def on_progress(d: dict):
            # 流式模式下这张表是边跑边长的：每处理完一条就把当前累积的行推给页面，
            # 前端能看到「刚发的那条」立刻出现，不用等整轮结束。
            with _LOCK:
                STATE["progress"] = d
                STATE["result"] = {"summary": d, "rows": list(rows), "partial": True}

        with Session(cfg, log) as sess:
            res = auto.run(cfg, sess, store, log, task, stopper=_STOP,
                           progress=on_progress, records=rows)

        with _LOCK:
            STATE["result"] = {"summary": res, "rows": rows}
        log.info(f"任务结束：{res}")

    except BlockedError as e:
        with _LOCK:
            STATE["error"] = f"被风控拦截：{e.where}（已停止，不要立刻重跑）"
        if log:
            log.error(f"被风控拦截：{e.where}")
    except Exception as e:  # noqa: BLE001
        with _LOCK:
            STATE["error"] = f"{type(e).__name__}: {e}"
        if log:
            log.error(f"任务异常：{e}")
            log.error(traceback.format_exc()[:2000])
    finally:
        with _LOCK:
            STATE["running"] = False
        _STOP = None


class Handler(BaseHTTPRequestHandler):
    server_version = "xianyu-local/1.0"

    def log_message(self, fmt, *args):   # 别把每个静态请求都打到控制台
        pass

    # ---------- 工具 ----------
    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return {}

    # ---------- 路由 ----------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            f = Path(__file__).parent / "index.html"
            if not f.exists():
                return self._send(500, b"index.html missing", "text/plain; charset=utf-8")
            return self._send(200, f.read_bytes(), "text/html; charset=utf-8")

        if path == "/stats":
            # 实时渲染看板：数据每次都从 sqlite 现查，所以跑完一轮 auto 直接刷新
            # 这个地址就能看到新数字，不用回命令行重新生成 html 文件。
            # ?days=30 可以改趋势天数。
            try:
                from urllib.parse import parse_qs
                from xianyu import dashboard
                from xianyu.config import load

                qs = parse_qs(parsed.query)
                days = int((qs.get("days") or ["14"])[0])
                cfg = load(ROOT / "config.yaml")
                data = dashboard.collect(cfg.db_path, days=max(1, min(days, 120)))
                body = dashboard.render_html(data).encode("utf-8")
                return self._send(200, body, "text/html; charset=utf-8")
            except FileNotFoundError:
                return self._send(
                    200,
                    "<meta charset='utf-8'><body style='font:15px sans-serif;padding:40px'>"
                    "还没有状态库，先跑一次任务再看。</body>".encode("utf-8"),
                    "text/html; charset=utf-8")
            except Exception as e:  # noqa: BLE001
                return self._send(
                    500,
                    f"<meta charset='utf-8'><pre>看板渲染失败：{e}</pre>".encode("utf-8"),
                    "text/html; charset=utf-8")

        if path == "/api/status":
            with _LOCK:
                return self._json({
                    "running": STATE["running"],
                    "started_at": STATE["started_at"],
                    "elapsed": int(time.time() - STATE["started_at"]) if STATE["running"] else 0,
                    "logs": list(STATE["logs"])[-200:],
                    "progress": STATE["progress"],
                    "result": STATE["result"],
                    "error": STATE["error"],
                })

        if path == "/api/config":
            # 把页面要用的默认值从 config.yaml 读出来，避免前端和配置两处维护
            try:
                from xianyu.config import load
                cfg = load(ROOT / "config.yaml")
                return self._json({
                    "auto": cfg.auto,
                    "template": cfg.outreach.get("message_template", ""),
                    "ack": bool(cfg.outreach.get("auto_send_ack")),
                })
            except Exception as e:  # noqa: BLE001
                return self._json({"error": str(e)}, 500)

        return self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_POST(self):
        global _THREAD
        path = urlparse(self.path).path

        if path == "/api/start":
            p = self._body()
            with _LOCK:
                if STATE["running"]:
                    return self._json({"ok": False, "error": "已经有一个任务在跑"}, 409)
                STATE.update({"running": True, "started_at": time.time(), "logs": deque(maxlen=600),
                              "progress": {}, "result": None, "error": "", "params": p})
            _THREAD = threading.Thread(target=_worker, args=(p,), daemon=True)
            _THREAD.start()
            return self._json({"ok": True})

        if path == "/api/stop":
            if _STOP is not None:
                _STOP.stop()
                return self._json({"ok": True, "msg": "已请求停止，当前这条处理完就退出"})
            return self._json({"ok": False, "error": "当前没有任务"})

        return self._send(404, b"not found", "text/plain; charset=utf-8")


def main(port: int | None = None) -> int:
    """argv 里可能是 `web` 或 `web 8778`，所以只认同纯数字参数，
    不能直接取 sys.argv[1]（那是子命令名，int() 会炸）。"""
    host = "127.0.0.1"
    if port is None:
        port = 8777
        for a in sys.argv[1:]:
            if str(a).isdigit():
                port = int(a)
    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"\n  闲鱼自动化控制台  →  http://{host}:{port}\n")
    print("  浏览器会弹出来，那是自动化在操作它，不要手动关掉。")
    print("  Ctrl+C 结束服务。\n")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
