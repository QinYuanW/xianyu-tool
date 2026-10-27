"""把「我聊过谁」从闲鱼消息页同步进本地库。

为什么要单独一个模块：CLI 的 `sync-im` 和控制台的「同步历史会话」按钮是同一件事，
逻辑分两份必然会漂——一边修了空会话误判、另一边还在把试跑过的卖家永久锁死。
所以真正的流程只写在这里，两边都调 sync_history()。

背景：去重只看 `sellers.contact_cnt`，而这个字段只有工具自己发消息成功才写。
用户在使用工具之前手动打过招呼的卖家，工具完全不知道，首轮会再打扰一遍。
本模块就是补这个基线——闲鱼没有「已沟通」这种按钮文案可判断，只能靠消息页
的会话列表反推「我跟这些人聊过」。
"""
from __future__ import annotations

from datetime import datetime

from .logger import ev


def self_opened(create_at_ms: int, act_ts: str, tol: float = 180.0) -> bool:
    """这个会话是不是工具自己点「聊一聊」建出来的空会话？

    判据：会话创建时间与工具某一次「只打开/只填话术」的时间差在容差内。
    调用方还需保证该卖家从没真发成功过（见 Store.draft_only_sellers）。

    为什么需要：点「聊一聊」在闲鱼侧就是建了一个真实会话，一个字没发也算。
    不排除的话，试跑一遍就等于把这些卖家永久锁成「已触达」。
    """
    if not create_at_ms or not act_ts:
        return False
    try:
        conv = int(create_at_ms) / 1000.0
        act = datetime.fromisoformat(str(act_ts)).timestamp()
    except (TypeError, ValueError):
        return False
    return abs(conv - act) <= tol


def sync_history(cfg, sess, store, log, progress=None) -> dict:
    """拉消息页会话 → 标记已聊过 → 清掉误标记的空会话。**幂等**。

    返回一个可直接展示的摘要 dict：
        {"peers": 解析到的会话数, "marked": 本次新增标记,
         "already": 之前就标过的, "self_made": 跳过的工具自建空会话,
         "reset": 放回未触达的数量, "purged": 清掉的系统号,
         "total": 累计已聊过卖家}

    progress: 可选回调 progress(str)，给控制台推日志用。
    """
    def say(msg: str, level: int = 20):
        ev(log, "sync_im", msg, level=level)
        if progress:
            progress(msg)

    say("读取消息页会话列表（要滚到底，约 15~45 秒）")
    peers = sess.fetch_chat_peers()
    if not peers:
        raise RuntimeError(
            "没从消息页解析到任何历史会话。可能原因：这个账号确实没有聊天记录、"
            "消息页改版导致 WebSocket 帧结构变化、或页面没加载完（重跑一次通常就好）。")

    # 先摘掉「工具自己造出来的空会话」：手动点「聊一聊」就会在闲鱼侧建会话，
    # 哪怕一个字都没发。不排除的话，试跑一遍就等于把这些卖家永久锁成「已触达」。
    drafts = store.draft_only_sellers()
    keep: list[str] = []
    self_made: list[str] = []
    for peer, info in peers.items():
        stamps = drafts.get(peer) or []
        # 任一一次「只打开/只填话术」的时间与会话创建时间对得上就算：
        # 同一个卖家被试跑多次时，闲鱼只建一次会话，后面的动作时间
        # 离 createAt 很远，只比最近一次会漏判。
        if any(self_opened(info.get("create_at") or 0, ts) for ts in stamps):
            self_made.append(peer)
        else:
            keep.append(peer)

    new_cnt = store.mark_history_contacted(keep)
    old_cnt = len(keep) - new_cnt
    # 顺带把历史上被误标的空会话放回「未触达」：它们一条消息都没发出去，
    # 却因为建了会话而被永久锁死，用户会看到「这商品怎么永远不发」。
    reset_n = store.unmark_draft_only(self_made)
    me = str(sess.cookie_value(sess.LOGIN_COOKIE) or "")
    purged = store.purge_system_sellers(me)
    total = store.count_contacted_sellers()

    say(f"同步完成：会话 {len(peers)} 个，新增标记 {new_cnt}，累计已聊过 {total}")
    if self_made:
        say(f"跳过工具自建的空会话 {len(self_made)} 个"
            + (f"（其中 {reset_n} 个被放回未触达）" if reset_n else ""))

    return {
        "peers": len(peers),
        "marked": new_cnt,
        "already": old_cnt,
        "self_made": len(self_made),
        "reset": reset_n,
        "purged": purged,
        "total": total,
    }
