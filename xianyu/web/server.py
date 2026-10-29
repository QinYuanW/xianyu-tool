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
import queue
import sqlite3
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
    "syncing": False,     # 「同步历史会话」进行中（和 running 一样会锁住按钮）
    "sync": None,         # 最近一次同步的摘要，给页面显示「上次同步 +N」
    "started_at": 0.0,
    "logs": deque(maxlen=600),
    "progress": {},
    "result": None,
    "error": "",
    "params": {},
}
_LOCK = threading.Lock()
_STOP = None          # auto.Stopper

# 浏览器归属锁：跑任务 / 登录核验 / 退出登录 三件事都要独占 profile。
# 两个 Chromium 同时 launch_persistent_context 同一个 user_data_dir 会直接崩，
# 而且崩的是「后起的那个」，看起来像是新功能有 bug。
_BROWSER_LOCK = threading.Lock()

# 常驻「浏览器主线程」：Playwright 的 sync API 对象只能在建它的那个线程里用，
# 所以任务/登录/退出不能各开各的线程各开各的浏览器——全部排进 _JOBS 队列，
# 由 _owner_loop 一个线程顺序执行。Session 活在两次任务之间，浏览器窗口不关，
# 下次任务直接复用（省掉 3~6 秒冷启动，登录态也一直是热的）。
_JOBS: "queue.Queue" = queue.Queue()
_OWNER: threading.Thread | None = None
_SESS = None          # owner 线程持有的长活 Session；None = 浏览器还没开

# 登录态缓存。精确判定要开浏览器 goto /im（6~8 秒 + 弹窗），不能放进页面轮询，
# 所以分两层：
#   · 便宜层 _cookie_probe()：只读 profile 里的 Cookies 库，回答「unb 这行还在不在」；
#   · 精确层：点「登录 / 核验」时跑 is_logged_in / verify_login，结论写进这里。
# 页面每 3 秒只读这个 dict，永远不会因为看状态而反复弹浏览器。
_SESSION = {
    "logged_in": None,     # None=未核验, True/False=浏览器实测过
    "has_cookie": None,    # 便宜层结论
    "account": "",         # unb 尾号
    "phase": "idle",       # idle | waiting | ok | fail | timeout
    "msg": "",
    "at": 0.0,
    "cookie_hint": "",
}


def _ensure_owner() -> None:
    """保证常驻线程活着。它死了（理论上不会）就重新拉一个，Session 丢了就重开。"""
    global _OWNER
    if _OWNER is None or not _OWNER.is_alive():
        _OWNER = threading.Thread(target=_owner_loop, name="browser-owner", daemon=True)
        _OWNER.start()


def _owner_loop() -> None:
    """浏览器唯一的操作者。每个队列元素是一个无参函数，直接在当前线程跑。"""
    global _SESS
    while True:
        job = _JOBS.get()
        if job is None:                      # 关服哨兵
            if _SESS is not None:
                try:
                    _SESS.close()
                except Exception:
                    pass
                _SESS = None
            break
        try:
            job()
        except Exception:                    # noqa: BLE001  job 内部已兜底，这里双保险
            traceback.print_exc()


def _get_sess(cfg, log, profile=None):
    """拿一个可用的 Session：有活的就复用（顺手换上新任务的 log），没有才冷启动。

    复用前先戳一下浏览器还活着——用户手动关掉窗口、或 Chromium 崩了的情况下，
    旧对象还在但一碰就 TargetClosedError，必须丢掉重开，否则任务一上来全灭。

    profile 非空时还要求「已开的浏览器就是开在这个目录上的」：账号切换后
    cfg.user_data_dir 会指向别的账号，拿着旧窗口去登录等于在别人的 profile 里扫码。
    """
    from xianyu.browser import Session
    from xianyu.logger import ev
    global _SESS
    want = Path(profile).resolve() if profile else Path(cfg.user_data_dir).resolve()
    if _SESS is not None:
        cur = _SESS.profile_dir
        if cur is not None and Path(cur).resolve() != want:
            ev(log, "session_switch",
               f"账号 profile 变了，关掉旧窗口：{cfg.accounts.rel(cur)} → {cfg.accounts.rel(want)}")
            try:
                _SESS.close()
            except Exception:
                pass
            _SESS = None
    if _SESS is not None:
        try:
            pg = _SESS.ctx.pages[0] if _SESS.ctx.pages else _SESS.ctx.new_page()
            pg.evaluate("1")                 # 最便宜的存活探针
            _SESS.cfg, _SESS.log = cfg, log
            ev(log, "session_reuse", "复用已打开的浏览器（上次任务未关闭）")
            return _SESS
        except Exception:
            try:
                _SESS.close()
            except Exception:
                pass
            _SESS = None
            ev(log, "session_rebuild", "旧浏览器已不可用（窗口被关或已崩溃），重新启动", level=30)
    s = Session(cfg, log)
    s.profile_dir = want                 # 先钉住，start() 里也会按 cfg 再算一遍
    s.start()
    _SESS = s
    return s


def _drop_sess() -> None:
    """显式关浏览器（退出登录后没必要留窗口；只由 owner 线程自己调用）。"""
    global _SESS
    if _SESS is not None:
        try:
            _SESS.close()
        except Exception:
            pass
        _SESS = None


def _bind_account(cfg, sess, log):
    """登录态确认之后，把「这轮是谁的账号」钉住，并返回该账号的 profile/库路径。

    必须在开 Store 之前调用：cfg.db_path 是按活跃账号算的，先 open 再切账号
    等于这一轮的操作流水记到上一个号身上。
    """
    from xianyu.accounts import mask

    unb = str(sess.cookie_value(sess.LOGIN_COOKIE) or "")
    if not unb:
        # 读不到 unb 不该把任务拦死：沿用当前解析结果，大概率还是同一个号
        log.warning("登录着但读不到 unb，本轮沿用当前账号目录")
        return cfg.accounts.resolve()
    p = cfg.accounts.register(unb, getattr(sess, "profile_dir", None))
    log.info(f"账号 {mask(unb)} → 数据目录 {cfg.accounts.rel(p.db)}{cfg.accounts.last_note}")
    return p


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


def _pick_dedupe(p: dict, cfg) -> str:
    """去重口径，三档。

    新前端的 segmented 控件传 `dedupe: all|run|off`；老页面（浏览器还开着
    旧标签页）传的是布尔 `dedupe_seller`，按下表翻译，别让用户的选择丢失。
    都没传才回落到 config。
    """
    if p.get("dedupe"):
        return str(p["dedupe"])
    if "dedupe_seller" in p:
        return "all" if p["dedupe_seller"] else "off"
    return str((cfg.auto or {}).get("dedupe") or "all")


def _cookie_db(cfg):
    """profile 里的 Cookies 库路径。Chrome 120+ 放在 Default/Network/ 下。

    优先级：正在跑的浏览器实际打开的那个 profile > 配置算出来的。
    账号切换后 cfg 已经指向新账号，但浏览器可能还开在旧目录上，读错地方会
    把「已登录」误判成「未登录」。
    """
    from xianyu.accounts import cookie_db_path
    prof = getattr(_SESS, "profile_dir", None)
    return cookie_db_path(prof or cfg.user_data_dir)


def _cookie_probe(cfg) -> tuple[bool | None, str]:
    """只读 profile 的 Cookies 库，回答「unb 这一行还在不在」。

    Chrome 127 之后 value 列一律为空，真值只存在 encrypted_value（App-Bound 加密），
    所以这里拿不到账号本身。但这已经够用：行都不在 = 必然没登录；行还在 = 可能有，
    而「服务端会话是否已失效」只有浏览器实测能判（见 browser.is_logged_in 的注释，
    cookie 齐全但会话已死是常态）。

    返回 (True/False/None, 说明)。None 表示读不出来。
    """
    db = _cookie_db(cfg)
    if db is None:
        return None, "还没有 profile，先点「登录」扫一次码"
    try:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro&immutable=1",
                              uri=True, timeout=1.0)
        try:
            row = con.execute(
                "select host_key from cookies where name = ? and host_key like ?",
                ("unb", "%goofish%"),
            ).fetchone()
        finally:
            con.close()
    except Exception as e:  # noqa: BLE001
        # 浏览器常驻模式下库会一直被锁，读不出来就先别下结论：
        # 「读不到」不等于「没登录」，保留上次核验的结论，以 _SESSION 为准
        return None, f"cookie 库正被浏览器占用（{type(e).__name__}），以最近一次核验为准"
    return (True, "") if row else (False, "profile 里没有 unb cookie")


def _session_payload(cfg) -> dict:
    has, hint = _cookie_probe(cfg)
    with _LOCK:
        if has is not None:
            _SESSION["has_cookie"] = has
            if has is False:
                # 库都干净了，就没必要再开浏览器确认
                _SESSION["logged_in"] = False
                _SESSION["account"] = ""
        # has 是 None：浏览器常驻把库锁住了，查不了也不该查——
        # 保留上次核验的 logged_in/account，别让绿点每 3 秒闪回黄点
        d = dict(_SESSION)
        d["cookie_hint"] = hint
        d["running"] = bool(STATE["running"])
        d["syncing"] = bool(STATE["syncing"])
        d["last_sync"] = STATE["sync"]
        d["browser_open"] = _SESS is not None
        try:
            d["acct"] = cfg.accounts.summary()
        except Exception as e:  # noqa: BLE001  台账坏了不该让整个状态接口 500
            d["acct"] = {"enabled": False, "error": str(e)}
        # 登录线程卡住的自检：is_logged_in 最多 3 轮 + login_wait_sec 等待，必然有尽头。
        # 超过上限还在 waiting，基本只可能是浏览器不响应 CDP 调用（ctx.cookies()
        # 没有超时参数）。这种情况下页面会一直挂着「等扫码」，让人以为扫码没生效，
        # 所以必须明说「线程卡了，去重启」，而不是继续陪它等。
        if d.get("phase") == "waiting" and d.get("at"):
            waited = time.time() - float(d["at"])
            limit = float(cfg.browser.get("login_wait_sec", 180) or 180) + 90
            if waited > limit:
                d["msg"] = (f"登录线程卡住了（已等 {int(waited)} 秒，正常上限 {int(limit)} 秒）。"
                            "请先关掉自动化浏览器窗口，再重启控制台。")
        # 登录/退出/同步线程一启动就把 phase 置成 waiting，前端据此锁按钮
        d["busy"] = (bool(STATE["running"]) or bool(STATE["syncing"])
                     or _SESSION["phase"] == "waiting")
    return d


def _login_worker():
    """后台登录：已登录就直接核验通过，没登录才等人扫码。

    ensure_login 内部本来就「已登录 → 立刻返回 False」，所以这个按钮天然兼职
    「核验」：有登录态 3~5 秒出结果，没有才弹二维码等 180 秒。
    浏览器走 _get_sess 复用：已有窗口就不再重开（窗口里的页面状态也不会被打断）。
    """
    from xianyu.accounts import mask, tail
    from xianyu.browser import BlockedError
    from xianyu.config import load
    from xianyu.logger import setup

    log = None
    try:
        cfg = load(ROOT / "config.yaml")
        log, _p = setup(cfg.log_dir, verbose=False)
        log.addHandler(WebLogHandler())
        acc = cfg.accounts
        plan = acc.begin_login()
        log.info("登录任务：profile=" + acc.rel(plan.profile)
                 + ("（核验当前账号）" if plan.mode == "owned" else "（等待扫码）"))

        sess = _get_sess(cfg, log, plan.profile)
        freshly = sess.ensure_login(interactive=True)
        if not sess.verify_login():
            acc.end_login()
            with _LOCK:
                _SESSION.update(
                    logged_in=False, account="", phase="fail", at=time.time(),
                    msg="扫码后页面仍要求登录，登录态没生效。常见原因：手机点完「确认登录」"
                        "马上就关了窗口、同账号在别处登录把它顶掉了、或触发了安全验证。")
            log.error("登录核验未通过：扫码后页面仍要求登录")
            return
        unb = str(sess.cookie_value(sess.LOGIN_COOKIE) or "")
        # 在 A 的 profile 里扫码登了 B：cookie 已经落进 A 的目录了，必须当场清掉。
        # 不清的话，下次切回 A 会静默变成 B，去重库也会跟着错位。
        if plan.mode == "owned" and plan.account and unb and unb != plan.account:
            acc.end_login()
            try:
                sess.clear_login_cookies()
            except Exception:  # noqa: BLE001
                pass
            _drop_sess()
            with _LOCK:
                _SESSION.update(
                    logged_in=False, account="", phase="fail", at=time.time(),
                    msg=f"你在账号尾号 {tail(plan.account)} 的登录环境里登了另一个号"
                        f"（尾号 {tail(unb)}）。这次的登录态已清掉——请先点「退出」，"
                        f"让工具换一个干净的 profile，再登录新账号。")
            log.error(f"账号冲突：当前 profile 属于 {mask(plan.account)}，"
                      f"但扫码登进来的是 {mask(unb)}，已清除本次登录态")
            return

        if not unb:
            acc.end_login()
            with _LOCK:
                _SESSION.update(
                    logged_in=False, account="", phase="fail", at=time.time(),
                    msg="页面看起来登录了，但读不到 unb cookie，没法确定是哪个账号。"
                        "请退出后重新扫码。")
            log.error("登录核验通过但读不到 unb，无法建立账号目录")
            return
        paths = acc.register(unb)
        with _LOCK:
            _SESSION.update(
                logged_in=True, has_cookie=True, account=tail(unb), phase="ok",
                at=time.time(),
                msg=("已登录（本次是重新扫码）" if freshly else "登录态有效，无需重新扫码")
                    + (f"｜数据目录 {acc.rel(paths.db)}"))
        log.info(f"登录态确认：unb={mask(unb)}，{'新扫码' if freshly else '复用 profile'}；"
                 f"独立库 {acc.rel(paths.db)}{acc.last_note}")
    except TimeoutError as e:
        with _LOCK:
            _SESSION.update(logged_in=False, account="", phase="timeout",
                            at=time.time(),
                            msg=f"{e}｜没扫上就再点一次「登录」。")
        if log:
            log.warning(f"等待扫码超时：{e}")
    except BlockedError as e:
        with _LOCK:
            _SESSION.update(phase="fail", at=time.time(),
                            msg=f"被风控拦截：{e.where}。别立刻重试，过一会儿再登。")
        if log:
            log.error(f"登录时被风控拦截：{e.where}")
    except Exception as e:  # noqa: BLE001
        with _LOCK:
            _SESSION.update(phase="fail", at=time.time(),
                            msg=f"{type(e).__name__}: {str(e)[:180]}")
        if log:
            log.error(f"登录异常：{e}")
            log.error(traceback.format_exc()[:1500])
    finally:
        # 登录失败/超时也要还原，否则 resolve() 会一直钉在这次没成功的 profile 上
        try:
            acc.end_login()
        except Exception:  # noqa: BLE001
            pass
        _BROWSER_LOCK.release()


def _logout_worker():
    """后台退出登录：清掉身份 cookie，然后关掉留着的浏览器窗口。

    为什么不直接删磁盘上的 Cookies 文件：浏览器没在跑的时候删文件也不会让
    已落盘的加密指纹失效，而且下次启动 Chrome 可能从 LevelDB 里恢复回来。
    走 ctx.clear_cookies() 是唯一能保证 Chrome 自己把变更写回去的路子。
    """
    from xianyu.config import load
    from xianyu.logger import setup

    log = None
    try:
        cfg = load(ROOT / "config.yaml")
        log, _p = setup(cfg.log_dir, verbose=False)
        log.addHandler(WebLogHandler())
        log.info("退出登录：清除 profile 里的身份 cookie")

        sess = _get_sess(cfg, log)
        n, wiped = sess.clear_login_cookies()
        still = sess.has_login_cookie()
        _drop_sess()      # 登录态都没了，留个空窗口没意义，关掉等下次重开
        # 浏览器已经关闭，这时才能安全地把「临时登录 profile」改名成 <unb>/profile。
        # 台账里记的还是临时路径也能用，所以改名失败不影响功能，下次关服再试。
        moved = cfg.accounts.finalize()
        if moved and log:
            log.info("账号 profile 已归档：" + "、".join(cfg.accounts.rel(
                cfg.accounts.dir_for(u) / "profile") for u in moved))

        if still:
            with _LOCK:
                _SESSION.update(phase="fail", at=time.time(),
                                msg=f"清完 {n} 个之后 unb 还在，退出没成功，可能是 profile 被占用。")
            if log:
                log.error("退出登录失败：unb 仍然存在")
            return
        with _LOCK:
            _SESSION.update(logged_in=False, has_cookie=False, account="", phase="ok",
                            at=time.time(),
                            msg=f"已退出登录（清掉 {n} 个 cookie"
                                + ("，含一次全清兜底" if wiped else "") + "）"
                                + (f"；数据没删，仍归属尾号 {cfg.accounts.summary()['active_tail']}，"
                                   f"下次登录别的号会切到它自己的库" if cfg.accounts.active() else ""))
        if log:
            log.info(f"退出登录完成：清掉 {n} 个 cookie" + ("（全清兜底）" if wiped else ""))
    except Exception as e:  # noqa: BLE001
        with _LOCK:
            _SESSION.update(phase="fail", at=time.time(),
                            msg=f"{type(e).__name__}: {str(e)[:180]}")
        if log:
            log.error(f"退出登录异常：{e}")
    finally:
        _BROWSER_LOCK.release()


def _sync_worker():
    """同步历史会话：把「我在用工具之前手动聊过谁」补进本地库。

    没有这一步，去重只能看见工具自己发过的卖家，首轮会把老客户再打扰一遍。
    流程本身在 sync_im.sync_history，CLI 的 `run.bat sync-im` 走的是同一份代码。
    """
    from xianyu.config import load
    from xianyu.logger import setup
    from xianyu.store import Store
    from xianyu.sync_im import sync_history

    log = None
    try:
        cfg = load(ROOT / "config.yaml")
        log, _p = setup(cfg.log_dir, verbose=False)
        log.addHandler(WebLogHandler())
        log.info("同步历史会话：读取消息页，把「我聊过谁」补进本地库")

        sess = _get_sess(cfg, log)
        if not sess.is_logged_in():
            with _LOCK:
                _SESSION.update(logged_in=False, account="", phase="fail",
                                at=time.time(), msg="登录态已失效，需要重新扫码")
            raise RuntimeError("登录态已失效，请点「登录 / 核验」扫码后再同步")
        unb = str(sess.cookie_value(sess.LOGIN_COOKIE) or "")
        # 账号一确定就把数据切到它自己的库：sync-im 写的是 contact_cnt，
        # 写错账号等于把 B 的历史会话记成 A 已经聊过的人。
        _bind_account(cfg, sess, log)
        with _LOCK:
            _SESSION.update(logged_in=True, has_cookie=True, account=unb[-6:],
                            phase="ok", at=time.time(), msg="")
            STATE["error"] = ""

        store = Store(cfg.db_path)
        try:
            r = sync_history(cfg, sess, store, log)
        finally:
            store.close()

        with _LOCK:
            STATE["sync"] = dict(r, at=time.time())
        log.info(f"同步完成：会话 {r['peers']} 个，新增标记 {r['marked']} 个，"
                 f"累计已聊过 {r['total']} 个卖家")
    except Exception as e:  # noqa: BLE001
        with _LOCK:
            STATE["error"] = f"同步失败：{type(e).__name__}: {e}"
        if log:
            log.error(f"同步历史会话失败：{e}")
            log.error(traceback.format_exc()[:1500])
    finally:
        with _LOCK:
            STATE["syncing"] = False
        try:
            _BROWSER_LOCK.release()
        except RuntimeError:
            pass


def _worker(p: dict):
    """后台任务：一个完整的 auto 运行。异常一律捕获，不能让线程静默死掉。

    浏览器用 _get_sess 复用，任务结束后**不关**——留着窗口，下次任务省掉
    冷启动；只有退出登录或关服务时才会真正关掉它。
    """
    global _STOP
    from xianyu import auto
    from xianyu.browser import BlockedError
    from xianyu.config import load
    from xianyu.logger import setup
    from xianyu.store import Store
    from xianyu.sync_im import sync_history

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
            max_send=int(p.get("max_send") or 10),
            # 留空就是 0 = 自动按 max_send 推算（看多少、翻几页）
            max_scan=int(_num(p, "max_scan") or 0),
            max_pages=int(_num(p, "max_pages") or 0),
            template=str(p.get("template") or ""),
            dry_run=bool(p.get("dry_run")),
            # 表单里是个三档选择（历史+本次 / 只本次 / 都不查），不传时按 config 来。
            dedupe=_pick_dedupe(p, cfg),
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
        rows: list[dict] = []

        def on_progress(d: dict):
            # 流式模式下这张表是边跑边长的：每处理完一条就把当前累积的行推给页面，
            # 前端能看到「刚发的那条」立刻出现，不用等整轮结束。
            with _LOCK:
                STATE["progress"] = d
                STATE["result"] = {"summary": d, "rows": list(rows), "partial": True}

        sess = _get_sess(cfg, log)
        # 开跑前必须确认登录态。少了这一步，登录失效时任务不会报错，
        # 只会「搜索页一条都抓不到、每个商品都失败」，人根本猜不到是没登录。
        if not sess.is_logged_in():
            with _LOCK:
                _SESSION.update(logged_in=False, account="", phase="fail",
                                at=time.time(), msg="登录态已失效，需要重新扫码")
            raise RuntimeError("登录态已失效，请点卡片顶部的「登录 / 核验」扫码后再运行")
        unb = str(sess.cookie_value(sess.LOGIN_COOKIE) or "")
        # 库必须等账号确定之后再开：cfg.db_path 是按活跃账号算的，
        # 提前 open 会拿错（甚至拿到还没认领的老库），这一轮的记录就记到别人身上了。
        _bind_account(cfg, sess, log)
        store = Store(cfg.db_path)
        with _LOCK:
            _SESSION.update(logged_in=True, has_cookie=True, account=unb[-6:],
                            phase="ok", at=time.time(), msg="")

        # 「开跑前先同步历史会话」：把用户手动聊过的卖家补进基线，
        # 否则这批人会被当成没聊过、再打扰一遍。同步失败不致命（只是去重不全），
        # 所以只记警告继续跑，不把整轮任务打断。
        if p.get("sync_first"):
            log.info("开跑前先同步历史会话（读消息页，约 15~45 秒）")
            try:
                r = sync_history(cfg, sess, store, log)
                with _LOCK:
                    STATE["sync"] = dict(r, at=time.time())
                log.info(f"同步完成：会话 {r['peers']} 个，新增标记 {r['marked']} 个，"
                         f"累计已聊过 {r['total']} 个卖家")
            except Exception as e:  # noqa: BLE001
                log.warning(f"同步历史会话失败，继续按现有基线去重：{e}")

        res = auto.run(cfg, sess, store, log, task, stopper=_STOP,
                       progress=on_progress, records=rows)

        with _LOCK:
            STATE["result"] = {"summary": res, "rows": rows}
        log.info(f"任务结束：{res}；浏览器保持打开，下次任务直接复用")

    except BlockedError as e:
        # 拦在哪个页面，那个页面就留在那儿：滑块浮层就在上面，
        # 关掉就等于把人唯一能拖的地方也关了。所以提示要指向「去那个窗口拖」，
        # 而不是笼统的「不要重跑」——用户不知道去哪儿处理，只会反复重跑。
        tip = (f"停在「{e.where}」的那个标签页已保留，请到那个窗口拖动滑块完成验证；"
               "过完也别马上重跑，隔 15~30 分钟再试，让风控先冷下来。"
               "如果那个窗口里根本没有滑块、页面也正常，那就是识别误判，直接重跑即可")
        with _LOCK:
            STATE["error"] = f"被风控拦截：{e.where}。{tip}"
        if log:
            log.error(f"被风控拦截：{e.where}｜{tip}")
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
        # Store 是每轮新开的（账号可能在两轮之间换了），关掉免得 WAL 越积越大
        try:
            store.close()  # type: ignore[possibly-undefined]
        except Exception:  # noqa: BLE001
            pass
        # 与 /api/start 里的 acquire 配对。正常情况下一定持有；
        # 万一将来有别的入口复用了 _worker，别让这里的 release 变成二次错误。
        try:
            _BROWSER_LOCK.release()
        except RuntimeError:
            pass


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
                _s = cfg.accounts.summary()
                if _s.get("active_tail"):
                    data["account"] = f"尾号 {_s['active_tail']}"
                data["db"] = _s.get("db") or data["db"]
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
                    "syncing": STATE["syncing"],
                    "sync": STATE["sync"],
                    "started_at": STATE["started_at"],
                    "elapsed": int(time.time() - STATE["started_at"]) if STATE["running"] else 0,
                    "logs": list(STATE["logs"])[-200:],
                    "progress": STATE["progress"],
                    "result": STATE["result"],
                    "error": STATE["error"],
                })

        if path == "/api/session":
            # 只读内存 + 一次几十毫秒的 sqlite 查询，前端每 3 秒轮询一次没问题。
            # 绝不在这里开浏览器：那会 6~8 秒弹出窗口，还会和正在跑的任务抢 profile。
            try:
                from xianyu.config import load
                cfg = load(ROOT / "config.yaml")
            except Exception as e:  # noqa: BLE001
                return self._json({
                    "logged_in": None, "has_cookie": None, "account": "",
                    "phase": "fail", "msg": f"配置读取失败：{e}", "at": time.time(),
                    "cookie_hint": str(e), "busy": False, "running": False,
                })
            return self._json(_session_payload(cfg))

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
        path = urlparse(self.path).path

        if path == "/api/start":
            p = self._body()
            # 先抢浏览器独占权，再谈「有没有任务在跑」：登录 / 退出也要开浏览器，
            # 两边同时起 Chromium 抢同一个 user_data_dir 会直接崩（崩的还是后起的那个）
            if not _BROWSER_LOCK.acquire(blocking=False):
                return self._json({"ok": False,
                                   "error": "登录 / 退出登录 / 同步历史会话正在进行，等它结束再开始"}, 409)
            with _LOCK:
                if STATE["running"]:
                    _BROWSER_LOCK.release()
                    return self._json({"ok": False,
                                       "error": "已经有一个任务在跑（任务在服务端跑，刷新或重开页面就能接着看进度）"}, 409)
                STATE.update({"running": True, "started_at": time.time(), "logs": deque(maxlen=600),
                              "progress": {}, "result": None, "error": "", "params": p})
            try:
                _ensure_owner()
                _JOBS.put(lambda p=p: _worker(p))
            except Exception as e:  # noqa: BLE001
                # 活儿都没排上，锁和状态得还回去，否则页面会永远卡在「运行中」
                _BROWSER_LOCK.release()
                with _LOCK:
                    STATE["running"] = False
                return self._json({"ok": False, "error": f"启动失败：{e}"}, 500)
            return self._json({"ok": True})

        if path == "/api/login":
            if not _BROWSER_LOCK.acquire(blocking=False):
                return self._json({"ok": False,
                                   "error": "任务正在运行，或另一个登录操作还没结束"}, 409)
            with _LOCK:
                STATE["error"] = ""
                STATE["logs"].clear()   # 别让上次任务的日志和这次的登录过程混在一起
                _SESSION.update(phase="waiting", at=time.time(),
                                msg="浏览器已打开，请用闲鱼 App 扫码（已登录则会直接核验通过）")
            try:
                _ensure_owner()
                _JOBS.put(_login_worker)
            except Exception as e:  # noqa: BLE001
                _BROWSER_LOCK.release()
                with _LOCK:
                    _SESSION.update(phase="fail", msg=f"启动登录线程失败：{e}")
                return self._json({"ok": False, "error": f"启动登录线程失败：{e}"}, 500)
            return self._json({"ok": True, "msg": "浏览器已打开，请扫码"})

        if path == "/api/logout":
            if not _BROWSER_LOCK.acquire(blocking=False):
                return self._json({"ok": False,
                                   "error": "任务正在运行，先停止任务再退出登录"}, 409)
            with _LOCK:
                STATE["error"] = ""
                STATE["logs"].clear()
                _SESSION.update(phase="waiting", at=time.time(),
                                msg="正在清除登录态（要开一次浏览器才能把 cookie 写回 profile）")
            try:
                _ensure_owner()
                _JOBS.put(_logout_worker)
            except Exception as e:  # noqa: BLE001
                _BROWSER_LOCK.release()
                with _LOCK:
                    _SESSION.update(phase="fail", msg=f"启动退出线程失败：{e}")
                return self._json({"ok": False, "error": f"启动退出线程失败：{e}"}, 500)
            return self._json({"ok": True, "msg": "正在退出登录，大约 5 秒"})

        if path == "/api/sync":
            if not _BROWSER_LOCK.acquire(blocking=False):
                return self._json({"ok": False,
                                   "error": "任务正在运行，或另一个操作还没结束"}, 409)
            with _LOCK:
                STATE["error"] = ""
                STATE["logs"].clear()
                STATE["syncing"] = True
            try:
                _ensure_owner()
                _JOBS.put(_sync_worker)
            except Exception as e:  # noqa: BLE001
                _BROWSER_LOCK.release()
                with _LOCK:
                    STATE["syncing"] = False
                return self._json({"ok": False, "error": f"启动同步失败：{e}"}, 500)
            return self._json({"ok": True, "msg": "正在同步历史会话，约 15~45 秒"})

        if path == "/api/stop":
            if _STOP is not None:
                _STOP.stop()
                return self._json({"ok": True, "msg": "已请求停止，当前这条处理完就退出"})
            return self._json({"ok": False, "error": "当前没有任务"})

        return self._send(404, b"not found", "text/plain; charset=utf-8")


def main(port: int | None = None) -> int:
    """argv 里可能是 `web` 或 `web 8778`，所以只认同纯数字参数，
    不能直接取 sys.argv[1]（那是子命令名，int() 会炸）。"""
    from xianyu.console import disable_quickedit

    # 先把控制台的「快速编辑」关掉：一旦这个黑窗口被人框选了文字，
    # Windows 就停止消费输出，任何写 stdout 的线程会永久挂住——包括登录等待。
    disable_quickedit()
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
        # 让常驻线程把还开着的浏览器关掉（Ctrl+C 正常退出才会走到这里；
        # 直接杀进程的话 Chromium 会变成孤儿，手动关窗口即可）
        try:
            _JOBS.put(None)
            if _OWNER is not None:
                _OWNER.join(timeout=10)
        except Exception:
            pass
        # 浏览器已经关了，趁机把临时登录 profile 归档成 <unb>/profile
        try:
            from xianyu.config import load

            cfg = load(ROOT / "config.yaml")
            for u in cfg.accounts.finalize():
                print(f"  账号 profile 已归档：{cfg.accounts.rel(cfg.accounts.dir_for(u) / 'profile')}")
        except Exception:  # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
