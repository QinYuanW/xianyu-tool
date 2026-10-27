"""风控页检测的自检（不需要联网，用本地 HTML 做靶子）。

为什么要有这个：BLOCK_JS 的判据宽了就误报，正常页面被当成验证页直接退出码 5；
判据窄了就漏报，被弹滑块时程序还以为是「选择器失灵」，然后反复重跑把风控喂饱。
两个方向都很难在真实跑动中自然遇到，所以用合成页面把边界钉住。

    .venv/Scripts/python.exe tools/test_block.py

三个用例：
  1. 正常页面            → 不应命中
  2. display:none 的滑块 → 不应命中（关掉的容器常留在 DOM 里，是最常见的误报源）
  3. 可见滑块            → 必须命中
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from xianyu.browser import BlockedError, Session  # noqa: E402
from xianyu.config import load  # noqa: E402
from xianyu.logger import setup  # noqa: E402

CASES = [
    ("正常页面", '<div>iPhone 13 128G 国行 ¥1299 江苏</div>', False),
    ("隐藏的滑块容器（display:none）",
     '<div class="geetest_panel" style="display:none">请拖动滑块</div><div>列表</div>', False),
    ("不可见的滑块（尺寸为 0）",
     '<div class="geetest_panel" style="width:0;height:0;overflow:hidden">滑块</div>', False),
    ("可见滑块", '<div class="geetest_panel" style="width:300px;height:100px">请拖动滑块完成验证</div>', True),
    ("阿里 nc 滑块", '<div id="nc_1_wrapper" style="width:300px;height:40px">按住左边滑块</div>', True),
    ("纯文案：访问过于频繁", '<div>访问过于频繁，请稍后再试</div>', True),
]


def main() -> int:
    cfg = load("config.yaml")
    log, _ = setup(cfg.log_dir, verbose=False)
    failed = 0

    with Session(cfg, log) as s:
        for name, html, should_block in CASES:
            s.page.set_content(f"<html><body>{html}</body></html>")
            try:
                s.check_block(s.page, where=name)
                blocked, detail = False, ""
            except BlockedError as e:
                blocked, detail = True, str(e.detail.get("hitDom") or "文本/URL 判据")

            if blocked == should_block:
                tag = "PASS"
                extra = f"  ← {detail}" if blocked else ""
            else:
                tag = "FAIL"
                extra = "  预期拦截但没拦" if should_block else "  预期放行但被拦"
                failed += 1
            print(f"  [{tag}] {name}{extra}")

    print()
    if failed:
        print(f"{failed} 个用例失败 —— 改 BLOCK_JS 时先把这个跑绿")
        return 1
    print("全部通过：既不会误杀正常页，也能拦住可见的验证墙")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
