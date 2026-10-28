"""验证风控识别 BLOCK_JS 的判据：既不能漏报，也不能再乱报。

为什么要专门写这个探针：2026-10-28 那次「被风控拦截」是纯误判——
商品标题「2026数字IC验证20多个实战项目…」里带了「验证」两个字，
旧的标题判据 `/验证|拦截|安全中心/` 直接命中，整轮任务当场停掉，
用户跑到浏览器前却只看到一页正常的商品详情，一个滑块都没有。

现在的判据要求「标题短 + 正文几乎为空」同时成立才算标题命中，
这个探针把两条防线一起钉住：真验证页必须认得出来，正常页面必须不认。

全程用 route 伪造响应，不访问真实网络（URL 判据看的是 location.href）。

跑法：python tools/probe_block_js.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from playwright.sync_api import sync_playwright      # noqa: E402

from xianyu.browser import BLOCK_JS                  # noqa: E402

ITEM_URL = "https://www.goofish.com/item?id=1058542851315"
PUNISH_URL = "https://www.goofish.com/punish/page.html"

# 一个「正常」的商品详情页：标题里带「验证」二字，正文几千字。
SHOP_BODY = "".join(
    f"<p>卖家档案 第{i}行：天人合一 杭州 5分钟前来过 卖出6700件宝贝 好评率97% "
    f"¥2.65 原价¥9999 包邮 175人想要 2700浏览</p>" for i in range(1, 60))

CASES = [
    # (说明, html, 期望判定, url)
    ("正常商品页，标题含「验证」二字",
     "<title>2026数字IC验证20多个实战项目｜含AXI/APB/CP_闲鱼</title>"
     "<body>" + SHOP_BODY + "</body>", False, ITEM_URL),
    ("正常商品页，标题含「验证码」",
     "<title>验证码代收服务_闲鱼</title><body>" + SHOP_BODY + "</body>", False, ITEM_URL),
    ("真的验证页：短标题 + 几乎空正文",
     "<title>安全验证</title><body><div>请拖动下方滑块完成验证</div></body>", True, ITEM_URL),
    ("真的验证页：只有标题，正文空",
     "<title>人机验证</title><body><div> </div></body>", True, ITEM_URL),
    ("隐藏的滑块容器（老坑：关掉的容器留在 DOM 里）",
     "<title>商品详情_闲鱼</title><body>正常内容" + SHOP_BODY +
     '<div class="geetest_panel" style="display:none">滑块</div></body>', False, ITEM_URL),
    ("可见的滑块容器",
     "<title>商品详情_闲鱼</title><body>正常内容" + SHOP_BODY +
     '<div class="geetest_panel" style="width:300px;height:200px">滑块</div></body>',
     True, ITEM_URL),
    ("可见的 baxia 验证 iframe",
     "<title>商品详情_闲鱼</title><body>正常内容" + SHOP_BODY +
     '<iframe src="https://h5api.m.goofish.com/punish/page.html" '
     'style="width:600px;height:400px"></iframe></body>', True, ITEM_URL),
    ("URL 直接跳到验证页（伪装成商品页内容也不行）",
     "<title>商品详情_闲鱼</title><body>" + SHOP_BODY + "</body>", True, PUNISH_URL),
]


def probe(page, html: str, url: str) -> dict:
    page.route("**/*", lambda r: r.fulfill(status=200, body=html,
                                           content_type="text/html; charset=utf-8"))
    try:
        page.goto(url, wait_until="domcontentloaded")
        return page.evaluate(BLOCK_JS)
    finally:
        page.unroute("**/*")


def verdict(info: dict) -> bool:
    return bool(info.get("hitUrl") or info.get("hitDom") or info.get("hitFrame")
                or info.get("hitTitle") or info.get("hitText"))


def main() -> int:
    ok = fail = 0
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        page = b.new_context().new_page()
        for desc, html, want, url in CASES:
            info = probe(page, html, url)
            got = verdict(info)
            good = got == want
            ok, fail = (ok + 1, fail) if good else (ok, fail + 1)
            print(f"  {'✓' if good else '✗'} {desc}")
            print(f"     期望={'拦' if want else '放行'} 实际={'拦' if got else '放行'}"
                  f"｜title={str(info.get('title'))[:26]} bodyLen={info.get('bodyLen')} "
                  f"hit={ {k: info.get(k) for k in ('hitUrl', 'hitDom', 'hitFrame', 'hitTitle', 'hitText')} }")
        b.close()

    print("=" * 52)
    print(f" 通过 {ok} 项，失败 {fail} 项")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
