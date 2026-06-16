"""
SQLite 状态持久化 — BaseAgent 的 checkpoint 后端 (Phase C)。

agent.py 里 ReAct loop 每跑完一轮 (assistant + tool_results 都进 messages 后) 调
self._checkpoint_save() → update_session()，把当轮的 messages + metrics 落盘。进程崩了
之后，新进程 new SQLiteCheckpointStore(同一个 .db) → agent.resume(session_id) 就能从
最后存盘的那一轮接着跑，不用从头来。

agent.py 期望的接口 (照它的调用点实现，签名别动):
    create_session(agent_name, user_query, system_prompt, model) -> session_id (8位 hex)
    update_session(session_id, messages=?, metrics=?, status=?)
    finalize_session(session_id, status=?, final_text=?, error=?)
    load_session(session_id) -> dict | None   # 含 status / messages / metrics / final_text

额外给"历史查询与状态追踪":
    list_sessions(limit=...) -> [摘要 dict]
    get_session(session_id)  -> 同 load_session

并发: WAL 模式 + 单连接 (check_same_thread=False) + 一把锁。WAL 让"agent 进程在写、
另开一个进程在 list/读历史"不打架。
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# ============================================================
# messages 序列化 — 把 content block 对象拍平成纯 dict (能 JSON)
# ============================================================

def _block_to_dict(block) -> dict:
    """单个 content block → 纯 dict。兼容 Anthropic SDK 原生 block / 本项目 Block / 已是 dict。"""
    if isinstance(block, dict):
        return block
    # Anthropic SDK 的 pydantic block 有 model_dump
    if hasattr(block, "model_dump"):
        try:
            return block.model_dump()
        except Exception:
            pass
    btype = getattr(block, "type", None)
    if btype == "text":
        return {"type": "text", "text": getattr(block, "text", "")}
    if btype == "tool_use":
        return {"type": "tool_use", "id": getattr(block, "id", None),
                "name": getattr(block, "name", None),
                "input": getattr(block, "input", {})}
    # 兜底: 把对象属性原样倒出来
    d = {"type": btype}
    try:
        d.update(vars(block))
    except TypeError:
        pass
    return d


def serialize_messages(messages: list) -> list:
    """self.messages (含 Block 对象) → 纯 dict list，可 json.dumps。"""
    out = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            out.append({"role": msg["role"],
                        "content": [_block_to_dict(b) for b in content]})
        else:  # 字符串 (user query) 或其它
            out.append({"role": msg["role"], "content": content})
    return out


# ============================================================
# Store
# ============================================================

class SQLiteCheckpointStore:
    """BaseAgent.checkpoint_store 的具体实现。一个 .db 文件存所有 session。"""

    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        # WAL: 单写多读不互锁，崩溃后已提交的轮次不丢
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._init_schema()

    def _init_schema(self):
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id     TEXT PRIMARY KEY,
                    agent_name     TEXT,
                    user_query     TEXT,
                    system_prompt  TEXT,
                    model          TEXT,
                    status         TEXT,        -- running / completed / failed
                    rounds         INTEGER DEFAULT 0,
                    messages_json  TEXT,
                    metrics_json   TEXT,
                    final_text     TEXT,
                    error          TEXT,
                    created_at     TEXT,
                    updated_at     TEXT
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sessions_status ON sessions(status)"
            )
            self._conn.commit()

    # ---------- agent.py 调的四个 ----------

    def create_session(self, agent_name: str, user_query: str,
                        system_prompt: str = "", model: str = "") -> str:
        sid = self._new_session_id()
        ts = _now()
        with self._lock:
            self._conn.execute(
                """INSERT INTO sessions
                   (session_id, agent_name, user_query, system_prompt, model,
                    status, rounds, messages_json, metrics_json, final_text, error,
                    created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (sid, agent_name, user_query, system_prompt, model,
                 "running", 0, "[]", "{}", None, None, ts, ts),
            )
            self._conn.commit()
        return sid

    def update_session(self, session_id: str, *, messages=None, metrics=None,
                        status: Optional[str] = None):
        sets, vals = [], []
        if messages is not None:
            sets.append("messages_json = ?")
            vals.append(json.dumps(serialize_messages(messages),
                                   ensure_ascii=False, default=str))
            sets.append("rounds = rounds + 1")
        if metrics is not None:
            sets.append("metrics_json = ?")
            vals.append(json.dumps(metrics, ensure_ascii=False, default=str))
        if status is not None:
            sets.append("status = ?")
            vals.append(status)
        sets.append("updated_at = ?")
        vals.append(_now())
        vals.append(session_id)
        with self._lock:
            self._conn.execute(
                f"UPDATE sessions SET {', '.join(sets)} WHERE session_id = ?", vals)
            self._conn.commit()

    def finalize_session(self, session_id: str, *, status: str,
                         final_text: Optional[str] = None,
                         error: Optional[str] = None):
        with self._lock:
            self._conn.execute(
                """UPDATE sessions
                   SET status = ?, final_text = COALESCE(?, final_text),
                       error = COALESCE(?, error), updated_at = ?
                   WHERE session_id = ?""",
                (status, final_text, error, _now(), session_id),
            )
            self._conn.commit()

    def load_session(self, session_id: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        if row is None:
            return None
        return {
            "session_id": row["session_id"],
            "agent_name": row["agent_name"],
            "user_query": row["user_query"],
            "system_prompt": row["system_prompt"],
            "model": row["model"],
            "status": row["status"],
            "rounds": row["rounds"],
            "messages": json.loads(row["messages_json"] or "[]"),
            "metrics": json.loads(row["metrics_json"] or "{}"),
            "final_text": row["final_text"],
            "error": row["error"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    # ---------- 历史查询 / 状态追踪 ----------

    def get_session(self, session_id: str) -> Optional[dict]:
        return self.load_session(session_id)

    def list_sessions(self, limit: int = 50,
                      status: Optional[str] = None) -> list[dict]:
        """最近的 session 摘要 (不含 messages 全文，省内存)。"""
        q = ("SELECT session_id, agent_name, user_query, model, status, rounds, "
             "created_at, updated_at FROM sessions")
        params: list = []
        if status:
            q += " WHERE status = ?"
            params.append(status)
        q += " ORDER BY created_at DESC LIMIT ?"
        params.append(int(limit))
        with self._lock:
            rows = self._conn.execute(q, params).fetchall()
        return [dict(r) for r in rows]

    def close(self):
        with self._lock:
            self._conn.close()

    # ---------- internal ----------

    def _new_session_id(self) -> str:
        """8 位 hex，撞了就重生成 (空间 4G，实际几乎不会撞)。"""
        for _ in range(10):
            sid = secrets.token_hex(4)  # 4 bytes → 8 hex chars
            exists = self._conn.execute(
                "SELECT 1 FROM sessions WHERE session_id = ?", (sid,)
            ).fetchone()
            if exists is None:
                return sid
        raise RuntimeError("无法生成唯一 session_id (连撞 10 次)")


__all__ = ["SQLiteCheckpointStore", "serialize_messages"]
