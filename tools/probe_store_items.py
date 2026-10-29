"""items / actions 两张表的记账回归。

2026-10-29 的现场：看板「关键词统计」只显示 config 里预设的三个采集词，
控制台实际搜「数字人接口」跑了 31 条却一条都不出现。根因是 auto 流水线
从不调用 touch_item()——items 表里没有它的商品行，而 set_item_status()
对不存在的行是 UPDATE 无匹配，静默白写，于是连「同一商品不重复处理」
也从来没生效过。

跑法：python tools/probe_store_items.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from xianyu.store import Store  # noqa: E402

ITEM = {
    "item_id": "1058542851315",
    "title": "智能AI数字人口播本地生成工具软件",
    "price": 2.65,
    "seller_key": "seller_a",
    "url": "https://www.goofish.com/item?id=1058542851315",
}


def main() -> int:
    ok = 0
    total = 0

    def check(cond: bool, msg: str) -> None:
        nonlocal ok, total
        total += 1
        ok += 1 if cond else 0
        print(f"{'✓' if cond else '✗'} {msg}")

    with tempfile.TemporaryDirectory() as d:
        st = Store(Path(d) / "t.db")

        # 1. 旧行为复现：没有 items 行时 set_item_status 是静默空写
        st.set_item_status(ITEM["item_id"], "contacted", "auto_sent")
        check(st.item_status(ITEM["item_id"]) is None,
              "没有 items 行时，set_item_status 是空操作（这就是那个 bug）")

        # 2. touch_item 建行，并带上关键词
        st.touch_item(ITEM, "数字人接口")
        row = st.conn.execute("SELECT keyword, status FROM items WHERE item_id=?",
                              (ITEM["item_id"],)).fetchone()
        check(row is not None and row["keyword"] == "数字人接口",
              "touch_item 落库并记下关键词")
        check(row["status"] == "new", "新行状态是 new")

        # 3. 现在再改状态就真的生效了
        st.set_item_status(ITEM["item_id"], "contacted", "auto_sent")
        check(st.item_status(ITEM["item_id"]) == "contacted",
              "touch_item 之后再 set_item_status 能改到行")

        # 4. 重复 touch 不会覆盖关键词，也不重置状态
        st.touch_item(ITEM, "别的词")
        row = st.conn.execute("SELECT keyword, status FROM items WHERE item_id=?",
                              (ITEM["item_id"],)).fetchone()
        check(row["keyword"] == "数字人接口",
              "同一商品被别的词再搜到，关键词保持第一次的值（看板只算一条）")
        check(row["status"] == "contacted", "重复 touch 不重置状态")

        # 5. 看板的口径：contacted 计入「通过筛选」，rejected 计入「被规则拦截」
        st.touch_item({**ITEM, "item_id": "x2"}, "数字人接口")
        st.set_item_status("x2", "rejected", "title_irrelevant")
        agg = st.conn.execute(
            """SELECT SUM(CASE WHEN status IN ('accepted','contacted') THEN 1 ELSE 0 END) a,
                      SUM(CASE WHEN status='rejected' THEN 1 ELSE 0 END) r
               FROM items WHERE keyword=?""", ("数字人接口",)).fetchone()
        check(agg["a"] == 1 and agg["r"] == 1,
              "看板口径：1 条通过筛选 + 1 条被规则拦截")

        # 6. 当日计数要合并 auto_sent 和 confirmed
        st.log_action("i1", "s1", "auto_sent", True, "sent")
        st.log_action("i2", "s2", "confirmed", True, "ok")
        st.log_action("i3", "s3", "failed", False, "x")
        check(st.count_sent_today() == 2, "count_sent_today 合并 auto_sent + confirmed")
        check(st.count_today("confirmed") == 1, "count_today 仍按单一 action 统计")

        st.close()

    print(f"\n{ok}/{total} 通过")
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
