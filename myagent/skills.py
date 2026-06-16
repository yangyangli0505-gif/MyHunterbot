"""
myagent.skills — Claude Code 式 "渐进披露 (progressive disclosure)" skill 层。

为什么要这一层 (区别于直接 tool_registry):
    把一个领域能力 (一组工具 + 一大段操作手册 instructions) 全塞进 system_prompt,
    会让上下文越堆越大、无关任务也得带着它。Claude Code 的做法是:
        - system_prompt 里只放每个 skill 的 **名字 + 一句话** (菜单, 几十 token)
        - 模型判断任务需要某 skill 时, 调 load_skill(name)
        - 该 skill 的**完整 instructions 通过 tool_result 按需注入**, 同时**解锁它的专属工具**
    没用到的 skill 永远不进上下文。这就是 "progressive disclosure"。

实现要点 (关键: 不改 agent.py):
    - BaseAgent 每轮 run 都重新读 self.tools 构造 tool schemas (见 agent.py
      _build_request_kwargs → _build_tool_schemas), 并在执行时按 self.tools 解析 handler。
      所以 load_skill 的 handler 只要往 agent.tools 里塞条目, 下一轮模型就能看到/调用该工具。
    - 各 skill 工具的 PermissionManager 策略**一开始就全注册好** (策略不发给模型, 没有
      上下文成本); 真正控制"模型能不能看到工具"的是 self.tools 是否有它。两者解耦:
      策略管"能不能调", self.tools 管"看不看得见"。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional, Union

from permissions import PermissionManager, ToolPolicy
from message_compression import EVICTED_PLACEHOLDER
from token_counter import estimate_tokens


# load_skill 返回的手册里埋一个 sentinel, 让 SkillReattachHook 能在 messages 里
# 认出"这条 tool_result 是某 skill 的手册", 即使后来被压缩/驱逐过也能定位还原。
# 放成 JSON 第一个字段, 这样即使手册被截断也保得住 marker。
_MANUAL_MARKER_RE = re.compile(r"<<SKILL_MANUAL:([^>]+)>>")


def _manual_marker(skill_name: str) -> str:
    return f"<<SKILL_MANUAL:{skill_name}>>"


def _content_to_str(c) -> str:
    """把 tool_result/text block 的 content 归一成字符串 (content 可能是 str 或 block list)。"""
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        parts = []
        for b in c:
            if isinstance(b, dict):
                parts.append(str(b.get("text") or b.get("content") or ""))
            else:
                parts.append(str(b))
        return "\n".join(parts)
    if isinstance(c, dict):
        return str(c.get("text") or c.get("content") or "")
    return "" if c is None else str(c)


def _parse_frontmatter(text: str) -> tuple[dict, str]:
    """解析 SKILL.md 的 YAML-ish frontmatter。

    只支持 `key: value` 单行字段 (skill 元数据 name/description/when_to_use 够用),
    不引 pyyaml —— 框架 dependency-light, 一个 12000 行的框架不该为 3 个字符串加依赖。

    返回 (meta: dict, body: str)。无 frontmatter 时返回 ({}, 原文)。
    """
    if not text.lstrip().startswith("---"):
        return {}, text
    lines = text.splitlines()
    # 跳过 BOM/空白后第一条 --- 围栏
    start = next((i for i, ln in enumerate(lines) if ln.strip() == "---"), None)
    if start is None:
        return {}, text
    end = next((i for i in range(start + 1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return {}, text
    meta: dict = {}
    for ln in lines[start + 1:end]:
        if not ln.strip() or ":" not in ln:
            continue
        k, _, v = ln.partition(":")
        meta[k.strip()] = v.strip().strip('"').strip("'")
    body = "\n".join(lines[end + 1:]).strip()
    return meta, body


@dataclass
class ToolSpec:
    """一个工具的完整声明: schema(含 name/description/input_schema) + handler + 可选 tag/权限策略。

    skill 用它携带自己的工具; 加载 skill 时这些工具被激活进 agent.tools, 它们的
    权限策略 (若有) 在 build 阶段就注册进 PermissionManager。
    """

    schema: dict
    handler: Callable
    tags: set = field(default_factory=set)
    policy: Optional[ToolPolicy] = None

    @property
    def name(self) -> str:
        return self.schema["name"]


@dataclass
class Skill:
    """一个可声明、可复用、可按需加载的能力包。

    name:         唯一标识, 也是 load_skill 的入参。
    description:  一句话, 进 system_prompt 菜单, 给模型路由用 (省 token, 别写长)。
    instructions: 完整操作手册。**不进 system_prompt**, load_skill 时经 tool_result 注入。
    tools:        该 skill 专属工具; load 后才解锁。
    when_to_use:  可选的触发提示, 也进菜单, 帮模型判断何时加载。
    """

    name: str
    description: str
    instructions: str
    tools: list[ToolSpec] = field(default_factory=list)
    when_to_use: str = ""

    @classmethod
    def from_md(
        cls,
        path: Union[str, Path],
        tools: Optional[list[ToolSpec]] = None,
    ) -> "Skill":
        """从 Claude Code 风格的 SKILL.md 加载 skill 的元数据 + 手册。

        SKILL.md 结构:
            ---
            name: product_hunter
            description: 一句话, 进 system_prompt 菜单
            when_to_use: 可选, 触发提示
            ---
            <这下面整段是 instructions (操作手册), load_skill 时经上下文注入>

        工具 (tools) 仍由调用方用 Python 传入 —— 工具是代码 (handler + 运行期依赖如
        store/llm), 没法写进 .md。.md 只承载"文本手册 + 元数据"那部分。
        name 缺省时回退成所在目录名 (Claude Code 同款约定)。
        """
        p = Path(path)
        meta, body = _parse_frontmatter(p.read_text(encoding="utf-8"))
        name = meta.get("name") or p.parent.name
        if not body.strip():
            raise ValueError(f"SKILL.md 正文为空 (没有手册内容): {p}")
        return cls(
            name=name,
            description=meta.get("description", ""),
            instructions=body,
            tools=tools or [],
            when_to_use=meta.get("when_to_use", ""),
        )


# ============================================================
# load_skill meta-tool
# ============================================================

LOAD_SKILL_SCHEMA = {
    "name": "load_skill",
    "description": (
        "加载一个 skill 的完整操作手册并解锁它的专属工具。当你判断当前任务匹配某个 skill 时调用; "
        "返回值里的 instructions 就是该 skill 的详细操作指南, 按它执行。加载后该 skill 的专属工具"
        "才会出现在你的工具列表里。可加载的 skill 见 system prompt 的 skill 菜单。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "要加载的 skill 名 (见 system prompt 菜单)"},
        },
        "required": ["name"],
    },
}


class SkillReattachHook:
    """Claude Code 式 re-attach: 压缩/驱逐后把被调用过的 skill 手册按预算补回上下文。

    背景 (为什么需要它):
        load_skill 注入的手册是一条 tool_result。BaseAgent 的 Layer1 驱逐会在
        keep_recent_tool_results 轮后把它换成占位符, Layer2 摘要甚至整条删掉。但任务
        没跑完时手册不能丢——否则模型后面几步就不知道该怎么干了。

    Claude Code 的做法 (本类对标):
        摘要/驱逐后, 把每个**被调用过的 skill 的最近一次手册**重新挂回上下文; 每个 skill
        上限 per_skill_tokens (默认 5000), 所有 re-attach 的 skill 共享 total_tokens
        预算 (默认 25000), 最近调用的优先, 预算耗尽的旧 skill 就不再挂回 (留占位符)。

    实现 (注册成 BaseAgent.context_hooks, 每次 _manage_context 末尾被调一次):
        - _capture: 从 messages 里扫描带 marker 的手册 tool_result, 按 skill 缓存其
          最近一次原文 (tool_use_id + content)。手册原文还在时就把它记下来。
        - _restore: 对每个缓存的 skill (最近优先, 受预算约束):
            * 它的块被 Layer1 换成占位符 → 就地把 content 还原成 (截断到预算的) 手册;
            * 它的块被 Layer2 整条删了 → 把手册补成一段文本挂到最后一条消息;
            * 手册仍完好 (intact) → 不动, 但计入预算占用。
        marker 让还原幂等: 还原后的内容仍带 marker, 下一轮认得出, 不会重复挂。
    """

    PER_SKILL_TOKENS = 5000
    TOTAL_TOKENS = 25000

    def __init__(self, per_skill_tokens: Optional[int] = None,
                 total_tokens: Optional[int] = None):
        self.per_skill_tokens = per_skill_tokens or self.PER_SKILL_TOKENS
        self.total_tokens = total_tokens or self.TOTAL_TOKENS
        # skill_name -> {"tuid": str, "content": str, "order": int}  (order 大=近)
        self._cache: dict[str, dict] = {}
        self._counter = 0

    # -- BaseAgent context_hook 接口 --
    def __call__(self, messages: list[dict], trigger_point: str = "") -> list[dict]:
        self._capture(messages)
        self._restore(messages)
        return messages

    def _capture(self, messages: list[dict]) -> None:
        for m in messages:
            content = m.get("content")
            if not isinstance(content, list):
                continue
            for blk in content:
                if not (isinstance(blk, dict) and blk.get("type") == "tool_result"):
                    continue
                cstr = _content_to_str(blk.get("content"))
                if cstr == EVICTED_PLACEHOLDER:
                    continue  # 已被驱逐, 原文不在这, 别覆盖缓存
                mt = _MANUAL_MARKER_RE.search(cstr)
                if not mt:
                    continue
                skill = mt.group(1)
                tuid = blk.get("tool_use_id")
                prev = self._cache.get(skill)
                if prev is None or prev.get("tuid") != tuid or prev.get("content") != cstr:
                    self._counter += 1
                    self._cache[skill] = {"tuid": tuid, "content": cstr, "order": self._counter}

    def _restore(self, messages: list[dict]) -> None:
        if not self._cache:
            return

        # 索引当前 messages: tool_result 块按 tuid; 以及哪些 skill 手册当前可见 (非占位符)
        blocks_by_tuid: dict[str, dict] = {}
        markers_present: set[str] = set()
        for m in messages:
            content = m.get("content")
            if not isinstance(content, list):
                continue
            for blk in content:
                if not isinstance(blk, dict):
                    continue
                if blk.get("type") == "tool_result":
                    blocks_by_tuid[blk.get("tool_use_id")] = blk
                cstr = _content_to_str(blk.get("content") if "content" in blk else blk.get("text"))
                if cstr and cstr != EVICTED_PLACEHOLDER:
                    for mt in _MANUAL_MARKER_RE.finditer(cstr):
                        markers_present.add(mt.group(1))

        skills_recent_first = sorted(
            self._cache, key=lambda s: self._cache[s]["order"], reverse=True
        )

        budget = self.total_tokens
        to_append: list[tuple[str, str]] = []
        for skill in skills_recent_first:
            info = self._cache[skill]
            tuid = info["tuid"]
            blk = blocks_by_tuid.get(tuid)

            if skill in markers_present:
                # 手册还在上下文里, 不动, 但占预算
                budget -= min(self.per_skill_tokens, estimate_tokens(info["content"]))
                continue

            cap = min(self.per_skill_tokens, budget)
            capped = self._cap(info["content"], cap, skill)
            if not capped:
                continue  # 预算耗尽 → 这个旧 skill 不挂回 (留占位符)

            if blk is not None and _content_to_str(blk.get("content")) == EVICTED_PLACEHOLDER:
                blk["content"] = capped          # Layer1: 就地还原
                budget -= estimate_tokens(capped)
            elif blk is None:
                to_append.append((skill, capped))  # Layer2: 整条没了 → 补回
                budget -= estimate_tokens(capped)

        if to_append:
            blob = "\n\n".join(
                f"[skill 手册已重新挂载: {s}]\n{txt}" for s, txt in to_append
            )
            self._append_text(messages, blob)

    def _cap(self, text: str, max_tokens: int, skill: str) -> str:
        """把手册截到预算内。marker 在 JSON 最前面, 截断也保得住; 仍兜底补一个 marker。"""
        if max_tokens <= 0:
            return ""
        if estimate_tokens(text) <= max_tokens:
            return text
        keep_chars = max(0, max_tokens * 3)  # 保守按 ~3 字符/token 折算预算
        truncated = text[:keep_chars]
        if _manual_marker(skill) not in truncated:
            truncated = _manual_marker(skill) + "\n" + truncated
        return truncated + "\n…[手册超 re-attach 预算, 已截断]"

    @staticmethod
    def _append_text(messages: list[dict], text: str) -> None:
        block = {"type": "text", "text": text}
        last = messages[-1] if messages else None
        if last and last.get("role") == "user" and isinstance(last.get("content"), list):
            last["content"].append(block)
        else:
            messages.append({"role": "user", "content": [block]})


class SkillManager:
    """注册 skill、生成 system_prompt 菜单、构造带渐进披露能力的 BaseAgent。"""

    def __init__(self):
        self._skills: dict[str, Skill] = {}

    def register(self, skill: Skill) -> "SkillManager":
        if skill.name in self._skills:
            raise ValueError(f"Skill '{skill.name}' already registered.")
        self._skills[skill.name] = skill
        return self

    def register_many(self, skills: list[Skill]) -> "SkillManager":
        for s in skills:
            self.register(s)
        return self

    def get(self, name: str) -> Optional[Skill]:
        return self._skills.get(name)

    def names(self) -> list[str]:
        return list(self._skills.keys())

    def menu(self) -> str:
        """生成进 system_prompt 的 skill 菜单 (只含名字+描述, 不含 instructions)。"""
        if not self._skills:
            return "(当前没有可加载的 skill)"
        lines = []
        for s in self._skills.values():
            line = f"- {s.name}: {s.description}"
            if s.when_to_use:
                line += f" (何时用: {s.when_to_use})"
            lines.append(line)
        return "\n".join(lines)

    def system_prompt(self, base: str = "") -> str:
        """把 base 身份 + skill 菜单 + 加载说明拼成完整 system_prompt。"""
        menu = self.menu()
        guide = (
            "你可以按需加载下列 skill 来获得专项能力。每个 skill 是一套操作手册 + 专属工具, "
            "默认不在你的上下文里——判断任务匹配哪个 skill, 先调 load_skill(name) 把它加载进来, "
            "拿到操作手册并解锁它的工具后再干活。未加载任何 skill 时, 你只有 load_skill 这一个工具。\n\n"
            f"可加载的 skill:\n{menu}"
        )
        return f"{base.rstrip()}\n\n{guide}" if base.strip() else guide

    def build_agent(
        self,
        *,
        name: str = "skill_agent",
        base_system_prompt: str = "",
        client=None,
        model: Optional[str] = None,
        permission_manager: Optional[PermissionManager] = None,
        load_skill_danger_level: str = "low",
        base_tools: Optional[list["ToolSpec"]] = None,
        **agent_kwargs,
    ):
        """构造一个挂好渐进披露 skills 的 BaseAgent。

        - 初始只暴露 load_skill (+ base_tools) ; 各 skill 工具加载后才进 self.tools。
        - base_tools: **常驻工具**, 开局就进 self.tools (跟 load_skill 一样一直发给模型),
          区别于 skill 工具的延后解锁。适合放任何任务都可能用、还没 load 任何 skill 就要用
          的通用能力 (如 get_current_date / web_search / list_skills)。
        - 各 skill 工具 + base_tools 的权限策略在此一次性注册 (不进上下文)。
        - 不改 agent.py: load_skill 的 handler 闭包持有 agent 引用, 直接写 agent.tools。
        """
        from agent import BaseAgent
        from tools import ToolRegistry

        # ---- 权限: load_skill + 所有 skill 工具的策略一次性注册好 ----
        pm = permission_manager or PermissionManager(default_deny=True, agent_name=name)

        def _validate_load_skill(inp: dict) -> tuple[bool, str]:
            nm = inp.get("name")
            if not nm:
                return False, "name 不能为空"
            if nm not in self._skills:
                return False, f"未知 skill: {nm!r}, 可选: {self.names()}"
            return True, "ok"

        pm.register_policy(ToolPolicy(
            name="load_skill", param_validator=_validate_load_skill,
            danger_level=load_skill_danger_level,
            description="加载 skill 的操作手册并解锁其工具",
        ))
        for skill in self._skills.values():
            for spec in skill.tools:
                if spec.policy is not None:
                    pm.register_policy(spec.policy)

        # ---- 初始 registry: 只有 load_skill ----
        registry = ToolRegistry()
        _agent_box: dict = {}  # 解决 handler 需要 agent 引用、agent 又依赖 registry 的循环

        def load_skill(name: str):
            skill = self._skills.get(name)
            if skill is None:
                return {"error": f"未知 skill: {name!r}, 可选: {self.names()}"}
            agent = _agent_box.get("agent")
            newly, already = [], []
            for spec in skill.tools:
                tn = spec.name
                if agent is not None and tn in agent.tools:
                    already.append(tn)
                    continue
                if agent is not None:
                    agent.tools[tn] = {
                        "description": spec.schema["description"],
                        "input_schema": spec.schema["input_schema"],
                        "handler": spec.handler,
                    }
                newly.append(tn)
            return {
                # marker 放第一字段: 让 SkillReattachHook 在压缩后能认出并还原本手册
                "_manual_marker": _manual_marker(skill.name),
                "skill": skill.name,
                "instructions": skill.instructions,
                "activated_tools": newly,
                "already_active": already,
                "note": (
                    "以上 instructions 是本 skill 的操作手册, 严格按它执行。"
                    f"现在你可以调用这些工具: {newly + already}。"
                ),
            }

        registry.register_from_schema(LOAD_SKILL_SCHEMA, load_skill, tags={"skill", "meta"})

        # ---- 常驻工具: 开局就进 registry (=self.tools), 策略也注册好 ----
        for spec in (base_tools or []):
            registry.register_from_schema(spec.schema, spec.handler, tags=spec.tags)
            if spec.policy is not None:
                pm.register_policy(spec.policy)

        # re-attach 钩子: 压缩/驱逐后把被调用过的 skill 手册按预算补回上下文 (对标 Claude Code)
        reattach_hook = SkillReattachHook()

        agent = BaseAgent(
            name=name,
            system_prompt=self.system_prompt(base_system_prompt),
            tool_registry=registry,
            permission_manager=pm,
            client=client,
            model=model,
            context_hooks=[reattach_hook],
            **agent_kwargs,
        )
        _agent_box["agent"] = agent
        return agent


__all__ = [
    "ToolSpec", "Skill", "SkillManager", "SkillReattachHook",
    "LOAD_SKILL_SCHEMA", "_parse_frontmatter",
]
