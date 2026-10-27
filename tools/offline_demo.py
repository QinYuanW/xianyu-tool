"""离线自检：不连网、不开浏览器，用假数据跑通「筛选 → 话术 → 报告」全链路。

用途有两件事：
  1. 调筛选规则时不用真的去搜 —— 改 config.yaml 再跑这个，秒级看到哪些被拦、为什么。
  2. 验证导出格式（CSV / HTML）没问题。

运行：
  python tools/offline_demo.py
  python tools/offline_demo.py -c config.yaml
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from xianyu import exporter, filters, message          # noqa: E402
from xianyu.config import KeywordSpec, load             # noqa: E402
from xianyu.store import Store                         # noqa: E402

# 自检用固定条件，不读 config.yaml 里的关键词 ——
# 否则你调一次真实价格区间，自检的预期结果就全变了，等于自检失效。
DEMO_SPEC = KeywordSpec(
    name="iPhone 13 128G（自检固定条件）",
    max_items=8,
    price_min=1800,
    price_max=2600,
    must_include=["国行"],
    must_exclude=["配件", "贴膜", "壳"],
)

# 刻意造脏数据：混入广告、超价、缺关键词、同卖家刷屏、重复 id
FAKE = [
    {"item_id": "1001", "title": "自用 iPhone 13 128G 国行 星尘色 无拆修",
     "price": 2350, "region": "杭州 西湖区", "want": "36", "seller_key": "u100", "seller_name": "阿泽"},
    {"item_id": "1002", "title": "iPhone 13 128G 国行 电池85%",
     "price": 2180, "region": "上海 浦东", "want": "12", "seller_key": "u101", "seller_name": "Ken"},
    {"item_id": "1003", "title": "iPhone 13 128G 港版 双卡",
     "price": 2050, "region": "杭州 拱墅", "want": "8", "seller_key": "u102", "seller_name": "小鹿"},
    {"item_id": "1004", "title": "专业回收 iPhone 13 全系列 高价上门",
     "price": 999, "region": "杭州", "want": "2", "seller_key": "u103", "seller_name": "回收站"},
    {"item_id": "1005", "title": "iPhone 13 128G 国行 全新未拆",
     "price": 4200, "region": "杭州", "want": "5", "seller_key": "u104", "seller_name": "数码旗舰店"},
    {"item_id": "1006", "title": "iPhone 13 手机壳 液态硅胶 多色可选",
     "price": 19, "region": "深圳", "want": "300", "seller_key": "u105", "seller_name": "壳工厂"},
    {"item_id": "1007", "title": "iPhone 13 128G 国行 屏幕有划痕",
     "price": 1900, "region": "杭州 余杭", "want": "21", "seller_key": "u100", "seller_name": "阿泽"},
    {"item_id": "1008", "title": "iPhone 13 128G 国行 蓝色 全套配件齐",
     "price": 2400, "region": "杭州 滨江", "want": "45", "seller_key": "u108", "seller_name": "雨天"},
    {"item_id": "1009", "title": "iPhone13 国行 128G 官方换过电池 低价出",
     "price": 1780, "region": "上海 徐汇", "want": "63", "seller_key": "u109", "seller_name": "老陈"},
    {"item_id": "1010", "title": "iPhone 13 128G 国行 电池100% 无维修",
     "price": 2100, "region": "杭州 上城", "want": "18", "seller_key": "u110", "seller_name": "小周"},
    {"item_id": "1001", "title": "重复的卡片（同一 item_id）",
     "price": 2350, "region": "杭州", "want": "36", "seller_key": "u100", "seller_name": "阿泽"},
]


def main() -> int:
    cfg_path = Path(sys.argv[sys.argv.index("-c") + 1]) if "-c" in sys.argv else ROOT / "config.yaml"
    cfg = load(cfg_path)
    spec = DEMO_SPEC

    # 用临时库，绝不碰 .state/xianyu.db。
    # 之前这里直接链 cfg.db_path，每跑一次 `bump_seller("u101")` 就往生产库
    # 累加 1，跑 6 次自检就把一个根本不存在的假卖家顶到 contact_cnt=6，
    # 看板的「已触达卖家」跟着虚高。自检必须是无副作用的。
    tmp_dir = Path(tempfile.mkdtemp(prefix="xianyu_demo_"))
    store = Store(tmp_dir / "demo.db")
    # 假定 u101 历史上已经被打过招呼，验证"同一卖家不二次打扰"
    store.bump_seller("u101", "Ken")
    contacted = {"u101"}

    # 假定 1001 是上次运行已处理过的商品 → already_handled
    blocked = {"1001": "already_handled"}
    ok, rej = filters.select([dict(x) for x in FAKE], spec, cfg, blocked, contacted)
    store.close()

    rows: list[dict] = []
    for it in ok:
        it["keyword"] = spec.name
        it["status"] = "accepted"
        it["reason"] = "ok"
        it["draft"] = message.render(cfg.outreach["message_template"], it, cfg.outreach.get("signature", ""))
        rows.append(it)
    for it in rej:
        it["keyword"] = spec.name
        it["status"] = "rejected"
        rows.append(it)

    print(f"\n关键词：{spec.name}")
    print(f"输入 {len(FAKE)} 条 → 通过 {len(ok)} 条，拦截 {len(rej)} 条\n")
    print(f"{'item_id':<8}{'判定':<10}{'原因':<34}标题")
    print("-" * 96)
    for it in ok:
        print(f"{it['item_id']:<8}{'PASS':<10}{'ok':<34}{it['title'][:40]}")
    for it in rej:
        print(f"{it.get('item_id',''):<8}{'REJECT':<10}{it.get('reason',''):<34}{(it.get('title') or '')[:40]}")

    print("\n话术示例：")
    if ok:
        print("  " + message.render(cfg.outreach["message_template"], ok[0], "").replace("\n", "\n  "))
        for w in message.sanity_check(message.render(cfg.outreach["message_template"], ok[0], "")):
            print(f"  ⚠ {w}")

    stats = {"关键词数": len(cfg.keywords), "原始条数": len(FAKE),
             "通过筛选": len(ok), "候选总数": len(ok)}
    csv_p = exporter.to_csv(rows, cfg.out_dir / "demo_candidates.csv")
    html_p = exporter.to_html(rows, cfg.out_dir / "demo_report.html", stats)
    print(f"\n报告已生成：\n  {csv_p}\n  {html_p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
