"""验证「退出登录」到底清了什么。

用临时 profile + 假 cookie，绝不碰 .state/profile —— 那里是真登录态，
验证脚本把真 profile 清了，用户就得重新扫码。

两个用例：
  1. 正常路径：只清身份 cookie，cna / _m_h5_tk / tfstk 这些设备指纹必须留着，
     无关域（example.com）也必须留着。
  2. 兜底路径：模拟「名单漏了，unb 清不掉」——这时应该退化成按域全清，
     把 .goofish.com 下的东西（含指纹）一起清掉，但依然不碰无关域。

跑法：python tools/probe_logout.py
"""
from __future__ import annotations

import logging
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from playwright.sync_api import sync_playwright          # noqa: E402

from xianyu.browser import Session                      # noqa: E402

logging.basicConfig(level=logging.INFO, format="  %(message)s")
log = logging.getLogger("probe")

SEED = [
    # (name, value, domain)
    ("unb",        "2217000000123", ".goofish.com"),
    ("cookie2",    "a1b2c3d4",      ".goofish.com"),
    ("sgcookie",   "s" * 122,       ".goofish.com"),
    ("_tb_token_", "tok",           ".goofish.com"),
    ("cna",        "fingerprint",   ".goofish.com"),
    ("_m_h5_tk",   "h5tk",          ".goofish.com"),
    ("tfstk",      "tfstack",       ".goofish.com"),
    ("uid",        "1",             ".example.com"),
    # havana 一族：静默续登的元凶，必须整族清掉（走前缀匹配）
    ("havana_lgc2_77", "hv" + "t" * 200, ".goofish.com"),
    ("havana_lgc_exp", "hvx",            ".goofish.com"),
    ("_hvn_lgc_",      "accname",        ".goofish.com"),
    ("last_cc",        "cn",             "passport.goofish.com"),
]
IDENTITY = {"unb", "cookie2", "sgcookie", "_tb_token_",
            "havana_lgc2_77", "havana_lgc_exp", "_hvn_lgc_", "last_cc"}
FINGERPRINT = {"cna", "_m_h5_tk", "tfstk"}
OTHER = {"uid"}


def _stub(ctx, force_logged_in: bool | None = None):
    """只借 Session 的几个方法，不走 start()——那会去开真 profile。"""
    from types import MethodType
    s = SimpleNamespace(ctx=ctx, log=log,
                        LOGIN_COOKIE=Session.LOGIN_COOKIE,
                        AUTH_COOKIES=Session.AUTH_COOKIES,
                        AUTH_COOKIE_PREFIXES=Session.AUTH_COOKIE_PREFIXES)
    s._is_auth_cookie = MethodType(Session._is_auth_cookie, s)
    if force_logged_in is None:
        s.has_login_cookie = lambda: bool(Session.cookie_value(s, Session.LOGIN_COOKIE))
    else:
        s.has_login_cookie = lambda: force_logged_in
    return s


def _run(pw, force_logged_in: bool | None, title: str):
    tmp = Path(tempfile.mkdtemp(prefix="xy-logout-"))
    ctx = pw.chromium.launch_persistent_context(str(tmp), headless=True)
    try:
        ctx.add_cookies([{"name": n, "value": v, "domain": d, "path": "/"}
                         for n, v, d in SEED])
        before = {c["name"] for c in ctx.cookies()}
        print(f"\n[{title}] 种下 {len(before)} 条：{sorted(before)}")

        n, wiped = Session.clear_login_cookies(_stub(ctx, force_logged_in))
        after = {c["name"] for c in ctx.cookies()}
        print(f"[{title}] 返回值：清掉 {n} 条，兜底={wiped}")
        print(f"[{title}] 残留：{sorted(after)}")
        return n, wiped, before, after
    finally:
        try:
            ctx.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    fails: list[str] = []
    with sync_playwright() as pw:
        # ---- 用例 1：名单能清干净，指纹必须活着 ----
        n, wiped, before, after = _run(pw, None, "正常")
        if before - after != IDENTITY:
            fails.append(f"正常：应清 {sorted(IDENTITY)}，实际清了 {sorted(before - after)}")
        if FINGERPRINT & after != FINGERPRINT:
            fails.append(f"正常：设备指纹被误清 {sorted(FINGERPRINT - after)}")
        if OTHER & after != OTHER:
            fails.append("正常：无关域的 cookie 被误清")
        if wiped:
            fails.append("正常：不该走兜底")

        # ---- 用例 2：unb 清不掉时，按域全清 ----
        n, wiped, before, after = _run(pw, True, "兜底")
        if not wiped:
            fails.append("兜底：has_login_cookie 恒真却没触发按域全清")
        if "unb" in after or "cna" in after:
            fails.append(f"兜底：goofish 域没清干净，残留 {sorted(after)}")
        if OTHER & after != OTHER:
            fails.append("兜底：无关域的 cookie 被误清")

    print("\n" + "=" * 52)
    if fails:
        for f in fails:
            print(f" ✗ {f}")
        print("=" * 52)
        return 1
    print(" ✓ 正常路径只清身份 cookie，指纹与无关域都保住了")
    print(" ✓ 兜底路径能按域清干净，且不跨域误伤")
    print("=" * 52)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
