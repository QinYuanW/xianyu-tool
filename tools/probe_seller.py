"""探测「卖家昵称 / 卖家 ID」到底藏在哪一层 DOM。

背景：搜索卡片抽 `userId=` 实测 0 次，于是历史上直接放弃了卖家名字。
这个脚本分三段验证，避免再靠猜：

  1. 搜索卡片：卡片内所有 a[href] / class 名 / 文本行，看有没有昵称或用户主页链接
  2. 商品详情页：找 a[href*=userId=] 和内联 JSON 里的 nick
  3. 详情页兜底：把含「卖家/用户/nick/avatar」的 class 全部列出来

    .venv/Scripts/python.exe tools/probe_seller.py "iPhone 13 128G"
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from xianyu.browser import Session  # noqa: E402
from xianyu.config import load  # noqa: E402
from xianyu.logger import setup  # noqa: E402


CARD_PROBE_JS = r"""
() => {
  const cards = Array.from(document.querySelectorAll("a[href*='item?id=']"));
  if (!cards.length) return {error: 'no cards'};
  const el = cards[0];
  const lines = (el.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
  const links = Array.from(el.querySelectorAll('a[href]'))
    .map(a => a.getAttribute('href'))
    .filter(Boolean);
  const classes = Array.from(el.querySelectorAll('*'))
    .map(n => n.getAttribute('class') || '')
    .filter(Boolean);
  // 卡片内所有 img 的 alt / src，部分卡片头像会带昵称
  const imgs = Array.from(el.querySelectorAll('img'))
    .map(i => ({alt: i.getAttribute('alt') || '', src: (i.getAttribute('src') || '').slice(0, 80)}));
  return {
    outerHTML: el.outerHTML.slice(0, 6000),
    lines,
    links,
    classes,
    imgs,
    hasUserId: /userId=/.test(el.outerHTML),
    hasNickWord: /nick|用户|卖家|个人主页/i.test(el.outerHTML),
  };
}
"""

DETAIL_PROBE_JS = r"""
() => {
  const html = document.documentElement.innerHTML;

  // 1. 显式的用户主页锚点
  const userLinks = Array.from(document.querySelectorAll("a[href*='userId=']"))
    .map(a => ({href: a.getAttribute('href'), text: (a.innerText || '').replace(/\n/g, ' ').slice(0, 60)}));

  // 2. 内联 JSON（闲鱼 Next.js/React 会把数据塞 __NEXT_DATA__ 或 window.__INIT_DATA__）
  let nickFromJson = '', idFromJson = '';
  for (const key of ['__NEXT_DATA__', '__INIT_DATA__', '__INITIAL_STATE__']) {
    const s = window[key];
    if (!s) continue;
    try {
      const t = JSON.stringify(s);
      const n = t.match(/"nick"\s*:\s*"([^"]{1,40})"/);
      if (n) nickFromJson = n[1];
      const u = t.match(/"userId"\s*:\s*"?(\d{4,})/);
      if (u) idFromJson = u[1];
      if (nickFromJson) break;
    } catch (e) {}
  }

  // 3. 直接扫整页 HTML 兜底
  const nickRe = html.match(/"nick"\s*:\s*"([^"]{1,40})"/);
  const uidRe = html.match(/"userId"\s*:\s*"?(\d{4,})/);

  // 4. 含关键词的 class 名，用来定位卖家信息容器
  const cls = new Set();
  document.querySelectorAll('[class]').forEach(n => {
    const c = n.getAttribute('class') || '';
    if (/nick|avatar|user|seller|profile|shop/i.test(c)) cls.add(c + ' :: ' + (n.innerText || '').trim().slice(0, 40));
  });

  return {
    userLinks: userLinks.slice(0, 8),
    nickFromJson, idFromJson,
    nickRe: nickRe ? nickRe[1] : '',
    uidRe: uidRe ? uidRe[1] : '',
    classes: Array.from(cls).slice(0, 40),
    title: document.title,
    bodyHead: (document.body.innerText || '').slice(0, 400).replace(/\n/g, ' | '),
  };
}
"""


def dump(tag: str, obj, out_dir: Path, stamp: int) -> Path:
    p = out_dir / f"probe_seller_{tag}_{stamp}.json"
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def main() -> int:
    kw = sys.argv[1] if len(sys.argv) > 1 else "iPhone 13 128G"
    cfg = load("config.yaml")
    log, _ = setup(cfg.log_dir, verbose=False)
    stamp = int(time.time())

    with Session(cfg, log) as s:
        p = s.page
        print(f"=== 1. 搜索页：{kw} ===")
        p.goto(cfg.search_url(kw, 1), wait_until="domcontentloaded")
        for _ in range(4):
            p.wait_for_timeout(2500)
            if p.locator("a[href*='item?id=']").count() >= 8:
                break

        card = p.evaluate(CARD_PROBE_JS)
        if card.get("error"):
            print(f"  [!] {card['error']}")
            return 1
        print(f"  卡片文本行 : {card['lines']}")
        print(f"  卡片内链接 : {card['links'][:6]}")
        print(f"  img alt    : {[i['alt'] for i in card['imgs']][:6]}")
        print(f"  含 userId= : {card['hasUserId']}")
        print(f"  含昵称词   : {card['hasNickWord']}")
        print(f"  卡片 class : {card['classes'][:12]}")
        f1 = dump("card", card, cfg.out_dir, stamp)
        print(f"  落盘: {f1.name}")

        # 拿第一个商品去详情页
        href = p.locator("a[href*='item?id=']").first.get_attribute("href") or ""
        url = href if href.startswith("http") else "https://www.goofish.com" + href
        print(f"\n=== 2. 商品详情页：{url} ===")
        p.goto(url, wait_until="domcontentloaded")
        p.wait_for_timeout(4000)

        det = p.evaluate(DETAIL_PROBE_JS)
        print(f"  title          : {det['title']}")
        print(f"  a[href*=userId]: {det['userLinks']}")
        print(f"  JSON nick      : {det['nickFromJson']!r}")
        print(f"  JSON userId    : {det['idFromJson']!r}")
        print(f"  HTML nick 兜底 : {det['nickRe']!r}")
        print(f"  HTML uid  兜底 : {det['uidRe']!r}")
        print(f"  相关 class     :")
        for c in det["classes"][:15]:
            print(f"    - {c}")
        print(f"  正文头         : {det['bodyHead'][:200]}")
        f2 = dump("detail", det, cfg.out_dir, stamp)
        print(f"  落盘: {f2.name}")

    print("\n完成。把上面 2 段的 nick / userId 结果贴给我即可判定改法。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
