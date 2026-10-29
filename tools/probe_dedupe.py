"""去重三档的语义回归。

用户的原话：「有的时候我不需要对历史列表中的卖家进行去重，只需要对当前
搜索出来的进行去重」。之前只有布尔开关（查历史 / 完全不查），缺的正是中间这档：
历史不算数，但同一轮里别把同一个人连打好几遍。

   all —— 历史 + 本次都查
   run —— 只查本次（历史上聊过的照样发）
   off —— 都不查（同卖家多个商品各发一次）

跑法：python tools/probe_dedupe.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from xianyu.auto import (  # noqa: E402
    DEDUPE_LABEL,
    Task,
    _contacted_sellers,
    _handled_items,
    _item_gate,
    _norm_dedupe,
)
from xianyu.store import Store  # noqa: E402

# 历史里已经打扰过的两个卖家、两件商品
HIST_SELLERS = ["seller_old_1", "seller_old_2"]
HIST_ITEMS = ["item_old_1", "item_old_2"]


def build_store(d: str) -> Store:
    st = Store(Path(d) / "xianyu.db")
    for i, sk in enumerate(HIST_SELLERS):
        st.bump_seller(sk, f"老王{i}")
        st.touch_item({"item_id": HIST_ITEMS[i], "title": "旧商品",
                       "price": 1, "seller_key": sk, "url": ""}, "旧关键词")
        st.set_item_status(HIST_ITEMS[i], "contacted", "auto_sent")
    return st


def simulate_run(task: Task, st: Store, feed: list[dict]) -> dict:
    """复刻 auto.run 里的去重判定（不含浏览器动作）。

    与真代码同源：初始集合用 _contacted_sellers/_handled_items（口径由
    task.dedupe_hist 决定），商品闸门用 _item_gate，卖家判定用
    open_chat_and_draft 里的同一个条件 `sid in contacted`。
    """
    contacted = _contacted_sellers(st) if task.dedupe_hist else set()
    handled = _handled_items(st) if task.dedupe_hist else set()
    seen: set[str] = set()
    out = {"发送": 0, "历史已处理": 0, "重复跳过": 0, "卖家聊过跳过": 0}
    for it in feed:
        iid, sid = it["item_id"], it["seller_key"]
        gate = _item_gate(iid, handled, seen)
        seen.add(iid)
        if gate == "dup":
            out["重复跳过"] += 1
            continue
        if gate == "hist":
            out["历史已处理"] += 1
            continue
        if sid and contacted and sid in contacted:
            out["卖家聊过跳过"] += 1
            continue
        out["发送"] += 1
        # 真代码里是 `if task.dedupe_run and sel_key: contacted.add(...)`
        if task.dedupe_run and sid:
            contacted.add(sid)
    return out


def main() -> int:
    ok = 0
    total = 0

    def check(cond: bool, msg: str) -> None:
        nonlocal ok, total
        total += 1
        ok += 1 if cond else 0
        print(f"{'✓' if cond else '✗'} {msg}")

    # ---------- 1. 写法归一 ----------
    for raw, want in [
        ("all", "all"), ("ALL", "all"), ("both", "all"), ("history", "all"),
        ("run", "run"), ("SESSION", "run"), ("once", "run"),
        ("off", "off"), ("none", "off"), ("disable", "off"),
        (True, "all"), (False, "off"),
        ("", "all"), ("???", "all"),  # 认不出来的值退回 all：宁可少发
    ]:
        got = _norm_dedupe(raw)
        check(got == want, f"归一 {raw!r:12s} → {got:4s}（期望 {want}）")

    # ---------- 2. 派生开关 ----------
    for mode, hist, run in [("all", True, True), ("run", False, True), ("off", False, False)]:
        t = Task(keyword="k", dedupe=mode)
        check(t.dedupe_hist is hist and t.dedupe_run is run,
              f"{mode}: dedupe_hist={t.dedupe_hist} dedupe_run={t.dedupe_run}"
              f"（期望 {hist}/{run}）")
        check(mode in DEDUPE_LABEL, f"{mode}: 日志文案存在 → {DEDUPE_LABEL[mode]}")

    # 旧字段名仍然能构造（老脚本/老配置直接传 dedupe_seller）
    check(Task(keyword="k", dedupe=False).dedupe == "off",
          "dedupe=False 被归一成 off（兼容旧写法）")

    # ---------- 3. 初始集合口径 ----------
    feed = [
        # 同卖家 A 的两件商品（本次新出现的卖家）
        {"item_id": "new_1", "seller_key": "seller_a"},
        {"item_id": "new_2", "seller_key": "seller_a"},
        # 一个新卖家 B
        {"item_id": "new_3", "seller_key": "seller_b"},
        # 历史里已经聊过的卖家（商品也是老的）
        {"item_id": "item_old_1", "seller_key": "seller_old_1"},
        # 历史卖家，但是一件全新商品
        {"item_id": "new_4", "seller_key": "seller_old_2"},
        # 翻页重叠：new_1 再来一次
        {"item_id": "new_1", "seller_key": "seller_a"},
    ]

    with tempfile.TemporaryDirectory() as d:
        st = build_store(d)
        check(_contacted_sellers(st) == set(HIST_SELLERS),
              f"库里有 {len(_contacted_sellers(st))} 个已联系卖家")
        check(_handled_items(st) == set(HIST_ITEMS),
              f"库里有 {len(_handled_items(st))} 件已处理商品")

        exp = {
            # all: new_1 发、new_2 卖家跳过、new_3 发、old_1 商品拦住、new_4 卖家跳过、new_1 重复
            "all": {"发送": 2, "历史已处理": 1, "重复跳过": 1, "卖家聊过跳过": 2},
            # run: 历史不算数，old_1 也发；A 的第二个仍被本次挡住
            "run": {"发送": 4, "历史已处理": 0, "重复跳过": 1, "卖家聊过跳过": 1},
            # off: 连本次都不挡，A 的两个商品都发
            "off": {"发送": 5, "历史已处理": 0, "重复跳过": 1, "卖家聊过跳过": 0},
        }
        for mode, want in exp.items():
            got = simulate_run(Task(keyword="k", dedupe=mode), st, feed)
            check(got == want, f"{mode}: {got}｜期望 {want}")

        # 关键差异逐条说明，失败时能一眼看出是哪一档理解错了
        run_r = simulate_run(Task(keyword="k", dedupe="run"), st, feed)
        all_r = simulate_run(Task(keyword="k", dedupe="all"), st, feed)
        off_r = simulate_run(Task(keyword="k", dedupe="off"), st, feed)
        check(run_r["发送"] > all_r["发送"],
              f"run 比 all 多发出消息（{run_r['发送']} > {all_r['发送']}）：历史不拦")
        check(off_r["发送"] > run_r["发送"],
              f"off 比 run 多发出消息（{off_r['发送']} > {run_r['发送']}）：同卖家不拦")
        check(run_r["发送"] < 6,
              f"run 仍有防重复：6 条输入只发 {run_r['发送']} 条（同卖家 + 翻页重叠被挡）")
        check(off_r["重复跳过"] == 1,
              "off 也拦翻页重叠：同一件商品本轮只处理一次")
        # Windows 上不关连接就删不掉库文件（WinError 32），必须显式关
        st.close()

    # ---------- 4. 商品闸门本身 ----------
    check(_item_gate("", set(), set()) == "", "空 item_id 不拦（拿不到 id 时别误跳）")
    check(_item_gate("x", {"x"}, set()) == "hist", "命中历史 → hist")
    check(_item_gate("x", set(), {"x"}) == "dup", "命中本次 → dup")
    check(_item_gate("x", {"x"}, {"x"}) == "dup", "两边都有 → 优先报 dup（本次重复比历史更近）")
    check(_item_gate("y", {"x"}, {"x"}) == "", "都没命中 → 放行")

    print(f"\n{ok}/{total} 通过")
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
