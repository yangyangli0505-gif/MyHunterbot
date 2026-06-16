"""
feedback.py — 收集用户在 Telegram 推送消息上点的 👍/👎, 写进跨会话记忆。

闭环全貌 (本项目的"偏好学习"):
    push.py 推送时给每条产品挂按钮 (callback_data='fb:u/d:<12位hash>'),
    hash→产品元数据 已存进记忆库 fb_map 表
 →  用户在 Telegram 里点按 (随时, 可能在两次会话之间)
 →  本脚本调 getUpdates 拉回 callback_query, 反查 hash, 写 feedback 表
    (同一产品重复点按以最后一次为准), 并 answerCallbackQuery 给用户"已记录"提示
 →  classify.py 打分时把 MemoryStore.preference_block() 注入 prompt,
    让打分参考用户的真实口味 (冷启动保护: 反馈 <5 条不注入)。

用法 (agent 每次会话开局跑一次, 把积压的反馈收进库):
    python skills/product_hunter/scripts/feedback.py

幂等性: getUpdates 的 offset 持久化在记忆库 kv 表 (key='tg_update_offset'),
重复运行不会重复计数。

注意: getUpdates 和 webhook 互斥; 若这个 bot 在别处配了 webhook, 先 deleteWebhook。
"""

import json

import _common
from memory_store import MemoryStore

OFFSET_KEY = "tg_update_offset"


# ============================================================
# 纯逻辑 (不碰网络, 可单测): 解析 updates → 写库
# ============================================================

def process_updates(updates: list[dict], mem: MemoryStore) -> dict:
    """解析 getUpdates 返回的 update 列表, 落库。返回统计 + 待应答的 callback id。"""
    recorded, unknown, callbacks = [], [], []
    max_update_id = None
    for u in updates:
        uid = u.get("update_id")
        if uid is not None:
            max_update_id = uid if max_update_id is None else max(max_update_id, uid)
        cq = u.get("callback_query")
        if not cq:
            continue
        data = cq.get("data") or ""
        parts = data.split(":")
        if len(parts) != 3 or parts[0] != "fb" or parts[1] not in ("u", "d"):
            continue  # 不是我们的按钮协议, 忽略
        verdict = "up" if parts[1] == "u" else "down"
        meta = mem.resolve_feedback_hash(parts[2])
        if meta is None:
            unknown.append(parts[2])
            callbacks.append((cq.get("id"), "⚠️ 该条目过旧, 无法匹配"))
            continue
        mem.record_feedback(meta, verdict)
        recorded.append({"name": meta["name"][:30], "verdict": verdict})
        callbacks.append((cq.get("id"), "已记录 👍" if verdict == "up" else "已记录 👎"))
    return {"recorded": recorded, "unknown_hashes": unknown,
            "callbacks": callbacks, "max_update_id": max_update_id}


# ============================================================
# 网络层
# ============================================================

def fetch_updates(bot_token: str, offset: int) -> list[dict]:
    import httpx
    r = httpx.get(
        f"https://api.telegram.org/bot{bot_token}/getUpdates",
        params={"offset": offset, "timeout": 0,
                "allowed_updates": json.dumps(["callback_query"])},
        timeout=30.0,
    )
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"getUpdates failed: {data}")
    return data.get("result", [])


def answer_callbacks(bot_token: str, callbacks: list[tuple]) -> None:
    """给每个 callback 一个轻提示 (按钮上的转圈消失)。失败不致命, 忽略。"""
    import httpx
    for cb_id, text in callbacks:
        if not cb_id:
            continue
        try:
            httpx.post(
                f"https://api.telegram.org/bot{bot_token}/answerCallbackQuery",
                json={"callback_query_id": cb_id, "text": text},
                timeout=15.0,
            )
        except Exception:
            pass


def main() -> int:
    import os
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not bot_token:
        _common.emit({"error": "TELEGRAM_BOT_TOKEN 未配置。"})
        return 0

    mem = MemoryStore()
    offset = int(mem.kv_get(OFFSET_KEY, "0") or 0)

    try:
        updates = fetch_updates(bot_token, offset)
    except Exception as e:
        _common.emit({"error": f"拉取 Telegram 更新失败: {type(e).__name__}: {e}"})
        return 0

    result = process_updates(updates, mem)
    answer_callbacks(bot_token, result["callbacks"])

    # offset 持久化: 下次从 max_update_id+1 开始, 不重复处理
    if result["max_update_id"] is not None:
        mem.kv_set(OFFSET_KEY, str(result["max_update_id"] + 1))

    prefs = mem.preference_block(days=30)
    _common.emit({
        "new_feedback": len(result["recorded"]),
        "items": result["recorded"],
        "unknown_hashes": result["unknown_hashes"],
        "current_preference_summary": prefs or "(反馈不足 5 条, 暂不注入打分)",
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
