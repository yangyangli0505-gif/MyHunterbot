"""
LLM Client - Multi-Provider Adapter
======================================

设计哲学:

    "Don't tie your agent to one SDK."

    v3 myagents 直接用 anthropic SDK, 切换 LLM 要改 BaseAgent。
    v4 加一层 LLMClient 抽象, BaseAgent 只跟它对话, 后端可以是:
        - Anthropic 原生 (api.anthropic.com)
        - OpenAI 协议 (api.openai.com / 中转站 / DeepSeek / Kimi / 智谱)

    Anthropic 是大模型岗的"参考标准", 但实际工作中很多公司用 OpenAI 协议
    (因为 ecosystem 大、中转站便宜)。能切换就是工程通用能力。

为什么不用 LiteLLM?

    LiteLLM 是开源的多家适配库, 看起来一步到位。但:
    1. 它把所有 provider 转成 OpenAI 协议, 转换层有自己的 bug
    2. 我们用 Anthropic 原生协议作为内部标准更干净 (tool_use blocks 是 first-class)
    3. 自己写适配层让我们更懂"两家协议到底有啥不同" (面试讲点)

两家协议的关键差异 (面试讲点):

    Anthropic                       OpenAI
    ─────────────────              ─────────────────
    response.content =              response.choices[0].message.content (str)
    [Block(type="text"),            response.choices[0].message.tool_calls
     Block(type="tool_use", ...)]      = [{id, function: {name, arguments}}]

    Tool call 是 content block 的一部分    Tool call 是 message 的独立字段
    arguments 直接是 dict                  arguments 是 JSON 字符串(要解析)
    stop_reason: "tool_use"/"end_turn"    finish_reason: "tool_calls"/"stop"

    我们的策略: 把 OpenAI 响应**转成 Anthropic 格式**, agent.py 完全不用改。

环境变量配置 (.env):

    LLM_PROVIDER=anthropic | openai     # 选哪家
    LLM_BASE_URL=...                    # 自定义 base url (中转站)
    LLM_API_KEY=sk-...
    LLM_MODEL=claude-sonnet-4 | gpt-4o | deepseek-chat
"""

import os
import json
import time
from typing import Optional


# ============================================================
# 统一的 Response / Block 格式 (内部用 Anthropic 格式作为标准)
# ============================================================

class Block:
    """模拟 Anthropic SDK 的 content block。所有 provider 的响应都转成这个。"""
    def __init__(self, type_, **kwargs):
        self.type = type_
        for k, v in kwargs.items():
            setattr(self, k, v)


class Usage:
    def __init__(self, input_tokens=0, output_tokens=0,
                 cache_creation_input_tokens=0, cache_read_input_tokens=0):
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        # Prompt cache 计量 (Anthropic 原生; OpenAI 自动缓存走 prompt_tokens_details.cached_tokens)
        self.cache_creation_input_tokens = cache_creation_input_tokens
        self.cache_read_input_tokens = cache_read_input_tokens


class UnifiedResponse:
    """统一的响应对象。BaseAgent 看到的就是这个,不用关心来源。"""
    def __init__(self, content, stop_reason, usage):
        self.content = content        # list of Block
        self.stop_reason = stop_reason  # "end_turn" | "tool_use"
        self.usage = usage


# ============================================================
# 重试退避 (transient 错误统一在这一层处理)
# ============================================================
#
# 设计决策: 重试策略**收口到这一层**, 两个 SDK 的内置重试全部关掉
# (Anthropic 默认 2 次 / OpenAI 之前配了 4 次)。理由:
#   1. 单一职责点 — 改重试策略只改一处, 不用记两个 SDK 各自的默认值;
#   2. 可观测 — SDK 内置重试是静默的, 这里每次重试打日志, 排查"为什么这批
#      classify 慢了 30 秒"时能看到是限流还是网络抖动;
#   3. 避免叠加 — SDK 重试 x 本层重试会变成乘法 (4x4=16 次), 失控。
#
# 什么算 transient (值得重试): 超时 / 连接错误 / 429 限流 / 5xx / 529 过载。
# 什么不重试: 401(key 错) / 400(请求体错) / 404(模型名错) — 重试一万次也不会好,
# 立刻抛出让上层看到真实错误。

_RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504, 529}


def _is_transient(e: Exception) -> bool:
    status = getattr(e, "status_code", None)
    if status is None:
        resp = getattr(e, "response", None)
        status = getattr(resp, "status_code", None)
    if status in _RETRYABLE_STATUS:
        return True
    name = type(e).__name__
    return any(k in name for k in
               ("Timeout", "Connection", "RateLimit", "InternalServer", "Overloaded"))


def call_with_retry(fn, label: str = "llm", max_attempts: int = 4,
                    base_delay: float = 1.0, max_delay: float = 30.0):
    """指数退避 + 抖动。只重试 transient 错误; 永久性错误立刻抛。"""
    import random
    last = None
    for attempt in range(max_attempts):
        try:
            return fn()
        except Exception as e:
            if not _is_transient(e) or attempt == max_attempts - 1:
                raise
            last = e
            delay = min(max_delay, base_delay * (2 ** attempt))
            delay += random.uniform(0, delay * 0.25)  # jitter: 防止并发线程同步重试
            import sys
            print(f"[retry] {label} attempt {attempt + 1}/{max_attempts} 失败 "
                  f"({type(e).__name__}), {delay:.1f}s 后重试", file=sys.stderr)
            time.sleep(delay)
    raise last  # pragma: no cover (循环里必 return 或 raise)


# ============================================================
# LLM Client 基类
# ============================================================

class LLMClient:
    """
    统一接口。BaseAgent 只调用 messages.create(), 不关心后端。

    用法:
        client = LLMClient.from_env()       # 根据 .env 自动选
        # 或者
        client = LLMClient.anthropic(...)
        client = LLMClient.openai_compat(...)

        response = client.messages.create(
            model="...", max_tokens=4096, system="...",
            messages=[...], tools=[...],
        )
        # response 是 UnifiedResponse
    """

    def __init__(self, provider: str):
        self.provider = provider
        self.messages = self  # 让 client.messages.create() 能调到 self.create()

    def create(self, **kwargs) -> UnifiedResponse:
        raise NotImplementedError

    # ============================================================
    # Factory: 根据环境变量自动构造
    # ============================================================

    @classmethod
    def from_env(cls) -> "LLMClient":
        """
        根据环境变量自动选择 provider。

        优先级:
            1. 显式 LLM_PROVIDER=anthropic|openai
            2. 没设, 但 LLM_BASE_URL 有 → 默认 openai (兼容协议中转最常见)
            3. 没设, 但 ANTHROPIC_API_KEY 有 → anthropic
            4. 没设, 但 OPENAI_API_KEY 有 → openai

        Fail-fast checks:
            会检查 base_url + provider 的组合是否合理,
            提前在构造时抛出有用的错误信息。这避免"配置错了但要跑真任务才发现"
            的隐蔽 bug。

        修复历史 (面试故事):
            第一版没做配置健全检查, 用户把 LLM_PROVIDER=anthropic 配错搭配
            OpenAI 协议中转站, 跑 task 时才发现 URL 拼成 /v1/v1/messages 报 404。
            教训: 配置层 fail fast 比 runtime fail 友好十倍 ——
            前者立刻指出问题, 后者要 debug 半天 stack trace。
        """
        provider = os.getenv("LLM_PROVIDER", "").lower()
        base_url = os.getenv("LLM_BASE_URL") or os.getenv("ANTHROPIC_BASE_URL") or os.getenv("OPENAI_BASE_URL")

        if not provider:
            if base_url:
                provider = "openai"  # 中转站绝大多数是 OpenAI 协议
            elif os.getenv("ANTHROPIC_API_KEY"):
                provider = "anthropic"
            elif os.getenv("OPENAI_API_KEY"):
                provider = "openai"
            else:
                raise RuntimeError(
                    "No LLM credentials found. Set one of: "
                    "LLM_PROVIDER + LLM_API_KEY, ANTHROPIC_API_KEY, OPENAI_API_KEY."
                )

        # ===== 配置健全性检查 (warning 而不是阻止) =====
        # 常见误配: 中转站(OpenAI 协议)填了 LLM_PROVIDER=anthropic
        # 检测方法: base_url 里有 "/v1" 后缀 → 大概率是 OpenAI 协议
        # 但 — 也存在一些 Anthropic 协议中转站把 "/v1" 写在 base_url 里
        # (因为 SDK 会自己加 "/v1/messages" 但有的中转配置会自动 dedup)。
        # 所以这里只 warn 不阻止, 让用户自己决定。
        #
        # 修复历史 (面试故事):
        #   v1: 没有任何检查 → 用户配错跑半天才发现 404
        #   v2: 死板拒绝 /v1 + anthropic 组合 → 误伤一些合法的中转站配置
        #   v3 (当前): 输出 warning 但不阻止, 把决策权留给用户
        #   教训: 安全检查的"严格度"要因地制宜, 在防误用和不误伤之间找平衡
        if provider == "anthropic" and base_url and base_url.rstrip("/").endswith("/v1"):
            import sys
            print(
                f"⚠️  配置提示: LLM_PROVIDER=anthropic 但 LLM_BASE_URL 以 '/v1' 结尾。\n"
                f"   绝大多数 OpenAI 协议中转站 URL 含 /v1; 一些 Anthropic 协议中转也是这种。\n"
                f"   如果跑任务时报 404 (Invalid URL /v1/v1/messages), 说明应改成 LLM_PROVIDER=openai。\n"
                f"   如果能跑通, 忽略这条提示。",
                file=sys.stderr,
            )

        if provider == "anthropic":
            return AnthropicClient(
                api_key=os.getenv("LLM_API_KEY") or os.getenv("ANTHROPIC_API_KEY"),
                base_url=base_url,
            )
        elif provider == "openai":
            return OpenAICompatClient(
                api_key=os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY"),
                base_url=base_url or "https://api.openai.com/v1",
            )
        else:
            raise ValueError(f"Unknown provider: {provider}. Use 'anthropic' or 'openai'.")


# ============================================================
# Anthropic 原生
# ============================================================

class AnthropicClient(LLMClient):
    """
    直连 Anthropic API (或兼容 Anthropic 协议的中转, 如某些 Claude 中转站)。
    """

    def __init__(self, api_key: str, base_url: Optional[str] = None):
        super().__init__(provider="anthropic")
        from anthropic import Anthropic
        # max_retries=0: 重试统一在 call_with_retry 做 (见模块顶部设计决策)
        self._sdk = Anthropic(api_key=api_key, base_url=base_url or None,
                              max_retries=0, timeout=120.0)

    def create(self, **kwargs) -> UnifiedResponse:
        resp = call_with_retry(lambda: self._sdk.messages.create(**kwargs),
                               label="anthropic.messages")
        # Anthropic 响应已经是我们的标准格式, 直接包一下
        return UnifiedResponse(
            content=resp.content,
            stop_reason=resp.stop_reason,
            usage=Usage(
                resp.usage.input_tokens,
                resp.usage.output_tokens,
                cache_creation_input_tokens=getattr(resp.usage, "cache_creation_input_tokens", 0) or 0,
                cache_read_input_tokens=getattr(resp.usage, "cache_read_input_tokens", 0) or 0,
            ),
        )


# ============================================================
# OpenAI 协议 (兼容 OpenAI / DeepSeek / Kimi / 中转站)
# ============================================================

class OpenAICompatClient(LLMClient):
    """
    OpenAI 协议的客户端。
    把 OpenAI 响应转成 Anthropic 格式, 让上层代码不用区分。
    """

    def __init__(self, api_key: str, base_url: str):
        super().__init__(provider="openai")
        if not api_key:
            raise RuntimeError("OpenAI API key not set.")
        try:
            from openai import OpenAI
        except ImportError:
            raise RuntimeError("Run: pip install openai")
        # max_retries=0: 重试统一在 call_with_retry 做 (见模块顶部设计决策)
        self._sdk = OpenAI(api_key=api_key, base_url=base_url,
                           timeout=120.0, max_retries=0)

    def create(self, **kwargs) -> UnifiedResponse:
        # ===== 1. Anthropic 参数 → OpenAI 参数 =====
        oai_messages = self._build_oai_messages(
            system=kwargs.get("system", ""),
            anthropic_messages=kwargs.get("messages", []),
        )

        oai_kwargs = {
            "model": kwargs["model"],
            "max_tokens": kwargs.get("max_tokens", 4096),
            "messages": oai_messages,
        }
        if "tools" in kwargs and kwargs["tools"]:
            oai_kwargs["tools"] = self._convert_tools_to_oai(kwargs["tools"])

        # ===== 2. 调 API (带重试退避) =====
        resp = call_with_retry(
            lambda: self._sdk.chat.completions.create(**oai_kwargs),
            label="openai.chat")

        # ===== 3. OpenAI 响应 → Anthropic 格式 =====
        return self._convert_response(resp)

    # ============================================================
    # 协议转换
    # ============================================================

    def _build_oai_messages(self, system: str, anthropic_messages: list) -> list:
        """
        Anthropic messages → OpenAI messages。

        关键转换:
            - system 单独字段 → messages[0] role=system
            - assistant content blocks → assistant message + tool_calls
            - user tool_result blocks → tool messages (注意: tool_call_id 必须对应)
        """
        oai = []
        if system:
            oai.append({"role": "system", "content": system})

        for msg in anthropic_messages:
            role = msg["role"]
            content = msg["content"]

            # ----- user message -----
            if role == "user":
                if isinstance(content, str):
                    oai.append({"role": "user", "content": content})
                elif isinstance(content, list):
                    # 可能是 tool_result blocks (多个)
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "tool_result":
                            oai.append({
                                "role": "tool",
                                "tool_call_id": block["tool_use_id"],
                                "content": block.get("content", ""),
                            })
                        elif isinstance(block, dict) and block.get("type") == "text":
                            oai.append({"role": "user", "content": block.get("text", "")})

            # ----- assistant message -----
            elif role == "assistant":
                # Anthropic content 是 list of Block 对象 (含 text 和 tool_use)
                # 我们把它合并成一条 OpenAI assistant message
                text_parts = []
                tool_calls = []
                for block in content:
                    btype = block.type if hasattr(block, "type") else block.get("type")
                    if btype == "text":
                        t = block.text if hasattr(block, "text") else block.get("text", "")
                        text_parts.append(t)
                    elif btype == "tool_use":
                        bid = block.id if hasattr(block, "id") else block.get("id")
                        bname = block.name if hasattr(block, "name") else block.get("name")
                        binput = block.input if hasattr(block, "input") else block.get("input", {})
                        tool_calls.append({
                            "id": bid,
                            "type": "function",
                            "function": {
                                "name": bname,
                                "arguments": json.dumps(binput, ensure_ascii=False),
                            },
                        })

                msg_dict = {"role": "assistant", "content": "\n".join(text_parts) or None}
                if tool_calls:
                    msg_dict["tool_calls"] = tool_calls
                oai.append(msg_dict)

        return oai

    def _convert_tools_to_oai(self, anthropic_tools: list) -> list:
        """Anthropic tools → OpenAI tools 格式。"""
        return [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["input_schema"],
                },
            }
            for t in anthropic_tools
        ]

    def _convert_response(self, oai_resp) -> UnifiedResponse:
        """OpenAI 响应 → UnifiedResponse (Anthropic 格式)。"""
        choice = oai_resp.choices[0]
        msg = choice.message

        blocks = []
        if msg.content:
            blocks.append(Block(type_="text", text=msg.content))

        if getattr(msg, "tool_calls", None):
            for tc in msg.tool_calls:
                # OpenAI 的 arguments 是 JSON 字符串, 解析回 dict
                try:
                    args = json.loads(tc.function.arguments) if tc.function.arguments else {}
                except json.JSONDecodeError:
                    # 极少数情况下 LLM 生成的 JSON 损坏
                    args = {"_raw_arguments": tc.function.arguments, "_parse_error": True}
                blocks.append(Block(
                    type_="tool_use",
                    id=tc.id,
                    name=tc.function.name,
                    input=args,
                ))

        # finish_reason → stop_reason
        finish = choice.finish_reason
        if finish == "tool_calls":
            stop_reason = "tool_use"
        elif finish == "stop":
            stop_reason = "end_turn"
        else:
            # length / content_filter / etc - 当作 end_turn 处理
            stop_reason = "end_turn"

        # OpenAI 自动缓存：cached_tokens 在 prompt_tokens_details 里 (新版 SDK)
        cached = 0
        details = getattr(oai_resp.usage, "prompt_tokens_details", None)
        if details is not None:
            cached = getattr(details, "cached_tokens", 0) or 0
        usage = Usage(
            input_tokens=getattr(oai_resp.usage, "prompt_tokens", 0),
            output_tokens=getattr(oai_resp.usage, "completion_tokens", 0),
            cache_read_input_tokens=cached,
        )

        return UnifiedResponse(content=blocks, stop_reason=stop_reason, usage=usage)


__all__ = ["LLMClient", "AnthropicClient", "OpenAICompatClient",
           "UnifiedResponse", "Block", "Usage"]
