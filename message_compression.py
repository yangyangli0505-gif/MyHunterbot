"""
Context Compression - 上下文自动压缩
====================================

When: messages 总 token 超过 context window 的 70% threshold
What: 把中间历史压缩成短摘要，保留首条 user 和最近 2 轮
Why: 避免撞 context window 上限崩溃；保留任务连续性

设计哲学（learn-claude-code 同款）:

"Recency + Saliency 原则"
- Recency: 最近的细节最重要（保留最近 2 轮）
- Saliency: 远期只需要"我之前做过什么"的主旨（压缩成 summary）
- Continuity: 第一条 user message 永远保留（不丢失原始任务）

为什么不一上来就用很小 max_iterations 来回避？
- max_iter 限制是 "事前防御"，但有些 query 就是需要多轮
- 压缩是 "事中应对"，让 agent 在长任务里继续推进
- 两者并存：先 max_iter 防御，超阈值时压缩续命
"""

from typing import Optional


# Layer 1 占位符：替换被驱逐的旧 tool_result content。
# 关键：保留 tool_use_id，只换 content —— 否则 tool_use/tool_result 配对断裂，
# Anthropic API 会报 "tool_use ids were found without tool_result blocks"。
EVICTED_PLACEHOLDER = "[历史 tool_result 已省略以节省上下文，如需重新获取请再次调用对应工具]"


def evict_old_tool_results(
    messages: list[dict],
    keep_recent_turns: int = 3,
    placeholder: str = EVICTED_PLACEHOLDER,
) -> tuple[list[dict], int]:
    """Layer 1 压缩：把较早的 tool_result content 替换成占位符（无 LLM 成本）。

    这是 Claude Code 式渐进压缩的第一层：每次调 LLM 前先做。
    tool_result 通常是 context 里最大的部分（网页正文 / 大 dataframe / 检索结果），
    但 agent 真正需要"原文"的往往只是最近几轮，更早的留个"我查过这个"的痕迹就够了。

    设计要点：
        - 只替换 content，保留 type/tool_use_id —— 维持 tool_use↔tool_result 配对完整
        - 已是占位符的不重复计数（幂等：反复调用不会越缩越多）
        - 按"含 tool_result 的 message"为单位计 turn，保留最近 keep_recent_turns 个

    Args:
        messages: 原 messages（不就地修改，返回新列表）
        keep_recent_turns: 保留最近 N 个含 tool_result 的 message 不动
        placeholder: 替换文本

    Returns:
        (new_messages, evicted_count) —— evicted_count 是本次新驱逐的 tool_result 块数
    """
    # 找出所有"含 tool_result 块"的 message 下标
    tr_indices = [
        i for i, msg in enumerate(messages)
        if isinstance(msg.get("content"), list)
        and any(
            isinstance(b, dict) and b.get("type") == "tool_result"
            for b in msg["content"]
        )
    ]

    if len(tr_indices) <= keep_recent_turns:
        return messages, 0

    to_evict = set(tr_indices[:-keep_recent_turns]) if keep_recent_turns > 0 else set(tr_indices)
    evicted = 0
    new_messages: list[dict] = []

    for i, msg in enumerate(messages):
        if i not in to_evict:
            new_messages.append(msg)
            continue

        new_content = []
        for b in msg["content"]:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                if b.get("content") != placeholder:
                    evicted += 1
                new_content.append({
                    "type": "tool_result",
                    "tool_use_id": b.get("tool_use_id"),
                    "content": placeholder,
                })
            else:
                new_content.append(b)
        new_messages.append({"role": msg["role"], "content": new_content})

    return new_messages, evicted


COMPRESSION_PROMPT = """You are a conversation summarizer. \
Your job is to compress a multi-turn conversation history into a brief summary \
that preserves the essential information for the next turn to continue.

The conversation is between a user and an AI assistant that uses tools \
(web_search, web_fetch, etc.) to research questions.

Rules:
1. Output a SHORT summary (under 300 tokens)
2. Preserve key facts the assistant has discovered
3. Preserve URLs of important sources (don't lose citations)
4. Note what tools have been called and key results
5. Note what the assistant was about to do next (if visible)
6. Format: prose paragraphs, NOT bullet points or markdown

Output ONLY the summary text. No preamble, no headers."""


def compress_messages(
    messages: list[dict],
    client,
    model: str,
    keep_first: int = 1,
    keep_last: int = 2,
) -> Optional[list[dict]]:
    """压缩 messages 历史。

    Args:
        messages: 原 messages 数组
        client: Anthropic client
        model: 用哪个模型做压缩（建议用 sonnet 或更轻的，省成本）
        keep_first: 保留前 N 条不压缩（默认 1，即原始 user query）
        keep_last: 保留后 N 条不压缩（默认 2，保留连续性）

    Returns:
        新的 messages 数组（已压缩），失败时返回 None（让调用方决定怎么办）

    设计要点:
        - 保留首尾，压缩中间
        - 压缩失败不抛异常，返回 None 让调用方降级
    """
    # 如果总条数太少，不需要压缩
    if len(messages) <= keep_first + keep_last:
        return messages

    # 切分
    head = messages[:keep_first]
    middle = messages[keep_first : len(messages) - keep_last]
    tail = messages[len(messages) - keep_last :]

    if not middle:
        return messages

    # 把中间部分序列化成可读文本
    middle_text = _serialize_middle(middle)

    # 调用 LLM 压缩
    try:
        response = client.messages.create(
            model=model,
            max_tokens=512,  # 摘要不需要长
            system=COMPRESSION_PROMPT,
            messages=[
                {
                    "role": "user",
                    "content": f"Compress this conversation history:\n\n{middle_text}",
                }
            ],
        )
        summary = "".join(
            block.text for block in response.content if getattr(block, "type", None) == "text"
        ).strip()
    except Exception:
        return None  # 压缩失败，调用方降级

    if not summary:
        return None

    # 构造压缩后的 messages
    # 把 summary 作为一条 assistant message 插入（伪装成"我之前的工作总结"）
    summary_message = {
        "role": "assistant",
        "content": f"[Previous conversation summary] {summary}",
    }

    return head + [summary_message] + tail


def _serialize_middle(middle_messages: list[dict]) -> str:
    """把中间 messages 序列化成可读文本，喂给压缩 LLM。"""
    lines = []
    for i, msg in enumerate(middle_messages, 1):
        role = msg.get("role", "?")
        content = msg.get("content", "")

        if isinstance(content, str):
            lines.append(f"[{i}] {role}: {content[:1000]}")
        elif isinstance(content, list):
            for block in content:
                # 处理 dict 和 ContentBlock 对象
                if isinstance(block, dict):
                    block_type = block.get("type")
                    if block_type == "text":
                        lines.append(f"[{i}] {role} (text): {block.get('text', '')[:500]}")
                    elif block_type == "tool_use":
                        import json as _json
                        lines.append(
                            f"[{i}] {role} (tool_use): {block.get('name')}({_json.dumps(block.get('input', {}))[:300]})"
                        )
                    elif block_type == "tool_result":
                        result_content = block.get("content", "")
                        if isinstance(result_content, str):
                            lines.append(f"[{i}] {role} (tool_result): {result_content[:500]}")
                else:
                    block_type = getattr(block, "type", None)
                    if block_type == "text":
                        lines.append(f"[{i}] {role} (text): {getattr(block, 'text', '')[:500]}")
                    elif block_type == "tool_use":
                        import json as _json
                        lines.append(
                            f"[{i}] {role} (tool_use): {getattr(block, 'name', '?')}({_json.dumps(getattr(block, 'input', {}))[:300]})"
                        )
                    elif block_type == "tool_result":
                        result_content = getattr(block, "content", "")
                        if isinstance(result_content, str):
                            lines.append(f"[{i}] {role} (tool_result): {result_content[:500]}")

    return "\n".join(lines)


def drop_orphan_tool_results(messages: list[dict]) -> list[dict]:
    """摘要后清理"孤儿 tool_result"：tool_use 被压进摘要、但 tool_result 还留着。

    Anthropic API 要求每个 tool_result 必须能在前面找到配对的 tool_use，
    否则报错。压缩（head+summary+tail）可能把某个 tool_use 收进 summary，
    却把它的 tool_result 留在 tail 里 → 配对断裂。

    这里把找不到配对 tool_use 的 tool_result 块降级成普通 text 块（保留内容摘要），
    既不丢信息也不破坏 API 约束。
    """
    present_ids: set = set()
    for m in messages:
        c = m.get("content")
        if isinstance(c, list):
            for b in c:
                btype = b.get("type") if isinstance(b, dict) else getattr(b, "type", None)
                if btype == "tool_use":
                    bid = b.get("id") if isinstance(b, dict) else getattr(b, "id", None)
                    if bid:
                        present_ids.add(bid)

    out: list[dict] = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, list) and any(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in c
        ):
            new_c = []
            for b in c:
                if (isinstance(b, dict) and b.get("type") == "tool_result"
                        and b.get("tool_use_id") not in present_ids):
                    txt = str(b.get("content", ""))[:500]
                    new_c.append({"type": "text", "text": f"[earlier tool result] {txt}"})
                else:
                    new_c.append(b)
            out.append({"role": m.get("role"), "content": new_c})
        else:
            out.append(m)
    return out


def save_conversation_snapshot(
    messages: list[dict],
    snapshot_dir: str,
    session_id: Optional[str] = None,
) -> Optional[str]:
    """Layer 2 触发前：把完整对话落盘，再做有损摘要。

    "压缩是有损的，但磁盘是无损的" —— 摘要替换 messages 之前先存全量，
    出问题能回溯，也能事后审计"摘要丢了什么"。静默失败不影响主流程。

    Returns:
        写入的文件路径；失败返回 None。
    """
    import os
    import json as _json
    import time as _time

    try:
        os.makedirs(snapshot_dir, exist_ok=True)
        ts = _time.strftime("%Y%m%d_%H%M%S")
        sid = session_id or "nosession"
        path = os.path.join(snapshot_dir, f"compact_{sid}_{ts}.json")

        # content 里可能有 SDK ContentBlock 对象，转成可序列化结构
        serializable = []
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, list):
                blocks = []
                for b in content:
                    if isinstance(b, dict):
                        blocks.append(b)
                    else:
                        blocks.append({
                            "type": getattr(b, "type", "unknown"),
                            "text": getattr(b, "text", None),
                            "name": getattr(b, "name", None),
                            "input": getattr(b, "input", None),
                            "id": getattr(b, "id", None),
                        })
                serializable.append({"role": msg.get("role"), "content": blocks})
            else:
                serializable.append({"role": msg.get("role"), "content": content})

        with open(path, "w", encoding="utf-8") as f:
            _json.dump(serializable, f, ensure_ascii=False, indent=2)
        return path
    except Exception:
        return None


def hard_truncate_fallback(
    messages: list[dict],
    keep_first: int = 1,
    keep_last: int = 3,
) -> list[dict]:
    """硬截断兜底方案：压缩失败时直接砍中间。

    保留首条 user + 最后 N 条。质量会降但保证不崩溃。
    """
    if len(messages) <= keep_first + keep_last:
        return messages

    return messages[:keep_first] + messages[-keep_last:]
