"""全自动流水线：搜索 → 应用前端筛选 → 边滚边处理 → 按卖家查重 → 直接发送。

与 `collect` + `run` 的区别（这是用户明确要的另一种模式）：
  collect : 先过全套本地规则（价格/必含/排除/地区），只对通过的翻详情页，不发送
  run     : 在 collect 的结果上，逐条填话术，停下等人敲回车才算发送
  auto    : 不预先筛商品。搜索结果边滚边处理，判定是「这个卖家聊过没有」，
            没聊过就发，发完立刻记库。筛选交给闲鱼自己的筛选控件（uifilter）。

流式（边滚边处理）而不是先爬整页：
  列表页留在标签页 A 不动，逐条处理在标签页 B 进行。人能看到列表停在哪、
  另一个标签页在一条条点进去。先爬整页的问题不只是慢——整页数组一旦落地，
  处理到第 20 条时那条商品可能已经下架/改价，而我们拿的是十几分钟前的快照。
  代价是拿不到总数，进度只能显示「已看 N 条」。

去重口径（task.dedupe）：
  all ：同一个卖家只打扰一次，命中历史会话就跳过（默认）
  run ：只查本次。历史聊过的不算跳过理由，但同一轮里同一个卖家/商品只发一次。
        「换了个话术，想把老客户也再问一遍」用这个——它不会让同一批人
        在一轮里被连打两遍，也不会因为「以前发过」而一条都发不出去。
  off ：历史、本次都不查。只按商品走，同一个卖家的多个商品会分别打招呼。
        注意 off 与 run 的差别很小，真正常用的是 run；留着 off 是为了
        「验证同一卖家的多个商品能不能都发出去」这种排查场景。

商品级 always 去重：无论上面哪一档，同一件商品在同一轮里只处理一次
（翻页重叠时会被 seen_items 拦下）。这是纯粹的重复劳动，不属于策略选择。

安全边界（不是技术限制，是刻意保留）：
  - 单次/当日配额照旧生效，默认只发几条
  - 每条之间随机长间隔，遇到风控立刻整体停止，不重试
  - 卖家查重以 userId 为键，昵称只用于展示
  - 已发送必须通过「输入框清空 + 消息区出现原文」双校验，校验不过就记失败，不猜
"""
from __future__ import annotations

import logging
import random
import re
import time
from dataclasses import dataclass, field
from typing import Callable

from . import message
from .browser import BlockedError, Session
from .config import Config
from .logger import ev
from .ratelimit import Pacer
from .store import Store


_DEDUPE_ALIASES = {
    "all": "all", "both": "all", "history": "all", "on": "all", "true": "all", "yes": "all",
    "run": "run", "session": "run", "current": "run", "once": "run", "batch": "run",
    "off": "off", "none": "off", "false": "off", "no": "off", "disable": "off",
}

# 打印用的人话。日志/CLI 都从这里取，避免两处文案各说各的。
DEDUPE_LABEL = {
    "all": "开（历史 + 本次都查）",
    "run": "只查本次（历史聊过的也会再发）",
    "off": "关（同一个卖家可重复打扰）",
}


def _norm_dedupe(v) -> str:
    """把各种写法收敛成 all / run / off。

    兼容旧配置里的布尔值 `dedupe_seller: true|false`：true=all，false=off。
    认不出来的值一律退回 all——宁可少发，也不该在用户没明确要求时重复骚扰。
    """
    if isinstance(v, bool):
        return "all" if v else "off"
    s = str(v or "all").strip().lower()
    return _DEDUPE_ALIASES.get(s, "all")


@dataclass
class Task:
    """一次自动运行的全部参数，由前端表单或 CLI 参数构造。"""

    keyword: str
    filters: dict = field(default_factory=dict)
    max_send: int = 10          # 本次最多发出几条
    # 下面两个是「看多少」的保护，0 = 自动按 max_send 推算。
    # 人只需要回答「我想发几条」，「要看多少个才够」是程序该算的事：
    # 列表里总有一堆会被跳过的（聊过的、标题不相关的），按发送数给余量更准。
    max_scan: int = 0           # 0 = 自动
    max_pages: int = 0          # 0 = 自动
    template: str = ""          # 空 = 用 config 里的默认话术
    dry_run: bool = False       # 只填不发
    # 去重口径，三档：
    #   "all" —— 查历史（sellers/items 里的都算聊过）+ 本次也查（默认）
    #   "run" —— 只查本次：历史聊过的不作为跳过理由，但同一轮里同一个卖家/商品
    #            不会重复发。换话术、老客户复跑的场合用这个。
    #   "off" —— 都不查：同一个卖家的多个商品会分别打招呼（同一商品本次仍只发一次）
    dedupe: str = "all"
    # 试跑时填完话术在聊天页停留几秒再返回。人要在浏览器里看清「填进去了、
    # 但没发出去」，0.2 秒一闪而过等于没演示。仅 dry_run 生效。
    hold_sec: float | None = None
    # 两条消息之间的固定等待秒数（控制台表单/--interval）。None = 用 config 的区间。
    # 只影响真发，试跑仍走 preview_* 那组快节奏。
    interval_sec: float | None = None

    def __post_init__(self) -> None:
        self.dedupe = _norm_dedupe(self.dedupe)

    # ---- 派生：把三档拆成两个开关，主循环里就不必到处比较字符串 ----
    @property
    def dedupe_hist(self) -> bool:
        """是否把历史记录当跳过依据（查 sellers / items 表）。"""
        return self.dedupe == "all"

    @property
    def dedupe_run(self) -> bool:
        """本次运行内是否防重复（同一卖家/同一商品只处理一次）。"""
        return self.dedupe in ("all", "run")



class Stopper:
    """前端「停止」按钮和 Ctrl+C 共用的开关。"""

    def __init__(self):
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    @property
    def stopped(self) -> bool:
        return self._stop

    def sleep(self, seconds: float) -> bool:
        """可中断等待。返回 False 表示等待期间被叫停。"""
        end = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < end:
            if self._stop:
                return False
            time.sleep(min(end - time.monotonic(), 0.4))
        return not self._stop


def _handled_items(store: Store) -> set[str]:
    """已经处理过的商品：发过、人工跳过、卖家聊过被跳，都不再重复进。"""
    try:
        cur = store.conn.execute(
            "SELECT item_id FROM items WHERE status IN "
            "('contacted','skipped','sent','auto_sent')")
        return {r["item_id"] for r in cur.fetchall()}
    except Exception:
        return set()


def _item_gate(iid: str, handled: set[str], seen: set[str]) -> str:
    """商品级闸门：'dup'=本次已看过 / 'hist'=历史处理过 / ''=该处理。

    无论哪种去重口径，同一件商品在同一轮里都只处理一次。翻页重叠是常态，
    重复处理纯属白点一次：多一个请求、多一次被风控看见的机会，什么也换不来。
    """
    if not iid:
        return ""
    if iid in seen:
        return "dup"
    if iid in handled:
        return "hist"
    return ""


def _contacted_sellers(store: Store) -> set[str]:
    try:
        cur = store.conn.execute("SELECT seller_key FROM sellers WHERE contact_cnt > 0")
        return {r["seller_key"] for r in cur.fetchall()}
    except Exception:
        return set()


def _interval(cfg: Config, dry_run: bool = False,
              override: float | None = None) -> tuple[float, float]:
    """auto 模式用自己的短间隔（默认 10s），和 run 的人工确认节奏分开配。

    为什么不复用 outreach.min/max_interval_sec：那组是「人在浏览器前面守着、
    每条都要敲回车」的节奏（45–120s），拿来做无人值守会慢到没意义；
    但也不能没有，连发 10 条无间隔等于自报机器。
    min 和 max 写成同一个数就是固定间隔（当前 config 就是 10/10），
    日志会直接显示「等待 10s 后处理下一条」。

    只填不发（试跑）时走另一组更短的 interval：这时候一个请求都没发出去，
    没有风控可言，长停顿只会让人以为程序卡住了。观察代码怎么点、
    怎么填才是这一轮的目的。

    override 来自控制台表单/CLI 的「发送间隔」。它只作用于真发——
    试跑本来就不发消息，套用发送间隔没有意义，反而会把观察节奏拖慢。
    给了值就固定等待这么多秒（lo == hi），不给才回落到 config 的区间。
    """
    a = cfg.auto or {}
    if dry_run:
        lo = float(a.get("preview_min_interval_sec") or 3)
        hi = max(lo, float(a.get("preview_max_interval_sec") or 6))
        return lo, hi
    if override is not None:
        v = max(0.0, float(override))
        return v, v
    lo = float(a.get("min_interval_sec") or 10)
    hi = max(lo, float(a.get("max_interval_sec") or 10))
    return lo, hi


# 下面三个是「停不下来」的保险，不是给人调的业务参数。
# 业务上的停止条件只有一个：发够了（或者列表真的到底了）。
HARD_MAX_PAGES = 20         # 一个词在闲鱼一般翻不到 20 页
HARD_MAX_SCAN = 1000        # 单个词最多滚过多少个商品
EMPTY_PAGE_LIMIT = 3        # 连续几页一条都没发出去就算挖完了


def _scope(max_scan: int, max_pages: int) -> tuple[int, int, str]:
    """范围限制。填 0 = 不限制：一直往下找，直到发够条数或列表到底。

    为什么默认不限：人只会问「这次想发 10 条」，那程序就该去找够 10 个能发
    的人，而不是「看 50 个就收手」——列表里聊过的、标题不相关的一多，
    固定扫描量会导致一条都没发出去，还得人再点一次开始。

    留两道兜底，防的是真的停不下来：
      · 最多 20 页 / 1000 个商品（同一个词很少能翻这么深）
      · 连续 3 页一条都没发出去就停 —— 页面上的卖家要么聊过、要么不相关，
        再翻只是把同一批人又看一遍，既慢又在给风控喂料
    """
    scan = int(max_scan or 0) or HARD_MAX_SCAN
    pages = int(max_pages or 0) or HARD_MAX_PAGES
    if not max_scan and not max_pages:
        note = (f"不限（发够即停；保险 {HARD_MAX_PAGES} 页 / {HARD_MAX_SCAN} 个，"
                f"连续 {EMPTY_PAGE_LIMIT} 页空转也停）")
    elif not max_scan:
        note = f"看多少个不限（保险 {HARD_MAX_SCAN} 个），翻 {pages} 页"
    elif not max_pages:
        note = f"看 {scan} 个，翻几页不限（保险 {HARD_MAX_PAGES} 页）"
    else:
        note = ""
    return scan, pages, note


def _hold(cfg: Config, task: "Task") -> float:
    """试跑时填完话术的停留秒数。"""
    if task.hold_sec is not None:
        return max(0.0, float(task.hold_sec))
    return max(0.0, float((cfg.auto or {}).get("draft_hold_sec") or 0))


# 关键词切词：空格、竖线、斜杠、顿号、逗号、分号、加号都当分隔符。
# 「数字人接口」「数字人 接口」「数字人|接口」三种写法结果一致。
_KW_SPLIT = re.compile(r"[\s|/、,，;；+]+")
_CJK = re.compile(r"[\u4e00-\u9fff]")


def _keyword_tokens(keyword: str) -> list[str]:
    return [t for t in _KW_SPLIT.split((keyword or "").strip()) if t]


def title_relevant(title: str, keyword: str, window: int = 3) -> bool:
    """标题是不是真的跟关键词沾边。

    闲鱼搜索是「宽匹配」而不是精确匹配：搜「数字人接口」，结果页会混进
    「三国全面战争」「Mastercam SDK」「麦序机器人源码」——因为它们在闲鱼的
    类目里同属「软件/源码/资源」。原来只要卡片进了列表就会点开打招呼，
    等于给一堆完全无关的卖家群发（2026-10-28 现场：6 条里 4 条不相关）。

    规则（宁可放宽，也不能把真命中的漏掉）：
      - 关键词按空格/竖线/顿号/逗号切词
      - 中文词：长度 ≤ window 就整词匹配；超过 window 就滑窗口，
        命中任意一段即算相关——「数字人接口」的窗口是「数字人/字人接/人接口」，
        标题「智能AI数字人口播本地生成工具」命中「数字人」，通过
      - 英文/数字词：整词匹配，不滑窗——"iPh"/"Pho" 这种碎片只会误放
      - 标题为空时一律放行（判不了就别擅自替人决定）
    """
    t = (title or "").casefold()
    if not t:
        return True
    toks = _keyword_tokens(keyword)
    if not toks:
        return True
    for tok in toks:
        tl = tok.casefold()
        if _CJK.search(tl):
            if len(tl) <= window:
                if tl in t:
                    return True
            else:
                for i in range(len(tl) - window + 1):
                    if tl[i:i + window] in t:
                        return True
        elif len(tl) >= 2 and tl in t:
            return True
    return False


def run(
    cfg: Config,
    sess: Session,
    store: Store,
    log,
    task: Task,
    stopper: Stopper | None = None,
    progress: Callable[[dict], None] | None = None,
    records: list[dict] | None = None,
) -> dict:
    """跑一轮自动流水线。

    records 传入一个 list 时，会把每个处理过的商品追加进去（用于导出报告）。
    前端也靠它显示「刚发的这几条」——流式模式下这张表是边跑边长的。
    """
    stopper = stopper or Stopper()
    out: list[dict] = records if records is not None else []
    res = {"扫描": 0, "不相关跳过": 0, "已聊过跳过": 0, "重复跳过": 0,
           "已发送": 0, "发送失败": 0, "已填话术": 0, "历史已处理": 0, "停止原因": ""}

    template = task.template or cfg.outreach["message_template"]
    signature = cfg.outreach.get("signature", "")

    # 去重分两个方向，必须分开装：
    #   contacted —— 交给 open_chat_and_draft 判「这个卖家聊过没有」。
    #   handled   —— 商品级「这条已经处理过」，在这里判。
    # 历史口径（dedupe_hist）决定初始装不装历史数据；本次口径（dedupe_run）
    # 决定跑动中要不要往里加。只查本次时初始集是空的，于是「换话术给老客户
    # 复跑」能发出去，而同一轮里同一个卖家仍然不会被自己拦第二次。
    contacted = _contacted_sellers(store) if task.dedupe_hist else set()
    handled = _handled_items(store) if task.dedupe_hist else set()
    # 本次已经看过的商品。翻页时常有重叠，无论哪种去重口径都不该重复处理同一件
    # 商品——那是纯粹的白点一次（多一次请求、多一次被风控看见的机会）。
    seen_items: set[str] = set()
    pacer = Pacer(cfg.outreach, store.count_sent_today(), log,
                  run_limit=task.max_send)
    # 标题过滤：默认开。关掉就是「列表里有什么就发什么」——只有在你明知
    # 闲鱼会混进无关商品、且你确实想发给它们时才该关。
    title_gate = str((cfg.auto or {}).get("title_match", "smart")).lower() not in (
        "off", "false", "0", "none", "")
    lo, hi = _interval(cfg, dry_run=task.dry_run, override=task.interval_sec)
    hold = _hold(cfg, task)
    # 范围：留空就按「想发几条」自动推，日志里写明推出来的数
    scan_cap, page_cap, scope_note = _scope(task.max_scan, task.max_pages)
    sent_this_run = 0
    n_seen = 0          # 跨页累计「已查看」条数，用来对照 scan_cap

    # 连续失败熔断。安全验证有两种形态：能认出来的（抛 BlockedError 立刻停）
    # 和认不出来的（页面变了、被降级成一个没有输入框的页面）。后者如果只记账
    # 不停手，就会一条接一条地白点下去——实测 8 次全灭还在跑，既浪费时间，
    # 也在持续给风控喂料。所以同一类失败连着撞几次就收手，交给人去看。
    fail_limit = max(1, int((cfg.auto or {}).get("max_consecutive_fail", 3)))
    fail_streak = 0
    fail_last = ""

    ev(log, "auto_start",
       f"自动模式启动：关键词「{task.keyword}」，筛选 {task.filters or '无'}，"
       f"最多发 {task.max_send} 条，{task.dry_run and '只填不发' or '真发'}，"
       f"去重 {DEDUPE_LABEL[task.dedupe]}",
       keyword=task.keyword, filters=task.filters,
       max_send=task.max_send, dedupe=task.dedupe)
    if task.dedupe == "run":
        # 这一档最容易误解成「完全不去重」，运行时明确说一次，免得看到老客户
        # 收到消息以为程序坏了。
        ev(log, "auto_dedupe_run",
           "历史记录不作为跳过理由：以前聊过的卖家这次也会收到消息；"
           "同一轮里同一个卖家只发一次")
    if not task.dry_run:
        src = "表单/命令行指定" if task.interval_sec is not None else "config.yaml"
        ev(log, "auto_pace",
           f"发送间隔 {lo:.0f}s（来源：{src}），"
           f"{'固定值' if lo == hi else '随机区间'}")
    if task.dry_run:
        ev(log, "auto_preview",
           f"试跑模式：填完话术停留 {hold:.1f}s 让你看清，然后自动返回列表、进下一条；"
           f"两条之间 {lo:.0f}–{hi:.0f}s。全程不会点「发 送」。")

    # 到底能发几条，只能有一个数说了算。以前 config 的 max_chats_per_run
    # 会在暗处先拦一刀，表单填 10 也照样停在 6（日志只写「已达单次运行
    # 上限 6」），用户根本看不出是被哪条配置卡的。现在把口径写明。
    cap_cfg = int((cfg.outreach or {}).get("max_chats_per_run") or 0)
    cap_day = int((cfg.outreach or {}).get("max_chats_per_day") or 0)
    used_day = store.count_sent_today()
    ev(log, "auto_cap",
       f"本次最多发 {task.max_send} 条；当日额度 {used_day}/{cap_day or '不限'}；"
       f"范围：{scope_note or f'看 {scan_cap} 个、翻 {page_cap} 页（手动填的）'}"
       + (f"；config 的 max_chats_per_run={cap_cfg} 只做兜底，不再拦你"
          if cap_cfg and cap_cfg != task.max_send else ""))

    def _tick(**kw) -> None:
        if progress:
            progress({**res, **kw})

    # 列表页和工作页分开：列表页负责「滚」，工作页负责「点进去」。
    # 顺序不能反——先拿到列表页（非接管模式下它是 ctx.pages[0]），再开工作页。
    list_page = sess.page
    work_page = sess.open_work_tab()
    ev(log, "tabs_split",
       "已分标签页：一个停在搜索结果，一个负责逐条点进去（你可以同时看到两边）")

    stop_all = False
    empty_pages = 0     # 连续多少页一条都没发出去（挖完了的信号）
    # 被风控拦住时，出问题的那个页面必须原样留给人过验证——滑块的入口就在那儿。
    # 之前 finally 里无条件 close_work_tab()，提示还写着「页面已保留」，
    # 结果用户跑去看只剩一个搜索页（2026-10-28 现场就是这样）。
    keep_pages = False
    try:
        for page_no in range(1, max(1, page_cap) + 1):
            if stopper.stopped:
                res["停止原因"] = "用户停止"
                break
            sent_before_page = sent_this_run

            # 一页最多抽这么多卡片。滚动过程中会有重复的，给点余量；
            # 但也不能无上限——单页滚太久既慢又容易被判定为机器。
            gen = sess.iter_search(task.keyword, page_no, task.filters,
                                   max_items=min(300, scan_cap * 3 + 10))
            try:
                for it in gen:
                    if stopper.stopped:
                        res["停止原因"] = "用户停止"
                        stop_all = True
                        break

                    # ---- 配额：先看，满了就没必要再开页面 ----
                    allowed, why = pacer.can_proceed()
                    if not allowed:
                        ev(log, "quota_stop", f"停止：{why}")
                        res["停止原因"] = why
                        stop_all = True
                        break
                    if sent_this_run >= int(task.max_send):
                        ev(log, "auto_limit", f"已达本次上限 {task.max_send} 条")
                        res["停止原因"] = f"已达本次上限 {task.max_send}"
                        stop_all = True
                        break
                    if n_seen >= scan_cap:
                        ev(log, "auto_scan_limit", f"已查看 {scan_cap} 个商品，停止")
                        res["停止原因"] = f"已查看 {scan_cap} 个商品"
                        stop_all = True
                        break

                    iid = it.get("item_id") or ""
                    n_seen += 1
                    res["扫描"] = n_seen

                    # 落库。看板的「关键词统计」和「同一商品不重复处理」都靠
                    # items 表，但 auto 以前从来不写这里——只有 collect 会写。
                    # 后果有两个，都是静默的：
                    #   1) 看板上永远只有 config.yaml 里预设的那几个采集词，
                    #      控制台实际搜的「数字人接口」一条都不出现；
                    #   2) set_item_status 对不存在的行是 UPDATE 无匹配 = 白写，
                    #      _handled_items() 因此一直是空集，商品级去重从没生效
                    #      （2026-10-29 实测：71 条 auto_sent 找不到对应 items 行）。
                    # 必须在任何 set_item_status 之前写，否则后面全是空更新。
                    if iid:
                        store.touch_item(it, task.keyword)

                    _tick(i=n_seen, page=page_no, item=iid,
                          title=(it.get("title") or "")[:40], price=it.get("price"))

                    if iid:
                        gate = _item_gate(iid, handled, seen_items)
                        seen_items.add(iid)
                        if gate == "dup":
                            res["重复跳过"] += 1
                            ev(log, "auto_dup_item",
                               f"商品 {iid} 本次已经看过，跳过（翻页重叠）")
                            continue
                        if gate == "hist":
                            res["历史已处理"] += 1
                            ev(log, "auto_skip_item", f"商品 {iid} 之前处理过，跳过")
                            continue

                    # ---- 相关性：闲鱼搜索结果很杂，标题不沾边的直接放过 ----
                    # 不打开聊天页、不发消息。只记一条日志和一个计数，
                    # 这样「为什么只发了 3 条」在界面上就能自己解释清楚。
                    if title_gate and not title_relevant(it.get("title"), task.keyword):
                        res["不相关跳过"] += 1
                        # 记成 rejected：看板「被规则拦截」那一列数的就是它，
                        # 不写的话这一列对自动模式永远是 0，看起来像没拦过东西。
                        if iid:
                            store.set_item_status(iid, "rejected", "title_irrelevant")
                        ev(log, "auto_skip_irrelevant",
                           f"标题跟「{task.keyword}」不沾边，跳过（不发消息）："
                           f"{(it.get('title') or '')[:34]}")
                        continue

                    # ---- 节奏：第一条不等待，之后随机长间隔 ----
                    if sent_this_run > 0 or n_seen > 1:
                        delay = random.uniform(lo, hi)
                        ev(log, "pace_wait", f"等待 {delay:.0f}s 后处理下一条")
                        _tick(i=n_seen, page=page_no, wait=int(delay))
                        if not stopper.sleep(delay):
                            res["停止原因"] = "用户停止"
                            stop_all = True
                            break

                    draft = message.render(template, it, signature)
                    tag = "failed"

                    before = set(sess.ctx.pages) if sess.ctx else set()
                    blocked_here = False
                    try:
                        ok, detail = sess.open_chat_and_draft(
                            it, draft, contacted, send=not task.dry_run,
                            hold=hold)
                    except BlockedError as e:
                        # 被拦的页面**故意不关**：验证浮层就在那个页面上，
                        # 关掉等于把「你去拖一下滑块」的唯一入口也关了，
                        # 用户还得自己重新点开商品找回来。留着它，人可以直接拖。
                        blocked_here = True
                        keep_pages = True
                        ev(log, "blocked", f"被风控拦住：{e}", level=40)
                        ev(log, "blocked_page_kept",
                           f"被拦的页面（{e.where}）已保留（没关），可直接在那个窗口拖动滑块"
                           "完成验证；过完等 15~30 分钟再重跑，让风控先冷下来",
                           level=logging.ERROR)
                        res["停止原因"] = "被风控拦截"
                        raise
                    except Exception as e:  # noqa: BLE001
                        ok, detail = False, f"error:{type(e).__name__}:{str(e)[:80]}"
                    finally:
                        # 聊天页用一条关一条。流式模式下列表页和工作页都在
                        # pages[1] 之后，不能用 pages[1:] 一刀切。
                        if not blocked_here:
                            sess.close_new_pages(before)

                    sel_key = it.get("seller_key") or ""

                    if ok and detail.startswith("sent"):
                        store.bump_seller(sel_key, it.get("seller_name", ""))
                        # 本次口径关掉时绝不能往 contacted 里加，
                        # 否则同一次运行里第二个同卖家商品就会被自己拦下——
                        # 那正是 off 档要放开的场景。
                        if task.dedupe_run and sel_key:
                            contacted.add(sel_key)
                        store.set_item_status(iid, "contacted", "auto_sent")
                        store.log_action(iid, sel_key, "auto_sent", True, detail)
                        pacer.record()
                        sent_this_run += 1
                        res["已发送"] += 1
                        tag = "sent"
                        fail_streak = 0      # 真发成功 = 聊天页链路是通的
                        ev(log, "auto_sent",
                           f"已发送 → {it.get('seller_name') or sel_key}｜"
                           f"{it.get('title','')[:26]}",
                           item=iid, seller=sel_key)
                    elif ok and detail.startswith("drafted"):
                        # dry_run：只填不发，但别记成已联系，否则下次会误跳过。
                        # 这里也要计进 sent_this_run，否则 --limit 在 dry-run 下完全失效
                        # （实测填了 3 条才停，--limit 1 形同虚设）。
                        store.set_item_status(iid, "drafted", "dry_run")
                        store.log_action(iid, sel_key, "draft_only", True, detail)
                        sent_this_run += 1
                        res["已填话术"] += 1
                        tag = "drafted"
                        fail_streak = 0      # 话术填进去了，说明输入框是找得到的
                        ev(log, "auto_drafted",
                           f"已填话术（未发送，停留 {hold:.1f}s 后已返回列表）｜"
                           f"{it.get('title','')[:26]}")
                    elif detail == "seller_already_contacted":
                        store.set_item_status(iid, "skipped", detail)
                        store.log_action(iid, sel_key, "skipped", True, detail)
                        res["已聊过跳过"] += 1
                        tag = "skipped"
                        ev(log, "auto_skip_seller",
                           f"卖家 {it.get('seller_name') or sel_key} 之前聊过，跳过")
                        # 刻意不重置 fail_streak：跳过根本没碰聊天页，
                        # 对「聊天页还正不正常」零信息量。若让它重置，
                        # 「失败-跳过-失败-跳过」就会永远攒不到熔断阈值。
                    else:
                        res["发送失败"] += 1
                        store.set_item_status(iid, "failed", detail)
                        store.log_action(iid, sel_key, "failed", False, detail)
                        ev(log, "auto_fail",
                           f"失败：{detail}（{it.get('title','')[:20]}）",
                           level=logging.WARNING, item=iid)
                        fail_streak = fail_streak + 1 if detail == fail_last else 1
                        fail_last = detail
                        if fail_streak >= fail_limit:
                            res["停止原因"] = (
                                f"连续 {fail_streak} 次同类失败（{detail}），已自动停止")
                            ev(log, "auto_circuit_break",
                               f"连续 {fail_streak} 次都是 {detail}，停下来别继续撞了。"
                               f"常见原因：聊天页弹了安全验证、闲鱼改了聊天页结构、"
                               f"或「聊一聊」不再开新标签页。"
                               f"现场已存到 logs/chat_fail_*.png/.json，看一眼再继续。",
                               level=logging.ERROR, detail=detail)
                            stop_all = True

                    out.append({
                        "keyword": task.keyword,
                        "item_id": iid,
                        "title": it.get("title", ""),
                        "price": it.get("price"),
                        "region": it.get("region", ""),
                        "want": it.get("want", ""),
                        "seller_name": it.get("seller_name", ""),
                        "seller_key": sel_key,
                        "seller_sold": it.get("seller_sold", ""),
                        "seller_rate": it.get("seller_rate", ""),
                        "status": tag,
                        "reason": detail,
                        "draft": draft,
                        "url": it.get("url", ""),
                    })
                    # 每处理完一条就把结果推给前端，表格才能边跑边长
                    _tick(i=n_seen, page=page_no, item=iid, done=tag)
                    # 熔断在这里生效：这条的流水和报告行都已经落下了，
                    # 现在退出不会丢掉「失败原因」这条证据。
                    if stop_all:
                        break
            finally:
                # 提前 break 时把生成器关掉，别让它挂在 yield 上占着页面
                try:
                    gen.close()
                except Exception:
                    pass

            # 一页翻完，一条都没发出去？连续几页这样就是这个词挖完了。
            # 不加这道刹车，默认不限页数就会老老实实翻 20 页、每页 30 个全是
            # 聊过的老客户——慢，而且持续给风控喂料。
            if not stop_all and not stopper.stopped:
                if sent_this_run == sent_before_page:
                    empty_pages += 1
                    ev(log, "page_no_send",
                       f"第 {page_no} 页没有可发的新卖家（都聊过或标题不相关），"
                       f"连续 {empty_pages}/{EMPTY_PAGE_LIMIT} 页")
                    if empty_pages >= EMPTY_PAGE_LIMIT:
                        res["停止原因"] = (
                            f"连续 {EMPTY_PAGE_LIMIT} 页没有可发的新卖家"
                            f"（翻到第 {page_no} 页）")
                        ev(log, "empty_pages_stop",
                           f"连续 {EMPTY_PAGE_LIMIT} 页一条都没发出去，说明「{task.keyword}」"
                           "这个词基本挖完了。换个关键词、或者过几天再来；"
                           "继续翻页只会把同一批老卖家再看一遍，还多喂风控。",
                           level=logging.WARNING)
                        break
                else:
                    empty_pages = 0

            if stop_all or stopper.stopped:
                break
    except BlockedError:
        # 拦在检索/列表页时也会从生成器里冒上来，同样要留住现场
        keep_pages = True
        raise
    finally:
        # 只有「正常收尾」才关工作页；被拦时留着让人去拖滑块
        if not keep_pages:
            sess.close_work_tab()

    ev(log, "auto_done", "自动模式结束", **{k: str(v) for k, v in res.items()})
    return res
