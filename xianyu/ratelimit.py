"""节奏控制：把「操作密度」压到人类手速区间，而不是机器全速。

三层限制叠加：
  1. 单次运行上限      max_chats_per_run
  2. 当日累计上限      max_chats_per_day（跨进程，读 SQLite actions 表）
  3. 操作间隔 + 抖动   min/max_interval_sec，随机取值而非固定值
  4. 周期性长冷却      cooldown_every_n 次后强制休息 cooldown_seconds

抖动（jitter）是必须的：固定 60 秒间隔本身就是一种机器特征。
"""
from __future__ import annotations

import random
import time
from typing import Callable

from .logger import ev
import logging


class Pacer:
    def __init__(self, outreach: dict, today_count: int, log: logging.Logger,
                 run_limit: int | None = None):
        self.o = outreach
        self.log = log
        self.count_run = 0
        self.count_day = today_count
        self._since_cooldown = 0
        # 单次上限只能有一个口径。表单「最多发送」/`--limit` 是用户当场填的，
        # 它才是「本次最多发几条」的答案；config 的 max_chats_per_run 只是
        # 没指定时的兜底。
        # 之前两个数字各管一段：页面填 10 在 task.max_send 上生效，可 pacer
        # 手里还攥着 config 的 6，发到第 6 条就被 pacer 拦下，日志写「已达
        # 单次运行上限 6」——看起来就是「填 10 却只发 6」（2026-10-28 现场）。
        self.run_limit = int(run_limit if run_limit is not None
                             else self.o["max_chats_per_run"])

    # ---- 配额检查 ----
    def can_proceed(self) -> tuple[bool, str]:
        if self.count_run >= self.run_limit:
            return False, f"已达单次运行上限 {self.run_limit} 条"
        if self.count_day >= int(self.o["max_chats_per_day"]):
            return False, f"已达当日上限 {self.o['max_chats_per_day']}"
        return True, ""

    # ---- 发送前等待 ----
    def wait(self) -> None:
        lo = float(self.o["min_interval_sec"])
        hi = max(lo, float(self.o["max_interval_sec"]))
        if self.count_run == 0:
            return  # 第一次不等待
        delay = random.uniform(lo, hi)
        every_n = int(self.o.get("cooldown_every_n") or 0)
        if every_n and self._since_cooldown >= every_n:
            cooldown = float(self.o.get("cooldown_seconds") or 0)
            self._since_cooldown = 0
            if cooldown > 0:
                ev(self.log, "cooldown", f"连续 {every_n} 次操作，冷却 {cooldown:.0f}s")
                _sleep_interruptible(cooldown)
        ev(self.log, "pace_wait", f"等待 {delay:.0f}s 后进行下一次操作")
        _sleep_interruptible(delay)

    def record(self) -> None:
        self.count_run += 1
        self.count_day += 1
        self._since_cooldown += 1


def _sleep_interruptible(seconds: float, on_tick: Callable[[], None] | None = None) -> None:
    """可被 Ctrl+C 打断的等待。分批 sleep，避免一次性 sleep 导致中断响应迟滞。"""
    end = time.monotonic() + seconds
    while True:
        left = end - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(left, 0.5))
        if on_tick:
            on_tick()
