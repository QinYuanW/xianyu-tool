"""闲鱼关键词检索 + 话术草稿助手。

子命令：
  login    扫码登录一次，登录态写入 .state/profile
  collect  只检索、筛选、出报告（不碰聊天）
  run      检索 + 逐条生成话术草稿，由人工在浏览器里确认发送
  debug    页面结构变了时导出 DOM 现场，便于改选择器
"""
from __future__ import annotations

import argparse
import random
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

from . import exporter, filters, message
from .config import Config, load
from .logger import ev, setup
from .ratelimit import Pacer
from .store import Store
from .sync_im import sync_history

if TYPE_CHECKING:  # 只为类型标注，避免在没装 playwright 时连 --help 都跑不起来
    from .browser import Session

ROOT = Path(__file__).resolve().parent.parent


def _bind_account(cfg: Config, sess: "Session", log) -> str:
    """登录态确认之后，把「这轮是谁的账号」记下来，并切到该账号的独立库。

    返回错误说明（空串 = 绑定成功）。账号冲突时已经顺手清掉了登录 cookie ——
    在 A 的 profile 里扫码登了 B，cookie 已经落在 A 的目录里，不清掉的话
    下次切回 A 会静默变成 B，两个号的去重基线会互相踩。
    """
    from .accounts import mask

    acc = cfg.accounts
    unb = str(sess.cookie_value(sess.LOGIN_COOKIE) or "")
    if not unb:
        # 读不到 unb 不该把整轮任务拦死：继续按当前解析出来的库跑，
        # 大概率还是同一个号，只是没法更新台账
        ev(log, "account_unknown", "登录着但读不到 unb，本轮沿用当前的账号目录", level=30)
        return ""
    plan = acc.plan
    if plan and plan.mode == "owned" and plan.account and unb != plan.account:
        try:
            sess.clear_login_cookies()
        except Exception:  # noqa: BLE001
            pass
        ev(log, "account_conflict",
           f"profile 属于 {mask(plan.account)}，登录态却是 {mask(unb)}，已清除", level=40)
        return (f"当前 profile 属于账号 {mask(plan.account)}，但登录态是 {mask(unb)}。\n"
                f"   已经把这个登录态清掉了。请重新执行 run.bat login 扫一次码。")
    paths = acc.register(unb, getattr(sess, "profile_dir", None))
    ev(log, "account_bound", f"账号 {mask(unb)} → {acc.rel(paths.db)}{acc.last_note}")
    return ""


# ---------------------------------------------------------------- 检索
def do_collect(cfg: Config, sess: "Session", store: Store, log, only: list[str] | None) -> list[dict]:
    specs = [k for k in cfg.keywords if not only or k.name in only]
    if not specs:
        raise SystemExit(f"关键词不匹配: {only}")

    rows: list[dict] = []
    report_ids: set[str] = set()
    picked: set[str] = set()
    stats = {"关键词数": len(specs), "原始条数": 0, "通过筛选": 0, "被规则拦截": 0, "重复跳过": 0}

    for spec in specs:
        # 1) 翻页抓取
        pool: list[dict] = []
        for page_no in range(1, int(cfg.glob["max_pages_per_keyword"]) + 1):
            try:
                got = sess.search_page(spec.name, page_no)
            except BlockedError:
                raise  # 风控要走全局停止逻辑，不能被当成「这页没抓到，翻下一页」
            except Exception as e:  # noqa: BLE001
                ev(log, "search_failed", f"[{spec.name}] 第 {page_no} 页失败：{e}",
                   level=40, error=str(e)[:200])
                break
            if not got:
                ev(log, "search_empty", f"[{spec.name}] 第 {page_no} 页无结果，结束翻页")
                break
            pool.extend(got)
            if len(pool) >= spec.max_items * 4:  # 候选池够大就不再翻，省请求
                break
            time.sleep(random.uniform(2.0, 4.0))

        stats["原始条数"] += len(pool)

        # 2) 去重 + 筛选
        #    blocked 区分两种语义：已处理过的（跨次增量）/ 本次已选中的（本次内去重）
        blocked: dict[str, str] = {iid: "already_handled" for iid in _handled_item_ids(store)}
        blocked.update({iid: "duplicate_seen" for iid in picked})
        contacted = _contacted_sellers(store)
        ok, rej = filters.select(pool, spec, cfg, blocked, contacted)

        # 2.5) 补全卖家身份 —— 必须在初筛之后、出报告之前。
        #      搜索卡片里没有卖家任何标识（无昵称、无 userId），所以卖家名字
        #      和 max_per_seller 都只能靠打开详情页拿到。放在这里的好处是：
        #      只对通过规则的商品付出翻页成本，被拦下的不浪费请求。
        if cfg.glob.get("enrich_seller") and ok:
            cap_hint = int(cfg.glob["max_candidates_per_run"])
            ok, seller_dropped = sess.enrich_sellers(
                ok,
                contacted_sellers=contacted,
                max_per_seller=int(cfg.glob["max_per_seller"]),
                max_open=max(cap_hint * 2, spec.max_items * 2),
            )
            for d in seller_dropped:
                d["status"] = "rejected"
                rej.append(d)
            stats["卖家剔除"] = stats.get("卖家剔除", 0) + len(seller_dropped)

        for it in pool:
            store.touch_item(it, spec.name)
        for it in ok:
            store.set_item_status(it["item_id"], "accepted", "ok")
            if it.get("seller_key"):
                store.remember_seller(it["seller_key"], it.get("seller_name", ""))
        for it in rej:
            if it.get("item_id") and it.get("reason") not in ("duplicate_seen", "already_handled"):
                store.set_item_status(it["item_id"], "rejected", it.get("reason", ""))

        stats["通过筛选"] += len(ok)
        stats["被规则拦截"] += len([r for r in rej if r.get("reason") not in ("duplicate_seen", "already_handled")])
        stats["重复跳过"] += len([r for r in rej if r.get("reason") in ("duplicate_seen", "already_handled")])

        for it in ok:
            it["status"] = "accepted"
            it["reason"] = "ok"
            it["draft"] = message.render(cfg.outreach["message_template"], it, cfg.outreach.get("signature", ""))
            picked.add(it["item_id"])
            if it["item_id"] not in report_ids:
                rows.append(it)
                report_ids.add(it["item_id"])
        for it in rej:
            it.setdefault("status", "rejected")
            iid = it.get("item_id")
            if iid and iid in report_ids:
                continue
            rows.append(it)
            if iid:
                report_ids.add(iid)

        # 注意：通过数 + 拦截数 ≠ 命中数。凑够 max_items 就提前停了，
        # 后面没被评估的卡片不该算成「拦截」。这里把三个数分开写清楚。
        ev(log, "keyword_done",
           f"[{spec.name}] 抓到 {len(pool)} → 去重评估 {len(ok) + len(rej)}"
           f"（通过 {len(ok)} / 拦截 {len(rej)}）",
           hit=len(pool), evaluated=len(ok) + len(rej),
           passed=len(ok), rejected=len(rej))

    # 3) 全局数量上限
    cap = int(cfg.glob["max_candidates_per_run"])
    accepted_all = [r for r in rows if r.get("status") == "accepted"]
    if len(accepted_all) > cap:
        for it in accepted_all[cap:]:
            it["status"] = "rejected"
            it["reason"] = "global_cap"
        accepted_all = accepted_all[:cap]
        ev(log, "global_cap", f"候选数超出全局上限，截断至 {cap}")

    ev(log, "collect_done", "检索完成", **{k: str(v) for k, v in stats.items()})
    return rows


def _handled_item_ids(store: Store) -> set[str]:
    """已经真正处理过的商品（打过招呼 / 人工跳过）才不再出现在候选里。

    注意：'rejected' 不算 —— 否则你调整了价格区间或排除词，之前被误杀的商品
    永远没有翻身机会。'accepted' 也不算，否则 collect 跑一次就把 run 的候选吃光了。
    """
    try:
        cur = store.conn.execute("SELECT item_id FROM items WHERE status IN ('contacted','skipped')")
        return {r["item_id"] for r in cur.fetchall()}
    except Exception:
        return set()


def _contacted_sellers(store: Store) -> set[str]:
    try:
        cur = store.conn.execute("SELECT seller_key FROM sellers WHERE contact_cnt > 0")
        return {r["seller_key"] for r in cur.fetchall()}
    except Exception:
        return set()


# ---------------------------------------------------------------- 触达
CONFIRM_HELP = "[Enter]=已发送  [r]=改话术  [s]=跳过  [q]=结束本次"


def do_outreach(cfg: Config, sess: "Session", store: Store, log, accepted: list[dict], limit: int | None) -> dict:
    if not cfg.outreach.get("enabled", True):
        ev(log, "outreach_disabled", "outreach.enabled=false，跳过触达环节")
        return {"已发送": 0, "跳过": 0, "失败": 0}

    if limit is not None:
        cfg.outreach["max_chats_per_run"] = min(int(cfg.outreach["max_chats_per_run"]), limit)

    pacer = Pacer(cfg.outreach, store.count_sent_today(), log)
    res = {"已发送": 0, "跳过": 0, "失败": 0}
    # 搜索卡片拿不到卖家 ID，所以「同一卖家不二次打扰」放在打开商品页那一刻判定。
    # 这里把历史已触达的卖家带进去，发送成功后再增量补进集合，避免同一次里重复打扰。
    blocked_sellers = _contacted_sellers(store)

    print("\n即将进入逐条确认环节。话术会填进输入框，发送由你点。\n")
    for idx, it in enumerate(accepted, 1):
        allowed, why = pacer.can_proceed()
        if not allowed:
            ev(log, "quota_stop", f"停止：{why}")
            print(f"\n⏹  {why}，本次结束。剩余 {len(accepted)-idx+1} 条留待下次。")
            break

        pacer.wait()

        draft = it.get("draft") or message.render(cfg.outreach["message_template"], it, "")
        warns = message.sanity_check(draft)

        print("\n" + "─" * 60)
        print(f"[{idx}/{len(accepted)}] {it.get('title','')[:56]}")
        print(f"  价格 {message.fmt_price(it.get('price'))}   地区 {it.get('region') or '-'}   "
              f"卖家 {it.get('seller_name') or it.get('seller_key') or '-'}")
        print(f"  {it.get('url','')}")
        print("─" * 60)
        print(draft)
        for w in warns:
            print(f"  ⚠ {w}")
        print(CONFIRM_HELP)

        ok, detail = sess.open_chat_and_draft(it, draft, blocked_sellers)
        store.log_action(it["item_id"], it.get("seller_key", ""), "draft_open", ok, detail)
        if not ok:
            res["失败"] += 1
            if detail == "seller_already_contacted":
                store.set_item_status(it["item_id"], "skipped", "seller_already_contacted")
                ev(log, "seller_skip", f"卖家已触达过，跳过 {it['item_id']}", item=it["item_id"])
                print("  ⤵ 这个卖家之前已经打过招呼，跳过（不重复打扰）")
            else:
                ev(log, "draft_failed", f"打开聊天/填充失败：{detail}", level=30, item=it["item_id"])
                print(f"  ✗ 失败：{detail}（已跳过，不自动重试）")
            _close_extra(sess)
            continue

        print("  → 话术已填入输入框，请切到浏览器检查后发送。")

        while True:
            try:
                ans = input("  操作> ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                ans = "q"
            if ans in ("", "y", "yes"):
                store.bump_seller(it.get("seller_key", ""), it.get("seller_name", ""))
                if it.get("seller_key"):
                    blocked_sellers.add(it["seller_key"])
                store.set_item_status(it["item_id"], "contacted", "sent")
                store.log_action(it["item_id"], it.get("seller_key", ""), "confirmed", True, "")
                pacer.record()
                res["已发送"] += 1
                ev(log, "sent", f"已确认发送 → {it['item_id']}", item=it["item_id"],
                   seller=it.get("seller_key", ""))
                break
            if ans == "r":
                print("  输入新话术（直接回车取消修改）：")
                try:
                    new = input("  > ").strip()
                except (EOFError, KeyboardInterrupt):
                    new = ""
                if new:
                    draft = new
                    it["draft"] = new
                    ok2, d2 = sess.open_chat_and_draft(it, new, blocked_sellers)
                    print("  已重新填入。" if ok2 else f"  重新填入失败：{d2}")
                continue
            if ans == "s":
                store.set_item_status(it["item_id"], "skipped", "manual_skip")
                store.log_action(it["item_id"], it.get("seller_key", ""), "aborted", True, "manual_skip")
                res["跳过"] += 1
                ev(log, "skipped", f"人工跳过 {it['item_id']}", item=it["item_id"])
                break
            if ans == "q":
                store.log_action(it["item_id"], it.get("seller_key", ""), "aborted", True, "quit")
                ev(log, "user_quit", "用户主动结束本次运行")
                _close_extra(sess)
                return res
            print("  ? " + CONFIRM_HELP)
        _close_extra(sess)

    return res


def _parse_price(s: str) -> list:
    """把 "900-1700" / "900-" / "-1700" 解析成 [lo, hi]。空值表示该边不限。"""
    if not s:
        return [None, None]
    lo, _, hi = str(s).partition("-")

    def num(x: str):
        x = x.strip()
        if not x:
            return None
        try:
            return int(float(x))
        except ValueError:
            return None

    return [num(lo), num(hi)]


def do_auto(cfg: Config, sess: "Session", store: Store, log, only: list[str] | None,
            args, stats: dict) -> list[dict]:
    """auto 子命令：一次跑完「搜 → 筛 → 逐条进 → 查重 → 发」。

    跟 collect/run 的两点根本差别，都在这里体现：
      1. 不做本地商品筛选。想收窄范围就让闲鱼自己筛（uifilter 去点它的控件）。
      2. 不等人敲回车。发送由程序完成，成功后立刻写库，下次不会再打扰同一个卖家。
    """
    from .auto import DEDUPE_LABEL, Task
    from .auto import run as auto_run

    kw = (only[0] if only else "") or (cfg.keywords[0].name if cfg.keywords else "")
    if not kw:
        raise SystemExit('auto 需要关键词，例如：run.bat auto -k "iPhone 13 128G"')

    filters = dict(cfg.auto.get("filters") or {})
    if args.price:
        filters["price"] = _parse_price(args.price)
    if args.sort:
        filters["sort"] = args.sort
    if args.time:
        filters["time"] = args.time
    if args.order:
        filters["order"] = args.order
    if args.checks:
        filters["checks"] = [s.strip() for s in args.checks.split(",") if s.strip()]

    max_send = args.limit or int(cfg.auto.get("max_send") or 10)
    task = Task(
        keyword=kw,
        filters=filters,
        max_send=int(max_send),
        max_scan=args.scan or int(cfg.auto.get("max_scan") or 0),
        max_pages=args.pages or int(cfg.auto.get("max_pages") or 0),
        template=args.template,
        dry_run=args.dry_run,
        hold_sec=args.hold,
        interval_sec=args.interval,
        dedupe=(args.dedupe
                or ("off" if args.no_seller_dedup
                    else str(cfg.auto.get("dedupe") or "all"))),
    )

    if not task.dry_run and not cfg.outreach.get("auto_send_ack"):
        raise SystemExit(
            "全自动发送未授权。\n"
            "  在 config.yaml 里设置 outreach.auto_send_ack: true 再跑；\n"
            "  或者先加 --dry-run 只填话术、不发送，确认话术和选品没问题。"
        )

    rows: list[dict] = []
    res = auto_run(cfg, sess, store, log, task, records=rows)
    stats.update(res)

    print("\n" + "=" * 62)
    print(f" 关键词：{kw}")
    print(f" 页面筛选：{ {k: v for k, v in filters.items() if v} }")
    print(f" 去重：{DEDUPE_LABEL.get(task.dedupe, task.dedupe)}")
    if task.dry_run:
        print(f" 扫描 {res.get('扫描', 0)} 个商品 → 填了话术 {res.get('已填话术', 0)} 条"
              f"（--dry-run，没有发送）")
    else:
        print(f" 扫描 {res.get('扫描', 0)} 个商品 → 发送 {res.get('已发送', 0)} 条，"
              f"卖家已聊过跳过 {res.get('已聊过跳过', 0)} 条，失败 {res.get('发送失败', 0)} 条")
    if res.get("停止原因"):
        print(f" 结束原因：{res['停止原因']}")
    print("=" * 62 + "\n")
    return rows


def _close_extra(sess: "Session") -> None:
    """关掉本次新开的聊天标签页，避免累积一堆窗口把内存吃满。

    接管模式（CDP）下什么都不做——那些标签页是用户自己 Chrome 里的，
    关掉别人的窗口是最讨人厌的一种「自动化」。
    """
    if sess.attached or not sess.ctx:
        return
    pages = sess.ctx.pages
    for p in pages[1:]:
        try:
            p.close()
        except Exception:
            pass


# ---------------------------------------------------------------- CLI
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="xianyu", description="闲鱼检索 + 话术草稿助手")
    ap.add_argument("cmd", choices=["login", "collect", "run", "auto", "web", "stats",
                                    "debug", "status", "sync-im", "unmark"])
    # unmark 用位置参数点名卖家 ID，可以一次给多个
    ap.add_argument("ids", nargs="*", help="unmark 专用：要放回「未触达」的卖家 ID")
    ap.add_argument("--force", action="store_true",
                    help="unmark 专用：即使这个卖家有真发送流水也强行归零")
    ap.add_argument("-c", "--config", default="config.yaml", help="配置文件路径")
    ap.add_argument("-k", "--keywords", default="", help="只跑指定关键词，逗号分隔")
    ap.add_argument("--limit", type=int, default=None, help="覆盖本次最多发起的会话数")
    ap.add_argument("--cdp", default="", help="接管已开的 Chrome，如 http://127.0.0.1:9222（配合 tools/open_chrome.py）")
    ap.add_argument("-q", "--quiet", action="store_true", help="不输出到控制台")
    # ---- auto 专用 ----
    ap.add_argument("--price", default="", help="价格区间，如 900-1700；只写一边用 900- 或 -1700")
    ap.add_argument("--sort", default="", help="排序：综合|最近活跃|距离最近|信用排序")
    ap.add_argument("--time", default="", help="时间：最新|1天内|3天内|7天内|14天内")
    ap.add_argument("--order", default="", help="价格方向：价格从低到高|价格从高到低")
    ap.add_argument("--checks", default="", help="勾选项，逗号分隔：个人闲置,包邮")
    ap.add_argument("--pages", type=int, default=0, help="翻几页（默认自动，按 --limit 推算）")
    ap.add_argument("--scan", type=int, default=0, help="最多查看几个商品（默认自动，按 --limit 推算）")
    ap.add_argument("--template", default="", help="临时替换话术模板")
    ap.add_argument("--dry-run", action="store_true", help="只填话术不发送（先看效果）")
    ap.add_argument("--hold", type=float, default=None,
                    help="试跑时填完话术在聊天页停留几秒再返回（默认取 config.auto.draft_hold_sec）")
    ap.add_argument("--interval", type=float, default=None,
                    help="两条消息之间的固定等待秒数（默认取 config.auto.min/max_interval_sec）")
    ap.add_argument("--dedupe", default="",
                    choices=["", "all", "run", "off"],
                    help="去重口径：all=历史+本次（默认）｜run=只查本次（历史聊过的也会再发，"
                         "但同轮同卖家只发一次）｜off=都不查")
    ap.add_argument("--no-seller-dedup", action="store_true",
                    help="等价于 --dedupe off：只按商品走，同一个卖家的多个商品会分别打招呼")
    ap.add_argument("--port", type=int, default=0, help="web 控制台端口，默认 8777")
    # ---- stats 专用 ----
    ap.add_argument("--days", type=int, default=14, help="stats 看板的趋势天数，默认 14")
    ap.add_argument("--open", action="store_true", help="stats 生成后自动用浏览器打开")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    # web 是常驻服务，不走「开浏览器跑一轮」那套流程，所以要在最前面分流，
    # 否则下面的 cfg/store/session 都会白初始化一遍。
    if args.cmd == "web":
        from .web.server import main as web_main
        return web_main(args.port or None)

    cfg_path = Path(args.config)
    if not cfg_path.is_absolute():
        cfg_path = ROOT / cfg_path

    try:
        cfg = load(cfg_path)
    except Exception as e:  # noqa: BLE001
        print(f"配置错误: {e}", file=sys.stderr)
        return 2

    # stats 只读 sqlite，不开浏览器、不初始化日志文件，所以也在 Session 之前分流。
    # 好处是 --cdp 没开、Playwright 没装、甚至闲鱼挂了，看板照样能出。
    if args.cmd == "stats":
        from . import dashboard
        _s = cfg.accounts.summary()
        try:
            path, data = dashboard.build(
                cfg.db_path, cfg.out_dir, days=args.days or 14,
                account=(f"尾号 {_s['active_tail']}" if _s.get("active_tail") else ""),
                db_label=_s.get("db") or "")
        except FileNotFoundError as e:
            print(f"\n {e}\n 先跑一次 collect 或 auto，库建起来之后看板才有东西可看。\n",
                  file=sys.stderr)
            return 7
        print(dashboard.summary(data))
        print(f"  数据账号      : {cfg.accounts.label()}")
        print(f"  看板文件      : {path}")
        print("=" * 58)
        print("  直接在浏览器里打开这个 html 就能看，数据是内嵌的，不依赖服务。\n")
        if args.open:
            import webbrowser
            webbrowser.open(path.resolve().as_uri())
        return 0

    # unmark 也只是改本地库，不开浏览器 —— 和 stats 同理，放在 Session 之前。
    if args.cmd == "unmark":
        if not args.ids:
            print("\n 用法：run.bat unmark <卖家ID> [更多ID...] [--force]\n"
                  " 作用：把这些卖家放回「未触达」，下次运行可以重新打招呼。\n"
                  " 场景：你手动点开「聊一聊」看了看、一个字没发，"
                  "下次 sync-im 会把它算成已聊过，用这条命令救回来。\n",
                  file=sys.stderr)
            return 2
        st = Store(cfg.db_path)
        rows = st.unmark_sellers(args.ids, force=args.force)
        total = st.count_contacted_sellers()
        st.close()

        why = {
            "cleared": "已放回未触达",
            "already_clear": "本来就是未触达",
            "not_found": "库里没这个卖家",
            "has_sent": "有真实发送流水，已跳过（要强行改加 --force）",
        }
        print("\n" + "=" * 64)
        print(f" 数据账号：{cfg.accounts.label()}")
        for r in rows:
            tag = why.get(r["state"], r["state"])
            name = f"（{r['name']}）" if r.get("name") else ""
            print(f" {r['key']:<16}{name:<12} 原触达 {r['cnt']:<3} {tag}")
        print("-" * 64)
        n = sum(1 for r in rows if r["state"] == "cleared")
        print(f" 共处理 {len(rows)} 个，改动 {n} 个")
        print(f" 当前已聊过卖家（contact_cnt>0）：{total} 个")
        print("=" * 64 + "\n")
        return 0

    log, log_path = setup(cfg.log_dir, verbose=not args.quiet)
    if args.cdp:
        cfg.browser["cdp_url"] = args.cdp.strip()
    ev(log, "run_start",
       f"命令={args.cmd}  配置={cfg_path}  接管={cfg.browser.get('cdp_url') or '自启浏览器'}")

    store = None
    files: list[Path] = []
    stats: dict = {}
    t0 = time.time()

    only = [s.strip() for s in args.keywords.split(",") if s.strip()] or None

    try:
        from .browser import BlockedError, Session
    except ImportError as e:
        print(f"缺少浏览器依赖（{e}）。请先执行：\n"
              f"  pip install -r requirements.txt\n"
              f"  python -m playwright install chromium", file=sys.stderr)
        return 2

    # 登录前就要定好开哪个 profile：老 profile 还带着登录态就直接核验；
    # 已经退出过（cookie 清干净了）就必须换一个空目录，否则新号的 cookie
    # 会写进上一个号的 profile。必须在 Session 之前调，start() 时就要用。
    if args.cmd == "login" and cfg.accounts.enabled:
        plan = cfg.accounts.begin_login()
        ev(log, "login_plan", f"profile={cfg.accounts.rel(plan.profile)} 模式={plan.mode}")

    try:
        with Session(cfg, log) as sess:
            if args.cmd == "debug":
                f = sess.dump_debug(only[0] if only else cfg.keywords[0].name)
                log.info(f"DOM 现场已保存: {f}")
                return 0

            if args.cmd == "status":
                # 只查不扫：登录态还活着就直说，失效了就给重扫命令，
                # 不会弹二维码等人，也不会打开第二个标签干扰你。
                cookie = sess.cookie_value(sess.LOGIN_COOKIE)
                ok = sess.is_logged_in()
                print("\n" + "=" * 56)
                print(f" 账号         : {cfg.accounts.label()}")
                print(f" profile      : {cfg.accounts.rel(sess.profile_dir or cfg.user_data_dir)}")
                print(f" 登录 cookie  : {sess.LOGIN_COOKIE} = {cookie or '(无)'}")
                print(f" 浏览器实测   : {'已登录' if ok else '未登录 / 会话已失效'}")
                if ok:
                    print(" 结论         : 可以直接跑 collect / run")
                else:
                    print(" 结论         : 需要重新扫码 —— run.bat login")
                    hint = ("cookie 还在但会话失效" if cookie else "profile 里没有登录 cookie")
                    print(f" 原因         : {hint}")
                print("=" * 56 + "\n")
                return 0 if ok else 4

            freshly = sess.ensure_login(interactive=True)

            # 走到这里的都是要动数据的命令（login / collect / run / auto / sync-im）。
            # 账号身份只有登录后才拿得到，所以 Store 必须等认领之后再开：
            # 提前 open 会按「上一次的活跃账号」建库，这轮记录就记到别人身上了。
            err = _bind_account(cfg, sess, log)
            if err:
                if args.cmd == "login":
                    print("\n" + "=" * 60)
                    print(f" ✗ {err}")
                    print("=" * 60 + "\n")
                    return 3
                raise RuntimeError(err)
            store = Store(cfg.db_path)

            if args.cmd == "sync-im":
                # 把「我聊过谁」从消息页同步进本地库。
                # 闲鱼没有 Boss 那种按钮文案可以区分是否聊过，所以这是唯一的冷启动办法：
                # 不跑它，工具只知道「自己发过消息的卖家」，用户手动聊过的完全不知情。
                # 具体流程在 sync_im.py，控制台的同名按钮走的是同一份代码。
                try:
                    r = sync_history(cfg, sess, store, log)
                except RuntimeError as e:
                    print("\n" + "=" * 58)
                    print(f" ✗ {e}")
                    print("   排查：tools/probe_im5.py 看消息页现场")
                    print("=" * 58 + "\n")
                    return 6

                print("\n" + "=" * 58)
                print(" ✓ 已从消息页同步历史会话")
                print(f"   账号归属          : {cfg.accounts.label()}")
                print(f"   本次解析会话      : {r['peers']} 个卖家")
                print(f"   其中之前已标记过  : {r['already']} 个")
                print(f"   本次新增标记      : {r['marked']} 个")
                print(f"   累计已聊过卖家    : {r['total']} 个")
                print("   这些卖家以后不会再被打招呼（collect 阶段就会被拦掉）")
                if r["self_made"]:
                    print("-" * 58)
                    print(f"   跳过的空会话      : {r['self_made']} 个")
                    print("   这是「只填不发」试跑时点开「聊一聊」建的会话：字一个没发，")
                    print("   所以不算聊过。不排除的话，试跑一遍就把这些卖家白锁了。")
                    if r["reset"]:
                        print(f"   放回未触达        : {r['reset']} 个（历史上被误标的空会话）")
                if r["purged"]:
                    print(f"   顺手清掉的系统号  : {r['purged']} 个（0 / -1 / 100 / 你自己）")
                print("=" * 58 + "\n")
                return 0
            if args.cmd == "login":
                # 登录成功不等于登录有效。必须再开一个干净标签确认页面真的进去了，
                # 否则会出现「控制台说成功、下次打开又要登录」这种最坑的情况。
                ok = sess.verify_login()
                if not ok:
                    ev(log, "login_invalid", "扫码后页面仍要求登录，登录态未生效", level=40)
                    print("\n" + "=" * 60)
                    print(" ✗ 扫码已收到，但页面仍然要求登录，登录态没有真正生效")
                    print("   常见原因：")
                    print("     · 手机上点完「确认登录」后页面还没跳转完成，浏览器就被关了")
                    print("     · 同一账号在别处（手机 App / 另一台电脑）刚登录过，把这次顶掉了")
                    print("     · 账号触发了安全验证，需要在手机上先通过")
                    print("   请重新运行：run.bat login")
                    print("=" * 60 + "\n")
                    return 3
                if freshly:
                    print("\n" + "=" * 60)
                    print(f" ✓ 登录成功，登录态已保存到 {cfg.accounts.rel(sess.profile_dir or cfg.user_data_dir)}")
                else:
                    print("\n" + "=" * 60)
                    print(" ✓ 当前已经是登录态，无需重新扫码")
                cookie = sess.cookie_value(sess.LOGIN_COOKIE)
                print(f"   {sess.LOGIN_COOKIE} = {cookie or '(空)'}")
                print(f"   账号归属     : {cfg.accounts.label()}{cfg.accounts.last_note}")
                print("   已二次验证：打开消息页不再要求登录。")
                print("   后续 collect / run 会直接复用，不用再扫。")
                print("   浏览器马上关闭，这是正常现象，不是失败。")
                print("=" * 60 + "\n")
                return 0

            if args.cmd == "auto":
                rows = do_auto(cfg, sess, store, log, only, args, stats)
                # auto 已经把结果写进 stats / rows，直接跳到输出
                accepted = []
                stats.setdefault("去重后条数", len(rows))
                stats.setdefault("通过筛选", len([r for r in rows if r.get("status") == "sent"]))
                stats.setdefault("被规则拦截", 0)

                stamp = time.strftime("%Y%m%d_%H%M%S")
                if "csv" in cfg.output["formats"]:
                    files.append(exporter.to_csv(rows, cfg.out_dir / f"auto_{stamp}.csv"))
                if "html" in cfg.output["formats"]:
                    files.append(exporter.to_html(rows, cfg.out_dir / f"auto_{stamp}.html", stats))
                stats["耗时(秒)"] = f"{time.time()-t0:.0f}"
                files.append(log_path)
                exporter.console_summary(log, stats, files)
                ev(log, "run_end", "完成", **{k: str(v) for k, v in stats.items()})
                return 0

            rows = do_collect(cfg, sess, store, log, only)
            accepted = [r for r in rows if r.get("status") == "accepted"]

            stats = {
                "关键词数": len(only or cfg.keywords),
                # 这三个数是闭合的：去重后 = 通过 + 拦截。
                # 别写「原始条数」，那是翻页抓到的总卡片数（含跨页重复），
                # 和报告行数对不上，看日志的人会以为统计错了。
                "去重后条数": len(rows),
                "通过筛选": len(accepted),
                "被规则拦截": len([r for r in rows if r.get("status") == "rejected"]),
            }

            if args.cmd == "run" and accepted:
                r = do_outreach(cfg, sess, store, log, accepted, args.limit)
                stats.update(r)
            elif args.cmd == "run":
                ev(log, "no_candidate", "没有通过筛选的候选，跳过触达")

        # 输出
        stamp = time.strftime("%Y%m%d_%H%M%S")
        if "csv" in cfg.output["formats"]:
            files.append(exporter.to_csv(rows, cfg.out_dir / f"candidates_{stamp}.csv"))
        if "html" in cfg.output["formats"]:
            files.append(exporter.to_html(rows, cfg.out_dir / f"report_{stamp}.html", stats))

        stats["耗时(秒)"] = f"{time.time()-t0:.0f}"
        files.append(log_path)
        exporter.console_summary(log, stats, files)
        ev(log, "run_end", "完成", **{k: str(v) for k, v in stats.items()})
        return 0

    except KeyboardInterrupt:
        ev(log, "interrupted", "用户中断（Ctrl+C）", level=30)
        log.warning("已中断。已抓取的结果仍会导出。")
        return 130
    except BlockedError as e:
        # 被风控/验证墙拦住。退出码 5 单独一个，脚本化调用时能和「跑完但没结果」区分开。
        # 关键是不能自动重试：重试只会让风控记住这个账号，得让人去过验证。
        d = e.detail or {}
        ev(log, "blocked_stop", f"{e.where} 触发安全验证，已停止", level=40)
        print("\n" + "=" * 62)
        print(f" ⛔ 在「{e.where}」被安全验证拦住了，程序已停止（不会自动重试）")
        if d.get("hitDom"):
            print(f"    页面出现验证容器：{d['hitDom']}")
        if d.get("hitUrl"):
            print(f"    跳转到了验证页：{str(d.get('url'))[:100]}")
        if d.get("sample"):
            print(f"    页面文字：{d['sample'][:90]}")
        print("    处理方式：")
        print("      1. 切到浏览器窗口，手动完成滑块/验证")
        print("      2. 等 10–30 分钟再跑，刚被风控时立刻重跑等于二次确认身份")
        print("      3. 下次跑把 global.enrich_interval_sec 调大（如 [4, 8]），")
        print("         或把 max_candidates_per_run 调小，降低详情页访问密度")
        print("=" * 62 + "\n")
        return 5
    except Exception as e:  # noqa: BLE001
        ev(log, "fatal", f"运行失败：{type(e).__name__}: {e}", level=40)
        log.error(f"运行失败：{e}")
        return 1
    finally:
        if store is not None:
            store.close()


if __name__ == "__main__":
    raise SystemExit(main())
