"""状态库：跨次运行的去重、历史与配额计数。

三张表：
  items      —— 见过的商品（按 item_id 唯一），记录每次检索命中的情况
  sellers    —— 已触达过的卖家（按 seller_key 唯一），防止同一个卖家被反复打扰
  actions    —— 每一次真实发生的操作流水，用于统计当日配额、复盘失败原因

用 SQLite 而不是 JSON：进程被 Ctrl+C 杀掉也不会写坏，且天然支持断点续跑。
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    item_id      TEXT PRIMARY KEY,
    keyword      TEXT,
    title        TEXT,
    price        REAL,
    seller_key   TEXT,
    url          TEXT,
    status       TEXT DEFAULT 'new',   -- new / accepted / rejected / drafted / skipped
    reason       TEXT,
    first_seen   TEXT,
    last_seen    TEXT
);
CREATE TABLE IF NOT EXISTS sellers (
    seller_key   TEXT PRIMARY KEY,
    seller_name  TEXT,
    contact_cnt  INTEGER DEFAULT 0,
    last_contact TEXT
);
CREATE TABLE IF NOT EXISTS actions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           TEXT,
    item_id      TEXT,
    seller_key   TEXT,
    action       TEXT,   -- draft_open / confirmed / aborted / failed
    ok           INTEGER,
    detail       TEXT
);
CREATE INDEX IF NOT EXISTS idx_actions_ts ON actions(ts);
"""


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


class Store:
    def __init__(self, path: Path):
        self.conn = sqlite3.connect(str(path), timeout=10)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # ---------- items ----------
    def item_status(self, item_id: str) -> str | None:
        row = self.conn.execute("SELECT status FROM items WHERE item_id=?", (item_id,)).fetchone()
        return row["status"] if row else None

    def touch_item(self, item: dict, keyword: str) -> None:
        self.conn.execute(
            """INSERT INTO items(item_id, keyword, title, price, seller_key, url, first_seen, last_seen)
               VALUES(?,?,?,?,?,?,?,?)
               ON CONFLICT(item_id) DO UPDATE SET last_seen=excluded.last_seen""",
            (
                item["item_id"], keyword, item.get("title"), item.get("price"),
                item.get("seller_key"), item.get("url"), _now(), _now(),
            ),
        )
        self.conn.commit()

    def set_item_status(self, item_id: str, status: str, reason: str = "") -> None:
        self.conn.execute(
            "UPDATE items SET status=?, reason=? WHERE item_id=?", (status, reason, item_id)
        )
        self.conn.commit()

    # ---------- sellers ----------
    def seller_seen(self, seller_key: str) -> bool:
        if not seller_key:
            return False
        row = self.conn.execute(
            "SELECT contact_cnt FROM sellers WHERE seller_key=?", (seller_key,)
        ).fetchone()
        return bool(row and row["contact_cnt"] > 0)

    def remember_seller(self, seller_key: str, seller_name: str = "") -> None:
        """只登记卖家档案（昵称），**不动触达计数**。

        和 bump_seller 的区别很关键：contact_cnt 表示「真的发过消息」，
        是 _contacted_sellers() 判断「这人已打过招呼」的唯一依据。
        collect 阶段只是把昵称存下来供报告使用，如果误用 bump_seller，
        会把 contact_cnt 顶到 1，下一轮 collect 就会把整批卖家当成已触达
        全部跳过 —— 表现为「跑着跑着候选突然变 0」。
        """
        if not seller_key:
            return
        self.conn.execute(
            """INSERT INTO sellers(seller_key, seller_name, contact_cnt, last_contact)
               VALUES(?,?,0,'')
               ON CONFLICT(seller_key) DO UPDATE SET
                 seller_name = COALESCE(NULLIF(excluded.seller_name,''), seller_name)""",
            (seller_key, seller_name),
        )
        self.conn.commit()

    def draft_only_sellers(self) -> dict[str, list[str]]:
        """只「打开过 / 填过话术」、从没真发成功的卖家 → {seller_key: [所有动作时间]}。

        为什么需要它：点「聊一聊」这个动作本身就会在闲鱼侧建一个真实会话，
        哪怕话术一个字都没发出去。下次 sync-im 从消息页拉回来，会把这个空会话
        当成「已经聊过」，于是同一批商品再跑就被 `seller_already_contacted` 跳过。
        实测后果：试跑 2 条 → sync-im → 再跑，这 2 条直接被跳过，用户会以为程序坏了。

        返回**全部**时间而不是最近一次：同一个卖家被试跑多次时，闲鱼只在第一次
        点「聊一聊」时建会话，之后是复用。若只比最近一次，第二次试跑后
        createAt 就对不上了（实测差 8 分钟 → 被误判成真人会话）。

        配合会话 createAt 就能精确识别哪些会话是工具造的，不该计入触达基线。
        """
        rows = self.conn.execute(
            """SELECT a.seller_key AS k, a.ts AS ts
                 FROM actions a
                WHERE a.action IN ('draft_only', 'draft_open')
                  AND COALESCE(a.seller_key, '') <> ''
                  AND NOT EXISTS (
                        SELECT 1 FROM actions b
                         WHERE b.seller_key = a.seller_key AND b.ok = 1
                           AND b.action IN ('auto_sent', 'confirmed'))
                ORDER BY a.ts"""
        ).fetchall()
        out: dict[str, list[str]] = {}
        for r in rows:
            out.setdefault(r["k"], []).append(r["ts"])
        return out

    def purge_system_sellers(self, me: str = "") -> int:
        """清掉误写进来的「系统号」和「自己」，返回删除行数。

        0 / -1 / 100 是闲鱼的通知类会话，用户自己的 unb 也在早年某次解析里
        被当过卖家写进来过。它们 contact_cnt 都是 0，本来就不会误杀候选，
        但会污染看板的「卖家」列表和累计数，所以顺手清掉。

        只删 contact_cnt=0 的：万一哪天真给某个 ID 发过消息（虽然不可能），
        删掉会丢真实的去重依据，宁可留一条噪音。
        """
        bad = ["0", "-1", "100"]
        if me:
            bad.append(str(me))
        cur = self.conn.execute(
            "DELETE FROM sellers WHERE contact_cnt = 0 AND seller_key IN ({})".format(
                ",".join("?" * len(bad))), bad)
        self.conn.commit()
        return cur.rowcount or 0

    def unmark_draft_only(self, seller_keys: list[str]) -> int:
        """把「只有空会话、从未真发成功」的卖家放回未触达，返回改动行数。

        背景：点「聊一聊」在闲鱼侧就是个真实会话，一个字没发也算。历史版本
        把它当成了「已聊过」，于是这些卖家被永久锁死——再也不会收到消息，
        而用户以为程序在正常跑。

        安全性：只动那些**一条 auto_sent/confirmed 都没有**的卖家。真人手动聊过
        的卖家会因为会话创建时间早于工具动作而被排除，不会进这个列表；
        真发过消息的卖家有流水，也不会被归零。
        """
        keys = [str(k) for k in seller_keys if k]
        if not keys:
            return 0
        n = 0
        for i in range(0, len(keys), 400):
            chunk = keys[i:i + 400]
            cur = self.conn.execute(
                """UPDATE sellers SET contact_cnt = 0, last_contact = ''
                    WHERE seller_key IN ({})
                      AND contact_cnt > 0
                      AND NOT EXISTS (
                            SELECT 1 FROM actions a
                             WHERE a.seller_key = sellers.seller_key
                               AND a.ok = 1
                               AND a.action IN ('auto_sent', 'confirmed'))""".format(
                    ",".join("?" * len(chunk))), chunk)
            n += cur.rowcount or 0
        self.conn.commit()
        return n

    def unmark_sellers(self, seller_keys: list[str], force: bool = False) -> list[dict]:
        """手动把点名卖家放回「未触达」，供 `xianyu unmark` 用。

        与 `unmark_draft_only` 的分工：
          - 那个是 sync-im 自动清理，只动「一条消息都没发出去」的卖家；
          - 这个是用户显式点名，所以默认也保护有真发送流水的卖家（怕手滑），
            `force=True` 才强行归零。

        典型场景：你手动点开某个卖家的「聊一聊」看了看，一个字没发，
        下次 sync-im 会把它算成已聊过，该卖家就再也不发了。手动点名的
        空会话在本地没有 draft 流水，自动清理识别不了，只能靠这条命令救。

        返回每个 ID 的处理结果，方便 CLI 如实打印「改了几个、跳过为什么」。
        """
        out: list[dict] = []
        for raw in seller_keys:
            key = str(raw or "").strip()
            if not key:
                continue
            row = self.conn.execute(
                "SELECT seller_key, seller_name, contact_cnt FROM sellers WHERE seller_key = ?",
                (key,)).fetchone()
            if not row:
                out.append({"key": key, "state": "not_found", "cnt": 0, "name": ""})
                continue
            sent = self.conn.execute(
                """SELECT COUNT(*) n FROM actions
                    WHERE seller_key = ? AND ok = 1
                      AND action IN ('auto_sent', 'confirmed')""", (key,)).fetchone()["n"]
            if row["contact_cnt"] <= 0:
                out.append({"key": key, "state": "already_clear", "cnt": 0,
                            "name": row["seller_name"] or ""})
                continue
            if sent and not force:
                out.append({"key": key, "state": "has_sent", "cnt": row["contact_cnt"],
                            "name": row["seller_name"] or "", "sent": sent})
                continue
            self.conn.execute(
                "UPDATE sellers SET contact_cnt = 0, last_contact = '' WHERE seller_key = ?",
                (key,))
            out.append({"key": key, "state": "cleared", "cnt": row["contact_cnt"],
                        "name": row["seller_name"] or "", "sent": sent})
        self.conn.commit()
        return out

    def count_contacted_sellers(self) -> int:
        """已聊过的卖家总数（contact_cnt > 0）。sync-im 的累计值用这个显示。"""
        try:
            row = self.conn.execute(
                "SELECT COUNT(*) AS n FROM sellers WHERE contact_cnt > 0").fetchone()
            return int(row["n"]) if row else 0
        except Exception:
            return 0

    def mark_history_contacted(self, seller_keys: list[str]) -> int:
        """把历史会话里的卖家标记为「已聊过」，**幂等**。

        只把 contact_cnt 从 0 抬到 1，不累加：否则每 sync 一次就 +1，
        这个数字就失去意义了（以后想用 cnt 区分「聊过一次」和「聊过多次」会废掉）。
        返回本次**新增**标记的数量，用来告诉用户「这次同步进来多少个新卖家」。

        存在的理由：`bump_seller` 只有工具自己发消息时才调用，所以冷启动时
        sellers 表是空的——用户手动在 App 里聊过的卖家，工具完全不知道，
        下一次还会去打招呼。sync-im 就是把这个基线补上的动作。
        """
        keys = [str(k) for k in seller_keys if k]
        if not keys:
            return 0

        already: set[str] = set()
        # SQLite 的变量上限是 999，分批查，别一次塞几万个 key
        for i in range(0, len(keys), 500):
            chunk = keys[i:i + 500]
            rows = self.conn.execute(
                "SELECT seller_key FROM sellers WHERE contact_cnt > 0 AND seller_key IN ({})"
                .format(",".join("?" * len(chunk))), chunk
            ).fetchall()
            already |= {r["seller_key"] for r in rows}

        now = _now()
        for k in keys:
            self.conn.execute(
                """INSERT INTO sellers(seller_key, seller_name, contact_cnt, last_contact)
                   VALUES(?, '', 1, ?)
                   ON CONFLICT(seller_key) DO UPDATE SET
                     contact_cnt = MAX(COALESCE(contact_cnt, 0), 1),
                     last_contact = COALESCE(NULLIF(last_contact, ''), excluded.last_contact)""",
                (k, now),
            )
        self.conn.commit()
        return len(set(keys) - already)

    def bump_seller(self, seller_key: str, seller_name: str = "") -> None:
        if not seller_key:
            return
        self.conn.execute(
            """INSERT INTO sellers(seller_key, seller_name, contact_cnt, last_contact)
               VALUES(?,?,1,?)
               ON CONFLICT(seller_key) DO UPDATE SET
                 contact_cnt = contact_cnt + 1,
                 last_contact = excluded.last_contact,
                 seller_name = COALESCE(NULLIF(excluded.seller_name,''), seller_name)""",
            (seller_key, seller_name, _now()),
        )
        self.conn.commit()

    # ---------- actions ----------
    def log_action(self, item_id: str, seller_key: str, action: str, ok: bool, detail: str = "") -> None:
        self.conn.execute(
            "INSERT INTO actions(ts,item_id,seller_key,action,ok,detail) VALUES(?,?,?,?,?,?)",
            (_now(), item_id, seller_key, action, 1 if ok else 0, detail),
        )
        self.conn.commit()

    def count_today(self, action: str = "confirmed") -> int:
        today = time.strftime("%Y-%m-%d")
        row = self.conn.execute(
            "SELECT COUNT(*) c FROM actions WHERE substr(ts,1,10)=? AND action=? AND ok=1",
            (today, action),
        ).fetchone()
        return int(row["c"])

    # 真正把消息发出去的两种记账名：
    #   auto_sent  auto 流水线发成功
    #   confirmed  run 子命令里人工敲回车后发成功
    # 当日上限必须把两者都算上。之前 Pacer 只查 "confirmed"，而 auto 流水线
    # 写的是 "auto_sent"，于是当日计数永远是 0——max_chats_per_day 从来没拦过
    # 任何人（2026-10-28 实测：库里当天 24 条 auto_sent，count_today 仍然返回 0）。
    SENT_ACTIONS = ("auto_sent", "confirmed")

    def count_sent_today(self) -> int:
        """今天真正发出去几条（各条流水线合并统计）。"""
        today = time.strftime("%Y-%m-%d")
        marks = ",".join("?" * len(self.SENT_ACTIONS))
        row = self.conn.execute(
            f"SELECT COUNT(*) c FROM actions WHERE substr(ts,1,10)=? "
            f"AND ok=1 AND action IN ({marks})",
            (today, *self.SENT_ACTIONS),
        ).fetchone()
        return int(row["c"])

    def close(self) -> None:
        try:
            self.conn.commit()
            self.conn.close()
        except Exception:
            pass
