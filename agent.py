"""
BaseAgent v4 - Permission-aware Agent Harness
=================================================

v4 在 v3.2 的基础上引入了几个重大改动:

    v3.2 → v4 升级要点:

    1. ToolRegistry 替代裸 dict
       - v3.2 直接接受 dict 作为 tools, 工具一多容易出错
       - v4 通过 ToolRegistry 统一管理 schema/handler/tags
       - 兼容性: v4 BaseAgent 仍接受裸 dict (tools 参数, 向下兼容)

    2. PermissionManager 接入
       - 每次 tool call 前先走 PermissionManager.check
       - DENY → 把拒绝原因作为 tool_result 返给 LLM (不 crash)
                让 LLM 看到"为什么被拒绝"自己换方法
       - NEEDS_CONFIRM → 通过 confirm_callback 走人工审批
       - 这是 learn-claude-code "Permissions are first gate" 思想的落地

    3. Per-tool metrics tracking
       - 每个 tool call 记录 (latency, success, output_size)
       - 为 v4.1 的 cost dashboard 打基础
       - 也是 audit log 的补充: audit log 记"决策",metrics 记"效果"

    4. 保留 v3.2 的 two-layer compression
       - 不动: pre_call + post_tool 两层 compression
       - 这是 v3.2 的核心成果, v4 继承

设计哲学:

    "The agent loop is sacred. Touch it as little as possible."

    BaseAgent 是整个系统的核心,改一点都可能引入难调的 bug。
    所以 v4 的改造原则: 在边界加东西,不动核心循环。
    具体:
        - tool_use 前面加 permission check (边界)
        - tool_use 后面加 metrics 收集 (边界)
        - 中间的"调 LLM → 解析 stop_reason → append messages"完全保持 v3.2 不变

为什么不直接修改 v3.2 而是新建 v4 文件?

    1. 可对比: 简历可以讲"v3.2→v4 的演化",不是"我把 v3.2 删了"
    2. 可回退: 如果 v4 翻车,v3.2 还在
    3. Eval 可对比: v3.2 vs v4 的 benchmark 直接对比
    4. 这是 academic 项目演化的常见做法
"""

import os
import json
import time
from typing import Callable, Optional
from dotenv import load_dotenv

from token_counter import estimate_messages_tokens
from message_compression import (
    compress_messages,
    hard_truncate_fallback,
    evict_old_tool_results,
    drop_orphan_tool_results,
    save_conversation_snapshot,
)
from permissions import PermissionManager, PermissionDecision

load_dotenv()


DEFAULT_CONTEXT_WINDOW = 200_000
DEFAULT_COMPRESSION_THRESHOLD = 0.70
DEFAULT_KEEP_RECENT_TOOL_RESULTS = 20

# Layer 3: 模型自决压缩工具。注册进 schema 让模型知道它能主动压缩，
# 但执行在 harness 侧拦截（compact 要改 self.messages，不是普通纯函数工具）。
COMPACT_TOOL_NAME = "compact"
COMPACT_TOOL_SCHEMA = {
    "name": COMPACT_TOOL_NAME,
    "description": (
        "压缩对话历史以释放上下文。当你判断早期的工具结果/对话细节已不再需要逐字保留、"
        "且历史明显变长时调用。压缩后早期历史会被替换成一段摘要，最近几轮保持原样。无需参数。"
    ),
    "input_schema": {"type": "object", "properties": {}},
}


def apply_prompt_cache(system, tools):
    """给 system 和 tools 注入 Anthropic prompt cache 断点（cache_control）。

    缓存命中的 input token 便宜 ~10x，写入贵 1.25x。system + tool schema 是
    每轮都重传的固定前缀，是最值得缓存的部分。

    做法：
        - system: str → [{"type":"text","text":..., "cache_control":{"type":"ephemeral"}}]
        - tools: 在最后一个 tool 上打 cache_control（缓存整个 tools 数组前缀）

    纯函数，便于单测；只在 anthropic provider 下由调用方启用。
    """
    if system:
        if isinstance(system, str):
            sys_blocks = [{
                "type": "text",
                "text": system,
                "cache_control": {"type": "ephemeral"},
            }]
        else:
            sys_blocks = system
    else:
        sys_blocks = system

    cached_tools = tools
    if tools:
        cached_tools = [dict(t) for t in tools]
        cached_tools[-1] = {**cached_tools[-1], "cache_control": {"type": "ephemeral"}}

    return sys_blocks, cached_tools


class ToolCallMetric:
    """单次 tool call 的 metrics 记录。"""

    def __init__(
        self,
        tool_name: str,
        tool_input: dict,
        permission_decision: str,
        success: bool,
        duration_s: float,
        output_size: int,
        error: Optional[str] = None,
    ):
        self.tool_name = tool_name
        self.tool_input = tool_input
        self.permission_decision = permission_decision
        self.success = success
        self.duration_s = duration_s
        self.output_size = output_size  # output 字符数 (近似 token 数)
        self.error = error

    def to_dict(self) -> dict:
        return {
            "tool_name": self.tool_name,
            "tool_input": self.tool_input,
            "permission_decision": self.permission_decision,
            "success": self.success,
            "duration_s": round(self.duration_s, 3),
            "output_size": self.output_size,
            "error": self.error,
        }


class AgentResult:
    """Agent 一次 run 的结果。v4 增加了 tool_metrics 字段。"""

    def __init__(
        self,
        final_text: str,
        messages: list[dict],
        iterations: int,
        input_tokens: int = 0,
        output_tokens: int = 0,
        error: Optional[str] = None,
        compression_count: int = 0,
        compression_pre_call: int = 0,
        compression_post_tool: int = 0,
        # v4 新增
        tool_metrics: Optional[list[ToolCallMetric]] = None,
        permission_denials: int = 0,
        # v5 新增: 分层压缩 + prompt cache
        tool_result_evictions: int = 0,
        cache_creation_tokens: int = 0,
        cache_read_tokens: int = 0,
    ):
        self.final_text = final_text
        self.messages = messages
        self.iterations = iterations
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.error = error
        self.compression_count = compression_count
        self.compression_pre_call = compression_pre_call
        self.compression_post_tool = compression_post_tool
        self.tool_metrics = tool_metrics or []
        self.permission_denials = permission_denials
        self.tool_result_evictions = tool_result_evictions
        self.cache_creation_tokens = cache_creation_tokens
        self.cache_read_tokens = cache_read_tokens

    @property
    def cache_hit_rate(self) -> float:
        """缓存命中率 = cache_read / (cache_read + cache_creation + 普通input)。粗略观测用。"""
        denom = self.cache_read_tokens + self.cache_creation_tokens + self.input_tokens
        return self.cache_read_tokens / denom if denom else 0.0

    @property
    def success(self) -> bool:
        return self.error is None

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def __repr__(self):
        return (
            f"AgentResult(success={self.success}, "
            f"iterations={self.iterations}, "
            f"tokens={self.input_tokens}+{self.output_tokens}, "
            f"compressions={self.compression_count} "
            f"[pre={self.compression_pre_call}, post={self.compression_post_tool}], "
            f"evictions={self.tool_result_evictions}, "
            f"cache[w={self.cache_creation_tokens},r={self.cache_read_tokens}], "
            f"tool_calls={len(self.tool_metrics)}, "
            f"denials={self.permission_denials})"
        )

    def get_tool_stats(self) -> dict:
        """汇总每个 tool 的统计 (供 dashboard 用)。"""
        stats: dict[str, dict] = {}
        for m in self.tool_metrics:
            s = stats.setdefault(m.tool_name, {
                "calls": 0,
                "successes": 0,
                "denials": 0,
                "total_duration_s": 0.0,
                "total_output_size": 0,
            })
            s["calls"] += 1
            if m.permission_decision == "deny":
                s["denials"] += 1
            elif m.success:
                s["successes"] += 1
            s["total_duration_s"] += m.duration_s
            s["total_output_size"] += m.output_size
        return stats


class BaseAgent:
    """
    v4: BaseAgent with Permission system + Tool metrics + Two-layer compression.

    主要 API 与 v3.2 兼容,新增可选参数:
        - permission_manager: PermissionManager 实例 (None 表示不做 permission check,
                              退化到 v3.2 行为)
        - tool_registry: ToolRegistry 实例 (优先级高于 tools 参数)
    """

    def __init__(
        self,
        name: str,
        system_prompt: str,
        tools: Optional[dict[str, dict]] = None,
        tool_registry=None,                                    # v4 新增
        permission_manager: Optional[PermissionManager] = None,  # v4 新增
        client=None,                                            # v4.1 新增: 注入 LLMClient
        model: str = None,
        max_iterations: int = 10,
        max_tokens: int = 4096,
        verbose: bool = True,
        context_window: int = DEFAULT_CONTEXT_WINDOW,
        compression_threshold: float = DEFAULT_COMPRESSION_THRESHOLD,
        enable_compression: bool = True,
        # v5 新增: 分层压缩
        keep_recent_tool_results: int = DEFAULT_KEEP_RECENT_TOOL_RESULTS,
        compaction_dir: Optional[str] = None,   # Layer2 落盘目录
        enable_compact_tool: bool = True,        # Layer3: 是否给模型 compact 工具
        # v5 新增: prompt caching
        enable_prompt_cache: bool = True,
        # v5 新增: 并行 tool call
        parallel_tools: bool = True,
        tool_max_workers: int = 8,
        # Phase C 新增 (Day 32): persistence
        checkpoint_store=None,         # CheckpointStore 实例, None 则不持久化
        session_id: Optional[str] = None,  # 用现有 session_id (resume 用)
        # 通用扩展点: 压缩/驱逐后跑的钩子, 签名 hook(messages, trigger_point) -> messages。
        # skills 层用它实现 Claude Code 式 re-attach (压缩后把被驱逐的 skill 手册补回上下文)。
        context_hooks: Optional[list] = None,
    ):
        # v4.1: client 可以是
        #   - None: 从环境变量自动构造 LLMClient (推荐)
        #   - LLMClient instance: 显式注入 (测试时用 MockLLM)
        #   - Anthropic SDK instance: 向下兼容 v3.2 / v4.0 (直接用)
        if client is None:
            from llm_client import LLMClient
            self.client = LLMClient.from_env()
        else:
            self.client = client

        self.name = name
        self.system_prompt = system_prompt

        # v4: tool_registry 优先,然后是 tools 参数 (向下兼容 v3.2)
        if tool_registry is not None:
            self.tools = tool_registry.export_for_agent()
        else:
            self.tools = tools or {}

        self.permission_manager = permission_manager  # 可以是 None
        # v4.1: model 优先级 — 显式参数 > LLM_MODEL > ANTHROPIC_MODEL > fallback
        self.model = (
            model
            or os.getenv("LLM_MODEL")
            or os.getenv("ANTHROPIC_MODEL")
            or "claude-3-5-sonnet-20241022"
        )
        self.max_iterations = max_iterations
        self.max_tokens = max_tokens
        self.verbose = verbose
        self.context_window = context_window
        self.compression_threshold = compression_threshold
        self.enable_compression = enable_compression
        # v5: 分层压缩配置
        self.keep_recent_tool_results = keep_recent_tool_results
        self.compaction_dir = compaction_dir or os.getenv("AGENT_COMPACTION_DIR", ".agent_compaction")
        self.enable_compact_tool = enable_compact_tool
        # v5: prompt cache + 并行
        self.enable_prompt_cache = enable_prompt_cache
        self.parallel_tools = parallel_tools
        self.tool_max_workers = tool_max_workers

        # State (重置在 run() 里)
        self.messages: list[dict] = []
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.compression_count = 0
        self.compression_pre_call = 0
        self.compression_post_tool = 0
        self.tool_metrics: list[ToolCallMetric] = []
        self.permission_denials = 0
        # v5 state
        self.tool_result_evictions = 0
        self.total_cache_creation_tokens = 0
        self.total_cache_read_tokens = 0

        # Phase C: persistence
        self.checkpoint_store = checkpoint_store
        self.session_id: Optional[str] = session_id  # set by run() / resume()

        # 通用上下文钩子 (压缩/驱逐后运行)
        self.context_hooks = list(context_hooks or [])

    # ============================================================
    # Tool execution (v4 关键改动)
    # ============================================================

    def _build_tool_schemas(self) -> list[dict]:
        """构造给 Claude API 的 tools 参数。"""
        schemas = [
            {
                "name": name,
                "description": meta["description"],
                "input_schema": meta["input_schema"],
            }
            for name, meta in self.tools.items()
        ]
        # Layer 3: 注册 compact 工具，让模型可以主动压缩
        if self.enable_compression and self.enable_compact_tool:
            schemas.append(dict(COMPACT_TOOL_SCHEMA))
        return schemas

    def _build_request_kwargs(self) -> dict:
        """构造一次 LLM 调用的 kwargs。集中处理 tools 注入 + prompt cache。

        run() 和 _react_loop_continue() 共用，避免两处逻辑漂移。
        """
        kwargs = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": self.system_prompt,
            "messages": self.messages,
        }
        tools = self._build_tool_schemas()
        if tools:
            kwargs["tools"] = tools

        # Prompt cache 只对 anthropic provider 生效（OpenAI 自动缓存，无需 cache_control）。
        # MockAnthropic 没有 provider 属性 → getattr 返回 None → 不注入，测试不受影响。
        if self.enable_prompt_cache and getattr(self.client, "provider", None) == "anthropic":
            sys_blocks, cached_tools = apply_prompt_cache(kwargs["system"], kwargs.get("tools"))
            kwargs["system"] = sys_blocks
            if cached_tools is not None:
                kwargs["tools"] = cached_tools

        return kwargs

    def _record_usage(self, usage):
        """累加一次响应的 token 用量（含 prompt cache 命中）。"""
        self.total_input_tokens += getattr(usage, "input_tokens", 0)
        self.total_output_tokens += getattr(usage, "output_tokens", 0)
        self.total_cache_creation_tokens += getattr(usage, "cache_creation_input_tokens", 0) or 0
        self.total_cache_read_tokens += getattr(usage, "cache_read_input_tokens", 0) or 0

    def _execute_tool(self, tool_name: str, tool_input: dict) -> str:
        """
        执行一次 tool call。v4 在执行前加了 permission check。

        关键设计:
            DENY 时不抛异常,而是把拒绝原因作为 tool_result 返给 LLM。
            这样 LLM 能"看到"被拒绝的事实,可以选择换工具/换参数继续。
            如果直接抛异常,agent 就 crash 了,LLM 的"自纠错能力"就废了。

        Returns:
            tool_result 字符串 (永远是 string, 即使是错误)。
        """
        start = time.time()

        # ===== Step 1: Permission check (v4 新增) =====
        decision_str = "allow"  # 默认值,无 permission_manager 时
        if self.permission_manager is not None:
            decision, reason = self.permission_manager.check(tool_name, tool_input)
            decision_str = decision.value

            if decision == PermissionDecision.DENY:
                self.permission_denials += 1
                self._log(f"  ✗ DENIED [{tool_name}]: {reason}")
                error_result = (
                    f"[PERMISSION_DENIED] Tool '{tool_name}' was denied by the harness. "
                    f"Reason: {reason}. "
                    f"You may try a different tool or adjust the parameters."
                )
                self._record_metric(
                    tool_name, tool_input, "deny",
                    success=False, duration=time.time() - start,
                    output=error_result, error="permission_denied",
                )
                return error_result

            # NEEDS_CONFIRM 在 PermissionManager 里通过 confirm_callback 处理,
            # 走到这里说明用户已经 confirm 了或者没注册 callback (auto-allow)。

        # ===== Step 2: Tool 存在性检查 =====
        if tool_name not in self.tools:
            error_result = f"Error: tool '{tool_name}' not found. Available: {list(self.tools.keys())}"
            self._record_metric(
                tool_name, tool_input, decision_str,
                success=False, duration=time.time() - start,
                output=error_result, error="tool_not_found",
            )
            return error_result

        # ===== Step 3: 执行 =====
        try:
            handler: Callable = self.tools[tool_name]["handler"]
            result = handler(**tool_input)
            if isinstance(result, (dict, list)):
                result_str = json.dumps(result, ensure_ascii=False, indent=2)
            else:
                result_str = str(result)

            self._record_metric(
                tool_name, tool_input, decision_str,
                success=True, duration=time.time() - start,
                output=result_str,
            )
            return result_str

        except Exception as e:
            # Tool handler 抛异常: 不让 agent crash,把异常信息返给 LLM
            error_msg = f"Tool execution error: {type(e).__name__}: {str(e)}"
            self._record_metric(
                tool_name, tool_input, decision_str,
                success=False, duration=time.time() - start,
                output=error_msg, error=str(e),
            )
            return error_msg

    def _record_metric(
        self,
        tool_name: str,
        tool_input: dict,
        decision: str,
        success: bool,
        duration: float,
        output: str,
        error: Optional[str] = None,
    ):
        """记录一次 tool call 的 metrics。"""
        self.tool_metrics.append(ToolCallMetric(
            tool_name=tool_name,
            tool_input=tool_input,
            permission_decision=decision,
            success=success,
            duration_s=duration,
            output_size=len(output),
            error=error,
        ))

    def _log(self, msg: str):
        if self.verbose:
            print(f"[{self.name}] {msg}")

    # ============================================================
    # Compression (从 v3.2 原样继承)
    # ============================================================

    def _manage_context(self, trigger_point: str = "pre_call") -> bool:
        """Claude Code 式分层上下文管理。每次 LLM 调用前/工具返回后调用。

            Layer 1 (无成本): 把 keep_recent_tool_results 轮以前的 tool_result
                              content 换成占位符。tool_result 是 context 大头，
                              但远期的不需要原文，留个痕迹即可。
            Layer 2 (LLM):    Layer1 之后仍超阈值 → 落盘 + LLM 全量摘要。

            Layer 3 (模型自决) 走 compact 工具，逻辑复用 _do_compact，见
            _process_tool_use_blocks。

        Returns:
            是否对 messages 做了任何修改。
        """
        if not self.enable_compression:
            return False

        changed = False

        # ===== Layer 1: tool_result 占位符驱逐 (cheap) =====
        self.messages, evicted = evict_old_tool_results(
            self.messages, keep_recent_turns=self.keep_recent_tool_results,
        )
        if evicted:
            self.tool_result_evictions += evicted
            changed = True
            self._log(f"🧹 [{trigger_point}] Layer1: 驱逐 {evicted} 个旧 tool_result → 占位符")

        # ===== 阈值检查 =====
        current_tokens = estimate_messages_tokens(self.messages)
        threshold_tokens = int(self.context_window * self.compression_threshold)
        if current_tokens < threshold_tokens:
            return self._apply_context_hooks(trigger_point) or changed

        # ===== Layer 2: 落盘 + LLM 摘要 =====
        self._log(
            f"⚠️  [{trigger_point}] Layer2: {current_tokens}/{self.context_window} "
            f"({100 * current_tokens / self.context_window:.0f}%) 超阈值 → 摘要压缩"
        )
        self._do_compact(trigger_point=trigger_point, current_tokens=current_tokens)
        self._apply_context_hooks(trigger_point)
        return True

    def _apply_context_hooks(self, trigger_point: str) -> bool:
        """跑注册的 context_hooks (Layer1/Layer2 之后)。返回 hooks 是否改了 messages。

        钩子签名: hook(messages, trigger_point) -> messages。skills 层用它做 re-attach,
        把被驱逐/摘要掉的 skill 手册按预算补回上下文。钩子异常不应炸主循环。
        """
        changed = False
        for hook in self.context_hooks:
            try:
                new_messages = hook(self.messages, trigger_point)
            except Exception as e:  # 钩子是扩展点, 失败降级, 不影响主流程
                self._log(f"⚠️  context_hook {getattr(hook, '__name__', hook)} 失败: {e}")
                continue
            if new_messages is not None and new_messages is not self.messages:
                self.messages = new_messages
                changed = True
        return changed

    def _do_compact(self, trigger_point: str = "manual",
                    current_tokens: Optional[int] = None) -> tuple[int, int]:
        """Layer 2 核心：落盘 → LLM 摘要 → 清孤儿 tool_result。被 Layer2 和 compact 工具共用。

        Returns:
            (old_tokens, new_tokens)
        """
        if current_tokens is None:
            current_tokens = estimate_messages_tokens(self.messages)

        # 摘要前先落盘全量（有损压缩前留无损备份）
        snap = save_conversation_snapshot(self.messages, self.compaction_dir, self.session_id)
        if snap:
            self._log(f"💾 全量对话已落盘: {snap}")

        compressed = compress_messages(
            self.messages, self.client, self.model, keep_first=1, keep_last=2,
        )
        if compressed is None:
            self._log("⚠️  LLM 摘要失败 → 硬截断兜底")
            compressed = hard_truncate_fallback(self.messages, keep_first=1, keep_last=3)

        # 摘要/截断可能把某些 tool_use 收走，留下孤儿 tool_result → 清理
        compressed = drop_orphan_tool_results(compressed)

        old_tokens = current_tokens
        self.messages = compressed
        new_tokens = estimate_messages_tokens(self.messages)
        self.compression_count += 1
        if trigger_point == "pre_call":
            self.compression_pre_call += 1
        else:
            self.compression_post_tool += 1

        reduction = 100 * (1 - new_tokens / old_tokens) if old_tokens else 0
        self._log(f"✅ Layer2 compact: {old_tokens} → {new_tokens} tokens ({reduction:.0f}% reduction)")
        return old_tokens, new_tokens

    # ============================================================
    # Tool-use 批处理 (v5: 并行 + compact 拦截)
    # ============================================================

    def _process_tool_use_blocks(self, content_blocks) -> list[dict]:
        """处理一个 assistant 响应里的所有 tool_use，返回有序 tool_results。

        v5 改动:
            - 多个普通工具 → ThreadPoolExecutor 并发 (parallel_tools=True)
            - compact 工具 → 串行拦截执行 (它要改 self.messages，不是纯函数)
            - tool_results 严格按原 block 顺序返回 (并发不打乱配对)

        关于 compact 的安全性: compress_messages keep_last>=2，当前 assistant
        (含 tool_use) 是最后一条，必被保留，所以 compact 后再 append 这些
        tool_use 对应的 tool_result 仍然配对成立。
        """
        tool_uses = []
        for block in content_blocks:
            if block.type == "text" and block.text.strip():
                self._log(f"  thinking: {block.text[:150]}")
            if block.type == "tool_use":
                tool_uses.append(block)

        normal = [b for b in tool_uses if b.name != COMPACT_TOOL_NAME]
        compacts = [b for b in tool_uses if b.name == COMPACT_TOOL_NAME]

        results_by_id: dict[str, str] = {}

        # ----- 普通工具: 并发或串行 -----
        for b in normal:
            self._log(f"  → {b.name}({json.dumps(b.input, ensure_ascii=False)[:100]})")

        if normal and self.parallel_tools and len(normal) > 1:
            from concurrent.futures import ThreadPoolExecutor
            workers = min(self.tool_max_workers, len(normal))
            with ThreadPoolExecutor(max_workers=workers) as ex:
                future_to_block = {
                    ex.submit(self._execute_tool, b.name, b.input): b for b in normal
                }
                for fut, b in future_to_block.items():
                    try:
                        results_by_id[b.id] = fut.result()
                    except Exception as e:
                        results_by_id[b.id] = f"Tool execution error: {type(e).__name__}: {e}"
            self._log(f"  ⚡ {len(normal)} 个工具并发执行完成 (workers={workers})")
        else:
            for b in normal:
                results_by_id[b.id] = self._execute_tool(b.name, b.input)

        # ----- compact: 串行 -----
        for b in compacts:
            old, new = self._do_compact(trigger_point="model_compact")
            results_by_id[b.id] = (
                f"[COMPACTED] 上下文已从 ~{old} 压缩到 ~{new} tokens。"
                f"最近几轮保留，更早历史已摘要。"
            )

        # ----- 按原顺序组装 tool_results -----
        tool_results = []
        for b in tool_uses:
            result = results_by_id.get(b.id, "")
            if len(result) > 5000:
                self._log(f"  ℹ️  Large tool_result: {len(result)} chars (~{len(result)//4} tokens)")
            tool_results.append({
                "type": "tool_result",
                "tool_use_id": b.id,
                "content": result,
            })
        return tool_results

    # ============================================================
    # Main loop
    # ============================================================

    def _checkpoint_metrics_dict(self) -> dict:
        """打包当前 metrics 为可 JSON 序列化的 dict (写 checkpoint 用)."""
        return {
            "total_input_tokens": self.total_input_tokens,
            "total_output_tokens": self.total_output_tokens,
            "compression_count": self.compression_count,
            "compression_pre_call": self.compression_pre_call,
            "compression_post_tool": self.compression_post_tool,
            "permission_denials": self.permission_denials,
            "tool_metrics": [
                {
                    "tool_name": m.tool_name,
                    "decision": m.permission_decision,
                    "duration_s": m.duration_s,
                    "success": m.success,
                    "output_size": m.output_size,
                }
                for m in self.tool_metrics
            ],
        }

    def _checkpoint_save(self, status: str = "running"):
        """每轮 ReAct 结束时调用. 静默失败不影响主流程."""
        if self.checkpoint_store is None or self.session_id is None:
            return
        try:
            self.checkpoint_store.update_session(
                self.session_id,
                messages=self.messages,
                metrics=self._checkpoint_metrics_dict(),
                status=status,
            )
        except Exception as e:
            self._log(f"  [checkpoint warn] save failed: {type(e).__name__}: {e}")

    def run(self, user_input: str) -> AgentResult:
        """主 ReAct loop。v3.2 → v4 几乎不变,新增 metrics + Phase C checkpoint。"""
        # Reset state
        self.messages = [{"role": "user", "content": user_input}]
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.compression_count = 0
        self.compression_pre_call = 0
        self.compression_post_tool = 0
        self.tool_metrics = []         # v4
        self.permission_denials = 0    # v4
        self.tool_result_evictions = 0          # v5
        self.total_cache_creation_tokens = 0    # v5
        self.total_cache_read_tokens = 0        # v5

        # 也清掉 PermissionManager 的 audit log (per-run scoped)
        if self.permission_manager is not None:
            self.permission_manager.reset_log()

        # Phase C: 创建 checkpoint session (如果 store 已配)
        if self.checkpoint_store is not None and self.session_id is None:
            self.session_id = self.checkpoint_store.create_session(
                agent_name=self.name,
                user_query=user_input,
                system_prompt=self.system_prompt,
                model=self.model,
            )
            self._log(f"checkpoint session_id={self.session_id}")

        self._log(f"START: {user_input[:100]}...")

        for iteration in range(self.max_iterations):
            # ===== 事前: 分层上下文管理 (Layer1 驱逐 + Layer2 摘要) =====
            self._manage_context(trigger_point="pre_call")

            try:
                kwargs = self._build_request_kwargs()
                response = self.client.messages.create(**kwargs)
                self._record_usage(response.usage)

            except Exception as e:
                error_msg = f"API error in iteration {iteration + 1}: {type(e).__name__}: {str(e)}"
                self._log(error_msg)
                # Phase C: 失败也写盘
                if self.checkpoint_store is not None and self.session_id is not None:
                    try:
                        self.checkpoint_store.finalize_session(
                            self.session_id, status="failed", error=error_msg,
                        )
                    except Exception:
                        pass
                return self._build_result(iteration, error_msg)

            self.messages.append({"role": "assistant", "content": response.content})

            if response.stop_reason == "end_turn":
                final_text = "\n".join(
                    block.text for block in response.content if block.type == "text"
                )
                self._log(
                    f"DONE in {iteration + 1} iterations, "
                    f"tokens: {self.total_input_tokens}+{self.total_output_tokens}, "
                    f"compressions: {self.compression_count} "
                    f"(pre={self.compression_pre_call}, post={self.compression_post_tool}), "
                    f"tool_calls={len(self.tool_metrics)}, denials={self.permission_denials}"
                )
                # Phase C: 完成时写最终状态
                if self.checkpoint_store is not None and self.session_id is not None:
                    try:
                        self.checkpoint_store.update_session(
                            self.session_id,
                            messages=self.messages,
                            metrics=self._checkpoint_metrics_dict(),
                        )
                        self.checkpoint_store.finalize_session(
                            self.session_id, status="completed", final_text=final_text,
                        )
                    except Exception as e:
                        self._log(f"  [checkpoint warn] finalize failed: {e}")
                return self._build_result(iteration + 1, None, final_text)

            if response.stop_reason == "tool_use":
                # v5: 并行执行 + compact 拦截，返回有序 tool_results
                tool_results = self._process_tool_use_blocks(response.content)
                self.messages.append({"role": "user", "content": tool_results})

                # ===== 事后: 分层上下文管理 (大 tool_result 在此时进入) =====
                self._manage_context(trigger_point="post_tool")

                # Phase C: 每完成一轮 (包括 tool_results 已写入 messages) 后存 checkpoint
                # 这是 resume 的"恢复点" — crash 后从这一轮的 messages 状态续上
                self._checkpoint_save(status="running")

                continue

            self._log(f"unexpected stop_reason: {response.stop_reason}")
            return self._build_result(
                iteration + 1,
                f"Unexpected stop_reason: {response.stop_reason}",
            )

        return self._build_result(
            self.max_iterations,
            f"Max iterations ({self.max_iterations}) reached",
        )

    def resume(self, session_id: str) -> AgentResult:
        """
        Phase C: 从 checkpoint 续跑.

        语义: 加载已保存的 messages, 然后从下一轮开始跑 ReAct loop.

        诚实声明: 这不是"完美 resume" — LLM 中间 reasoning state 不可序列化.
        我们恢复的是已完成轮次的 messages 历史 (包括 user query / assistant /
        tool_result), 然后从此为基础进入下一轮 LLM 调用.

        Args:
            session_id: 之前 run() 创建并存盘的 session.

        Raises:
            RuntimeError: checkpoint_store 未配置, 或 session_id 不存在.

        Returns:
            AgentResult: 续跑后的最终结果.
        """
        if self.checkpoint_store is None:
            raise RuntimeError("Cannot resume: checkpoint_store not configured.")

        sess = self.checkpoint_store.load_session(session_id)
        if sess is None:
            raise RuntimeError(f"Session not found: {session_id}")

        if sess["status"] == "completed":
            self._log(f"Session {session_id} already completed. Returning final_text.")
            m = sess.get("metrics", {})
            return AgentResult(
                final_text=sess.get("final_text", ""),
                messages=sess.get("messages", []),
                iterations=0,  # 没有新轮次
                input_tokens=m.get("total_input_tokens", 0),
                output_tokens=m.get("total_output_tokens", 0),
                error=None,
                compression_count=m.get("compression_count", 0),
                tool_metrics=[],
                permission_denials=m.get("permission_denials", 0),
            )

        # 恢复状态
        self.session_id = session_id
        self.messages = sess["messages"]
        m = sess.get("metrics", {})
        self.total_input_tokens = m.get("total_input_tokens", 0)
        self.total_output_tokens = m.get("total_output_tokens", 0)
        self.compression_count = m.get("compression_count", 0)
        self.compression_pre_call = m.get("compression_pre_call", 0)
        self.compression_post_tool = m.get("compression_post_tool", 0)
        self.permission_denials = m.get("permission_denials", 0)
        self.tool_metrics = []  # 历史 metrics 不可恢复成对象, 留空, 后续轮的会进来

        if self.permission_manager is not None:
            self.permission_manager.reset_log()

        # 标记 status 重新进入 running
        try:
            self.checkpoint_store.update_session(session_id, status="running")
        except Exception:
            pass

        self._log(f"RESUME session_id={session_id}, messages={len(self.messages)}")

        # 进入主 loop. 注意我们已有 messages, 直接进 LLM 调用循环.
        # 复用 run() 主体不可行 (它会 reset state), 这里走简化版循环.
        return self._react_loop_continue()

    def _react_loop_continue(self) -> AgentResult:
        """
        从当前 self.messages 状态进入 ReAct 循环.
        run() 和 resume() 共用的核心循环 — 但为最小化改动, run() 仍保持原状,
        只有 resume() 走这条路径.
        """
        for iteration in range(self.max_iterations):
            self._manage_context(trigger_point="pre_call")

            try:
                kwargs = self._build_request_kwargs()
                response = self.client.messages.create(**kwargs)
                self._record_usage(response.usage)
            except Exception as e:
                error_msg = f"API error during resume iter {iteration + 1}: {type(e).__name__}: {e}"
                self._log(error_msg)
                if self.checkpoint_store is not None and self.session_id is not None:
                    try:
                        self.checkpoint_store.finalize_session(
                            self.session_id, status="failed", error=error_msg)
                    except Exception:
                        pass
                return self._build_result(iteration, error_msg)

            self.messages.append({"role": "assistant", "content": response.content})

            if response.stop_reason == "end_turn":
                final_text = "\n".join(
                    b.text for b in response.content if b.type == "text"
                )
                self._log(f"RESUME DONE in {iteration + 1} more iterations")
                if self.checkpoint_store is not None and self.session_id is not None:
                    try:
                        self.checkpoint_store.update_session(
                            self.session_id,
                            messages=self.messages,
                            metrics=self._checkpoint_metrics_dict(),
                        )
                        self.checkpoint_store.finalize_session(
                            self.session_id, status="completed", final_text=final_text)
                    except Exception:
                        pass
                return self._build_result(iteration + 1, None, final_text)

            if response.stop_reason == "tool_use":
                tool_results = self._process_tool_use_blocks(response.content)
                self.messages.append({"role": "user", "content": tool_results})
                self._manage_context(trigger_point="post_tool")
                self._checkpoint_save(status="running")
                continue

            return self._build_result(
                iteration + 1, f"Unexpected stop_reason: {response.stop_reason}")

        return self._build_result(
            self.max_iterations, f"Max iterations ({self.max_iterations}) reached")

    def _build_result(
        self,
        iterations: int,
        error: Optional[str],
        final_text: str = "",
    ) -> AgentResult:
        """统一构造 AgentResult,避免散在各处。"""
        return AgentResult(
            final_text=final_text,
            messages=self.messages,
            iterations=iterations,
            input_tokens=self.total_input_tokens,
            output_tokens=self.total_output_tokens,
            error=error,
            compression_count=self.compression_count,
            compression_pre_call=self.compression_pre_call,
            compression_post_tool=self.compression_post_tool,
            tool_metrics=list(self.tool_metrics),
            permission_denials=self.permission_denials,
            tool_result_evictions=self.tool_result_evictions,
            cache_creation_tokens=self.total_cache_creation_tokens,
            cache_read_tokens=self.total_cache_read_tokens,
        )
