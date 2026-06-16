"""
Token Counter - 轻量 token 估算
==============================

为什么不用 anthropic 的 count_tokens API？
- 它是网络调用，每次都要往返，慢且占用 rate limit
- 我们只需要"估算"，不需要精确值
- 业界通用估算法：1 token ≈ 4 字符（英文）/ 2 字符（中文）

精确度：误差 ±15%。够用，因为我们用它判断"是否到 70% threshold"，
不需要精确到 1 token。

为什么不用 tiktoken？
- tiktoken 是 OpenAI 的 BPE，Claude 用不同的 tokenizer
- 估算法跨模型通用，反而更稳定
"""


def estimate_tokens(text: str) -> int:
    """估算文本的 token 数。

    简单规则：
    - 默认 4 字符/token
    - 包含中文时混合估算（中文 2 字符/token）
    """
    if not text:
        return 0

    # 粗略检测中文比例
    cjk_count = sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
    other_count = len(text) - cjk_count

    # 中文 ~2 字符/token，英文 ~4 字符/token
    return cjk_count // 2 + other_count // 4


def estimate_messages_tokens(messages: list[dict]) -> int:
    """估算 messages 数组总 token。

    处理 Anthropic 的复杂 content 结构：
    - content 可能是 str
    - 也可能是 list of blocks (text / tool_use / tool_result)
    """
    total = 0
    for msg in messages:
        content = msg.get("content", "")

        if isinstance(content, str):
            total += estimate_tokens(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict):
                    # tool_result block
                    if block.get("type") == "tool_result":
                        result_content = block.get("content", "")
                        if isinstance(result_content, str):
                            total += estimate_tokens(result_content)
                    # text block
                    elif block.get("type") == "text":
                        total += estimate_tokens(block.get("text", ""))
                    # tool_use block
                    elif block.get("type") == "tool_use":
                        # tool_use 本身的 input JSON
                        import json as _json
                        total += estimate_tokens(_json.dumps(block.get("input", {})))
                else:
                    # ContentBlock 对象（Anthropic SDK 返回的）
                    block_type = getattr(block, "type", None)
                    if block_type == "text":
                        total += estimate_tokens(getattr(block, "text", ""))
                    elif block_type == "tool_use":
                        import json as _json
                        total += estimate_tokens(_json.dumps(getattr(block, "input", {})))
                    elif block_type == "tool_result":
                        result_content = getattr(block, "content", "")
                        if isinstance(result_content, str):
                            total += estimate_tokens(result_content)

        # 角色标识也算一点开销
        total += 5

    return total


if __name__ == "__main__":
    # 简单自测
    print(f"'hello world' -> {estimate_tokens('hello world')} tokens (expected ~3)")
    print(f"'你好世界' -> {estimate_tokens('你好世界')} tokens (expected ~2)")
    print(f"long text -> {estimate_tokens('a' * 1000)} tokens (expected ~250)")
