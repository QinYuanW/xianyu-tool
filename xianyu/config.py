"""配置加载与校验。

所有可调参数都收敛到 config.yaml，代码里不写死关键词、价格区间、选择器。
这样页面改版时只改配置，不动逻辑。
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .accounts import Accounts

DEFAULTS: dict[str, Any] = {
    "keywords": [],
    # 多账号隔离：每个闲鱼账号一套 profile + 一套状态库。
    # 关掉就退回「所有账号共用 .state/profile 和 .state/xianyu.db」的老行为，
    # 只在你确定永远只用一个号时才建议关。
    "accounts": {
        "enabled": True,
        "dir": ".state/accounts",
    },
    "global": {
        "max_candidates_per_run": 30,
        "max_pages_per_keyword": 3,
        "max_per_seller": 1,
        # 搜索卡片里没有卖家任何标识，要拿到卖家名字/ID 必须打开商品详情页。
        # 关掉这个开关会退化成「卖家列全空 + max_per_seller 失效」的老行为。
        "enrich_seller": True,
        # 详情页之间的随机停顿（秒）。密集连开详情页是最容易触发风控的动作，
        # 参考 get_jobs 实测：7 分钟连刷 297 个详情页即被弹安全验证。
        "enrich_interval_sec": [1.5, 3.5],
        "region_allow": [],
        "region_deny": [],
    },
    "outreach": {
        "enabled": True,
        "max_chats_per_run": 10,
        "max_chats_per_day": 25,
        "min_interval_sec": 45,
        "max_interval_sec": 120,
        "cooldown_every_n": 5,
        "cooldown_seconds": 300,
        "require_manual_confirm": True,
        # 关掉人工确认（全自动发送）时必须显式置 true。
        # 一个开关走不到「无人值守群发」是刻意的：这个 bool 的作用是让人
        # 在配置文件里写下第二句话，而不是随手把一个 true 改成 false。
        "auto_send_ack": False,
        "message_template": "你好，看到你在出「{title}」，{price} 这个价格还在吗？方便的话回我一下，谢谢～",
        "signature": "",
    },
    # 全自动模式（auto 子命令 / 前端页面）专用
    "auto": {
        "max_send": 10,          # 单次最多发出几条
        # 0 = 自动：按 max_send 推（扫描量 ≈ 发送数 ×5，页数 ≈ 每页 30 个）
        "max_scan": 0,
        "max_pages": 0,
        "min_interval_sec": 20,  # 两条之间的随机停留
        "max_interval_sec": 45,
        # 标题相关性闸门：smart=只给标题沾边的卖家发；off=列表里有什么发什么。
        # 闲鱼搜索会混进同类目但完全无关的商品（搜"数字人接口"出"三国全面战争"）。
        "title_match": "smart",
        # 去重口径：all=历史+本次都查（默认）｜run=只查本次（历史聊过的也会再发）
        # ｜off=都不查（同卖家多个商品各发一次）。控制台可临时改。
        "dedupe": "all",
        # 前端表单的默认值。实际运行时以前端提交的为准。
        "filters": {
            "sort": "综合",
            "time": "最新",
            "order": "",
            "price": [None, None],
            "checks": [],
            "region": "",
        },
    },
    "browser": {
        "headless": False,
        "user_data_dir": ".state/profile",
        # 留空 = 自己启动浏览器；填 http://127.0.0.1:9222 = 接管一个已开的 Chrome
        "cdp_url": "",
        "slow_mo_ms": 80,
        "navigation_timeout_ms": 30000,
        "login_check_url": "https://www.goofish.com/im",
        "login_wait_sec": 180,
        "search_url_template": "https://www.goofish.com/search?q={q}&page={page}",
        "selectors": {
            "result_card": "a[href*='item']",
            "title": "[class*='title']",
            "price": "[class*='price']",
            "seller": "[class*='seller'], [class*='user']",
            # 详情页的卖家昵称容器（2026-10 实测 class 为 item-user-info-nick--xxxx）
            "seller_nick": "[class*='item-user-info-nick'], [class*='user-info-nick']",
            # 详情页指向卖家主页的锚点，userId 查询参数就是卖家唯一 ID
            "seller_link": "a[href*='userId=']",
            "want": "[class*='want']",
            "chat_entry": "text=聊一聊",
            "chat_editor": "textarea, [contenteditable='true']",
            "login_marker": "[class*='avatar'], [class*='user-info']",
        },
    },
    "output": {"dir": "out", "log_dir": "logs", "formats": ["csv", "html"]},
}


def _deep_merge(base: dict, override: dict) -> dict:
    """递归合并，list 直接覆盖（关键词列表不做合并，避免误继承）。"""
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


@dataclass
class KeywordSpec:
    """单个关键词的检索 + 筛选约束。"""

    name: str
    max_items: int = 20
    price_min: float = 0.0
    price_max: float = 999999.0
    must_include: list[str] = field(default_factory=list)
    must_exclude: list[str] = field(default_factory=list)
    region_allow: list[str] = field(default_factory=list)

    @classmethod
    def from_raw(cls, raw: Any) -> "KeywordSpec":
        if isinstance(raw, str):
            return cls(name=raw)
        if not isinstance(raw, dict) or not raw.get("name"):
            raise ValueError(f"keywords 条目格式不合法: {raw!r}")
        return cls(
            name=str(raw["name"]).strip(),
            max_items=int(raw.get("max_items", 20)),
            price_min=float(raw.get("price_min", 0) or 0),
            price_max=float(raw.get("price_max", 999999) or 999999),
            must_include=[s for s in raw.get("must_include", []) if s],
            must_exclude=[s for s in raw.get("must_exclude", []) if s],
            region_allow=[s for s in raw.get("region_allow", []) if s],
        )


class Config:
    def __init__(self, raw: dict, base_dir: Path):
        self.raw = raw
        self.base_dir = base_dir
        self.keywords = [KeywordSpec.from_raw(k) for k in raw["keywords"]]
        self.glob = raw["global"]
        self.outreach = raw["outreach"]
        self.auto = raw.get("auto") or {}
        self.browser = raw["browser"]
        self.output = raw["output"]
        # 账号台账。db_path / user_data_dir 都从它派生，所以登录核验拿到 unb、
        # 调用 accounts.register() 之后，同一次运行里后面的代码自然就用上新账号的库了。
        self.accounts = Accounts(base_dir, raw.get("accounts") or {})

    # ---- 派生路径 ----
    @property
    def user_data_dir(self) -> Path:
        return self.accounts.resolve().profile

    @property
    def out_dir(self) -> Path:
        p = (self.base_dir / self.output["dir"]).resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def log_dir(self) -> Path:
        p = (self.base_dir / self.output["log_dir"]).resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def db_path(self) -> Path:
        p = self.accounts.resolve().db
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def search_url(self, keyword: str, page: int) -> str:
        from urllib.parse import quote

        tpl = self.browser["search_url_template"]
        return tpl.format(q=quote(keyword), page=page)

    def validate(self) -> None:
        # auto 模式的关键词由命令行/前端传入，config 里可以留空；
        # collect/run 仍然要求有（那条检查在 main.do_collect 里）。
        if not self.keywords and self.outreach.get("require_manual_confirm"):
            raise ValueError("配置里没有任何 keywords，至少给一个搜索词")
        if not self.outreach["require_manual_confirm"]:
            # 这把锁只管 run 子命令（填完话术停下等人敲回车）。
            # 全自动发送走 auto 子命令，授权在 outreach.auto_send_ack，两件事分开。
            raise ValueError(
                "outreach.require_manual_confirm 是 run 子命令的人工闸门，必须为 true。\n"
                "要无人值守发送请用 auto 子命令，并把 outreach.auto_send_ack 设为 true。"
            )
        for k in self.keywords:
            if k.price_min > k.price_max:
                raise ValueError(f"关键词「{k.name}」price_min > price_max")
            if k.max_items <= 0:
                raise ValueError(f"关键词「{k.name}」max_items 必须 > 0")
        if "{q}" not in self.browser["search_url_template"]:
            raise ValueError("search_url_template 必须包含 {q} 占位符")


def load(path: str | Path) -> Config:
    p = Path(path).resolve()
    if not p.exists():
        raise FileNotFoundError(f"配置文件不存在: {p}")
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    auto_raw = raw.get("auto") or {}
    # 旧键兜底：以前是布尔开关 auto.dedupe_seller，现在换成三档 auto.dedupe。
    # 老配置文件不该因为升级就悄悄变成默认值——true→all、false→off 照原意搬过来。
    if "dedupe" not in auto_raw and "dedupe_seller" in auto_raw:
        raw.setdefault("auto", {})["dedupe"] = (
            "all" if auto_raw["dedupe_seller"] else "off")
    merged = _deep_merge(DEFAULTS, raw)
    cfg = Config(merged, p.parent)
    cfg.validate()
    return cfg
