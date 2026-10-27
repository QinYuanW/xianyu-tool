"""多账号隔离：每个闲鱼账号一套 Chromium profile + 一套状态库。

为什么必须分账号
----------------
`xianyu.db` 里 `sellers.contact_cnt` 是「这个卖家已经打过招呼」的唯一依据。
不分账号会出两种错，方向相反但都伤人：

  · A 号聊过的人，在 B 号被当成已触达直接跳过 —— 该发的没发；
  · sync-im 把 B 号的会话写进同一张表 —— A 号的基线被污染，事后也拆不开。

profile 同理：换号时如果还开老 profile，页面会拿着上一个号的 cookie
静默续登（就是之前修过的 havana 票据那个问题），等于换号没换成。

目录布局
--------
    .state/
      current_account        当前账号 unb（一行文本）；没有 = 还没认领过
      profile                老版本单 profile，首个账号原地收养，不搬动
      xianyu.db              老版本单库，注册首个账号时复制一份进账号目录
      accounts.json          账号台账 {active, accounts:{unb:{profile,db,...}}}
      accounts/
        <unb>/profile        该账号独占的 Chromium profile
        <unb>/xianyu.db      该账号独占的去重/统计库
        _login/profile       登录一个未知账号时用的临时 profile

三条关键规则
------------
1. 认领发生在「拿到 unb 之后」。启动时不知道是谁，所以默认沿用老 profile / 老库，
   等登录核验拿到 unb 再 register()，那一刻起 cfg.db_path 才切到账号目录。
2. 登录用哪个 profile 由 begin_login() 决定，判据是「这个 profile 里还有没有
   unb cookie」：有 → 直接用它核验（还能顺便判断是不是同一个号）；
   没有 → 说明之前退出过，必须开一个干净目录，否则新号的 cookie 会写进
   上一个号的 profile，下次切回来就变成静默登进了别人的号。
3. Chromium 占着 profile 时不能改名（Windows 会拒绝），所以临时目录先记进台账，
   等浏览器关掉（退出登录 / 关服务）再由 finalize() 改成 <unb>/profile。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

LOGIN_DIR = "_login"
LEGACY_PROFILE = "profile"
LEGACY_DB = "xianyu.db"
DB_NAME = "xianyu.db"


# ---------------------------------------------------------------- 小工具
def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def mask(unb: str | None) -> str:
    """日志里用的半遮蔽账号：2217…0377。"""
    s = str(unb or "")
    if not s:
        return "(未知)"
    if len(s) <= 8:
        return s
    return f"{s[:4]}…{s[-4:]}"


def tail(unb: str | None) -> str:
    """页面上显示的后六位。"""
    return str(unb or "")[-6:]


def _safe(name: str) -> str:
    """文件夹名只留数字字母下划线，防止 unb 里混进路径分隔符。"""
    return re.sub(r"[^0-9A-Za-z_-]", "_", str(name)) or "unknown"


def cookie_db_path(profile_dir: Path | str | None) -> Path | None:
    """profile 里的 Cookies 库。Chrome 120+ 放在 Default/Network/ 下。"""
    if not profile_dir:
        return None
    for rel in ("Default/Network/Cookies", "Default/Cookies"):
        p = Path(profile_dir) / rel
        if p.exists():
            return p
    return None


def profile_has_login(profile_dir: Path | str | None) -> bool | None:
    """这个 profile 里还有没有闲鱼登录 cookie。

    True/False 是确定的；None 表示库被占着读不出来（浏览器正在跑），
    调用方应把它当「可能有」处理，别据此清空任何东西。
    """
    db = cookie_db_path(profile_dir)
    if db is None:
        return False
    try:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro&immutable=1",
                              uri=True, timeout=1.0)
        try:
            row = con.execute(
                "select 1 from cookies where name='unb' and host_key like '%goofish%' limit 1"
            ).fetchone()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return None
    return bool(row)


# ---------------------------------------------------------------- 数据结构
@dataclass
class Paths:
    """一次解析出来的「用哪个 profile、写哪个库」。"""

    profile: Path
    db: Path
    unb: str | None = None
    bootstrap: bool = False      # 用的还是升级前的老 profile


@dataclass
class LoginPlan:
    """这次登录该开哪个 profile。

    mode:
      owned  —— 活跃账号自己的 profile，登录只是为了核验，正常不会换人
      legacy —— 升级前的老 profile，还没有账号认领过它
      fresh  —— 临时目录，给「未知账号」扫码用，成功后再改名成账号目录
    """

    profile: Path
    mode: str
    account: str | None = None


# ---------------------------------------------------------------- 主体
class Accounts:
    def __init__(self, base_dir: Path, opts: dict | None = None):
        o = opts or {}
        self.enabled = bool(o.get("enabled", True))
        self.base_dir = Path(base_dir)
        self.state = self.base_dir / ".state"
        sub = str(o.get("dir") or ".state/accounts")
        self.root = (self.base_dir / sub).resolve()
        self.last_note = ""          # register() 的附带说明，给调用方打日志用
        self._plan: LoginPlan | None = None
        self._lock = threading.Lock()
        self._meta: dict | None = None
        self._meta_mtime = 0.0

    # ---- 路径 ----
    @property
    def legacy_profile(self) -> Path:
        return (self.state / LEGACY_PROFILE).resolve()

    @property
    def legacy_db(self) -> Path:
        return self.state / LEGACY_DB

    @property
    def meta_path(self) -> Path:
        return self.state / "accounts.json"

    def dir_for(self, unb: str) -> Path:
        return self.root / _safe(unb)

    def rel(self, p: Path | str | None) -> str:
        """显示用短路径：尽量相对项目根，读起来比 C:\\Users\\... 清爽。"""
        if not p:
            return "-"
        try:
            return Path(p).resolve().relative_to(self.base_dir).as_posix()
        except Exception:  # noqa: BLE001
            return str(p)

    # ---- 台账读写 ----
    def _load(self) -> dict:
        with self._lock:
            try:
                m = self.meta_path.stat().st_mtime
            except OSError:
                m = 0.0
            if self._meta is not None and m == self._meta_mtime:
                return self._meta
            d: dict = {"active": None, "accounts": {}}
            if self.meta_path.exists():
                try:
                    raw = json.loads(self.meta_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        d["active"] = raw.get("active") or None
                        acc = raw.get("accounts")
                        d["accounts"] = acc if isinstance(acc, dict) else {}
                except Exception:  # noqa: BLE001  台账坏了不该让整个工具起不来
                    d = {"active": None, "accounts": {}}
            self._meta, self._meta_mtime = d, m
            return d

    def _save(self, d: dict) -> None:
        with self._lock:
            self.state.mkdir(parents=True, exist_ok=True)
            tmp = self.meta_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.meta_path)
            self._meta = d
            try:
                self._meta_mtime = self.meta_path.stat().st_mtime
            except OSError:
                self._meta_mtime = 0.0

    def active(self) -> str | None:
        if not self.enabled:
            return None
        a = self._load().get("active")
        return str(a) if a else None

    def records(self) -> dict:
        return dict(self._load()["accounts"])

    @property
    def plan(self) -> LoginPlan | None:
        """本次登录用的 profile 计划（begin_login 之后才有）。"""
        return self._plan

    # ---- 解析 ----
    def paths(self, unb: str) -> Paths:
        rec = self._load()["accounts"].get(unb) or {}
        prof = Path(rec["profile"]) if rec.get("profile") else self.dir_for(unb) / "profile"
        db = Path(rec["db"]) if rec.get("db") else self.dir_for(unb) / DB_NAME
        return Paths(prof, db, unb)

    def _fallback(self) -> Paths:
        """还没有账号归属时用什么。

        升级上来的老用户：profile 和库都在 .state/ 根下，继续用，
        等第一次登录核验拿到 unb 再认领，绝不能一上来就开个空目录让人重新扫码。
        """
        prof = self.legacy_profile if self.legacy_profile.exists() \
            else self.root / LOGIN_DIR / "profile"
        db = self.legacy_db if self.legacy_db.exists() \
            else self.root / "_unknown" / DB_NAME
        return Paths(prof, db, None, bootstrap=True)

    def resolve(self) -> Paths:
        """当前该用哪个 profile / 哪个库。每次访问都重新算，账号一切换立刻生效。"""
        if not self.enabled:
            return Paths(self.legacy_profile, self.legacy_db, None)
        if self._plan is not None:
            base = self.paths(self._plan.account) if self._plan.account else self._fallback()
            return Paths(self._plan.profile, base.db, self._plan.account)
        a = self.active()
        if a:
            return self.paths(a)
        return self._fallback()

    # ---- 登录 ----
    def begin_login(self) -> LoginPlan:
        """决定这次登录开哪个 profile，并让 resolve() 在登录期间跟着它走。"""
        if not self.enabled:
            self._plan = LoginPlan(self.legacy_profile, "legacy")
            return self._plan

        a = self.active()
        if a:
            owned = self.paths(a)
            if profile_has_login(owned.profile) is not False:
                # 还有 cookie：直接开它核验。是同一个号就 3 秒通过；
                # 万一是别的号（会话过期后手动登了别人），register() 会发现并拒绝。
                self._plan = LoginPlan(owned.profile, "owned", a)
                return self._plan
            # cookie 已经清干净了（点过退出）：它的 profile 不能再给下一个号用

        if not a and profile_has_login(self.legacy_profile) is not False:
            self._plan = LoginPlan(self.legacy_profile, "legacy")
            return self._plan

        self._plan = LoginPlan(self._fresh_profile(), "fresh")
        return self._plan

    def _fresh_profile(self) -> Path:
        """给未知账号准备一个干净 profile。

        上一次登录中途放弃留下的目录要清掉——里面可能还带着某个号的 cookie，
        不清的话新号一开就被静默续登成上一个人。
        """
        tmp = self.root / LOGIN_DIR / "profile"
        parent = tmp.parent
        if self._referenced(tmp):
            # 台账里还有账号指着它（比如上次改名失败），那就换一个，别动别人的
            parent = self.root / f"{LOGIN_DIR}-{time.strftime('%Y%m%d%H%M%S')}"
            tmp = parent / "profile"
        elif parent.exists():
            shutil.rmtree(parent, ignore_errors=True)
        parent.mkdir(parents=True, exist_ok=True)
        return tmp

    def _referenced(self, profile: Path) -> bool:
        try:
            me = profile.resolve()
        except Exception:  # noqa: BLE001
            me = profile
        for rec in self._load()["accounts"].values():
            try:
                if Path(rec.get("profile") or "").resolve() == me:
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def register(self, unb: str, profile_used: Path | str | None = None) -> Paths:
        """登录核验成功后调用：把这个 unb 记为活跃账号，并落地它的 profile / 库。"""
        unb = str(unb or "").strip()
        if not unb:
            raise ValueError("账号 ID 为空，无法建立账号目录")
        if not self.enabled:
            self._plan = None
            return Paths(self.legacy_profile, self.legacy_db, None)

        plan = self._plan
        if plan is None:
            prof = Path(profile_used) if profile_used else self.paths(unb).profile
            plan = LoginPlan(prof, "owned", unb)

        d = self._load()
        recs = d["accounts"]
        rec = dict(recs.get(unb) or {})
        adir = self.dir_for(unb)
        adir.mkdir(parents=True, exist_ok=True)

        prof = Path(plan.profile)
        is_legacy = self._same(prof, self.legacy_profile)

        # ---- 库 ----
        db = Path(rec["db"]) if rec.get("db") else adir / DB_NAME
        seeded = ""
        if not db.exists():
            first = not recs
            # 老库只在两种情况下「继承」给这个账号：正在收养老 profile，
            # 或者这是台账里的第一个账号（升级上来的就是本人）。
            if (is_legacy or plan.mode == "legacy" or first) and self.legacy_db.exists() \
                    and not self._same(self.legacy_db, db):
                if self._copy_db(self.legacy_db, db):
                    seeded = f"（已从老库复制历史：{self.rel(self.legacy_db)}）"
                else:
                    # 复制失败就把老库接着用：宁可暂时不隔离，也不能让已聊过的人
                    # 全部变成「没聊过」再被打扰一遍。
                    db = self.legacy_db
                    seeded = "（老库复制失败，暂用老库，数据没丢但暂未隔离）"

        rec.update({
            "unb": unb,
            "profile": str(prof),
            "db": str(db),
            "created": rec.get("created") or _now(),
            "last_login": _now(),
        })
        recs[unb] = rec
        d["active"] = unb
        self._save(d)
        self.last_note = seeded
        self._plan = None
        return Paths(prof, db, unb)

    def adopt(self, unb: str) -> Paths:
        """只改归属不建目录：给 stats / unmark 这类不开浏览器的命令用。"""
        return self.register(unb)

    # ---- 收尾 ----
    def finalize(self) -> list[str]:
        """浏览器关掉之后调用：把临时登录 profile 改成 <unb>/profile。

        改名失败不算错（可能还有别的 Chromium 占着），台账里记的还是临时路径，
        下次登录/任务照样能用，下次关服务再试一次。
        """
        if not self.enabled:
            return []
        d = self._load()
        moved: list[str] = []
        for unb, rec in list(d["accounts"].items()):
            prof = Path(rec.get("profile") or "")
            target = self.dir_for(unb) / "profile"
            if not rec.get("profile") or self._same(prof, target) or not prof.exists():
                continue
            if not (prof.parent.name == LOGIN_DIR
                    or prof.parent.name.startswith(LOGIN_DIR + "-")):
                continue          # 老 profile 原地收养，不搬
            try:
                if target.exists():
                    old = self.dir_for(unb) / "profile.old"
                    if old.exists():
                        shutil.rmtree(old, ignore_errors=True)
                    target.rename(old)
                prof.rename(target)
            except Exception:  # noqa: BLE001
                continue
            rec["profile"] = str(target)
            moved.append(unb)
            try:
                parent = prof.parent
                if not any(parent.iterdir()):
                    parent.rmdir()
            except Exception:  # noqa: BLE001
                pass
        if moved:
            self._save(d)
        return moved

    def end_login(self) -> None:
        """放弃这次登录（超时/失败），把 resolve() 还原成按台账算。"""
        self._plan = None

    # ---- 展示 ----
    def summary(self) -> dict:
        p = self.resolve()
        a = self.active()
        recs = self.records()
        return {
            "enabled": self.enabled,
            "active": a or "",
            "active_tail": tail(a) if a else "",
            "account_count": len(recs),
            "db": self.rel(p.db),
            "profile": self.rel(p.profile),
            "bootstrap": bool(p.bootstrap),
            "owned": bool(a),          # 库是不是已经属于某个账号
        }

    def label(self) -> str:
        s = self.summary()
        if not s["enabled"]:
            return "单账号模式（accounts.enabled=false）"
        if s["active"]:
            return f"账号 {mask(s['active'])}（尾号 {s['active_tail']}）→ {s['db']}"
        return f"尚未绑定账号，暂用 {s['db']}"

    # ---- 内部 ----
    @staticmethod
    def _same(a: Path | str | None, b: Path | str | None) -> bool:
        try:
            return Path(a).resolve() == Path(b).resolve()
        except Exception:  # noqa: BLE001
            return str(a) == str(b)

    @staticmethod
    def _copy_db(src: Path, dst: Path) -> bool:
        """用 sqlite 的 backup API 复制，WAL 模式下也不会拿到半截数据。"""
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                dst.unlink()
            s = sqlite3.connect(f"file:{Path(src).as_posix()}?mode=ro", uri=True, timeout=5)
            try:
                t = sqlite3.connect(str(dst))
                try:
                    s.backup(t)
                finally:
                    t.close()
            finally:
                s.close()
            return True
        except Exception:  # noqa: BLE001
            return False
