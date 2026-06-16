"""
跨会话长期记忆 — hunter agent 的 memory 后端 (SQLite WAL)。

和 checkpoint_store 的区别:
    checkpoint = 单次会话的 messages/metrics, 为崩溃恢复; 新会话开局会 reset 产品 store。
    memory     = **跨会话持久**, 永不随会话清空。这才是"记忆"。

存两类东西 (对应用户要的三块, 其中"会话历史回顾"由 pushed 表的时间戳天然承载):
    1. pushed 表 —— 推过哪些产品 (item_id 去重键 + 推送时间)。
       · 去重: push.py 推送前过滤掉 is_pushed 的, 不重复推。
       · 历史回顾: list_pushed(days=7) 就是"上周推了啥"。
    2. notes 表 —— agent 随手写/查的通用长期记忆 (类似 Claude Code 的 MEMORY.md)。

agent 进程 (hunt.py) 和 push.py (独立脚本进程) 共用同一个 .db 文件, 走默认路径
(default_path())。WAL 让两进程一写一读不互锁。
"""

from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_DB = PROJECT_ROOT / ".memory" / "hunter_memory.db"


def _resolve_default_db() -> str:
    """默认 .db 路径; 可用环境变量 HUNTER_MEMORY_DB 覆盖 (测试/运维换库用)。"""
    return os.getenv("HUNTER_MEMORY_DB") or str(DEFAULT_DB)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def product_fingerprint(product) -> str:
    """产品的稳定去重键。优先 Product.item_id (f'{source}:{native_id}'), 退到 url。"""
    fp = getattr(product, "item_id", "") or ""
    if fp:
        return fp
    url = (getattr(product, "url", "") or "").strip().rstrip("/")
    if url:
        return f"url:{url}"
    return f"name:{getattr(product, 'name', '')}"


class MemoryStore:
    """跨会话记忆。一个 .db 存 pushed + notes。"""

    def __init__(self, db_path: str | Path | None = None):
        self.db_path = str(db_path or _resolve_default_db())
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._init_schema()

    @staticmethod
    def default_path() -> str:
        return _resolve_default_db()

    def _init_schema(self):
        with self._lock:
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS pushed (
                       fingerprint TEXT PRIMARY KEY,
                       name        TEXT,
                       source      TEXT,
                       url         TEXT,
                       category    TEXT,
                       score       INTEGER,
                       session_id  TEXT,
                       pushed_at   TEXT
                   )"""
            )
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS notes (
                       id         INTEGER PRIMARY KEY AUTOINCREMENT,
                       text       TEXT,
                       tags       TEXT,
                       created_at TEXT
                   )"""
            )
            # feedback 表: 用户在 Telegram 按钮上的真实反馈 (up=有用 / down=没用)。
            # fingerprint 为主键 → 同一产品多次点按, 以最后一次为准 (用户可反悔)。
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS feedback (
                       fingerprint TEXT PRIMARY KEY,
                       name        TEXT,
                       source      TEXT,
                       category    TEXT,
                       maker       TEXT,
                       verdict     TEXT,      -- 'up' / 'down'
                       created_at  TEXT
                   )"""
            )
            # fb_map 表: callback_data 受 64 字节限制, 推送时存 短hash → 产品元数据,
            # 收反馈时反查。也顺便记录"哪些产品挂了按钮"。
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS fb_map (
                       hash        TEXT PRIMARY KEY,
                       fingerprint TEXT,
                       name        TEXT,
                       source      TEXT,
                       category    TEXT,
                       maker       TEXT,
                       pushed_at   TEXT
                   )"""
            )
            # kv 表: 小型持久键值 (目前只存 telegram getUpdates 的 offset)。
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS kv (
                       key   TEXT PRIMARY KEY,
                       value TEXT
                   )"""
            )
            self._conn.commit()

    # ---------- 已推产品去重 / 推送历史 ----------

    def is_pushed(self, fingerprint: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM pushed WHERE fingerprint = ?", (fingerprint,)
            ).fetchone()
        return row is not None

    def filter_unpushed(self, fingerprints: Iterable[str]) -> set[str]:
        """返回这些指纹里**还没推过**的子集。"""
        fps = list(fingerprints)
        if not fps:
            return set()
        with self._lock:
            qs = ",".join("?" * len(fps))
            rows = self._conn.execute(
                f"SELECT fingerprint FROM pushed WHERE fingerprint IN ({qs})", fps
            ).fetchall()
        pushed = {r["fingerprint"] for r in rows}
        return {fp for fp in fps if fp not in pushed}

    def record_pushed(self, products: list, session_id: str = "") -> int:
        """把刚推送的产品记进 pushed 表 (INSERT OR REPLACE, 幂等)。返回写入条数。"""
        ts = _now()
        n = 0
        with self._lock:
            for p in products:
                fp = product_fingerprint(p)
                self._conn.execute(
                    """INSERT OR REPLACE INTO pushed
                       (fingerprint, name, source, url, category, score,
                        session_id, pushed_at)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (fp, getattr(p, "name", ""), getattr(p, "source", ""),
                     getattr(p, "url", ""), getattr(p, "category", ""),
                     int(getattr(p, "interest_score", 0) or 0), session_id, ts),
                )
                n += 1
            self._conn.commit()
        return n

    def list_pushed(self, limit: int = 50, days: Optional[int] = None) -> list[dict]:
        """最近推过的产品 (days 给了就只看近 N 天) — 即"会话历史回顾"。"""
        q = "SELECT name, source, url, category, score, pushed_at FROM pushed"
        params: list = []
        if days is not None:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=days)
                      ).strftime("%Y-%m-%d %H:%M:%S")
            q += " WHERE pushed_at >= ?"
            params.append(cutoff)
        q += " ORDER BY pushed_at DESC LIMIT ?"
        params.append(int(limit))
        with self._lock:
            rows = self._conn.execute(q, params).fetchall()
        return [dict(r) for r in rows]

    # ---------- 通用长期记忆 (notes) ----------

    def add_note(self, text: str, tags: str = "") -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO notes (text, tags, created_at) VALUES (?,?,?)",
                (text, tags, _now()),
            )
            self._conn.commit()
            return cur.lastrowid

    def search_notes(self, query: str, limit: int = 20) -> list[dict]:
        like = f"%{query}%"
        with self._lock:
            rows = self._conn.execute(
                """SELECT id, text, tags, created_at FROM notes
                   WHERE text LIKE ? OR tags LIKE ?
                   ORDER BY created_at DESC LIMIT ?""",
                (like, like, int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_notes(self, limit: int = 50) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, text, tags, created_at FROM notes "
                "ORDER BY created_at DESC LIMIT ?", (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    def close(self):
        with self._lock:
            self._conn.close()

    # ---------- 用户反馈 (Telegram 按钮闭环) ----------

    def register_feedback_targets(self, mapping: dict) -> None:
        """推送时调用: 存 {hash: {fingerprint,name,source,category,maker}}, 供收反馈时反查。"""
        ts = _now()
        with self._lock:
            for h, m in mapping.items():
                self._conn.execute(
                    """INSERT OR REPLACE INTO fb_map
                       (hash, fingerprint, name, source, category, maker, pushed_at)
                       VALUES (?,?,?,?,?,?,?)""",
                    (h, m.get("fingerprint", ""), m.get("name", ""),
                     m.get("source", ""), m.get("category", ""),
                     m.get("maker", ""), ts),
                )
            self._conn.commit()

    def resolve_feedback_hash(self, h: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM fb_map WHERE hash = ?", (h,)).fetchone()
        return dict(row) if row else None

    def record_feedback(self, meta: dict, verdict: str) -> None:
        """记一条反馈; 同一产品重复点按以最后一次为准。verdict: 'up'/'down'。"""
        with self._lock:
            self._conn.execute(
                """INSERT OR REPLACE INTO feedback
                   (fingerprint, name, source, category, maker, verdict, created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (meta.get("fingerprint", ""), meta.get("name", ""),
                 meta.get("source", ""), meta.get("category", ""),
                 meta.get("maker", ""), verdict, _now()),
            )
            self._conn.commit()

    def list_feedback(self, days: int = 30, limit: int = 100) -> list[dict]:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)
                  ).strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            rows = self._conn.execute(
                """SELECT name, source, category, maker, verdict, created_at
                   FROM feedback WHERE created_at >= ?
                   ORDER BY created_at DESC LIMIT ?""",
                (cutoff, int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]

    def preference_block(self, days: int = 30, min_total: int = 5) -> str:
        """把近期反馈压缩成一小段中文偏好描述, 供注入打分 prompt。

        反馈太少 (< min_total) 返回空串 —— 几条样本不构成统计意义上的偏好,
        注入只会放大噪声 (冷启动保护)。
        """
        fb = self.list_feedback(days=days)
        if len(fb) < min_total:
            return ""
        # 按 category 聚合 up/down
        agg: dict[str, list[int]] = {}
        for r in fb:
            cat = r["category"] or "other"
            agg.setdefault(cat, [0, 0])
            agg[cat][0 if r["verdict"] == "up" else 1] += 1
        cat_lines = []
        for cat, (up, down) in sorted(agg.items(), key=lambda kv: -(kv[1][0] + kv[1][1])):
            total = up + down
            if total < 2:
                continue
            cat_lines.append(f"{cat}: 👍{up}/👎{down}")
        liked = [r["name"][:30] for r in fb if r["verdict"] == "up"][:3]
        disliked = [r["name"][:30] for r in fb if r["verdict"] == "down"][:3]
        parts = []
        if cat_lines:
            parts.append("分类反馈统计: " + ", ".join(cat_lines))
        if liked:
            parts.append("最近觉得有用: " + "; ".join(liked))
        if disliked:
            parts.append("最近觉得没用: " + "; ".join(disliked))
        return "\n".join(parts)

    # ---------- kv (持久小状态) ----------

    def kv_get(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def kv_set(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO kv (key, value) VALUES (?,?)",
                (key, str(value)))
            self._conn.commit()


__all__ = ["MemoryStore", "product_fingerprint", "DEFAULT_DB"]
