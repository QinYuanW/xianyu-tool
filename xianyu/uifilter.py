"""把「前端选的条件」落到闲鱼搜索页的真实控件上。

为什么不做本地过滤：用户要的是让闲鱼自己筛，这样翻页、排序、结果数都由它负责，
本地再过滤一遍会出现「筛选后只有 3 条」这种和网页不一致的情况。

实测结构（2026-10）：
  筛选栏 = div[class*='search-filter-select-container']
    子节点顺序固定：[0]综合(排序) [1]新降价 [2]新发布(时间) [3]价格(升降序)
                    [4]价格区间（2 个 input + 1 个确定按钮）
    再往下是复选框行：个人闲置 / 验货宝 / 验号担保 / 包邮 / 超赞鱼小铺 / 全新 / 严选 / 转卖

两个关键坑：
  1. 下拉必须 **hover** 才展开，click 无效（click 只会把页面滚一下）
  2. 价格区间点「确定」后靠 XHR 刷新列表，**URL 不变**
     —— 所以翻页时必须重新应用一次筛选，goto 会把它清掉
"""
from __future__ import annotations

import logging
import re

from playwright.sync_api import Page

from .logger import ev

SEL = {
    "bar": "[class*='search-filter-select-container']",
    "box": "[class*='search-select-container']",
    "title": "[class*='search-select-title']",
    "items": "[class*='search-select-items-container']",
    "item": "[class*='search-select-item']",
    "price_in": "input[class*='search-price-input']",
    "price_ok": "button[class*='search-price-confirm-button']",
    "check": "[class*='search-checkbox-item-container']",
}

# 三个下拉各自的选项（实测文案，用于校验前端传进来的值是否合法）
GROUPS: dict[str, list[str]] = {
    "综合": ["综合", "最近活跃", "距离最近", "信用排序"],
    "新发布": ["最新", "1天内", "3天内", "7天内", "14天内"],
    "价格": ["价格从低到高", "价格从高到低"],
    "新降价": ["新降价"],
}

# 前端复选框的合法取值
CHECKS = ["个人闲置", "验货宝", "验号担保", "包邮", "超赞鱼小铺", "全新", "严选", "转卖"]


def _log(log, level, msg, **kw):
    if log:
        ev(log, "ui_filter", msg, level=level, **kw)


def _find_box(page: Page, group: str):
    """按下拉的标题文字定位容器，不按索引——索引会随改版变，文字相对稳定。"""
    try:
        boxes = page.locator(SEL["box"])
        n = boxes.count()
    except Exception:
        return None
    for i in range(n):
        b = boxes.nth(i)
        try:
            t = (b.locator(SEL["title"]).first.inner_text() or "").strip()
        except Exception:
            continue
        if t == group:
            return b
    return None


def choose_option(page: Page, group: str, option: str, log=None) -> tuple[bool, str]:
    """在某个下拉里选一项。必须先 hover 展开，再点选项。"""
    if group not in GROUPS:
        return False, f"未知下拉组:{group}"
    if option not in GROUPS[group]:
        return False, f"选项不在允许列表:{group}/{option}"

    box = _find_box(page, group)
    if box is None:
        _log(log, logging.WARNING, f"找不到下拉「{group}」，跳过")
        return False, "group_not_found"

    # 已经选中的话不用再点（hover+click 会白白触发一次刷新）
    try:
        cur = (box.locator(SEL["title"]).first.inner_text() or "").strip()
        if cur == option:
            _log(log, logging.INFO, f"下拉「{group}」已是「{option}」，跳过")
            return True, "already"
    except Exception:
        pass

    try:
        box.hover(timeout=4000)
    except Exception as e:  # noqa: BLE001
        _log(log, logging.WARNING, f"hover「{group}」失败：{type(e).__name__}")
        return False, "hover_failed"

    # 等下拉真正可见（items 容器默认在 DOM 里但尺寸为 0）
    items = box.locator(SEL["items"]).first
    visible = False
    for _ in range(10):
        page.wait_for_timeout(200)
        try:
            b = items.bounding_box()
            if b and b["width"] > 10 and b["height"] > 10:
                visible = True
                break
        except Exception:
            pass
    if not visible:
        _log(log, logging.WARNING, f"下拉「{group}」没展开")
        return False, "dropdown_not_open"

    # 点选项
    try:
        opts = items.locator(SEL["item"])
        for i in range(opts.count()):
            o = opts.nth(i)
            if (o.inner_text() or "").strip() == option:
                o.click(timeout=4000)
                page.wait_for_timeout(2500)
                _log(log, logging.INFO, f"已选「{group}」→「{option}」")
                return True, "ok"
    except Exception as e:  # noqa: BLE001
        _log(log, logging.WARNING, f"点选项「{option}」失败：{type(e).__name__}")
        return False, "option_click_failed"

    _log(log, logging.WARNING, f"下拉「{group}」里没找到「{option}」")
    return False, "option_not_found"


def set_price(page: Page, lo, hi, log=None) -> tuple[bool, str]:
    """填价格区间并点确定。只填一边时另一边留空即可（闲鱼接受单边）。"""
    try:
        ins = page.locator(SEL["price_in"])
        n = ins.count()
    except Exception:
        n = 0
    if n < 2:
        _log(log, logging.WARNING, f"价格输入框只有 {n} 个，跳过价格筛选")
        return False, "input_not_found"

    lo_s = "" if lo in (None, "", 0, "0") else str(int(float(lo)))
    hi_s = "" if hi in (None, "", 0, "0") else str(int(float(hi)))
    if not lo_s and not hi_s:
        return True, "noop"

    try:
        ins.nth(0).click()
        page.wait_for_timeout(200)
        ins.nth(0).fill(lo_s)
        page.wait_for_timeout(250)
        ins.nth(1).click()
        page.wait_for_timeout(200)
        ins.nth(1).fill(hi_s)
        page.wait_for_timeout(300)

        got = [ins.nth(0).input_value(), ins.nth(1).input_value()]
        if got != [lo_s, hi_s]:
            _log(log, logging.WARNING, f"价格填值不匹配：期望 {[lo_s, hi_s]}，实际 {got}")

        # 按 Escape 收掉填值时可能弹出的联想/下拉，否则它会盖住「确定」按钮
        try:
            page.keyboard.press("Escape")
            page.wait_for_timeout(200)
        except Exception:
            pass

        btn = page.locator(SEL["price_ok"]).first
        btn.scroll_into_view_if_needed(timeout=3000)
        try:
            btn.click(timeout=4000)
        except Exception:
            # 遮罩层挡住时普通 click 会一直等到超时（实测网页模式比 CLI 更容易撞上，
            # 因为 _wait_cards 已经把页面滚下去了）。force 会跳过可点性检查直接派发事件。
            _log(log, logging.WARNING, "「确定」普通点击被挡，改用 force 点击")
            btn.click(force=True, timeout=3000)
        page.wait_for_timeout(3500)
        _log(log, logging.INFO, f"价格区间已应用 {lo_s or '-'} ~ {hi_s or '-'}")
        return True, "ok"
    except Exception as e:  # noqa: BLE001
        _log(log, logging.WARNING, f"价格筛选失败：{type(e).__name__}: {str(e)[:100]}")
        return False, "error"


def click_check(page: Page, label: str, log=None) -> tuple[bool, str]:
    """点一个复选框（个人闲置 / 包邮 / ...）。幂等性靠调用方保证只调用一次。"""
    if label not in CHECKS:
        return False, f"未知筛选项:{label}"
    try:
        item = page.locator(SEL["check"]).filter(
            has_text=re.compile(rf"^{re.escape(label)}$")).first
        if not item.count():
            item = page.get_by_text(label, exact=True).first
        item.click(timeout=4000)
        page.wait_for_timeout(3000)
        _log(log, logging.INFO, f"已勾选「{label}」")
        return True, "ok"
    except Exception as e:  # noqa: BLE001
        _log(log, logging.WARNING, f"勾选「{label}」失败：{type(e).__name__}")
        return False, "click_failed"


def apply(page: Page, f: dict, log=None) -> dict:
    """按顺序应用一组筛选。顺序有讲究：

    1. 先排序/时间（下拉，每次点击会刷新列表，早点做省得白等）
    2. 再复选框
    3. 最后价格（它是输入框 + 确定，放最后，避免前面刷新时把输入值冲掉）

    f 支持：
      sort:   综合|最近活跃|距离最近|信用排序
      time:   最新|1天内|3天内|7天内|14天内
      order:  价格从低到高|价格从高到低
      price:  [min, max]
      checks: ["个人闲置", ...]
      region: "江西"  ← 地区浮层未探通，这里忽略，由上层做本地过滤
    """
    done: dict = {}

    # 筛选栏在页面顶部，但 _wait_cards 为了触发懒加载会一路往下滚，
    # 到这里时它多半在视口外。不先滚回去，Playwright 定位到元素也会因为
    # 「被遮挡/不可点」一路等到超时——实测网页模式下就是这么失败了一次。
    try:
        page.mouse.wheel(0, -9000)
        page.wait_for_timeout(1200)
    except Exception:
        pass

    if f.get("sort") and f["sort"] != "综合":
        done["sort"] = choose_option(page, "综合", f["sort"], log)[1]
    if f.get("time") and f["time"] != "最新":
        done["time"] = choose_option(page, "新发布", f["time"], log)[1]
    if f.get("order"):
        done["order"] = choose_option(page, "价格", f["order"], log)[1]

    for c in (f.get("checks") or []):
        done[f"check:{c}"] = click_check(page, c, log)[1]

    pmin, pmax = (f.get("price") or [None, None])[:2]
    if pmin or pmax:
        done["price"] = set_price(page, pmin, pmax, log)[1]

    if f.get("region"):
        done["region"] = "skipped(本地过滤)"
        _log(log, logging.INFO, f"地区「{f['region']}」改由本地过滤，页面浮层未接入")

    # 没填任何筛选条件时 done 是空的，这时候「0/0 生效」既没信息量又像报错，
    # 直接不出声（默认就是「综合 + 最新」，本来就不需要点任何控件）。
    if not done:
        return done

    ok_n = sum(1 for v in done.values() if v in ("ok", "already", "noop"))
    failed = {k: v for k, v in done.items()
              if v not in ("ok", "already", "noop", "skipped(本地过滤)")}
    _log(log, logging.WARNING if failed else logging.INFO,
         f"筛选应用完成：{ok_n}/{len(done)} 生效 {done}")
    return done
