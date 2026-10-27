"""多账号隔离的离线回归：不碰真 profile、不联网、不开浏览器。

跑法：  .venv\\Scripts\\python.exe tools\\probe_accounts.py

覆盖的路径：
  1. 升级前的老状态（.state/profile + .state/xianyu.db，没有台账）
     → 还能继续用，不能一上来就让人重新扫码
  2. 第一次登录认领：老库复制进账号目录，老 profile 原地收养（不搬）
  3. 同一个号再核验：直接复用它的 profile，不新建目录
  4. 退出登录后再登录「另一个号」：必须换干净的临时 profile，
     不能在 A 的 profile 里写 B 的 cookie
  5. 临时 profile 在浏览器关闭后被归档成 accounts/<unb>/profile
  6. 第二个账号的库是空的，不会继承 A 的 49 个已聊过
  7. accounts.enabled=false 退回单账号老路径
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from xianyu.accounts import Accounts, profile_has_login  # noqa: E402

PASS, FAIL = [], []


def check(name: str, cond: bool, extra: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"  {'✓' if cond else '✗'} {name}{('  ← ' + extra) if extra and not cond else ''}")


def make_cookie_db(profile: Path, unb: str | None) -> None:
    """造一个最小可读的 Cookies 库，只留探测用的 cookies 表。"""
    d = profile / "Default" / "Network"
    d.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(d / "Cookies"))
    con.execute("create table cookies(host_key text, name text, value text)")
    if unb:
        con.execute("insert into cookies values('.goofish.com','unb',?)", (unb,))
    con.commit()
    con.close()


def make_db(path: Path, sellers: int = 3) -> None:
    from xianyu.store import Store
    st = Store(path)
    for i in range(sellers):
        st.conn.execute(
            "insert into sellers(seller_key, seller_name, contact_cnt, last_contact)"
            " values(?,?,1,'2026-10-01T00:00:00')", (f"old{i}", f"老卖家{i}"))
    st.conn.commit()
    st.close()


def count_contacted(path: Path) -> int:
    if not path.exists():
        return -1
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        return con.execute("select count(*) from sellers where contact_cnt>0").fetchone()[0]
    finally:
        con.close()


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="xianyu-acct-"))
    print(f"沙箱目录：{tmp}\n")
    try:
        state = tmp / ".state"
        legacy_profile = state / "profile"
        legacy_db = state / "xianyu.db"
        make_cookie_db(legacy_profile, "2217000000123")
        make_db(legacy_db, 3)

        acc = Accounts(tmp)
        print("1) 升级前的老状态")
        p = acc.resolve()
        check("能用老 profile", p.profile == legacy_profile.resolve(), str(p.profile))
        check("能用老库", p.db == legacy_db, str(p.db))
        check("标记为待认领", p.bootstrap)
        plan = acc.begin_login()
        check("登录沿用老 profile", plan.mode == "legacy" and plan.profile == legacy_profile)

        print("\n2) 第一次登录认领 2217000000123")
        paths = acc.register("2217000000123")
        check("指针已写入", acc.active() == "2217000000123")
        check("库落在账号目录", paths.db == acc.dir_for("2217000000123") / "xianyu.db", str(paths.db))
        check("老库历史被复制过来", count_contacted(paths.db) == 3, str(count_contacted(paths.db)))
        check("老库原样保留", count_contacted(legacy_db) == 3)
        check("老 profile 原地收养（不搬）", paths.profile == legacy_profile.resolve(), str(paths.profile))
        check("resolve 跟着走", acc.resolve().db == paths.db and acc.resolve().profile == paths.profile)

        print("\n3) 同一个号再核验")
        plan = acc.begin_login()
        check("走 owned 模式", plan.mode == "owned" and plan.account == "2217000000123")
        check("复用同一个 profile", plan.profile == paths.profile)

        print("\n4) 退出后再登录另一个号")
        # 退出登录 = 身份 cookie 被清掉
        con = sqlite3.connect(str(legacy_profile / "Default/Network/Cookies"))
        con.execute("delete from cookies")
        con.commit()
        con.close()
        check("老 profile 已认不出登录态", profile_has_login(legacy_profile) is False)
        plan = acc.begin_login()
        check("换成了干净临时 profile", plan.mode == "fresh", plan.mode)
        check("临时目录在 accounts/_login 下",
              plan.profile.parent.name == "_login", str(plan.profile))
        check("不是 A 的 profile", plan.profile != paths.profile)
        check("resolve 在登录期间跟随临时 profile", acc.resolve().profile == plan.profile)

        print("\n5) B 登录成功 + 归档")
        paths_b = acc.register("2218000000456")
        check("指针切到 B", acc.active() == "2218000000456")
        check("B 的库是空的，没继承 A 的已聊过",
              count_contacted(paths_b.db) in (-1, 0), str(count_contacted(paths_b.db)))
        check("A 的库没被动过", count_contacted(paths.db) == 3)
        make_cookie_db(paths_b.profile, "2218000000456")   # 模拟扫码后写入 cookie
        moved = acc.finalize()
        target_b = acc.dir_for("2218000000456") / "profile"
        check("finalize 归了档", moved == ["2218000000456"], str(moved))
        check("目录名变成账号 unb", target_b.exists() and (target_b / "Default/Network/Cookies").exists())
        check("台账已指向正式目录", acc.paths("2218000000456").profile == target_b, str(acc.paths("2218000000456").profile))
        check("临时目录已清理", not (acc.root / "_login").exists() or
              not any((acc.root / "_login").iterdir()))
        check("B 的登录态读得到", profile_has_login(target_b) is True)

        print("\n6) 再切回 A：A 的库和数据还在")
        check("A 的记录还在", count_contacted(acc.paths("2217000000123").db) == 3)
        check("A 的 profile 还是老目录", acc.paths("2217000000123").profile == legacy_profile.resolve())

        print("\n7) 关掉隔离开关")
        off = Accounts(tmp, {"enabled": False})
        q = off.resolve()
        check("退回老 profile", q.profile == legacy_profile.resolve())
        check("退回老库", q.db == legacy_db)

        print("\n8) 台账损坏时不该让工具起不来")
        (state / "accounts.json").write_text("{坏掉的 json", encoding="utf-8")
        broken = Accounts(tmp)
        try:
            q = broken.resolve()
            check("坏台账自动降级成空台账", q.db == legacy_db, str(q.db))
        except Exception as e:  # noqa: BLE001
            check("坏台账自动降级成空台账", False, f"{type(e).__name__}: {e}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n{'=' * 52}\n 通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
    if FAIL:
        for f in FAIL:
            print(f"   ✗ {f}")
        return 1
    print(" 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
