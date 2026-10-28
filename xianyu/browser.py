"""浏览器层：持久化登录态、翻页检索、DOM 抽取、带退避的重试。

登录态方案：launch_persistent_context(user_data_dir=...)
  —— cookies、localStorage、IndexedDB 全部落在 .state/profile 目录里，
     一次扫码后可以复用很多天，不需要脚本去碰账号密码。

不使用账号密码自动登录的原因：
  1. 触发验证码/风控的概率极高，且失败后会污染整个 profile；
  2. 密码落盘是额外的安全风险，而扫码登录本来就是闲鱼 web 的主路径。
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import BrowserContext, Page, TimeoutError as PWTimeout, sync_playwright

from .config import Config
from .console import say
from .logger import ev

PROXY_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")


class BlockedError(RuntimeError):
    """被风控/验证墙拦住。

    单独一个异常类型，是因为它和普通报错的处置方式完全不同：
    普通异常可以重试，被弹验证时重试只会把风控喂得更饱。命中就该立刻停手，
    由人去浏览器里过验证。若混在 Exception 里，用户看到的是「没找到卡片」，
    会以为选择器坏了，然后反复重跑——这是最坏的一种误导。
    """

    def __init__(self, where: str, detail: dict):
        self.where = where
        self.detail = detail or {}
        super().__init__(f"{where} 被安全验证拦截：{self.detail}")


# 风控页识别。闲鱼与 Boss 这类站点多数用阿里系滑块（nc_*）或极验（geetest_*），
# 兜底再看 URL 特征和正文话术。三条判据任一命中即视为被拦。
BLOCK_JS = r"""
() => {
  const url = location.href || '';
  const hitUrl = /verify|captcha|security-check|safe\/verify|punish|baxia|_____tmd_____/i.test(url);

  const sels = [
    '.geetest_panel', '.geetest_slider', '.geetest_widget', '[class*="geetest"]',
    '#nc_1_wrapper', '.nc-container', '[class*="nc_scale"]',
    '[class*="slider-verify"]', '[class*="captcha"]', '[class*="baxia"]'
  ];
  let hitDom = '';
  for (const s of sels) {
    const n = document.querySelector(s);
    if (!n) continue;
    const st = getComputedStyle(n);
    const r = n.getBoundingClientRect();
    // 关掉的容器常常留在 DOM 里，必须同时看样式和尺寸，否则会误报成验证页
    const shown = st.display !== 'none' && st.visibility !== 'hidden'
                  && parseFloat(st.opacity || '1') > 0.1
                  && r.width > 0 && r.height > 0;
    if (shown) { hitDom = s; break; }
  }

  // 阿里系的验证墙（punish / _____tmd_____）常常是整页塞进一个跨域 iframe，
  // 父页面既读不到它的 DOM，body.innerText 也可能是空的或仍是原页面文案。
  // 这种情况只能看 iframe 自己的 src，并且必须确认它真的显示出来了——
  // 站点常年挂着一个隐藏的验证 iframe，不判可见就会把正常页面全判成被拦。
  let hitFrame = '';
  for (const f of document.querySelectorAll('iframe')) {
    const src = String(f.src || '');
    if (!/punish|_____tmd_____|captcha|baxia|verify|security/i.test(src)) continue;
    const st = getComputedStyle(f);
    const r = f.getBoundingClientRect();
    const shown = st.display !== 'none' && st.visibility !== 'hidden'
                  && parseFloat(st.opacity || '1') > 0.1
                  && r.width > 160 && r.height > 120;
    if (shown) { hitFrame = src.slice(0, 120); break; }
  }

  const bodyFull = (document.body && document.body.innerText || '');
  const body = bodyFull.slice(0, 3000);
  const hitText = /(滑动|拖动|按住).{0,8}(验证|滑块)|请完成.{0,6}验证|访问.{0,4}频繁|操作.{0,4}频繁|安全验证|人机验证|请稍后再试|点击.{0,6}验证/.test(body);

  // 标题判据必须「标题短」+「正文几乎为空」同时成立，绝不能只看关键词。
  // 踩过的坑（2026-10-28）：原来 /验证|拦截|安全中心/ 直接匹配标题，
  // 于是商品「2026数字IC验证20多个实战项目」把整轮任务停了——那个页面
  // 正常得很，一个有内容的商品页正文动辄几千字，而真验证页只有一两句提示。
  const titleText = (document.title || '').trim();
  const TITLE_BLOCK = /(安全验证|人机验证|滑块验证|滑动验证|身份验证|验证码|访问受限|访问异常|请求异常|禁止访问|punish|access denied|security check|captcha)/i;
  const hitTitle = titleText.length > 0 && titleText.length <= 24
                   && TITLE_BLOCK.test(titleText) && bodyFull.length < 800;

  return {
    url,
    title: titleText,
    bodyLen: bodyFull.length,
    hitUrl,
    hitDom,
    hitFrame,
    hitTitle,
    hitText,
    sample: body.replace(/\s+/g, ' ').slice(0, 160)
  };
}
"""


def sanitize_proxy_env() -> None:
    """把本机回环地址从代理里摘出来。

    Playwright 的驱动进程会读 HTTP_PROXY / HTTPS_PROXY。本机一旦设了代理
    （比如开发环境常见的 127.0.0.1:53432），连 http://127.0.0.1:9222 也会被
    代理转发，结果拿到 502 Bad Gateway，报错信息还会误导成「Chrome 没起来」。
    实际是代理连不上自己后面那个端口。
    """
    for k in PROXY_KEYS:
        os.environ.pop(k, None)
    os.environ["NO_PROXY"] = "127.0.0.1,localhost,::1"
    os.environ["no_proxy"] = os.environ["NO_PROXY"]


def cdp_ws_endpoint(cdp_url: str) -> str:
    """把 http://host:port 换成 ws:// 调试端点。

    直接把 ws 地址交给 connect_over_cdp，可以跳过它内部那次
    「先 HTTP 取 /json/version 再连 ws」的动作，少一个会被代理干扰的环节。
    """
    if cdp_url.startswith(("ws://", "wss://")):
        return cdp_url
    import urllib.request

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 明确不走代理
    url = cdp_url.rstrip("/") + "/json/version"
    try:
        with opener.open(url, timeout=5) as r:
            info = json.loads(r.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(
            f"连不上调试端口 {cdp_url}（{type(e).__name__}）。"
            f"确认 Chrome 是用 --remote-debugging-port 启动的，并且启动它的那个窗口/进程还活着。"
        ) from e
    ws = info.get("webSocketDebuggerUrl")
    if not ws:
        raise RuntimeError(f"{cdp_url} 未返回 webSocketDebuggerUrl，确认它是 Chrome 调试端口")
    return ws

EXTRACT_JS = r"""
(cfg) => {
  const parsePrice = (t) => {
    if (!t) return null;
    let m = t.replace(/,/g, '').match(/[¥￥]\s*(\d+(?:\.\d+)?)\s*(万)?/);
    if (m) {
      let v = parseFloat(m[1]);
      if (m[2]) v *= 10000;
      return v;
    }
    m = t.match(/^(\d+(?:\.\d+)?)\s*(万)?$/);
    if (m) { let v = parseFloat(m[1]); if (m[2]) v *= 10000; return v; }
    return null;
  };
  const pick = (root, sel) => {
    if (!sel) return '';
    for (const s of sel.split(',')) {
      try {
        const el = root.querySelector(s.trim());
        if (el && el.innerText && el.innerText.trim()) return el.innerText.trim();
      } catch (e) {}
    }
    return '';
  };

  const cards = Array.from(document.querySelectorAll(cfg.result_card || "a[href*='item?id=']"));
  const out = [];
  const seen = new Set();

  for (const el of cards) {
    const href = el.getAttribute('href') || (el.querySelector('a') ? el.querySelector('a').getAttribute('href') : '') || '';
    if (!href) continue;
    const idm = href.match(/[?&]id=(\d+)/) || href.match(/item[\/](\d+)/);
    const item_id = idm ? idm[1] : '';
    if (!item_id || seen.has(item_id)) continue;
    seen.add(item_id);

    const text = (el.innerText || '').trim();
    let title = pick(el, cfg.title);
    if (!title) {
      const ls = text.split('\n').map(s => s.trim()).filter(Boolean);
      title = ls.find(l => !/^[¥￥\d]/.test(l) && l.length > 4) || ls[0] || '';
    }
    let price = parsePrice(pick(el, cfg.price));
    if (price === null) price = parsePrice(text);

    // 卡片里没有卖家 ID（实测整页 0 个 userId=），也没有卖家昵称，
    // 只有「地区 + 信用标签」两种信息。所以这里一律留空，绝不拿
    // 「卖家信用极好」这种东西当卖家名 —— 卖家身份在打开商品页时才抓得到。
    const seller_key = '';
    const seller_name = cfg.seller ? (pick(el, cfg.seller).split('\n')[0] || '').trim() : '';

    // 「11人想要」这一栏也可能显示「累计降价120.00元」，两个来源都试一遍
    const want = ((pick(el, cfg.want) + ' ' + text).match(/(\d+)\s*人想要/) || [])[1] || '';

    // 地区：优先用显式选择器（seller-text 里就是「湖南」这种）；
    // 没取到才退回「卡片最后一行是 2–10 个纯汉字且不像噪音」。
    const REGION_BAD = ['广告', '包邮', '验货宝', '闲鱼优品', '想要', '信用', '回复',
                        '卖家', '全新', '成色', '自提', '降价', '发货', '分钟', '小时', '刚刚'];
    let region = (pick(el, cfg.region).split('\n')[0] || '').trim();
    if (!region) {
      const ls = text.split('\n').map(s => s.trim()).filter(Boolean);
      const lastLine = ls.length ? ls[ls.length - 1] : '';
      region = /^[\u4e00-\u9fa5]{2,10}$/.test(lastLine) && !REGION_BAD.some(w => lastLine.includes(w))
        ? lastLine : '';
    }
    if (REGION_BAD.some(w => region.includes(w))) region = '';

    out.push({
      item_id,
      title,
      price,
      url: href.startsWith('http') ? href : 'https://www.goofish.com' + href,
      seller_key,
      seller_name,
      want,
      region,
      raw_text: text.slice(0, 300),
    });
  }
  return out;
}
"""

# 商品详情页的卖家档案抽取。
# 实测（2026-10）详情页结构：
#   a[href*='userId=']            → https://www.goofish.com/personal?userId=2208652072842
#   [class*='item-user-info-nick'] → 昵称，如「小星开心1点」
#   [class*='item-user-info-label'] × N → 「南京」「来闲鱼5年」「卖出766件宝贝」「好评率99%」
# 后两类是信誉画像，抓下来能直接进报告，顺便为后续「好评率下限」类规则留好数据。
SELLER_JS = r"""
(cfg) => {
  const out = { seller_id: '', seller_name: '', seller_sold: '', seller_rate: '', seller_region: '' };
  const firstLine = (s) => (s || '').trim().split('\n').map(x => x.trim()).filter(Boolean)[0] || '';

  // 1) 昵称：先按配置的显式选择器取，最稳
  if (cfg.nick) {
    const n = document.querySelector(cfg.nick);
    if (n) out.seller_name = firstLine(n.innerText);
  }

  // 2) 主页锚点：href 里带 userId，文本第一行通常也是昵称
  const a = document.querySelector(cfg.link || "a[href*='userId=']");
  if (a) {
    const m = (a.getAttribute('href') || '').match(/userId=([^&]+)/);
    if (m) out.seller_id = decodeURIComponent(m[1]);
    if (!out.seller_name) out.seller_name = firstLine(a.innerText);
  }

  // 3) 兜底：页面内联数据里通常有 nick / userId 字段
  if (!out.seller_name || !out.seller_id) {
    const html = document.documentElement.innerHTML;
    if (!out.seller_name) {
      const n = html.match(/"nick"\s*:\s*"([^"]{1,40})"/);
      if (n) out.seller_name = n[1];
    }
    if (!out.seller_id) {
      const u = html.match(/"userId"\s*:\s*"?(\d{4,})/);
      if (u) out.seller_id = u[1];
    }
  }

  // 4) 信誉画像：从标签行里正则提数字
  const labels = Array.from(document.querySelectorAll(
      "[class*='item-user-info-label'], [class*='item-user-info-intro']"))
    .map(n => (n.innerText || '').trim()).filter(Boolean);
  const joined = labels.join(' ');
  const sold = joined.match(/卖出\s*(\d+)\s*件/);
  if (sold) out.seller_sold = sold[1];
  const rate = joined.match(/好评率\s*(\d+)\s*%/);
  if (rate) out.seller_rate = rate[1];

  // 地区：纯 2–6 汉字，且排除擦亮/闲鱼年数/成交/好评这类标签
  for (const l of labels) {
    if (/^[\u4e00-\u9fa5]{2,6}$/.test(l) && !/擦亮|闲鱼|卖出|好评|实名|认证|已验/.test(l)) {
      out.seller_region = l;
      break;
    }
  }
  return out;
}
"""


class Retry:
    """指数退避 + 抖动。只包裹幂等的读操作；发消息不自动重试（见下方说明）。"""

    def __init__(self, log: logging.Logger, attempts: int = 3, base: float = 2.0):
        self.log = log
        self.attempts = attempts
        self.base = base

    def __call__(self, fn, *args, what: str = "操作", **kwargs) -> Any:
        last = None
        for i in range(1, self.attempts + 1):
            try:
                return fn(*args, **kwargs)
            except Exception as e:  # noqa: BLE001  Playwright 的错误基类不统一，读操作一律可重试
                last = e
                if i == self.attempts:
                    break
                delay = self.base * (2 ** (i - 1)) + random.uniform(0, 1.5)
                ev(self.log, "retry", f"{what} 第 {i} 次失败（{type(e).__name__}），{delay:.1f}s 后重试",
                   level=logging.WARNING, error=str(e)[:200])
                time.sleep(delay)
        raise last  # type: ignore[misc]


class Session:
    def __init__(self, cfg: Config, log: logging.Logger):
        self.cfg = cfg
        self.log = log
        self._pw = None
        self._browser = None          # 只有 CDP 接管模式才会用到
        self._cdp_url = ""            # 非空表示「接管已有 Chrome」，不是自己启动
        self._own_page = None         # 接管模式下专用的标签页，不碰用户的页面
        self._work_page = None        # 流式模式下专做「进详情/聊天」的标签页
        self.ctx: BrowserContext | None = None
        # 启动时真正用的 profile 目录。必须存一份快照：登录核验拿到 unb 后
        # cfg.accounts.register() 会让 cfg.user_data_dir 指向账号目录，
        # 那时浏览器还开在旧路径上，再去读 cfg 就指错地方了（cookie 探针会失灵）。
        self.profile_dir: Path | None = None
        # 最近一次 is_logged_in() 的判定理由。调用方（控制台/日志）要能看到
        # 「到底是没 cookie，还是页面把人踢回登录页」——否则只能靠猜。
        self.last_login_note = ""
        self.retry = Retry(log)

    # ---------- 生命周期 ----------
    def __enter__(self) -> "Session":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @property
    def attached(self) -> bool:
        """True 表示这是接管的别人的浏览器，不能随手关标签页/关窗口。"""
        return bool(self._cdp_url)

    def start(self) -> None:
        b = self.cfg.browser
        self._cdp_url = str(b.get("cdp_url") or "").strip()

        if self._cdp_url:
            # 接管模式：连到已经开着的 Chrome（需带 --remote-debugging-port=9222 启动）。
            # 好处是直接用那个浏览器里现成的登录态和真实指纹，
            # 调试时你能同时在窗口里手动操作，我这边看到的是同一个页面。
            # 顺序很关键：先摘代理、再解析 ws、最后才起 Playwright 驱动，
            # 否则驱动进程已经带着 HTTP_PROXY 起来了，改环境变量就没用了。
            sanitize_proxy_env()
            ws = cdp_ws_endpoint(self._cdp_url)
            self._pw = sync_playwright().start()
            try:
                self._browser = self._pw.chromium.connect_over_cdp(ws)
            except Exception as e:  # noqa: BLE001
                self._pw.stop()
                raise RuntimeError(
                    f"接管 Chrome 失败（{self._cdp_url}）：{type(e).__name__}: {str(e)[:160]}\n"
                    f"请先用调试端口启动 Chrome：python tools/open_chrome.py"
                ) from e
            if not self._browser.contexts:
                raise RuntimeError("接管的 Chrome 没有可用上下文，请确认浏览器窗口已打开")
            self.ctx = self._browser.contexts[0]
            self.ctx.set_default_timeout(int(b["navigation_timeout_ms"]))
            ev(self.log, "session_start",
               f"已接管现有 Chrome（{self._cdp_url}），共 {len(self.ctx.pages)} 个标签页")
            return

        self._pw = sync_playwright().start()
        # 外面预设了 profile_dir 就用它（控制台切换账号时用），否则按配置算
        self.profile_dir = Path(self.profile_dir or self.cfg.user_data_dir)
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.ctx = self._pw.chromium.launch_persistent_context(
            user_data_dir=str(self.profile_dir),
            headless=bool(b["headless"]),
            slow_mo=int(b["slow_mo_ms"]),
            viewport={"width": 1440, "height": 900},
            args=["--disable-blink-features=AutomationControlled"],
        )
        self.ctx.set_default_timeout(int(b["navigation_timeout_ms"]))
        ev(self.log, "session_start", f"浏览器已启动，profile={self.profile_dir}")

    def close(self) -> None:
        try:
            # 接管模式绝不关别人的浏览器和标签页——那是用户正在用的窗口
            if self.ctx and not self.attached:
                self.ctx.close()
        finally:
            if self._pw:
                self._pw.stop()
        ev(self.log, "session_end",
           "已断开接管（你的 Chrome 未关闭）" if self.attached else "浏览器已关闭")

    @property
    def page(self) -> Page:
        assert self.ctx is not None, "Session 未启动"
        if self.attached:
            # 接管模式下 ctx.pages[0] 是用户自己的标签页，导航过去等于把人家的页面顶掉。
            # 所以单独开一个我们自己的标签，只在它上面操作。
            if self._own_page is None or self._own_page.is_closed():
                self._own_page = self.ctx.new_page()
            return self._own_page
        return self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()

    def open_work_tab(self) -> Page:
        """再开一个标签页，专门用来「进商品详情 / 聊天」，把搜索列表页留在原地。

        流式模式必须这么做：处理一条就要 goto 商品页，如果用列表页当工作页，
        滚到第几屏、筛选条件、已加载的卡片会全部作废，回来只能从头再搜一遍。
        两个标签页各干各的，列表页就能一直停在你看着的那个位置。
        """
        assert self.ctx is not None, "Session 未启动"
        if self._work_page is None or self._work_page.is_closed():
            self._work_page = self.ctx.new_page()
        return self._work_page

    def close_work_tab(self) -> None:
        if self._work_page is not None:
            try:
                if not self._work_page.is_closed():
                    self._work_page.close()
            except Exception:
                pass
            self._work_page = None

    def close_new_pages(self, before: set) -> None:
        """关掉 since 之后新开的标签页（通常是点了「聊一聊」弹出的聊天页）。

        用「快照差集」而不是 `pages[1:]`：流式模式下列表页和工作页都在 1 之后，
        按序号扫会把它们一起关掉，下一次循环就没有页面可用了。
        """
        if not self.ctx:
            return
        for pg in list(self.ctx.pages):
            if pg in before:
                continue
            try:
                pg.close()
            except Exception:
                pass

    # ---------- 登录态 ----------
    # 只认 unb：它是闲鱼/淘宝侧的「用户数字 ID」，只有真正登录后才会下发。
    #
    # 曾经把 _m_h5_tk / cookie2 / _tb_token_ 也算作登录标志，结果踩了坑：
    # 匿名访客访问首页同样会拿到 _m_h5_tk、cna、tfstk、_uab_collina 这些 cookie，
    # 于是「打开登录页 → 3 秒后判定已登录 → 关窗口」，人连二维码都没看见。
    # 实测未登录 profile 的 cookie 全表：
    #   _m_h5_tk, _m_h5_tk_enc, _uab_collina, arms_uid, cbc, cna,
    #   mtop_partitioned_detect, t, tfstk, xlly_s
    # 其中没有任何一个能代表「已登录」。
    LOGIN_COOKIE = "unb"

    def cookie_value(self, name: str) -> str:
        assert self.ctx is not None
        for c in self.ctx.cookies():
            if c["name"] == name:
                return c.get("value") or ""
        return ""

    def has_login_cookie(self) -> bool:
        """轻量判定：只读 cookie，不产生任何页面跳转。

        扫码等待期间必须用它 —— 完整判定会 goto 跳转，一旦放进轮询循环，
        就等于每隔两秒把二维码页面刷新一次，人根本扫不上。
        """
        return bool(self.cookie_value(self.LOGIN_COOKIE))

    # 登录身份 cookie。注意不能按域清：cna / _m_h5_tk / tfstk 这些设备指纹
    # 也挂在 .goofish.com 底下，按域清会让下次登录看起来「像台新机器」，
    # 反而更容易被安全验证拦下来。
    #
    # 踩过的坑：只清 unb / cookie2 / sgcookie 三个是不够的 ——
    # havana_lgc2_77 是淘宝统一登录体系的加密票据（HttpOnly），清了 unb
    # 它还在，页面一打开就静默续登并重新下发 unb，表现为「退出后点登录
    # 不用扫码直接就进去了」。所以 havana / _hvn 系列必须整族清掉。
    AUTH_COOKIES = ("unb", "cookie2", "sgcookie", "cookie17", "tracknick",
                    "_nk_", "lgc", "_l_g_", "dnk", "tt", "_tb_token_",
                    "uc1", "uc3", "uc4", "x5sec", "csg", "skt",
                    "existShopCookie", "cancelledSubSites",
                    "last_cc", "last_u_xianyu_xianyu_sdkSilent")
    # 淘宝隔三差五给 havana 系列 cookie 改名/加后缀（havana_lgc2_77、
    # havana_lgc_exp…），精确名单追不完，按前缀整族匹配。
    AUTH_COOKIE_PREFIXES = ("havana_", "_hvn_")

    def _is_auth_cookie(self, name: str) -> bool:
        return name in self.AUTH_COOKIES or any(
            name.startswith(p) for p in self.AUTH_COOKIE_PREFIXES)

    def clear_login_cookies(self) -> tuple[int, bool]:
        """退出登录：清掉闲鱼/淘宝的身份 cookie。返回 (清掉的条数, 是否退化成按域全清)。

        先按名单精确清，保住 cna / _m_h5_tk / tfstk 这类设备指纹 ——
        登录环境看起来还是「同一台机器」，下次扫码不容易被安全验证刁难。

        清完必须验一次 unb：淘宝隔三差五加新的登录 cookie，名单不可能永远全。
        万一 unb 还在，就退回「按域全清」兜底，并在日志里说清楚代价（指纹也没了）。
        宁可多清，也不能出现「点了退出、下次打开还是登录状态」。

        Chrome 127+ 起 cookie 的 value 是 App-Bound 加密的，读磁盘上的
        Cookies 库拿不到值，所以判断一律走 ctx 的实时视图。
        """
        assert self.ctx is not None
        n = 0
        for c in self.ctx.cookies():
            if not self._is_auth_cookie(c.get("name") or ""):
                continue
            try:
                self.ctx.clear_cookies(name=c["name"], domain=c["domain"])
                n += 1
            except Exception:
                pass

        if self.has_login_cookie():
            host_ok = lambda h: any(  # noqa: E731
                (h or "").lstrip(".").lower() == d
                or (h or "").lstrip(".").lower().endswith("." + d)
                for d in ("goofish.com", "taobao.com", "tmall.com",
                          "alicdn.com", "alipay.com", "taobao.net"))
            for c in self.ctx.cookies():
                if host_ok(c.get("domain")):
                    try:
                        self.ctx.clear_cookies(name=c["name"], domain=c["domain"])
                        n += 1
                    except Exception:
                        pass
            ev(self.log, "logout_wipe",
               f"名单里的 cookie 清完 unb 仍在，已按域全清（设备指纹一并清除），共 {n} 条",
               level=logging.WARNING)
            return n, True

        ev(self.log, "logout_ok", f"已清除 {n} 个身份 cookie（{self.LOGIN_COOKIE} 已消失）")
        return n, False

    # 登录弹窗独有文案（iframe 外可见的部分）。只能挑「只在登录框里出现」的词：
    # 顶上导航那个「登录」按钮文字太通用，页脚、帮助页都可能命中。
    LOGGED_OUT_MARKERS = ("短信登录", "密码登录", "请输入手机号", "获取验证码")

    # 真正的判据写成一个 JS：登录二维码是装在 iframe 里的，
    # 所以 body.innerText 永远读不到「短信登录 / 请输入手机号」，
    # 只能查弹窗容器和顶部导航入口这两处「登录态专属」的节点。
    LOGGED_OUT_JS = r"""
    () => {
      const visible = el => {
        const r = el.getBoundingClientRect();
        if (r.width <= 2 || r.height <= 2) return false;   // display:none 时为 0
        const s = getComputedStyle(el);
        // 关掉的 ant-modal 有时是 visibility:hidden / opacity:0，光看尺寸会误判
        return s.display !== "none" && s.visibility !== "hidden" && parseFloat(s.opacity || "1") > 0.05;
      };
      // 1) 登录弹窗容器（实测类名 login-modal-wrap--Tb8DyHnb / loginCon--d9IpwYeU）
      for (const el of document.querySelectorAll("[class*='login-modal-wrap'],[class*='loginCon'],[class*='login-iframe-wrap']")) {
        if (visible(el)) return "modal";
      }
      // 2) 顶部导航的「登录」入口（实测 <a class="item--xxx">登录</a>，无 href）
      for (const el of document.querySelectorAll("a,div,span,button")) {
        if ((el.innerText || "").trim() === "登录" && visible(el)) return "nav_login";
      }
      return "";
    }
    """

    def _logged_out_ui(self, page: Page | None = None, probe: int = 2000) -> bool:
        """页面上出现登录弹窗/登录入口 → 未登录。

        这是比 cookie 更硬的判据。实测踩过：unb / cookie2 / sgcookie / tracknick
        全都在、值也合法（unb=2217…377，sgcookie 122 字节，都没过期），
        但打开 /im 页面上仍然挂着登录弹窗。原因是服务端那边会话已经失效，
        cookie 只是「还没被浏览器清掉」。所以只看 cookie 必然假阳性。
        """
        p = page or self.page
        try:
            return bool(p.evaluate(self.LOGGED_OUT_JS))
        except Exception:
            # 页面正在跳转时会抛，退回文本判据
            try:
                body = p.locator("body").inner_text(timeout=probe)
            except Exception:
                return False
            return sum(1 for m in self.LOGGED_OUT_MARKERS if m in body) >= 2

    def is_logged_in(self, rounds: int = 3) -> bool:
        """完整判定：unb cookie → 是否被踢回登录页 → 页面上还有没有登录弹窗。

        会打开一次 /im，所以只适合在「进入业务前」调用，不要放进轮询。

        为什么要「最多三轮、一轮比一轮等得久」，而不是看一眼就下结论：
        持久化 profile 冷启动后第一次打开 /im，顶栏会先把「登录」入口渲染出来，
        等服务端把用户信息拉回来才换成头像。固定等 2 秒在冷机上经常抢在切换之前，
        于是「明明登录着」被判成未登录，接着开始等一个根本不用扫的码——
        2026-10-28 的现场就是这样：浏览器停在正常的聊天页，控制台却一直要求扫码。

        last_login_note 记下判定理由，由调用方写进日志，
        免得下次再出现「到底为什么判我未登录」却无从下手。
        """
        if not self.has_login_cookie():
            self.last_login_note = "profile 里没有 unb cookie"
            return False
        p = self.page
        reason = ""
        for i in range(max(1, int(rounds))):
            try:
                p.goto(self.cfg.browser["login_check_url"], wait_until="domcontentloaded")
                p.wait_for_timeout(2000 + 1500 * i)      # 2s / 3.5s / 5s
            except PWTimeout:
                reason = "打开 /im 超时"
                continue
            if any(k in p.url for k in ("login", "passport")):
                reason = f"被踢回登录页（{p.url[:60]}）"
                continue
            if self._logged_out_ui(p):
                reason = "页面上还挂着登录入口/登录弹窗"
                continue
            self.last_login_note = f"已登录（第 {i + 1} 轮确认）"
            return True
        self.last_login_note = f"{reason or '判定失败'}，{rounds} 轮都一样"
        return False

    def verify_login(self) -> bool:
        """登录后的硬验证：独立标签打开 /im，确认没有登录弹窗。

        为什么要在扫码之后单独再验一次：扫码瞬间 cookie 就下发了，
        但会话真正激活还要页面跑一轮请求，而且服务端可能因为
        「刚在手机端确认」而短暂不认这个 web 会话。
        不验这一下，就会出现「控制台说登录成功、窗口一关就没了」。
        """
        assert self.ctx is not None
        p = self.ctx.new_page()
        try:
            p.goto(self.cfg.browser["login_check_url"], wait_until="domcontentloaded")
            p.wait_for_timeout(2500)
            if self._logged_out_ui(p, probe=3000):
                return False
            # 再等一轮：有些时候弹窗是异步冒出来的
            p.wait_for_timeout(1500)
            return not self._logged_out_ui(p, probe=2000)
        except Exception:
            return False
        finally:
            try:
                p.close()
            except Exception:
                pass

    def ensure_login(self, interactive: bool = True) -> bool:
        """确保处于登录态。返回 True 表示本次是「新扫码」，False 表示「本来就有登录态」。"""
        if self.is_logged_in():
            ev(self.log, "login_ok", "登录态有效（复用 profile）")
            return False
        if not interactive:
            raise RuntimeError("登录态失效，请先运行 `run.bat login` 扫码登录")

        p = self.page
        try:
            p.goto("https://www.goofish.com/im", wait_until="domcontentloaded")
            p.wait_for_timeout(2000)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"打开登录页失败：{type(e).__name__}: {str(e)[:160]}") from e

        # 闲鱼有基础的自动化访问限制，偶尔会返回「非法访问」拦截页。
        # 真遇到就退回首页，让人手动点右上角「登录」，流程照样能走完。
        blocked = False
        try:
            body = p.locator("body").inner_text(timeout=3000)
            blocked = ("非法访问" in body) or ("正常浏览器访问" in body)
        except Exception:
            pass
        if blocked:
            ev(self.log, "login_blocked", "落到访问限制页，切回首页", level=30)
            p.goto("https://www.goofish.com/", wait_until="domcontentloaded")
            p.wait_for_timeout(1500)

        ev(self.log, "login_required",
           "需要在打开的浏览器里扫码登录"
           + (f"（判定依据：{self.last_login_note}）" if self.last_login_note else ""))
        # 这里必须用非阻塞输出：一旦控制台被人选住文字，print 会永久挂住，
        # 扫描循环连启动的机会都没有（2026-10-28 的真实故障）。
        say("\n" + "=" * 62 + "\n"
            " 请在已弹出的浏览器窗口里用【闲鱼 App】扫码登录\n"
            " · 扫码后还要在手机端点「确认登录」\n"
            " · 没看到二维码的话，点页面右上角「登录」再扫\n"
            f" · 最长等待 {self.cfg.browser['login_wait_sec']} 秒，登录成功自动继续\n"
            " · 登录成功前窗口不会关闭，也不用管控制台\n"
            + "=" * 62 + "\n")

        deadline = time.time() + int(self.cfg.browser["login_wait_sec"])
        while time.time() < deadline:
            p.wait_for_timeout(1500)
            try:
                # 先看页面（evaluate / locator 都带超时），最后才读一次 cookie。
                # 顺序不能反：ctx.cookies() 没有超时参数，浏览器一旦不响应，
                # 这个循环会静默卡死到天荒地老（2026-10-28 现场等了 10 分钟没动，
                # 页面明明停在正常的聊天页）。
                if any(k in p.url for k in ("login", "passport")):
                    continue
                # 光有 cookie 不算数：必须看到登录弹窗消失
                if self._logged_out_ui(p, probe=2500):
                    continue              # 弹窗还在，继续等（可能只是刚扫完还没跳）
                p.wait_for_timeout(1500)  # 让页面把跳转和首屏请求走完
                if self._logged_out_ui(p, probe=2500):
                    continue
                if not self.has_login_cookie():
                    continue
                ev(self.log, "login_ok", "扫码登录成功，unb 已下发，登录态写入 profile",
                   cookie=self.LOGIN_COOKIE)
                # 会话激活后再多停一会儿，别急着关浏览器——
                # 关太快会导致 cookie 已落盘但服务端会话没建立，下次打开就是未登录。
                p.wait_for_timeout(2000)
                return True
            except Exception:
                continue

        ev(self.log, "login_timeout", f"等待扫码超时，当前页面 {p.url}", level=30)
        raise TimeoutError(
            f"等待扫码登录超时（{self.cfg.browser['login_wait_sec']} 秒）。"
            f"当前页面：{p.url}"
        )

    # ---------- 检索 ----------
    def check_block(self, page: Page | None = None, where: str = "页面") -> None:
        """检查是否被弹到风控/验证页，命中就抛 BlockedError。

        参照 get_jobs 项目的教训：它在 7 分钟内连刷 297 个详情页，直接把 Boss 风控
        刷出来，之后所有关键词都被弹到安全验证页。密集访问详情页是最容易踩线的动作，
        而我们 collect 阶段恰好要逐条开详情页，所以每开一个都要过一遍这个检查。
        """
        p = page or self.page
        try:
            info = p.evaluate(BLOCK_JS)
        except Exception:
            return  # 页面正在导航/关闭时的瞬时异常，不据此判定被拦
        if not info:
            return
        if (info.get("hitUrl") or info.get("hitDom") or info.get("hitFrame")
                or info.get("hitTitle") or info.get("hitText")):
            why = []
            if info.get("hitUrl"):
                why.append("URL 跳转到验证页")
            if info.get("hitDom"):
                why.append(f"出现滑块容器 {info['hitDom']}")
            if info.get("hitFrame"):
                why.append(f"出现验证 iframe {info['hitFrame'][:60]}")
            if info.get("hitTitle"):
                why.append(f"页面标题为「{str(info.get('title'))[:24]}」"
                           f"、正文仅 {info.get('bodyLen', 0)} 字")
            if info.get("hitText"):
                why.append("正文出现验证话术")
            ev(self.log, "blocked",
               f"{where} 命中安全验证（{'、'.join(why)}）：{str(info.get('sample',''))[:100]}",
               level=logging.ERROR, where=where, detail=str(info)[:400])
            raise BlockedError(where, info)

    def _wait_cards(self, p: Page, want: int = 8, budget_sec: float = 12.0) -> int:
        """等搜索结果真正渲染出来。

        闲鱼搜索页是客户端渲染：goto 的 domcontentloaded 事件触发时页面上
        只有骨架屏，商品卡片是之后异步插入的。原来固定 wait 1.2–2.2 秒，
        实测经常只拿到 0–3 条（还会被 sitemap 链接凑数）。这里改成轮询 +
        边滚边等，拿到足够多的卡片就提前返回。
        """
        card_sel = self.cfg.browser["selectors"].get("result_card") or "a[href*='item?id=']"
        deadline = time.time() + budget_sec
        n = 0
        while time.time() < deadline:
            p.wait_for_timeout(1000)
            try:
                n = p.locator(card_sel).count()
            except Exception:
                n = 0
            if n >= want:
                break
            try:
                p.mouse.wheel(0, 1400)   # 触发懒加载，也给渲染一点时间
            except Exception:
                pass
        return n

    def search_page(self, keyword: str, page_no: int) -> list[dict]:
        url = self.cfg.search_url(keyword, page_no)
        p = self.page
        ev(self.log, "search_open", f"[{keyword}] 打开第 {page_no} 页")

        def _do():
            p.goto(url, wait_until="domcontentloaded")
            self.check_block(p, where=f"检索 {keyword} p{page_no}")
            n = self._wait_cards(p)
            # 等渲染的这十几秒里也可能被弹验证，出结果前再核一次
            self.check_block(p, where=f"检索 {keyword} p{page_no} 渲染后")
            # 再滚两屏，把首屏以下的卡片也顶出来
            for _ in range(2):
                p.mouse.wheel(0, 1600)
                p.wait_for_timeout(random.randint(600, 1100))
            ev(self.log, "search_rendered", f"[{keyword}] p{page_no} 渲染出 {n} 张卡片")
            return p.evaluate(EXTRACT_JS, self.cfg.browser["selectors"])

        items = self.retry(_do, what=f"检索 {keyword} p{page_no}") or []
        for it in items:
            it["keyword"] = keyword
        ev(self.log, "search_parsed", f"[{keyword}] p{page_no} 解析到 {len(items)} 条")
        return items

    def search_with_filters(self, keyword: str, page_no: int,
                            filters: dict | None = None) -> list[dict]:
        """打开搜索页 → 应用前端筛选 → 采集卡片。

        为什么翻页必须重新应用一遍筛选：价格区间的「确定」走的是前端 XHR，
        URL 里一个字都不带；排序/时间也是纯前端状态。goto 一个新 URL 等于把
        这些全清掉，不重放就会静默拿到「未过滤的第 2 页」——这种错误最坏，
        因为结果看起来完全正常，只是筛选失效了。
        """
        from . import uifilter

        url = self.cfg.search_url(keyword, page_no)
        p = self.page
        ev(self.log, "search_open", f"[{keyword}] 打开第 {page_no} 页")
        p.goto(url, wait_until="domcontentloaded")
        self.check_block(p, where=f"检索 {keyword} p{page_no}")
        n0 = self._wait_cards(p)
        ev(self.log, "search_rendered", f"[{keyword}] p{page_no} 渲染出 {n0} 张卡片")

        if filters:
            applied = uifilter.apply(p, filters, self.log)
            # 筛选会触发列表重建，等新结果回来再采集。
            # 这里不判断「卡片数变少」——有些筛选本来就不改变数量（比如排序）。
            n1 = self._wait_cards(p, budget_sec=12.0)
            ev(self.log, "search_filtered",
               f"[{keyword}] p{page_no} 筛选后 {n1} 张卡片，生效项 "
               f"{ {k: v for k, v in applied.items() if v in ('ok', 'already', 'noop')} }")

        self.check_block(p, where=f"检索 {keyword} p{page_no} 筛选后")
        for _ in range(2):
            p.mouse.wheel(0, 1600)
            p.wait_for_timeout(random.randint(600, 1100))

        items = p.evaluate(EXTRACT_JS, self.cfg.browser["selectors"])
        for it in items:
            it["keyword"] = keyword
        ev(self.log, "search_parsed", f"[{keyword}] p{page_no} 解析到 {len(items)} 条")
        return items

    def iter_search(self, keyword: str, page_no: int = 1,
                    filters: dict | None = None, *,
                    max_items: int = 80, batch: int = 6,
                    idle_rounds: int = 2, budget_sec: float = 300.0):
        """边滚边吐：每滚一屏就把新出现的卡片 yield 出去，不攒满整页再处理。

        跟 search_with_filters 的区别只在「什么时候交出去」：
          search_with_filters：滚完 → 一次性返回整页数组（先拿清单再干活）
          iter_search       ：渲染出 6 张就先交 6 张，滚出新的再交（边滚边干）

        这样调用方（auto 流式模式）能在页面还停在第一屏的时候就开始第一条动作，
        人肉眼能看到「列表停在这里、另一个标签页在逐条点进去」，而不是先黑屏几十秒。

        停止条件三选一：超过 max_items、连续 idle_rounds 轮滚不出新卡片（到底了）、
        超过 budget_sec。滚不动的判定用「本轮新增 0」而不是等固定秒数。
        """
        from . import uifilter

        url = self.cfg.search_url(keyword, page_no)
        p = self.page
        ev(self.log, "search_open", f"[{keyword}] 打开第 {page_no} 页（流式）")
        p.goto(url, wait_until="domcontentloaded")
        self.check_block(p, where=f"检索 {keyword} p{page_no}")
        n0 = self._wait_cards(p, want=batch, budget_sec=12.0)
        ev(self.log, "search_rendered", f"[{keyword}] p{page_no} 首屏渲染 {n0} 张卡片")

        if filters:
            applied = uifilter.apply(p, filters, self.log)
            # 筛选会重建列表，等新结果回来再开始吐，否则吐出去的是过滤前的旧卡片
            self._wait_cards(p, want=batch, budget_sec=10.0)
            ok_map = {k: v for k, v in applied.items()
                      if v in ("ok", "already", "noop")}
            # 一个都没生效时不再重复打一行 "{}"，uifilter 已经把细节报过了
            if ok_map:
                ev(self.log, "search_filtered",
                   f"[{keyword}] p{page_no} 筛选已应用 {ok_map}")

        self.check_block(p, where=f"检索 {keyword} p{page_no} 筛选后")

        seen: set[str] = set()      # 已经抽出过的商品（含还在排队没交出去的）
        pending: list[dict] = []    # 抽出来了但还没交出去
        idle = 0
        deadline = time.time() + budget_sec

        while time.time() < deadline:
            # 队列空了才去 DOM 抽新的一批。首屏通常已经把 30 张全渲染出来了，
            # 所以这里不是「一屏一屏抽」，而是「抽一次、分小批交」——
            # 目的是让列表页跟着处理进度往下滚，人能看到「正在处理第几屏」。
            if not pending:
                try:
                    cards = p.evaluate(EXTRACT_JS, self.cfg.browser["selectors"])
                except Exception as e:  # noqa: BLE001
                    ev(self.log, "stream_extract_failed", f"抽取失败，停止本页：{e}",
                       level=logging.WARNING)
                    break
                for it in cards:
                    iid = it.get("item_id") or ""
                    if not iid or iid in seen:
                        continue
                    seen.add(iid)
                    it["keyword"] = keyword
                    pending.append(it)
                ev(self.log, "stream_batch",
                   f"[{keyword}] p{page_no} 抽出 {len(pending)} 个新商品（累计 {len(seen)}）")

            if pending:
                batch_now = pending[:batch]
                del pending[:batch]
                for it in batch_now:
                    yield it

                if len(seen) >= max_items:
                    ev(self.log, "stream_limit", f"已滚到 {max_items} 个商品，停止翻更多")
                    break
                # 交完一批就把列表往下推一屏，让「滚」和「处理」是同步的。
                # 用 JS scrollBy 而不是 mouse.wheel：工作页在前台时，
                # 鼠标事件能不能落到后台的列表页上要看浏览器的焦点策略，JS 不受影响。
                try:
                    p.evaluate("(y) => window.scrollBy({top: y, behavior: 'instant'})",
                               random.randint(700, 1100))
                except Exception:
                    pass
                p.wait_for_timeout(random.randint(500, 900))
                idle = 0
                continue

            # 队列空了，等懒加载吐新的出来；等不到就是到底了
            n = self._wait_cards(p, want=len(seen) + batch, budget_sec=7.0)
            if len(seen) >= n:
                idle += 1
                if idle >= idle_rounds:
                    ev(self.log, "stream_end",
                       f"[{keyword}] p{page_no} 已到底，共 {len(seen)} 个商品")
                    break
            else:
                idle = 0

    # ---------- 历史会话（卖家去重的冷启动基线） ----------
    IM_URL = "https://www.goofish.com/im"

    def fetch_chat_peers(self, wait_sec: float = 45.0) -> dict[str, dict]:
        """从消息页拉全部历史会话，返回 {对方userId: {"cid","create_at"}}。

        `create_at` 是会话创建时间（毫秒时间戳），用来区分「真人聊过」和
        「工具自己点『聊一聊』建的空会话」——后者绝不能当成已触达，
        否则试跑一次就把卖家永久锁掉了（实测踩过：试跑 2 条后 sync-im
        把这两个卖家标成已聊过，再跑就被 `seller_already_contacted` 跳过）。

        为什么必须走消息页：闲鱼不像 Boss 直聘能用按钮文案区分「立即沟通 / 继续沟通」，
        同一件商品反复打开永远是「聊一聊」，所以去重信号只能来自卖家身份。
        而卖家身份若靠逐个商品翻详情页获得，冷启动时是空的——工具只记得自己发过的，
        用户手动在 App 里聊过的一个都不知道。消息页恰好是「我聊过谁」的全集。

        数据来源不是 HTTP 接口：DOM 上有 13 个会话项但一个 userId 都没有
        （`[class*="conversation"]` 只有昵称/最后消息/时间），
        `mtop...session.sync` 又是增量接口（只回变更的那一条）。
        真正的全量列表走 WebSocket（wss://wss-goofish.dingtalk.com/），
        帧里 body.userConvs 是数组，元素形如：
            {"singleChatUserConversation": {"singleChatConversation": {
                "cid": "39069023152@goofish",
                "pairFirst":  "0@goofish",              ← 一方
                "pairSecond": "2201234567890@goofish",  ← 另一方
                "extension": {"ownerUserId": "2201234567890"}}}}   ← 自己
        所以「对方」= pairFirst / pairSecond 里不等于自己的那个。
        """
        p = self.page
        found: dict[str, dict] = {}
        # 「我是谁」必须以登录 cookie 的 unb 为准，**不能**从帧里认。
        # 帧里 extension.ownerUserId 指的是「会话归属方」，部分会话归属方就是对方，
        # 拿它当自己会导致后面所有判定反转，把自己的 ID 当成卖家写进库
        # （实测踩过：自己的 unb 被当成卖家标记为已聊过）。
        me = str(self.cookie_value(self.LOGIN_COOKIE) or "")
        owner_votes: dict[str, int] = {}

        def on_ws(ws):
            def on_frame(payload):
                try:
                    text = payload if isinstance(payload, str) else payload.decode("utf-8", "ignore")
                    if "singleChatUserConversation" not in text:
                        return
                    obj = json.loads(text)
                    body = obj.get("body")
                    convs = body.get("userConvs") if isinstance(body, dict) else body
                    if not isinstance(convs, list):
                        return
                    for c in convs:
                        node = (c or {}).get("singleChatUserConversation") or {}
                        sc = node.get("singleChatConversation") or {}
                        if not sc:
                            continue
                        ext = sc.get("extension") or {}
                        # 兜底统计：cookie 里没有 unb 时，用帧里出现最多的 ownerUserId
                        # 当作自己（众数比「第一个」可靠，单条会话的归属方可能是对方）。
                        if ext.get("ownerUserId"):
                            ov = str(ext["ownerUserId"])
                            owner_votes[ov] = owner_votes.get(ov, 0) + 1
                        who = me or (max(owner_votes, key=owner_votes.get) if owner_votes else "")
                        a = str(sc.get("pairFirst") or "").split("@")[0]
                        b = str(sc.get("pairSecond") or "").split("@")[0]
                        peer = b if a == who else a
                        # 系统会话不是卖家：0 是系统号、100 是「通知消息」，
                        # 留着会让统计虚高，虽然不会误杀（商品详情页不存在这些 ID）。
                        # 真实闲鱼 userId 都是 10 位以上，用长度兜一道。
                        if peer and peer != who and len(peer) >= 6:
                            found[peer] = {
                                "cid": str(sc.get("cid") or ""),
                                "create_at": int(sc.get("createAt") or 0),
                            }
                except Exception:
                    pass  # 非会话帧（心跳、回执）直接忽略

            try:
                ws.on("framereceived", on_frame)
            except Exception:
                pass

        p.on("websocket", on_ws)
        ev(self.log, "im_open", "打开消息页拉历史会话（WebSocket）")
        p.goto(self.IM_URL, wait_until="domcontentloaded")

        # 帧是分批到的：会话列表往往拆在好几帧里，而且帧之间有空档。
        # 判断「拉干净了」用「连续 N 轮无增长」——阈值取 8 是有原因的：
        # 实测取 3 会在两批帧的间隙提前收工（只拿到 26/44 个会话）；
        # 取 5 仍不够稳：同一个账号连续三次 sync-im 分别拿到 43 / 45 / 50 个，
        # 少掉的那几个恰恰是「最该排除的历史卖家」，漏标就等于重复打扰。
        # 另外加一道「至少观察 min_wait 秒」：前几秒一帧都没到的时候，
        # 空转 8 轮也会被当成"稳定"而提前退出。
        deadline = time.time() + wait_sec
        started = time.time()
        min_wait = 15.0
        last_len, stable = -1, 0
        while time.time() < deadline:
            p.wait_for_timeout(1000)
            if len(found) == last_len:
                stable += 1
                if found and stable >= 8 and time.time() - started >= min_wait:
                    break
            else:
                stable, last_len = 0, len(found)

        # 最后一道保险：无论如何不能把「自己」当成卖家写进库
        if me:
            found.pop(me, None)

        ev(self.log, "im_peers", f"历史会话解析到 {len(found)} 个卖家（me={me or '未知'}）")
        return found

    # ---------- 卖家身份 ----------
    def seller_info(self, page: Page) -> dict:
        """从**商品详情页**抓卖家档案：ID、昵称、成交件数、好评率、所在地。

        为什么只能在详情页抓：搜索卡片实测全文只有
        「标题 / 发布时间 / 价格 / 想要人数 / 地区 / 卖家信用极好」六类信息，
        既没有 userId= 也没有昵称节点。所以卖家身份天然是一个
        「先过规则初筛 → 再进详情页补全」的两段式动作，不存在纯卡片方案。

        返回空 dict 说明没抓到（风控页、加载未完成、或页面改版），
        调用方据此决定是放行还是记一条 warning —— 绝不因为抓不到就丢掉商品。
        """
        try:
            sel = self.cfg.browser["selectors"]
            return page.evaluate(SELLER_JS, {
                "nick": sel.get("seller_nick") or "",
                "link": sel.get("seller_link") or "a[href*='userId=']",
            }) or {}
        except Exception:
            return {}

    def _seller_id(self, page: Page) -> str:
        """只要 ID 的场景（聊天页兜底判定）。保留薄封装，避免调用点到处改。"""
        return str(self.seller_info(page).get("seller_id") or "")

    def _enrich_interval(self) -> tuple[float, float]:
        """详情页之间的随机停顿区间（秒）。

        随机而不是固定值：固定节奏本身就是一种可识别特征，
        这点和 get_jobs 里 pauseBetweenJobs 的做法一致（它在 [wait/2, wait] 内取随机）。
        """
        v = self.cfg.glob.get("enrich_interval_sec") or [1.5, 3.5]
        try:
            lo, hi = float(v[0]), float(v[1])
        except (TypeError, ValueError, IndexError):
            lo, hi = 1.5, 3.5
        if lo < 0:
            lo = 0.0
        if hi < lo:
            lo, hi = hi, lo
        return lo, hi

    def enrich_sellers(
        self,
        items: list[dict],
        contacted_sellers: set[str] | None = None,
        max_per_seller: int = 1,
        max_open: int | None = None,
    ) -> tuple[list[dict], list[dict]]:
        """打开每个候选商品的详情页，补全卖家档案，并做同卖家去重。

        这是 `max_per_seller` 真正生效的地方。此前该参数写在 config 里、
        也出现在 filters.judge 里，但卡片阶段 seller_key 恒为空字符串，
        `if sk and ...` 直接短路 —— 配额判断从来没执行过，同一个卖家的
        5 个商品能全部进入候选。现在改为在详情页拿到真实 ID 之后判定。

        返回 (保留, 剔除)，剔除项的 reason 为：
          seller_already_contacted —— 这个卖家历史上已经打过招呼
          seller_quota             —— 本次运行中同卖家已取满 max_per_seller 条
        """
        kept: list[dict] = []
        dropped: list[dict] = []
        seen: dict[str, int] = {}
        contacted = contacted_sellers or set()
        todo = items[:max_open] if max_open else items
        lo, hi = self._enrich_interval()

        for i, it in enumerate(todo, 1):
            # 条目之间留随机间隔。get_jobs 的实测教训是 7 分钟连刷 297 个详情页
            # 直接触发风控、后续关键词全被弹验证页（约 0.7 个/秒）。
            # 我们连续开详情页的密度必须明显低于那个量级，否则等于自己撞线。
            if i > 1:
                time.sleep(random.uniform(lo, hi))

            try:
                self.page.goto(it["url"], wait_until="domcontentloaded")
                self.page.wait_for_timeout(random.randint(900, 1600))
                self.check_block(self.page, where=f"商品详情 {it.get('item_id')}")
                info = self.seller_info(self.page)
            except BlockedError:
                raise  # 被风控必须立刻上抛，不能当成「这条抓不到」继续跑
            except Exception as e:  # noqa: BLE001
                ev(self.log, "seller_probe_failed",
                   f"打开详情页失败，卖家信息留空：{it.get('item_id')}（{type(e).__name__}）",
                   level=logging.WARNING, item=it.get("item_id"))
                kept.append(it)
                continue

            sid = str(info.get("seller_id") or "")
            if not sid and not info.get("seller_name"):
                ev(self.log, "seller_probe_empty",
                   f"详情页没解析出卖家信息（可能风控/改版）：{it.get('item_id')}",
                   level=logging.WARNING, item=it.get("item_id"))
                kept.append(it)
                continue

            # 昵称可能重名，ID 才是唯一键。只抓到昵称没抓到 ID 时，用昵称降级去重，
            # 宁可偶尔误杀也不能让同一个人被反复打扰。
            key = sid or f"nick:{info.get('seller_name')}"
            it["seller_key"] = sid
            it["seller_name"] = str(info.get("seller_name") or "")
            it["seller_sold"] = str(info.get("seller_sold") or "")
            it["seller_rate"] = str(info.get("seller_rate") or "")
            it["seller_region"] = str(info.get("seller_region") or "")

            if sid and sid in contacted:
                it["reason"] = "seller_already_contacted"
                dropped.append(it)
                ev(self.log, "seller_guard", f"卖家 {sid} 已触达过，跳过 {it.get('item_id')}")
                continue
            if seen.get(key, 0) >= int(max_per_seller):
                it["reason"] = "seller_quota"
                dropped.append(it)
                ev(self.log, "seller_quota",
                   f"卖家 {it['seller_name'] or key} 本次已取满 {max_per_seller} 条，"
                   f"跳过 {it.get('item_id')}")
                continue

            seen[key] = seen.get(key, 0) + 1
            kept.append(it)
            if i % 5 == 0:
                ev(self.log, "seller_progress", f"卖家补全进度 {i}/{len(todo)}")

        ev(self.log, "seller_enriched",
           f"补全卖家信息 {len(todo)} 条：保留 {len(kept)}，剔除 {len(dropped)}"
           f"（其中已触达 {len([d for d in dropped if d.get('reason') == 'seller_already_contacted'])}、"
           f"同卖家超配 {len([d for d in dropped if d.get('reason') == 'seller_quota'])}）")
        return kept, dropped

    # ---------- 聊天页 ----------
    def _send_button(self, page: Page):
        """定位聊天页的发送按钮。

        实测（2026-10）：文案是「**发 送**」，中间有个空格，空输入框时 disabled。
        所以既要用正容忍空格，也不能靠 ant-btn 这种通用类名（页面上有十几个）。
        优先在 sendbox 容器里找，缩小范围再按文案过滤。
        """
        for scope in ("[class*='sendbox-bottom'] button",
                      "[class*='sendbox'] button",
                      "button"):
            try:
                loc = page.locator(scope).filter(has_text=re.compile(r"发\s*送"))
                if loc.count():
                    return loc.first
            except Exception:
                continue
        return None

    def _verify_sent(self, page: Page, editor, text: str) -> tuple[bool, str]:
        """发送成功 = 输入框被清空 且 消息区出现了这段话。

        只看输入框清空不够：点到别的地方、或者前端把输入吞掉，都会清空但不发。
        只看到文本不够：历史消息里可能本来就有同样的话。
        两个条件同时满足才算发出去了——远程动作宁可判失败让人复核，也不能假报成功。
        """
        key = re.sub(r"\s", "", text)[:12]
        for _ in range(20):
            page.wait_for_timeout(300)
            try:
                left = str(editor.evaluate(
                    "el => (el.value || el.innerText || el.textContent || '')") or "").strip()
            except Exception:
                left = "?"
            if left:
                continue
            try:
                body = re.sub(r"\s", "", page.locator("body").inner_text())
            except Exception:
                body = ""
            if not key or key in body:
                return True, "sent"
        return False, "sent_unverified"

    def open_chat_and_draft(
        self,
        item: dict,
        text: str,
        contacted_sellers: set[str] | None = None,
        send: bool = False,
        hold: float = 0.0,
    ) -> tuple[bool, str]:
        """打开商品页→校验卖家→点「聊一聊」→把话术填进输入框（默认不点发送）。

        send=True 时继续点「发 送」并校验真的发出去了（输入框清空 + 消息区有这段文字）。
        这是不可逆的对外动作，所以校验做双条件，失败就明确返回，绝不猜「应该发出去了」。

        刻意不点发送：最后一步留给人在浏览器里确认。
        这既是合规边界，也是实际效果最好的做法——每条消息本来就该有点人味。

        contacted_sellers: 历史上已打过招呼的卖家 ID。因为搜索卡片拿不到卖家 ID，
        「同一卖家不二次打扰」只能在这里判定——打开商品页后先抓 userId，
        命中就返回 seller_already_contacted，连「聊一聊」都不点。
        """
        p = self._work_page if (self._work_page is not None
                                and not self._work_page.is_closed()) else self.page
        sel = self.cfg.browser["selectors"]
        try:
            # enrich_sellers 通常已经打开过这个商品页，页面上就带着卖家档案。
            # 再 goto 一次既慢又白白多一次请求，所以同 URL 直接复用。
            if not (item.get("item_id") and item["item_id"] in (p.url or "")):
                p.goto(item["url"], wait_until="domcontentloaded")
                p.wait_for_timeout(random.randint(1500, 2500))
            self.check_block(p, where=f"商品详情 {item.get('item_id')}")

            # 补全/复核卖家身份。enrich_sellers 已经写过就跳过 evaluate，省一次解析。
            if not item.get("seller_key") or not item.get("seller_name"):
                info = self.seller_info(p)
                if info.get("seller_id"):
                    item["seller_key"] = str(info["seller_id"])
                if info.get("seller_name"):
                    item["seller_name"] = str(info["seller_name"])
                if info.get("seller_sold"):
                    item["seller_sold"] = str(info["seller_sold"])
                if info.get("seller_rate"):
                    item["seller_rate"] = str(info["seller_rate"])

            sid = item.get("seller_key") or ""
            if sid and contacted_sellers and sid in contacted_sellers:
                ev(self.log, "seller_guard", f"卖家 {sid} 已触达过，跳过 {item.get('item_id')}")
                return False, "seller_already_contacted"

            before = set(self.ctx.pages) if self.ctx else set()
            entry = p.locator(sel["chat_entry"]).first
            if not entry.count():
                return False, "chat_entry_not_found"
            entry.click()

            # 可能新开标签页
            new_page = None
            if self.ctx:
                for _ in range(6):
                    p.wait_for_timeout(500)
                    added = [x for x in self.ctx.pages if x not in before]
                    if added:
                        new_page = added[0]
                        break
            target = new_page or p
            target.wait_for_timeout(random.randint(1200, 2000))

            # 点「聊一聊」是这一轮里最容易踩线的动作：短时间里反复开聊天页，
            # 闲鱼会把验证墙弹在**聊天页**上（商品页和搜索页反而是干净的）。
            # 之前只在商品页查过风控，于是验证页被当成「找不到输入框」，
            # 程序既不报被拦也不停手，一条接一条白点 8 次，等于把风控喂得更饱。
            if new_page is not None:
                self._check_chat_block(target, f"聊天页 {item.get('item_id')}", item)

            # 没开出新标签页，多半是「聊一聊」根本不是开新页的形态（或者点了没反应）。
            # 这种情况在商品页上找聊天输入框必然落空，如实报出来比报错成
            # chat_editor_not_found 更能指向真正的原因。
            if new_page is None:
                ev(self.log, "chat_page_missing",
                   f"点开「聊一聊」后没有新标签页，仍在 {target.url[:80]}",
                   level=logging.WARNING, item=item.get("item_id"))

            # 聊天页也能补抓一次卖家档案（商品页偶尔是纯图墙/未渲染完，抓不到）
            if not item.get("seller_key") or not item.get("seller_name"):
                info2 = self.seller_info(target)
                if info2.get("seller_id"):
                    item["seller_key"] = str(info2["seller_id"])
                if info2.get("seller_name"):
                    item["seller_name"] = str(info2["seller_name"])
                sid2 = item.get("seller_key") or ""
                if sid2 and contacted_sellers and sid2 in contacted_sellers:
                    ev(self.log, "seller_guard", f"卖家 {sid2} 已触达过，跳过 {item.get('item_id')}")
                    return False, "seller_already_contacted"

            editor = None
            # 聊天输入框在闲鱼有几种形态（textarea / contenteditable / role=textbox），
            # 部署时很容易只命中一种，所以按顺序兜底。
            # 判定条件比原来多加两条（学 get_jobs）：count() 只能说明节点存在于 DOM，
            # 页面里常驻一个隐藏的镜像输入框，只判断 count 会选中它、点上去毫无反应。
            for s in (sel["chat_editor"], "textarea", "[contenteditable='true']",
                      "div[role='textbox']", "[class*='editor'] [contenteditable]"):
                if not s:
                    continue
                try:
                    loc = target.locator(s).first
                    if not loc.count():
                        continue
                    if not (loc.is_visible() and loc.is_editable()):
                        continue
                    editor = loc
                    ev(self.log, "chat_editor_found", f"聊天输入框命中：{s}")
                    break
                except Exception:
                    continue
            if editor is None:
                # 再查一次风控：验证页有时比输入框晚一步出现，
                # 上面那次 check_block 可能扑空（iframe 还在加载）。
                self._check_chat_block(target, f"聊天页 {item.get('item_id')}", item)
                self._dump_chat_failure(target, item)
                return False, ("chat_page_not_opened" if new_page is None
                               else "chat_editor_not_found")

            editor.click()
            # 按标签分流：textarea 用 fill（写 value + 触发 input），
            # contenteditable 用真实键盘输入（走 CDP Input.insertText，比赋 innerText 更像人）。
            tag = str(editor.evaluate("el => el.tagName.toLowerCase()") or "")
            if tag in ("textarea", "input"):
                editor.fill(text)
            else:
                target.keyboard.insert_text(text)
                try:
                    typed = str(editor.evaluate(
                        "el => (el.innerText || el.textContent || '')") or "").strip()
                    if not typed:
                        # 少数前端框架会吞掉 insertText，退回 JS 赋值并派发 input 事件，
                        # 让受控组件感知到变化（这是 get_jobs 在 contenteditable 上的做法）
                        editor.evaluate(
                            "(el, msg) => { el.innerText = msg;"
                            " el.dispatchEvent(new Event('input', {bubbles: true})); }",
                            text,
                        )
                        ev(self.log, "editor_fallback",
                           "insert_text 没写进 contenteditable，已改用 JS 赋值 + 派发 input")
                except Exception:
                    pass

            # 读回校验：必须确认输入框里真的有内容。
            # 不做这一步的话，「返回成功但实际没填」会拖到人工确认那一刻才暴露，
            # 而那时人已经切到浏览器在等，体验最差。
            try:
                final = str(editor.evaluate(
                    "el => (el.value || el.innerText || el.textContent || '')") or "").strip()
            except Exception:
                final = ""
            if not final:
                return False, "chat_editor_empty_after_fill"

            if not send:
                # 试跑观察用：填完不走，停在这里让人看到「字已经进输入框了、
                # 但按钮没被点」。不等就直接关页面的话，人眼只会看到一闪。
                if hold > 0:
                    ev(self.log, "draft_hold",
                       f"话术已填入，停留 {hold:.1f}s 供观察（不会发送）")
                    target.wait_for_timeout(int(hold * 1000))
                return True, f"drafted:{target.url[:80]}"

            # ---------- 真发送 ----------
            btn = self._send_button(target)
            if btn is None:
                return False, "send_button_not_found"

            # 刚填完时按钮可能还是 disabled（前端要等校验通过才解禁）
            for _ in range(20):
                try:
                    if not btn.is_disabled():
                        break
                except Exception:
                    break
                target.wait_for_timeout(150)
            try:
                if btn.is_disabled():
                    return False, "send_button_disabled"
            except Exception:
                pass

            btn.click()
            ok, det = self._verify_sent(target, editor, text)
            if ok:
                ev(self.log, "sent", f"已发送 → {item.get('item_id')} 卖家 "
                                     f"{item.get('seller_name') or item.get('seller_key')}",
                   item=item.get("item_id"), seller=item.get("seller_key", ""))
                return True, f"sent:{target.url[:80]}"
            return False, det
        except BlockedError:
            raise  # 风控要上抛，返回 False 会被当成「这一条失败」，然后继续撞下一条
        except PWTimeout as e:
            return False, f"timeout:{str(e)[:120]}"
        except Exception as e:  # noqa: BLE001
            return False, f"error:{type(e).__name__}:{str(e)[:120]}"

    # 聊天页失败现场的配额：一轮最多留 2 份。
    # 连败 8 次不该写出 8 份一模一样的现场，头两份足够定位问题。
    _FAIL_DUMP_MAX = 2

    def _check_chat_block(self, p: Page, where: str, item: dict) -> None:
        """聊天页的风控检查：命中时先把现场存下来，再把异常抛出去。

        BlockedError 一抛，auto.run 的 finally 立刻 close_new_pages，
        聊天页就没了。不在这里留证据，事后只剩一行「命中安全验证」，
        看不到是滑块、punish 页还是整页 iframe——而这三者的处理办法完全不同。
        """
        try:
            self.check_block(p, where=where)
        except BlockedError:
            self._dump_chat_failure(p, item)
            raise

    def _dump_chat_failure(self, p: Page, item: dict) -> None:
        """聊天页找不到输入框时，把现场存下来再返回。

        这类失败最难查：日志里只有一句 chat_editor_not_found，看不出到底是
        安全验证、页面改版、还是「聊一聊」根本没开出聊天页。只靠猜改选择器，
        改错一次就要再被抓一轮。存下截图 + DOM + 各候选选择器的探测结果，
        下次照着它改，一次就能对上。

        位置放 logs/ 而不是 out/：out/ 是给用户看的报告，logs/ 是排障现场，
        两者混在一起，久了谁都找不到东西。
        """
        n = getattr(self, "_fail_dumps", 0)
        if n >= self._FAIL_DUMP_MAX:
            return
        self._fail_dumps = n + 1

        stamp = time.strftime("%m%d_%H%M%S")
        base = self.cfg.log_dir / f"chat_fail_{stamp}_{item.get('item_id') or 'x'}"

        try:
            p.screenshot(path=f"{base}.png")
        except Exception:
            pass

        # 逐个候选选择器探一遍：count 有但 visible 为 False，说明是隐藏的镜像框；
        # count 为 0 才是真的改版。两种情况的修法完全不同，必须分开记录。
        probe: dict[str, Any] = {}
        for s in (self.cfg.browser["selectors"].get("chat_editor", ""), "textarea",
                  "[contenteditable='true']", "div[role='textbox']",
                  "[class*='editor'] [contenteditable]"):
            if not s:
                continue
            try:
                loc = p.locator(s).first
                c = loc.count()
                probe[s] = {"count": c,
                            "visible": bool(loc.is_visible()) if c else False,
                            "editable": bool(loc.is_editable()) if c else False}
            except Exception as e:  # noqa: BLE001
                probe[s] = {"err": type(e).__name__}

        try:
            body = re.sub(r"\s+", " ", p.locator("body").inner_text())[:600]
        except Exception:
            body = ""

        try:
            block = p.evaluate(BLOCK_JS)
        except Exception:
            block = {}

        try:
            page_title = p.title()
        except Exception:
            page_title = ""

        meta = {
            "item_id": item.get("item_id"),
            "title": item.get("title"),
            "url": p.url,
            "page_title": page_title,
            "editor_probe": probe,
            "block_info": block,
            "body": body,
            "all_pages": [pg.url for pg in (self.ctx.pages if self.ctx else [])],
        }
        try:
            (self.cfg.log_dir / f"chat_fail_{stamp}_{item.get('item_id') or 'x'}.json"
             ).write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            (self.cfg.log_dir / f"chat_fail_{stamp}_{item.get('item_id') or 'x'}.html"
             ).write_text(p.content(), encoding="utf-8")
        except Exception:
            pass

        ev(self.log, "chat_fail_dump",
           f"失败现场已存：{base.name}.png / .json（聊天页 {p.url[:70]}，"
           f"标题「{str(meta.get('page_title'))[:24]}」）",
           level=logging.WARNING, item=item.get("item_id"), detail=str(probe)[:300])

    def dump_debug(self, keyword: str) -> Path:
        """页面结构变了的时候，先把现场存下来再改选择器。

        必须等结果渲染完再抓，否则存下来的是骨架屏，照着它改选择器会改错。
        """
        p = self.page
        p.goto(self.cfg.search_url(keyword, 1), wait_until="domcontentloaded")
        n = self._wait_cards(p)

        stamp = int(time.time())
        out = self.cfg.out_dir / f"debug_{stamp}.html"
        out.write_text(p.content(), encoding="utf-8")

        strict = self.cfg.browser["selectors"].get("result_card") or "a[href*='item?id=']"
        meta = self.cfg.out_dir / f"debug_{stamp}.json"
        meta.write_text(
            json.dumps(
                {
                    "url": p.url,
                    "title": p.title(),
                    "cards": n,                                   # 等待后渲染出的卡片数
                    "cards_strict": p.locator(strict).count(),     # 严格选择器命中数
                    "cards_loose": p.locator("a[href*='item']").count(),  # 宽松写法（含 sitemap，仅对照）
                    "sample": p.evaluate(EXTRACT_JS, self.cfg.browser["selectors"])[:3],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return out
