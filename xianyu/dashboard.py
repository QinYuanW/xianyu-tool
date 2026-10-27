"""触达看板：把「打过招呼的卖家」和「打过招呼的商品」摊开成一页 HTML。

数据全部来自 .state/xianyu.db，三张表各管一段：

  actions —— 每一次动作的流水。只有 auto_sent / confirmed 且 ok=1 才是「真发出去的」
  sellers —— 卖家档案与触达计数。contact_cnt > 0 才叫「打过招呼」
  items   —— 见过的商品、价格、以及筛选结论

为什么不直接拿 sellers.contact_cnt 交差：

  那个数字只说明「聊过几次」，答不出「聊的是哪件商品、什么时候聊的、是工具发的
  还是你在 App 里手动聊的」。所以卖家表要回 actions 去 join 出发送时间与次数；
  sync-im 导入的卖家没有 action 流水，得单独标出来，否则看起来像「查不到记录」。

口径（页面底部也写了，避免看图的人自己猜）：

  已触达卖家  = sellers.contact_cnt > 0 的行数
  打招呼次数  = SUM(sellers.contact_cnt)，手动聊过 + 工具发过都算
  已发商品    = actions 里 auto_sent / confirmed 且 ok=1 的 distinct item_id
  待发草稿    = 只填过话术、但从没真发出去过的商品（--dry-run 的产物）
  失败        = actions.ok=0 或 action='failed'

输出是**单个自包含 HTML**：样式和数据都内嵌，双击就能看，不需要起服务，
也不需要外网（图表用 SVG 手画，不引 CDN —— 离线环境打开不能是一张白图）。
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import date, timedelta
from pathlib import Path

SENT_ACTIONS = ("auto_sent", "confirmed")
DRAFT_ACTIONS = ("draft_only", "draft_open")

# 这两个是直接拼进 SQL 的 IN 列表片段。
# 不用 ? 占位符，是因为多处子查询要重复同一组条件，占位符得按顺序数个数，
# 改一句 SQL 就要重新数一遍参数，很容易像刚才那样报 "bindings supplied"。
# 常量只来自本文件，不涉及用户输入，不存在注入面。
_SENT_SQL = "('auto_sent','confirmed')"
_DRAFT_SQL = "('draft_only','draft_open')"

ACTION_LABEL = {
    "auto_sent": "自动发送",
    "confirmed": "人工确认发送",
    "draft_only": "只填未发",
    "draft_open": "打开草稿",
    "skipped": "跳过（已聊过）",
    "failed": "失败",
    "aborted": "放弃",
}


# ---------------------------------------------------------------- 取数
def _connect(db_path: Path) -> sqlite3.Connection:
    """只读连接。

    query_only 是保险丝：看板是纯展示，任何一句 SQL 误写成 UPDATE 都不该落到
    真实库上。WAL 模式下只读连接也能看到已提交的最新数据。
    """
    if not db_path.exists():
        raise FileNotFoundError(f"找不到状态库：{db_path}（先跑一次 collect / auto 生成）")
    conn = sqlite3.connect(str(db_path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _seller_label(key: str, name: str) -> str:
    """卖家显示名：有昵称用昵称，没有就退化成 ID 片段并明确标注。

    空字符串直接渲染成空白会让「未收录昵称」和「数据坏了」看起来一样，
    所以这里统一给一个能认出来的占位。
    """
    name = (name or "").strip()
    if name:
        return name
    tail = (key or "")[-6:]
    return f"卖家 …{tail}" if tail else "未知卖家"


def collect(db_path: Path, days: int = 14) -> dict:
    conn = _connect(db_path)
    try:
        return _collect(conn, db_path, days)
    finally:
        conn.close()


def _collect(conn: sqlite3.Connection, db_path: Path, days: int) -> dict:
    q = lambda sql, args=(): conn.execute(sql, args).fetchall()  # noqa: E731

    # ---------- KPI ----------
    seller_total = q("SELECT COUNT(*) n FROM sellers WHERE contact_cnt > 0")[0]["n"]
    contact_sum = q("SELECT COALESCE(SUM(contact_cnt),0) n FROM sellers WHERE contact_cnt > 0")[0]["n"]
    sent_total = q(
        f"SELECT COUNT(*) n FROM actions WHERE ok=1 AND action IN {_SENT_SQL}")[0]["n"]
    sent_items = q(
        f"SELECT COUNT(DISTINCT item_id) n FROM actions WHERE ok=1 AND action IN {_SENT_SQL}")[0]["n"]
    today = time.strftime("%Y-%m-%d")
    sent_today = q(
        f"""SELECT COUNT(*) n FROM actions WHERE ok=1 AND action IN {_SENT_SQL}
            AND substr(ts,1,10)=?""", (today,))[0]["n"]
    failed_total = q("SELECT COUNT(*) n FROM actions WHERE ok=0")[0]["n"]
    seen_items = q("SELECT COUNT(*) n FROM items")[0]["n"]
    rejected_items = q("SELECT COUNT(*) n FROM items WHERE status='rejected'")[0]["n"]

    # 只填过、但从没发成功过的商品：dry-run 的痕迹，最容易让人以为「已经发过了」
    draft_items = q(
        f"""SELECT COUNT(DISTINCT a.item_id) n FROM actions a
            WHERE a.ok=1 AND a.action IN {_DRAFT_SQL}
              AND a.item_id NOT IN (SELECT item_id FROM actions
                                    WHERE ok=1 AND action IN {_SENT_SQL})""")[0]["n"]

    # sync-im 导入的卖家：计数 > 0 但一条发送流水都没有
    history_only = q(
        f"""SELECT COUNT(*) n FROM sellers s
            WHERE s.contact_cnt > 0
              AND NOT EXISTS (SELECT 1 FROM actions a WHERE a.seller_key = s.seller_key
                              AND a.action IN {_SENT_SQL})""")[0]["n"]

    # ---------- 近 N 天趋势 ----------
    rows = q(
        """SELECT substr(ts,1,10) d,
                  SUM(CASE WHEN ok=1 AND action IN ('auto_sent','confirmed') THEN 1 ELSE 0 END) sent,
                  SUM(CASE WHEN ok=1 AND action IN ('draft_only','draft_open') THEN 1 ELSE 0 END) draft,
                  SUM(CASE WHEN ok=1 AND action='skipped' THEN 1 ELSE 0 END) skipped,
                  SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END) failed
           FROM actions WHERE substr(ts,1,10) >= ? GROUP BY d""",
        ((date.today() - timedelta(days=days - 1)).isoformat(),),
    )
    by_day = {r["d"]: r for r in rows}
    timeline = []
    for i in range(days):
        d = (date.today() - timedelta(days=days - 1 - i)).isoformat()
        r = by_day.get(d)
        timeline.append({
            "date": d,
            "short": d[5:],                       # 10-26
            "sent": int(r["sent"] or 0) if r else 0,
            "draft": int(r["draft"] or 0) if r else 0,
            "skipped": int(r["skipped"] or 0) if r else 0,
            "failed": int(r["failed"] or 0) if r else 0,
        })

    # ---------- 触达方式构成 ----------
    method_rows = q(
        f"SELECT action, COUNT(*) n FROM actions WHERE ok=1 AND action IN {_SENT_SQL} GROUP BY action")
    m = {r["action"]: int(r["n"]) for r in method_rows}
    methods = [
        {"name": "自动发送", "n": m.get("auto_sent", 0), "color": "#2f9e6f"},
        {"name": "人工确认后发送", "n": m.get("confirmed", 0), "color": "#3b7dd8"},
        {"name": "历史会话（sync-im 导入）", "n": int(history_only), "color": "#c9a227"},
    ]

    # ---------- 关键词维度 ----------
    kw_rows = q(
        """SELECT i.keyword,
                  COUNT(*) seen,
                  SUM(CASE WHEN i.status='rejected' THEN 1 ELSE 0 END) rejected,
                  SUM(CASE WHEN i.status IN ('accepted','contacted') THEN 1 ELSE 0 END) accepted
           FROM items i GROUP BY i.keyword ORDER BY seen DESC""")
    contacted_by_kw = {
        r["keyword"]: int(r["n"]) for r in q(
            f"""SELECT i.keyword, COUNT(DISTINCT a.item_id) n
               FROM actions a JOIN items i ON i.item_id = a.item_id
               WHERE a.ok=1 AND a.action IN {_SENT_SQL} GROUP BY i.keyword""")
    }
    keywords = [{
        "keyword": r["keyword"] or "(未记录)",
        "seen": int(r["seen"]),
        "accepted": int(r["accepted"] or 0),
        "rejected": int(r["rejected"] or 0),
        "contacted": contacted_by_kw.get(r["keyword"], 0),
    } for r in kw_rows]

    # ---------- 卖家 ----------
    seller_rows = q(
        f"""SELECT s.seller_key, s.seller_name, s.contact_cnt, s.last_contact,
                   (SELECT COUNT(*) FROM items i WHERE i.seller_key = s.seller_key) item_cnt,
                   (SELECT COUNT(*) FROM actions a WHERE a.seller_key = s.seller_key
                      AND a.ok=1 AND a.action IN {_SENT_SQL}) sent_cnt,
                   (SELECT MIN(a.ts) FROM actions a WHERE a.seller_key = s.seller_key
                      AND a.ok=1 AND a.action IN {_SENT_SQL}) first_sent
            FROM sellers s WHERE s.contact_cnt > 0
            ORDER BY sent_cnt DESC, s.last_contact DESC""")
    sellers = []
    for r in seller_rows:
        name = (r["seller_name"] or "").strip()
        origin = "工具发送" if r["sent_cnt"] else "历史会话"
        sellers.append({
            "key": r["seller_key"],
            "name": _seller_label(r["seller_key"], name),
            "named": bool(name),
            "cnt": int(r["contact_cnt"] or 0),
            "sent": int(r["sent_cnt"] or 0),
            "items": int(r["item_cnt"] or 0),
            "first": (r["first_sent"] or "")[:16].replace("T", " "),
            "last": (r["last_contact"] or "")[:16].replace("T", " "),
            "origin": origin,
        })

    # ---------- 已打招呼的商品 ----------
    item_rows = q(
        f"""SELECT a.item_id, MAX(a.ts) ts, COUNT(*) times, a.seller_key,
                  i.title, i.price, i.keyword, i.url, i.status
           FROM actions a LEFT JOIN items i ON i.item_id = a.item_id
           WHERE a.ok=1 AND a.action IN {_SENT_SQL}
           GROUP BY a.item_id ORDER BY ts DESC""")
    name_of = {s["key"]: s["name"] for s in sellers}
    items = []
    for r in item_rows:
        url = r["url"] or f"https://www.goofish.com/item?id={r['item_id']}"
        items.append({
            "item_id": r["item_id"],
            "title": (r["title"] or "").strip() or f"商品 {r['item_id']}（标题未入库）",
            "price": r["price"],
            "kw": r["keyword"] or "",
            "url": url,
            "seller": name_of.get(r["seller_key"]) or _seller_label(r["seller_key"], ""),
            "seller_key": r["seller_key"] or "",
            "ts": (r["ts"] or "")[:16].replace("T", " "),
            "times": int(r["times"]),
        })

    # ---------- 待发草稿 ----------
    draft_rows = q(
        f"""SELECT a.item_id, MAX(a.ts) ts, a.seller_key,
                   i.title, i.price, i.keyword, i.url
            FROM actions a LEFT JOIN items i ON i.item_id = a.item_id
            WHERE a.ok=1 AND a.action IN {_DRAFT_SQL}
              AND a.item_id NOT IN (SELECT item_id FROM actions
                                    WHERE ok=1 AND action IN {_SENT_SQL})
            GROUP BY a.item_id ORDER BY ts DESC""")
    drafts = [{
        "item_id": r["item_id"],
        "title": (r["title"] or "").strip() or f"商品 {r['item_id']}（标题未入库）",
        "price": r["price"],
        "kw": r["keyword"] or "",
        "url": r["url"] or f"https://www.goofish.com/item?id={r['item_id']}",
        "seller": name_of.get(r["seller_key"]) or _seller_label(r["seller_key"], ""),
        "ts": (r["ts"] or "")[:16].replace("T", " "),
    } for r in draft_rows]

    # ---------- 失败 ----------
    fail_rows = q(
        """SELECT a.ts, a.item_id, a.seller_key, a.action, a.detail,
                  i.title, i.url
           FROM actions a LEFT JOIN items i ON i.item_id = a.item_id
           WHERE a.ok=0 ORDER BY a.ts DESC LIMIT 200""")
    failures = [{
        "ts": (r["ts"] or "")[:16].replace("T", " "),
        "item_id": r["item_id"],
        "title": (r["title"] or "").strip() or f"商品 {r['item_id']}",
        "seller": name_of.get(r["seller_key"]) or _seller_label(r["seller_key"], ""),
        "detail": r["detail"] or ACTION_LABEL.get(r["action"], r["action"] or ""),
        "url": r["url"] or f"https://www.goofish.com/item?id={r['item_id']}",
    } for r in fail_rows]

    return {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "db": str(db_path),
        # 多账号隔离后，同一个看板页可能对应不同账号的库，
        # 显式标出来，免得把 A 的数字当成 B 的
        "account": "",
        "today": today,
        "kpi": {
            "sellers": int(seller_total),
            "contacts": int(contact_sum),
            "sent": int(sent_total),
            "sent_items": int(sent_items),
            "today": int(sent_today),
            "drafts": int(draft_items),
            "failed": int(failed_total),
            "seen": int(seen_items),
            "rejected": int(rejected_items),
            "history_only": int(history_only),
        },
        "timeline": timeline,
        "methods": methods,
        "keywords": keywords,
        "sellers": sellers,
        "items": items,
        "drafts": drafts,
        "failures": failures,
    }


# ---------------------------------------------------------------- 页面
# CSS / JS 单独放常量：它们满屏花括号，塞进 f-string 里要写成 {{ }}，
# 改一行样式就得数一遍括号，得不偿失。
CSS = r"""
:root{
  color-scheme: light;
  --bg:#f4f6f8; --panel:#ffffff; --line:#e4e8ee; --line2:#eef1f5;
  --text:#1b1f26; --muted:#6b7280; --faint:#9aa3af;
  --accent:#e8b400; --accent-bg:#fff8e1;
  --ok:#2f9e6f; --warn:#d98c1f; --err:#d9534f; --blue:#3b7dd8;
  --mono:ui-monospace,Consolas,"Cascadia Mono",monospace;
}
@media (prefers-color-scheme: dark){
  :root{
    color-scheme: dark;
    --bg:#0e1014; --panel:#161a21; --line:#272d38; --line2:#1e232c;
    --text:#e7eaf0; --muted:#8c94a6; --faint:#5c6474;
    --accent:#ffcf3f; --accent-bg:#2a2410;
    --ok:#3ecf8e; --warn:#ffb020; --err:#ff5f5f; --blue:#7aa8ff;
  }
}
*{box-sizing:border-box}
body{margin:0;padding:26px 22px 60px;background:var(--bg);color:var(--text);
     font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
.wrap{max-width:1240px;margin:0 auto}
h1{font-size:21px;margin:0 0 6px;letter-spacing:-.2px}
.meta{color:var(--muted);font-size:12px;margin-bottom:22px}
.meta code{font-family:var(--mono);font-size:11px;background:var(--panel);
           border:1px solid var(--line);border-radius:5px;padding:1px 6px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px}
.pad{padding:16px 18px}
h2{font-size:13px;font-weight:600;margin:0 0 2px;letter-spacing:.2px}
.sub{font-size:11px;color:var(--faint);margin-bottom:14px}

.kpis{display:grid;grid-template-columns:repeat(6,1fr);gap:12px;margin-bottom:18px}
@media(max-width:1000px){.kpis{grid-template-columns:repeat(3,1fr)}}
.kpi{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.kpi .n{font-size:26px;font-weight:700;line-height:1.15;letter-spacing:-.6px}
.kpi .l{font-size:11px;color:var(--muted);margin-top:3px}
.kpi.hl{border-color:var(--accent);background:var(--accent-bg)}
.kpi.hl .n{color:var(--accent)}
.kpi.quiet .n{color:var(--muted)}

.grid2{display:grid;grid-template-columns:1.75fr 1fr;gap:16px;margin-bottom:16px}
@media(max-width:1000px){.grid2{grid-template-columns:1fr}}
#chart{width:100%;height:auto;display:block}
.legend{display:flex;gap:14px;flex-wrap:wrap;font-size:11px;color:var(--muted);margin-top:10px}
.legend i{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:5px}

.donutwrap{display:flex;align-items:center;gap:18px;flex-wrap:wrap}
.donutwrap svg{flex:0 0 auto}
.mlist{flex:1;min-width:170px}
.mitem{margin-bottom:11px}
.mitem .top{display:flex;justify-content:space-between;font-size:12px;margin-bottom:3px}
.mitem .bar{height:6px;border-radius:3px;background:var(--line2);overflow:hidden}
.mitem .bar i{display:block;height:100%;border-radius:3px}

.tabs{display:flex;gap:8px;margin:22px 0 12px;flex-wrap:wrap}
.tab{padding:8px 16px;border-radius:20px;border:1px solid var(--line);background:var(--panel);
     color:var(--muted);font-size:13px;cursor:pointer;user-select:none}
.tab.on{background:var(--accent-bg);border-color:var(--accent);color:var(--text);font-weight:600}
.tab b{font-family:var(--mono);font-size:12px;opacity:.75;margin-left:4px}

.toolbar{display:flex;justify-content:space-between;align-items:center;gap:12px;
         padding:12px 16px;border-bottom:1px solid var(--line);flex-wrap:wrap}
input[type=search]{background:var(--bg);border:1px solid var(--line);border-radius:8px;
  padding:7px 11px;font-size:13px;color:var(--text);font-family:inherit;outline:none;width:230px}
input[type=search]:focus{border-color:var(--accent)}
.tip{font-size:11px;color:var(--faint)}

table{width:100%;border-collapse:collapse;font-size:12.5px}
th{text-align:left;color:var(--muted);font-weight:500;font-size:11px;letter-spacing:.3px;
   padding:9px 12px;border-bottom:1px solid var(--line);white-space:nowrap;
   background:var(--panel);position:sticky;top:0;cursor:pointer}
th:hover{color:var(--text)}
td{padding:10px 12px;border-bottom:1px solid var(--line2);vertical-align:top}
tbody tr:hover{background:rgba(127,127,127,.055)}
tbody tr:last-child td{border-bottom:0}
.scroll{max-height:520px;overflow:auto}
a{color:var(--blue);text-decoration:none}
a:hover{text-decoration:underline}
.mono{font-family:var(--mono);font-size:11.5px;color:var(--muted)}
.price{font-family:var(--mono);font-weight:600;white-space:nowrap;color:var(--accent)}
.nw{white-space:nowrap}
.ellip{max-width:430px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tag{display:inline-block;padding:1px 8px;border-radius:6px;font-size:11px;font-weight:600;white-space:nowrap}
.tag.ok{background:rgba(47,158,111,.13);color:var(--ok)}
.tag.warn{background:rgba(217,140,31,.15);color:var(--warn)}
.tag.err{background:rgba(217,83,79,.13);color:var(--err)}
.tag.info{background:rgba(59,125,216,.13);color:var(--blue)}
.tag.gray{background:rgba(140,148,166,.14);color:var(--muted)}
.empty{padding:44px 0;text-align:center;color:var(--faint);font-size:13px}
.hide{display:none}
.notes{font-size:11.5px;color:var(--muted);line-height:1.85}
.notes b{color:var(--text);font-weight:600}
.notes code{font-family:var(--mono);background:var(--bg);border:1px solid var(--line);
            border-radius:4px;padding:0 5px}
"""

JS = r"""
const $ = s => document.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const money = v => (v === null || v === undefined || v === "") ? "—" : "¥" + v;
const num = v => (v || 0).toLocaleString("zh-CN");

/* ---------- KPI ---------- */
(function kpi(){
  const k = D.kpi;
  const cells = [
    ["已触达卖家", k.sellers, "hl"],
    ["打招呼总次数", k.contacts, ""],
    ["已发送商品", k.sent_items, ""],
    ["今日发送", k.today, ""],
    ["待发草稿", k.drafts, k.drafts ? "" : "quiet"],
    ["发送失败", k.failed, k.failed ? "" : "quiet"],
  ];
  $("#kpis").innerHTML = cells.map(([l,n,c]) =>
    `<div class="kpi ${c}"><div class="n">${num(n)}</div><div class="l">${l}</div></div>`).join("");
})();

/* ---------- 14 天堆叠柱 ---------- */
(function chart(){
  const t = D.timeline, W = 760, H = 210, P = {t:14, r:8, b:26, l:34};
  const iw = W - P.l - P.r, ih = H - P.t - P.b;
  const keys = [["sent","#2f9e6f","已发送"],["draft","#d98c1f","只填未发"],
                ["skipped","#9aa4b2","跳过"],["failed","#d9534f","失败"]];
  const rawMax = Math.max(1, ...t.map(d => keys.reduce((s,[k]) => s + d[k], 0)));

  /* 刻度取整：直接四等分会得到 7 / 13 / 20 这种刻度，读图的人得心算。
     先按 1-2-5-10 的量级挑一个步长，再向上取整成一整格，刻度就都是整数。 */
  function niceStep(v){
    const raw = Math.max(v, 4) / 4;
    const mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const n = raw / mag;
    return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10) * mag;
  }
  const step0 = niceStep(rawMax);
  const max = Math.max(step0, Math.ceil(rawMax / step0) * step0);
  const bw = Math.max(6, Math.min(34, iw / t.length - 8));
  const stepX = iw / t.length;

  let grid = "";
  for (let v = 0; v <= max + 1e-9; v += step0){
    const y = P.t + ih - ih * (v / max);
    grid += `<line x1="${P.l}" y1="${y.toFixed(1)}" x2="${W-P.r}" y2="${y.toFixed(1)}"
              stroke="currentColor" stroke-opacity=".12" stroke-dasharray="3 4"/>
             <text x="${P.l-8}" y="${(y+3.5).toFixed(1)}" text-anchor="end" font-size="10"
              fill="currentColor" fill-opacity=".45">${Math.round(v)}</text>`;
  }

  const bars = t.map((d, i) => {
    const x = P.l + stepX * i + (stepX - bw) / 2;
    let y = P.t + ih;
    const segs = keys.map(([k, color, label]) => {
      const h = ih * (d[k] / max);
      if (!h) return "";
      y -= h;
      return `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${bw.toFixed(1)}"
               height="${h.toFixed(1)}" fill="${color}" rx="${Math.min(2, h/2).toFixed(1)}">
               <title>${d.date} ${label} ${d[k]}</title></rect>`;
    }).join("");
    const total = keys.reduce((s,[k]) => s + d[k], 0);
    const lab = total
      ? `<text x="${(x+bw/2).toFixed(1)}" y="${(y-6).toFixed(1)}" text-anchor="middle"
           font-size="10" fill="currentColor" fill-opacity=".6">${total}</text>` : "";
    return segs + lab +
      `<text x="${(x+bw/2).toFixed(1)}" y="${H-8}" text-anchor="middle"
        font-size="9.5" fill="currentColor" fill-opacity=".42">${d.short}</text>`;
  }).join("");

  $("#chart").setAttribute("viewBox", `0 0 ${W} ${H}`);
  $("#chart").innerHTML = grid + bars;
  $("#chartLegend").innerHTML = keys.map(([,c,l]) =>
    `<span><i style="background:${c}"></i>${l}</span>`).join("");
})();

/* ---------- 环形图：触达方式 ---------- */
(function donut(){
  const m = D.methods.filter(x => x.n > 0);
  const total = m.reduce((s,x) => s + x.n, 0);
  const R = 56, C = 2 * Math.PI * R;
  if (!total){
    $("#donut").innerHTML =
      `<svg width="140" height="140"><circle cx="70" cy="70" r="${R}" fill="none"
        stroke="currentColor" stroke-opacity=".12" stroke-width="16"/></svg>
       <div class="mlist"><div class="tip">还没有任何触达记录。<br>跑一次 auto 或 sync-im 后这里会有数据。</div></div>`;
    return;
  }
  let off = 0;
  const arcs = m.map(x => {
    const len = C * x.n / total;
    const s = `<circle cx="70" cy="70" r="${R}" fill="none" stroke="${x.color}" stroke-width="16"
        stroke-dasharray="${len.toFixed(2)} ${(C-len).toFixed(2)}"
        stroke-dashoffset="${(-off).toFixed(2)}" transform="rotate(-90 70 70)">
        <title>${x.name} ${x.n}</title></circle>`;
    off += len;
    return s;
  }).join("");
  $("#donut").innerHTML = `
    <div class="donutwrap">
      <svg width="140" height="140">
        ${arcs}
        <text x="70" y="66" text-anchor="middle" font-size="22" font-weight="700"
          fill="currentColor">${total}</text>
        <text x="70" y="84" text-anchor="middle" font-size="10"
          fill="currentColor" fill-opacity=".5">次触达</text>
      </svg>
      <div class="mlist">${D.methods.map(x => `
        <div class="mitem">
          <div class="top"><span>${x.name}</span>
            <span class="mono">${x.n}${total ? " · " + Math.round(x.n/total*100) + "%" : ""}</span></div>
          <div class="bar"><i style="width:${total ? (x.n/total*100) : 0}%;background:${x.color}"></i></div>
        </div>`).join("")}</div>
    </div>`;
})();

/* ---------- 关键词 ---------- */
(function keywords(){
  if (!D.keywords.length){ $("#kwBody").innerHTML =
    `<tr><td colspan="5"><div class="empty">还没有采集过任何关键词</div></td></tr>`; return; }
  const max = Math.max(...D.keywords.map(k => k.seen));
  $("#kwBody").innerHTML = D.keywords.map(k => `
    <tr>
      <td><b>${esc(k.keyword)}</b></td>
      <td class="nw"><div style="display:flex;align-items:center;gap:8px">
        <div style="flex:1;height:6px;border-radius:3px;background:var(--line2);min-width:80px">
          <i style="display:block;height:100%;border-radius:3px;background:var(--blue);
             width:${(k.seen/max*100).toFixed(1)}%"></i></div>
        <span class="mono">${k.seen}</span></div></td>
      <td class="mono nw">${k.accepted}</td>
      <td class="mono nw">${k.rejected}</td>
      <td class="nw">${k.contacted
        ? `<span class="tag ok">已触达 ${k.contacted}</span>`
        : `<span class="tag gray">未触达</span>`}</td>
    </tr>`).join("");
})();

/* ---------- 通用表格渲染 + 搜索 + 排序 ---------- */
function fill(tbody, cols, rows, emptyText){
  const tb = $(tbody);
  if (!rows.length){
    tb.innerHTML = `<tr><td colspan="${cols.length}"><div class="empty">${emptyText}</div></td></tr>`;
    tb.dataset.n = 0;
    return;
  }
  tb.innerHTML = rows.map(r => "<tr>" + cols.map(c => `<td class="${c.cls||''}">${c.html(r)}</td>`).join("") + "</tr>").join("");
  tb.dataset.n = rows.length;
}
function bindSearch(input, tbody){
  $(input).addEventListener("input", e => {
    const q = e.target.value.trim().toLowerCase();
    let shown = 0;
    $(tbody).querySelectorAll("tr").forEach(tr => {
      const hit = !q || tr.textContent.toLowerCase().includes(q);
      tr.classList.toggle("hide", !hit);
      if (hit && tr.querySelector("td .empty") === null) shown++;
    });
    const c = document.getElementById(input.slice(1) + "Count");
    if (c) c.textContent = q ? `${shown} / ${$(tbody).dataset.n || 0}` : "";
  });
}
let sortState = {};
function bindSort(tableId, tbody, cols){
  document.querySelectorAll(`#${tableId} th`).forEach((th, i) => {
    th.addEventListener("click", () => {
      const key = tableId + i;
      sortState[key] = !sortState[key];
      const dir = sortState[key] ? 1 : -1;
      const tb = $(tbody);
      const trs = [...tb.querySelectorAll("tr")].filter(tr => tr.querySelectorAll("td").length > 1);
      if (!trs.length) return;
      trs.sort((a, b) => {
        const x = a.children[i].dataset.v ?? a.children[i].textContent.trim();
        const y = b.children[i].dataset.v ?? b.children[i].textContent.trim();
        const nx = parseFloat(x), ny = parseFloat(y);
        if (!isNaN(nx) && !isNaN(ny)) return (nx - ny) * dir;
        return String(x).localeCompare(String(y), "zh") * dir;
      });
      trs.forEach(tr => tb.appendChild(tr));
    });
  });
}

/* ---------- Tab 1 卖家 ---------- */
const sellerCols = [
  {html: s => `<b>${esc(s.name)}</b>${s.named ? "" :
      `<div class="mono" style="font-size:10.5px">昵称未收录</div>`}`},
  {cls:"mono", html: s => s.key},
  {cls:"nw", html: s => `<span class="tag ${s.origin === "工具发送" ? "ok" : "info"}">${s.origin}</span>`},
  {cls:"mono nw", html: s => `<span data-v="${s.cnt}">${s.cnt}</span>`},
  {cls:"mono nw", html: s => s.items || "—"},
  {cls:"mono nw", html: s => s.first || "—"},
  {cls:"mono nw", html: s => s.last || "—"},
];
fill("#sellerBody", sellerCols, D.sellers, "还没有打过招呼的卖家");
bindSearch("#sellerSearch", "#sellerBody");
bindSort("sellerTable", "#sellerBody", sellerCols);

/* ---------- Tab 2 商品 ---------- */
const itemCols = [
  {cls:"", html: i => `<a href="${esc(i.url)}" target="_blank" rel="noreferrer"
      class="ellip" style="display:block" title="${esc(i.title)}">${esc(i.title)}</a>
      <div class="mono" style="font-size:10.5px">${i.item_id}</div>`},
  {cls:"price", html: i => `<span data-v="${i.price ?? 0}">${money(i.price)}</span>`},
  {cls:"nw", html: i => esc(i.seller)},
  {cls:"nw", html: i => i.kw ? `<span class="tag gray">${esc(i.kw)}</span>` : "—"},
  {cls:"mono nw", html: i => `<span data-v="${i.times}">${i.ts}</span>`},
];
fill("#itemBody", itemCols, D.items, "还没有真正发出去的打招呼记录（只填不发不算）");
bindSearch("#itemSearch", "#itemBody");
bindSort("itemTable", "#itemBody", itemCols);

/* ---------- Tab 3 草稿 ---------- */
const draftCols = [
  {html: d => `<a href="${esc(d.url)}" target="_blank" rel="noreferrer"
      class="ellip" style="display:block" title="${esc(d.title)}">${esc(d.title)}</a>
      <div class="mono" style="font-size:10.5px">${d.item_id}</div>`},
  {cls:"price", html: d => money(d.price)},
  {cls:"nw", html: d => esc(d.seller)},
  {cls:"nw", html: d => d.kw ? `<span class="tag gray">${esc(d.kw)}</span>` : "—"},
  {cls:"mono nw", html: d => d.ts},
];
fill("#draftBody", draftCols, D.drafts, "没有待发草稿");
bindSort("draftTable", "#draftBody", draftCols);

/* ---------- Tab 4 失败 ---------- */
const failCols = [
  {cls:"mono nw", html: f => f.ts},
  {html: f => `<a href="${esc(f.url)}" target="_blank" rel="noreferrer"
      class="ellip" style="display:block" title="${esc(f.title)}">${esc(f.title)}</a>
      <div class="mono" style="font-size:10.5px">${f.item_id}</div>`},
  {cls:"nw", html: f => esc(f.seller)},
  {cls:"mono", html: f => `<span class="tag err">${esc(f.detail)}</span>`},
];
fill("#failBody", failCols, D.failures, "没有失败记录");
bindSort("failTable", "#failBody", failCols);

/* ---------- Tab 切换 ---------- */
document.querySelectorAll(".tab").forEach(t => t.addEventListener("click", () => {
  document.querySelectorAll(".tab").forEach(x => x.classList.toggle("on", x === t));
  document.querySelectorAll(".pane").forEach(p =>
    p.classList.toggle("hide", p.id !== t.dataset.pane));
}));
"""


def _fmt_price(v) -> str:
    if v in (None, ""):
        return "—"
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "—"
    return f"¥{int(f)}" if f == int(f) else f"¥{f:.2f}"


def render_html(data: dict) -> str:
    """把 collect() 的结果渲成一个自包含页面。

    数据用 JSON 内嵌，表格由前端脚本绘制：好处是搜索/排序/切 tab 全在本地完成，
    页面本身是静态文件，可以直接发给别人看，不用起服务。
    """
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    k = data["kpi"]
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>闲鱼触达看板 · {data["generated_at"]}</title>
<style>{CSS}</style>
</head>
<body>
<div class="wrap">

  <h1>闲鱼触达看板</h1>
  <div class="meta">
    生成于 {data["generated_at"]} · {('<b>账号 ' + data["account"] + '</b> · ') if data.get("account") else ''}数据源 <code>{data["db"]}</code> ·
    累计采集商品 {k["seen"]} 个（被规则拦截 {k["rejected"]} 个）
  </div>

  <div class="kpis" id="kpis"></div>

  <div class="grid2">
    <div class="panel pad">
      <h2>近 14 天动作分布</h2>
      <div class="sub">按天统计每次动作；「已发送」是真正发出去的消息，其余是过程记录</div>
      <svg id="chart" preserveAspectRatio="xMidYMid meet"></svg>
      <div class="legend" id="chartLegend"></div>
    </div>
    <div class="panel pad">
      <h2>触达来源</h2>
      <div class="sub">工具发出去的和历史会话要分开看，否则会高估自动化成果</div>
      <div id="donut"></div>
    </div>
  </div>

  <div class="panel">
    <div class="pad" style="padding-bottom:4px">
      <h2>关键词 · 采集与触达</h2>
      <div class="sub">采集数来自 items 表（同一商品多次命中只算一条）</div>
    </div>
    <table id="kwTable">
      <thead><tr><th style="width:26%">关键词</th><th>采集条数</th>
        <th style="width:100px">通过筛选</th><th style="width:100px">被规则拦截</th>
        <th style="width:130px">触达情况</th></tr></thead>
      <tbody id="kwBody"></tbody>
    </table>
  </div>

  <div class="tabs">
    <div class="tab on" data-pane="paneSeller">卖家<b id="tabSellerN"></b></div>
    <div class="tab" data-pane="paneItem">已打招呼商品<b id="tabItemN"></b></div>
    <div class="tab" data-pane="paneDraft">待发草稿<b id="tabDraftN"></b></div>
    <div class="tab" data-pane="paneFail">失败记录<b id="tabFailN"></b></div>
  </div>

  <div class="panel pane" id="paneSeller">
    <div class="toolbar">
      <div><h2 style="margin:0">已打过招呼的卖家</h2>
        <div class="tip" style="margin-top:2px">
          点表头可排序 · 「工具发送」有消息流水，「历史会话」来自 sync-im 导入</div></div>
      <div style="display:flex;align-items:center;gap:10px">
        <span class="tip" id="sellerSearchCount"></span>
        <input type="search" id="sellerSearch" placeholder="搜昵称 / 卖家 ID">
      </div>
    </div>
    <div class="scroll">
      <table id="sellerTable">
        <thead><tr><th>卖家</th><th style="width:150px">卖家 ID</th>
          <th style="width:96px">来源</th><th style="width:66px">触达次数</th>
          <th style="width:76px">关联商品</th><th style="width:140px">首次发送</th>
          <th style="width:140px">最近触达</th></tr></thead>
        <tbody id="sellerBody"></tbody>
      </table>
    </div>
  </div>

  <div class="panel pane hide" id="paneItem">
    <div class="toolbar">
      <div><h2 style="margin:0">已打招呼的商品</h2>
        <div class="tip" style="margin-top:2px">只统计真发出去的消息；同一商品多次发送只列一行</div></div>
      <div style="display:flex;align-items:center;gap:10px">
        <span class="tip" id="itemSearchCount"></span>
        <input type="search" id="itemSearch" placeholder="搜标题 / 卖家 / 关键词">
      </div>
    </div>
    <div class="scroll">
      <table id="itemTable">
        <thead><tr><th>商品</th><th style="width:88px">价格</th>
          <th style="width:150px">卖家</th><th style="width:150px">关键词</th>
          <th style="width:140px">发送时间</th></tr></thead>
        <tbody id="itemBody"></tbody>
      </table>
    </div>
  </div>

  <div class="panel pane hide" id="paneDraft">
    <div class="toolbar">
      <div><h2 style="margin:0">待发草稿</h2>
        <div class="tip" style="margin-top:2px">
          只填了话术、从未真发出去的商品（试跑或中途停止的产物），下一次运行会重新处理</div></div>
    </div>
    <div class="scroll">
      <table id="draftTable">
        <thead><tr><th>商品</th><th style="width:88px">价格</th>
          <th style="width:150px">卖家</th><th style="width:150px">关键词</th>
          <th style="width:140px">最后填充</th></tr></thead>
        <tbody id="draftBody"></tbody>
      </table>
    </div>
  </div>

  <div class="panel pane hide" id="paneFail">
    <div class="toolbar">
      <div><h2 style="margin:0">失败记录</h2>
        <div class="tip" style="margin-top:2px">多为聊天输入框没加载出来，重跑通常能过</div></div>
    </div>
    <div class="scroll">
      <table id="failTable">
        <thead><tr><th style="width:140px">时间</th><th>商品</th>
          <th style="width:150px">卖家</th><th style="width:220px">原因</th></tr></thead>
        <tbody id="failBody"></tbody>
      </table>
    </div>
  </div>

  <div class="panel pad" style="margin-top:16px">
    <h2>数字是怎么算的</h2>
    <div class="notes" style="margin-top:8px">
      <b>已触达卖家</b> = <code>sellers.contact_cnt &gt; 0</code> 的行数，含工具发送与历史会话导入。<br>
      <b>打招呼总次数</b> = <code>SUM(contact_cnt)</code>，同一个卖家聊两次算两次。<br>
      <b>已发送商品</b> = <code>actions</code> 里 <code>auto_sent / confirmed</code> 且成功的去重商品数；
      <code>draft_only</code>（只填不发）不计入。<br>
      <b>待发草稿</b> = 只填过话术、没有任何成功发送记录的商品，重跑时会重新处理。<br>
      <b>失败</b> = <code>actions.ok = 0</code> 的记录。<br>
      数据全部来自 <code>.state/xianyu.db</code>，由 <code>run.bat stats</code> 重新生成；看板本身不写库。
    </div>
  </div>

</div>
<script>const D = {payload};</script>
<script>{JS}</script>
<script>
  // tab 角标在这里补：必须在 fill() 跑完、知道每个表格有几行之后
  $("#tabSellerN").textContent = D.sellers.length;
  $("#tabItemN").textContent = D.items.length;
  $("#tabDraftN").textContent = D.drafts.length;
  $("#tabFailN").textContent = D.failures.length;
</script>
</body>
</html>
"""


def build(db_path: Path, out_dir: Path, days: int = 14,
          account: str = "", db_label: str = "") -> tuple[Path, dict]:
    """取数 → 渲染 → 落盘。返回 (HTML 路径, 统计数据)。

    统计结果一起返回，是为了让 CLI 能顺手把摘要打在控制台上——
    否则要么重复查一遍库，要么为了看几个数字专门去开浏览器。

    account / db_label 只影响页眉那行小字：多账号隔离后同一个看板对应
    不同账号的库，必须让人一眼看出这是谁的数据。
    """
    data = collect(db_path, days=days)
    if account:
        data["account"] = account
    if db_label:
        data["db"] = db_label
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"dashboard_{time.strftime('%Y%m%d_%H%M%S')}.html"
    path.write_text(render_html(data), encoding="utf-8")
    return path, data


def summary(data: dict) -> str:
    """控制台摘要。窗口里能直接看到数，就不必为了确认「生成了没」去开浏览器。"""
    k = data["kpi"]
    lines = [
        "",
        "=" * 58,
        "  触达看板",
        "=" * 58,
        f"  已触达卖家    : {k['sellers']} 个"
        f"（其中历史会话导入 {k['history_only']} 个）",
        f"  打招呼总次数  : {k['contacts']} 次",
        f"  已发送商品    : {k['sent_items']} 个（今日 {k['today']} 条）",
        f"  待发草稿      : {k['drafts']} 个",
        f"  失败          : {k['failed']} 条",
        f"  累计采集商品  : {k['seen']} 个（被规则拦截 {k['rejected']} 个）",
        "-" * 58,
    ]
    return "\n".join(lines)
