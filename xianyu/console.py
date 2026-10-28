"""控制台输出：主流程写 stdout 绝不能被窗口卡住。

踩过的坑（2026-10-28）：Windows 控制台一旦被点住、或框选了文字（QuickEdit
进入选择态），控制台就不再消费输出缓冲区，任何往 stdout 写东西的线程直接挂死。
而这程序「请扫码」的提示正好写在 browser-owner 线程上——人在黑窗口里一选文字，
登录线程就跟着停摆，连 180 秒超时都没设上，页面上表现成「扫了码没反应」。

两级处理：
1. disable_quickedit()：关掉控制台的快速编辑，从源头不让它进入选择态；
2. say()：输出丢给后台 daemon 线程去写，队列满了就丢，调用方永不阻塞。

注意：这里只用于「后台线程里的提示」。CLI 里给人看的交互提示（main.py 的
逐条确认）仍然直接用 print —— 那里本来就是人在看控制台，卡住也该卡住。
"""
from __future__ import annotations

import queue
import sys
import threading

_Q: "queue.Queue[str]" = queue.Queue(maxsize=200)
_LOCK = threading.Lock()
_STARTED = False


def _writer() -> None:
    while True:
        text = _Q.get()
        try:
            sys.stdout.write(text)
            sys.stdout.flush()
        except Exception:  # noqa: BLE001
            pass          # 窗口没了就闭嘴，绝不能把主流程一起带走


def _ensure_writer() -> None:
    global _STARTED
    if _STARTED:
        return
    with _LOCK:
        if _STARTED:
            return
        threading.Thread(target=_writer, name="console-writer", daemon=True).start()
        _STARTED = True


def say(*parts, sep: str = " ", end: str = "\n") -> None:
    """非阻塞打印：调用方立即返回，真正的写由后台线程做。

    控制台卡死时队列会积压，满了就丢新行——宁可少打几行提示，
    也不能让业务线程陪着控制台一起停。
    """
    _ensure_writer()
    text = sep.join(str(p) for p in parts) + end
    try:
        _Q.put_nowait(text)
    except queue.Full:
        pass


def disable_quickedit() -> bool:
    """关掉 Windows 控制台的快速编辑（选中即冻结输出）。

    只影响当前控制台实例，不写注册表。失败（非 Windows、无控制台、
    输出被重定向到管道）就返回 False，什么都没发生。
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        h = k32.GetStdHandle(-10)          # STD_INPUT_HANDLE
        if h in (None, 0, -1):
            return False
        mode = wintypes.DWORD()
        if not k32.GetConsoleMode(h, ctypes.byref(mode)):
            return False                   # 没有控制台（被重定向/pyinstaller）
        ENABLE_EXTENDED_FLAGS = 0x0080
        ENABLE_QUICK_EDIT = 0x0040
        new = (mode.value | ENABLE_EXTENDED_FLAGS) & ~ENABLE_QUICK_EDIT
        return bool(k32.SetConsoleMode(h, new))
    except Exception:  # noqa: BLE001
        return False
