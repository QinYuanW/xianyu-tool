"""结果输出：CSV（给 Excel 用）+ HTML（给人看，可点开直达商品页）+ 控制台摘要。"""
from __future__ import annotations

import csv
import html
import time
from pathlib import Path

from .message import fmt_price

COLS = ["keyword", "item_id", "title", "price", "region", "want", "seller_name",
        "seller_sold", "seller_rate", "status", "reason", "draft", "url"]


def to_csv(rows: list[dict], path: Path) -> Path:
    with path.open("w", newline="", encoding="utf-8-sig") as f:  # utf-8-sig 让 Excel 不乱码
        w = csv.DictWriter(f, fieldnames=COLS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            # price 写成裸数字：Excel 里能直接排序筛选，带 ¥ 就变成文本了
            w.writerow({**r, "price": r.get("price") if r.get("price") is not None else ""})
    return path


def to_html(rows: list[dict], path: Path, stats: dict) -> Path:
    def cls(r: dict) -> str:
        # 只有被规则拦下的才置灰；accepted / contacted / skipped 都是真实处理过的
        return "rej" if r.get("status") == "rejected" else "ok"

    body = []
    for r in rows:
        draft = r.get("draft") or ""
        # 卖家：昵称 + 信誉小字（卖出件数 / 好评率）。没补全的留「—」，
        # 不能因为字段空就渲染成空白，否则分不清「没抓到」和「没有卖家」。
        nick = (r.get("seller_name") or "").strip()
        sold = (r.get("seller_sold") or "").strip()
        rate = (r.get("seller_rate") or "").strip()
        credit = " · ".join(x for x in (
            f"卖出{sold}件" if sold else "",
            f"好评{rate}%" if rate else "",
        ) if x)
        seller_cell = html.escape(nick) if nick else '<span class="na">—</span>'
        if credit:
            seller_cell += f'<div class="credit">{html.escape(credit)}</div>'
        body.append(f"""
        <tr class="{cls(r)}">
          <td><span class="kw">{html.escape(str(r.get('keyword','')))}</span></td>
          <td class="t"><a href="{html.escape(r.get('url') or '#')}" target="_blank" rel="noreferrer">{html.escape((r.get('title') or '').strip()[:70])}</a>
              <div class="id">{html.escape(str(r.get('item_id','')))}</div></td>
          <td class="p">{html.escape(fmt_price(r.get('price')))}</td>
          <td>{html.escape(str(r.get('region') or ''))}</td>
          <td class="c">{html.escape(str(r.get('want') or ''))}</td>
          <td>{seller_cell}</td>
          <td><b>{html.escape(str(r.get('status','')))}</b><div class="rsn">{html.escape(str(r.get('reason') or ''))}</div></td>
          <td class="draft">{html.escape(draft)}</td>
        </tr>""")

    stat_cards = "".join(
        f'<div class="card"><div class="n">{v}</div><div class="l">{html.escape(k)}</div></div>'
        for k, v in stats.items()
    )

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>闲鱼检索报告 · {time.strftime('%Y-%m-%d %H:%M')}</title>
<style>
  :root {{ color-scheme: light; }}
  * {{ box-sizing: border-box; }}
  body {{ margin:0; padding:28px; background:#f6f7f9; color:#1c1f23;
         font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif; }}
  h1 {{ font-size:20px; margin:0 0 4px; }}
  .sub {{ color:#6b7280; font-size:12px; margin-bottom:20px; }}
  .stats {{ display:flex; gap:12px; flex-wrap:wrap; margin-bottom:22px; }}
  .card {{ background:#fff; border:1px solid #e5e7eb; border-radius:10px;
           padding:12px 18px; min-width:104px; }}
  .card .n {{ font-size:22px; font-weight:700; letter-spacing:-.5px; }}
  .card .l {{ font-size:11px; color:#6b7280; margin-top:2px; }}
  table {{ width:100%; border-collapse:collapse; background:#fff;
           border:1px solid #e5e7eb; border-radius:10px; overflow:hidden; }}
  th {{ background:#f9fafb; text-align:left; font-size:11px; letter-spacing:.4px;
        color:#6b7280; text-transform:uppercase; padding:10px; border-bottom:1px solid #e5e7eb; }}
  td {{ padding:10px; border-bottom:1px solid #f1f2f4; vertical-align:top; }}
  tr.rej {{ opacity:.55; }}
  tr:hover {{ background:#fcfcfd; }}
  a {{ color:#0b6bcb; text-decoration:none; }}
  a:hover {{ text-decoration:underline; }}
  .id {{ font-size:11px; color:#9ca3af; font-family:ui-monospace,Consolas,monospace; }}
  .p {{ font-weight:600; white-space:nowrap; color:#c0392b; }}
  .c,.kw {{ white-space:nowrap; }}
  .kw {{ background:#eef2ff; color:#3b4cca; padding:1px 7px; border-radius:5px; font-size:12px; }}
  .rsn {{ font-size:11px; color:#9ca3af; font-family:ui-monospace,Consolas,monospace; }}
  .credit {{ font-size:11px; color:#6b7280; margin-top:1px; }}
  .na {{ color:#c7cbd1; }}
  .draft {{ font-size:12px; color:#374151; max-width:260px; white-space:pre-wrap; }}
</style></head><body>
<h1>闲鱼检索报告</h1>
<div class="sub">生成时间 {time.strftime('%Y-%m-%d %H:%M:%S')} · 灰行为被规则拦截的条目，reason 说明拦截原因</div>
<div class="stats">{stat_cards}</div>
<table>
<thead><tr><th>关键词</th><th>商品</th><th>价格</th><th>地区</th><th>想要</th>
<th>卖家</th><th>状态 / 原因</th><th>话术草稿</th></tr></thead>
<tbody>{''.join(body)}</tbody></table>
</body></html>"""
    path.write_text(doc, encoding="utf-8")
    return path


def console_summary(log, stats: dict, files: list[Path]) -> None:
    log.info("=" * 52)
    for k, v in stats.items():
        log.info(f"  {k:<14}{v}")
    log.info("-" * 52)
    for f in files:
        log.info(f"  {f}")
    log.info("=" * 52)
