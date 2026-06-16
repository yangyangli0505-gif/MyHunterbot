"""
Permission Manager - Tool-level Permission System
===================================================

设计哲学（来自 learn-claude-code 的核心抽象）:

    Harness = Tools + Knowledge + Observation + Action + Permissions
              ─────────────────────────────────────────  ──────────
                         能做什么                          能不能做

    "Permissions are first gate: should this tool run at all?"
    "Sandboxing is second gate: if it runs, what can it touch?"
                                            ── Anthropic Claude Code Docs

为什么需要 Permission？(v4 新增背景)

v3 的 myagents 只有 web_search/web_fetch 两个工具，都是只读、无副作用的。
v4 加入 python_exec / file_ops / bash_exec / browser_use 之后，agent 可以：
  - 写文件、删文件
  - 跑系统命令
  - 访问任意网络
  - 修改用户数据

如果不加 permission 层，一次 prompt injection 就能让 agent 干坏事。
更现实的问题是：agent 经常会"过度热情"——你让它处理一个数据集，
它会顺手 pip install 一堆东西、改你的环境变量、删除中间文件。
这不是恶意，是 agent 不知道"边界在哪里"。

Permission 的本质是：把"边界"显式声明给 agent，agent 越界时由 harness 拦截。

设计要点:

1. 三层 check（防御纵深）:
   - Layer 1: Tool whitelist     ← 这个工具能不能用？
   - Layer 2: Parameter validation ← 这个参数是不是危险的？
   - Layer 3: User confirmation  ← 高危操作是不是要人审批？

2. Audit log（可观测性）:
   每次 tool call 不管允不允许都记 log，便于事后分析。
   面试讲点："agent 的 debug 不能靠 print，要靠 audit log
              才能复现一个跑了 50 轮的任务里第 37 轮发生了什么"

3. 默认拒绝（fail-safe）:
   未知工具一律拒绝。这是从 production security 借来的原则。
   宁可让 agent 报错，也不要让它在不该跑的地方跑。

4. 不阻止 agent 思考：permission 拒绝时返回结构化错误，
   让 agent "知道为什么被拒绝"，而不是直接 crash。
   这样 agent 可以选择换个方法继续。
"""

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Optional


class PermissionDecision(Enum):
    """权限决策结果。"""
    ALLOW = "allow"           # 允许执行
    DENY = "deny"             # 直接拒绝
    NEEDS_CONFIRM = "confirm" # 需要用户确认（高危但合法）


@dataclass
class AuditLogEntry:
    """审计日志条目。"""
    timestamp: float
    tool_name: str
    tool_input: dict
    decision: PermissionDecision
    reason: str
    agent_name: str = "unknown"

    def to_dict(self) -> dict:
        return {
            "timestamp": self.timestamp,
            "tool_name": self.tool_name,
            "tool_input": self.tool_input,
            "decision": self.decision.value,
            "reason": self.reason,
            "agent_name": self.agent_name,
        }


# Validator 类型签名：拿到 tool_input，返回 (是否通过, 拒绝理由)
ParamValidator = Callable[[dict], tuple[bool, str]]


@dataclass
class ToolPolicy:
    """单个工具的权限策略。"""

    name: str
    # Layer 1: 是否在白名单
    allowed: bool = True
    # Layer 2: 参数校验函数（None 表示不校验参数）
    param_validator: Optional[ParamValidator] = None
    # Layer 3: 是否需要用户确认（典型场景：写操作、shell 执行）
    requires_confirm: bool = False
    # 工具的危险等级（仅用于 log 排序和 dashboard 展示）
    danger_level: str = "low"  # low / medium / high
    # 备注（写给 agent 看，被拒绝时返回给 agent 让它知道为什么）
    description: str = ""


class PermissionManager:
    """
    Tool 权限管理器。

    用法:
        pm = PermissionManager(default_deny=True)
        pm.register_policy(ToolPolicy(
            name="python_exec",
            allowed=True,
            param_validator=validate_python_code,
            requires_confirm=False,
            danger_level="medium",
        ))

        # 在 agent loop 里：
        decision, reason = pm.check("python_exec", {"code": "print(1)"})
        if decision == PermissionDecision.ALLOW:
            result = execute_tool(...)
        elif decision == PermissionDecision.DENY:
            result = f"[DENIED] {reason}"   # 返给 LLM
        elif decision == PermissionDecision.NEEDS_CONFIRM:
            if user_confirms():
                result = execute_tool(...)
            else:
                result = "[USER_DENIED]"
    """

    def __init__(
        self,
        default_deny: bool = True,
        confirm_callback: Optional[Callable[[str, dict, str], bool]] = None,
        agent_name: str = "default",
    ):
        """
        Args:
            default_deny: 未注册的工具是否默认拒绝。production 强烈推荐 True。
            confirm_callback: 高危操作的确认回调，签名 (tool_name, tool_input, reason) -> bool。
                              None 表示自动通过（适合非交互场景，如 batch eval）。
            agent_name: 当前 agent 名称，用于 audit log 区分。
        """
        self.default_deny = default_deny
        self.confirm_callback = confirm_callback
        self.agent_name = agent_name
        self.policies: dict[str, ToolPolicy] = {}
        self.audit_log: list[AuditLogEntry] = []

    def register_policy(self, policy: ToolPolicy):
        """注册一个工具的权限策略。"""
        self.policies[policy.name] = policy

    def register_many(self, policies: list[ToolPolicy]):
        """批量注册。"""
        for p in policies:
            self.register_policy(p)

    def check(self, tool_name: str, tool_input: dict) -> tuple[PermissionDecision, str]:
        """
        检查一次 tool call 是否被允许。

        Returns:
            (decision, reason)。reason 在 deny/confirm 时给 agent/user 看。

        三层 check 顺序（按成本从低到高）:
            Layer 1 (Whitelist) → Layer 2 (Param validation) → Layer 3 (User confirm)
        """
        policy = self.policies.get(tool_name)

        # ===== Layer 1: Whitelist =====
        if policy is None:
            if self.default_deny:
                reason = f"Tool '{tool_name}' is not registered (default-deny policy)."
                self._log(tool_name, tool_input, PermissionDecision.DENY, reason)
                return PermissionDecision.DENY, reason
            else:
                # default-allow 模式（不推荐，仅用于开发调试）
                reason = f"Tool '{tool_name}' not registered, default-allowed."
                self._log(tool_name, tool_input, PermissionDecision.ALLOW, reason)
                return PermissionDecision.ALLOW, reason

        if not policy.allowed:
            reason = f"Tool '{tool_name}' is explicitly disallowed. {policy.description}"
            self._log(tool_name, tool_input, PermissionDecision.DENY, reason)
            return PermissionDecision.DENY, reason

        # ===== Layer 2: Parameter validation =====
        if policy.param_validator is not None:
            try:
                ok, reason = policy.param_validator(tool_input)
            except Exception as e:
                # validator 自身抛异常视为拒绝（fail-safe）
                reason = f"Param validator crashed: {type(e).__name__}: {e}"
                self._log(tool_name, tool_input, PermissionDecision.DENY, reason)
                return PermissionDecision.DENY, reason

            if not ok:
                self._log(tool_name, tool_input, PermissionDecision.DENY, reason)
                return PermissionDecision.DENY, reason

        # ===== Layer 3: User confirm (高危操作) =====
        if policy.requires_confirm:
            if self.confirm_callback is None:
                # 没注册回调，默认通过（log 里会留痕）
                reason = "High-risk tool, but no confirm_callback registered → auto-allow."
                self._log(tool_name, tool_input, PermissionDecision.ALLOW, reason)
                return PermissionDecision.ALLOW, reason

            confirmed = self.confirm_callback(
                tool_name,
                tool_input,
                f"Tool '{tool_name}' is {policy.danger_level}-risk. Approve?",
            )
            if not confirmed:
                reason = f"User denied confirmation for high-risk tool '{tool_name}'."
                self._log(tool_name, tool_input, PermissionDecision.DENY, reason)
                return PermissionDecision.DENY, reason

        # 三层都通过
        self._log(tool_name, tool_input, PermissionDecision.ALLOW, "All checks passed.")
        return PermissionDecision.ALLOW, "OK"

    def _log(
        self,
        tool_name: str,
        tool_input: dict,
        decision: PermissionDecision,
        reason: str,
    ):
        """写一条 audit log。"""
        self.audit_log.append(AuditLogEntry(
            timestamp=time.time(),
            tool_name=tool_name,
            tool_input=tool_input,
            decision=decision,
            reason=reason,
            agent_name=self.agent_name,
        ))

    # ===== 可观测性接口 =====

    def get_audit_log(self, tool_name: Optional[str] = None) -> list[dict]:
        """获取审计日志，可按工具名过滤。"""
        entries = self.audit_log
        if tool_name:
            entries = [e for e in entries if e.tool_name == tool_name]
        return [e.to_dict() for e in entries]

    def get_stats(self) -> dict:
        """统计：每个工具被 allow/deny/confirm 多少次。"""
        stats: dict[str, dict[str, int]] = {}
        for entry in self.audit_log:
            tool_stats = stats.setdefault(entry.tool_name, {"allow": 0, "deny": 0, "confirm": 0})
            tool_stats[entry.decision.value] = tool_stats.get(entry.decision.value, 0) + 1
        return stats

    def reset_log(self):
        """清空 audit log（用于 eval 时每个 case 单独统计）。"""
        self.audit_log.clear()
