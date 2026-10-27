"""用调试端口启动 Chrome，让本工具通过 CDP 接管它。

为什么要这个而不是直接跑 Playwright：
  - 接管模式下我用的是**你眼前这个 Chrome**，你手动点、我脚本点，看到的是同一个页面，
    调试选择器时不用再猜「我这边和你那边是不是一样」。
  - 用的是这个浏览器里现成的登录态和真实指纹，比再开一套私有 profile 更接近真实使用。

三种 profile：
  --profile playwright  复用本项目 .state/profile（**保留已扫码的登录态**，推荐先用这个）
  --profile real        你的日常 Chrome profile（登录态直接可用，但必须先完全退出 Chrome）
  --profile debug       独立目录 .state/chrome-debug（不碰任何现有数据，要重新扫码）

用法：
  python tools/open_chrome.py                      # 默认 playwright，端口 9222
  python tools/open_chrome.py --profile real
  python tools/open_chrome.py --port 9333

启动后把 config.yaml 里 browser.cdp_url 设为 http://127.0.0.1:9222 即可接管。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/usr/bin/google-chrome",
]


def find_browser() -> str:
    for p in CHROME_CANDIDATES:
        if p and Path(p).exists():
            return p
    raise SystemExit("没找到 Chrome/Edge，请手动用 --exe 指定可执行文件路径")


def profile_dir(kind: str) -> Path:
    if kind == "playwright":
        return (ROOT / ".state" / "profile").resolve()
    if kind == "debug":
        return (ROOT / ".state" / "chrome-debug").resolve()
    # real：Windows 上 Chrome 的默认用户数据目录
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        return Path(local) / "Google" / "Chrome" / "User Data"
    raise SystemExit("无法定位日常 Chrome profile，请用 --user-data-dir 指定")


def port_ready(port: int) -> dict | None:
    # 关键：显式不走代理。本机设了 HTTP_PROXY 时，连 127.0.0.1 也会被转发，
    # 拿到的是代理的 502，看起来像「Chrome 没起来」，其实是自己打自己。
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/json/version", timeout=1.5) as r:
            return json.loads(r.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, json.JSONDecodeError):
        return None


def launch_detached(cmd: list[str]) -> subprocess.Popen:
    """让 Chrome 脱离当前进程树。

    不这样做的话，启动它的那个终端/宿主进程一退出，Chrome 会被一并回收，
    调试端口随即消失（表现为「刚才还通，下一步就 ECONNREFUSED」）。
    """
    kwargs: dict = {"close_fds": True}
    if os.name == "nt":
        kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(cmd, **kwargs)


def chrome_running() -> bool:
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq chrome.exe"],
            capture_output=True, text=True, timeout=8,
        ).stdout
        return out.lower().count("chrome.exe") > 0
    except Exception:
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description="用调试端口启动 Chrome 供工具接管")
    ap.add_argument("--profile", default="playwright", choices=["playwright", "real", "debug"])
    ap.add_argument("--port", type=int, default=9222)
    ap.add_argument("--user-data-dir", default="")
    ap.add_argument("--exe", default="")
    args = ap.parse_args()

    ver = port_ready(args.port)
    if ver:
        print(f"端口 {args.port} 已经在监听，无需重复启动。")
        print(f"  浏览器: {ver.get('Browser')}")
        print(f"  接管地址: http://127.0.0.1:{args.port}")
        return 0

    exe = args.exe or find_browser()
    udd = Path(args.user_data_dir).resolve() if args.user_data_dir else profile_dir(args.profile)

    if args.profile == "real" and chrome_running():
        print("检测到 Chrome 正在运行。用日常 profile 开调试端口，必须先把 Chrome 完全退出")
        print("（右上角关闭不够，托盘/后台进程也要退，任务管理器里确认没有 chrome.exe）。")
        print("或者改用：python tools/open_chrome.py --profile playwright")
        return 2

    udd.mkdir(parents=True, exist_ok=True)
    cmd = [
        exe,
        f"--remote-debugging-port={args.port}",
        f"--user-data-dir={udd}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=Translate",
        "about:blank",
    ]
    print(f"启动 {Path(exe).name}   profile={udd}")
    proc = launch_detached(cmd)

    deadline = time.time() + 20
    while time.time() < deadline:
        ver = port_ready(args.port)
        if ver:
            print("\n调试端口已就绪")
            print(f"  浏览器: {ver.get('Browser')}")
            print(f"  接管地址: http://127.0.0.1:{args.port}")
            print("\n跑一下自检：")
            print(f"  run.bat collect --cdp http://127.0.0.1:{args.port}")
            print("\n也可以把 config.yaml 固化成：")
            print("  browser:")
            print(f'    cdp_url: "http://127.0.0.1:{args.port}"')
            print("\n用完直接关掉 Chrome 窗口即可。")
            return 0
        if proc.poll() is not None:
            print(f"\nChrome 启动后立即退出（退出码 {proc.returncode}）。常见原因：")
            print("  · 该 profile 已被另一个 Chrome 占用 → 换 --profile debug，或先完全退出 Chrome")
            print("  · 该 profile 是别的浏览器版本创建的 → 同样换 --profile debug")
            return 1
        time.sleep(0.8)

    print("\n20 秒内没等到调试端口。常见原因：")
    print("  1. 该 profile 已被一个正在运行的 Chrome 占用 → 先完全退出 Chrome")
    print("  2. 端口被占用 → 换 --port 9333")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
