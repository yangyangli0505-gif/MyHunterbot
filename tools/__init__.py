"""
Tool Registry - Centralized tool management for MyAgent v4
============================================================

设计哲学:
    每个工具自己定义 schema + handler，通过 register_tool 注册到 registry。
    Registry 是 BaseAgent 唯一需要知道的"工具入口"。

    这种设计借鉴了：
    - Anthropic Claude Code 的 tool registration pattern
    - nanobot 的 MCP server tool registration
    - LangChain 的 Tool class（但简化掉了 abstract class 的复杂度）

为什么用 dict-based 注册而不是 class-based?

    LangChain 喜欢 BaseTool(ABC) 这种风格。我们不用，因为：
    1. 工具的本质是 (name, description, schema, handler) 4 元组
    2. dict 比 class 更轻、更易序列化、更易调试
    3. 每加一个工具不需要继承一个类
    4. 这跟 Claude SDK 原生的 tool 格式直接对应

为什么需要 registry 而不是 agent.tools 直接 dict?

    v3 的 myagents 直接用 dict，工具一多了之后:
    1. 注册时容易漏字段（schema 写了但 handler 没绑）
    2. 没法做 batch operation（启用/禁用一组工具）
    3. 没法 scope（不同 agent 用不同工具子集）

    Registry 提供：
    - 统一注册接口（少出错）
    - 标签分组（"读类工具"、"写类工具"、"网络类工具"）
    - 子集导出（agent 可以只拿"read-only" 工具）
"""

from typing import Callable, Optional


class ToolRegistry:
    """
    工具注册中心。

    用法:
        registry = ToolRegistry()
        registry.register(
            name="python_exec",
            description="...",
            input_schema={...},
            handler=python_exec_handler,
            tags={"compute", "write"},
        )

        # 给 agent 一个子集
        agent_tools = registry.export_subset(tags={"read-only"})
    """

    def __init__(self):
        self._tools: dict[str, dict] = {}

    def register(
        self,
        name: str,
        description: str,
        input_schema: dict,
        handler: Callable,
        tags: Optional[set[str]] = None,
    ):
        """注册一个工具。"""
        if name in self._tools:
            raise ValueError(f"Tool '{name}' already registered.")
        self._tools[name] = {
            "description": description,
            "input_schema": input_schema,
            "handler": handler,
            "tags": tags or set(),
        }

    def register_from_schema(
        self,
        schema: dict,
        handler: Callable,
        tags: Optional[set[str]] = None,
    ):
        """从 *_SCHEMA dict 注册。这种 schema 必含 name/description/input_schema 三个字段。"""
        self.register(
            name=schema["name"],
            description=schema["description"],
            input_schema=schema["input_schema"],
            handler=handler,
            tags=tags,
        )

    def unregister(self, name: str):
        self._tools.pop(name, None)

    def get(self, name: str) -> Optional[dict]:
        return self._tools.get(name)

    def all_names(self) -> list[str]:
        return list(self._tools.keys())

    def export_for_agent(self, names: Optional[list[str]] = None) -> dict[str, dict]:
        """
        导出为 BaseAgent.tools 兼容的格式: {name: {description, input_schema, handler}}。

        Args:
            names: 只导出这些工具。None 表示全部。
        """
        if names is None:
            names = self.all_names()
        return {
            name: {
                "description": self._tools[name]["description"],
                "input_schema": self._tools[name]["input_schema"],
                "handler": self._tools[name]["handler"],
            }
            for name in names
            if name in self._tools
        }

    def export_subset(self, tags: set[str]) -> dict[str, dict]:
        """按 tag 过滤导出。"""
        names = [n for n, t in self._tools.items() if t["tags"] & tags]
        return self.export_for_agent(names)

    def list_with_tags(self) -> list[dict]:
        """列出所有工具及其 tag，用于 dashboard 展示。"""
        return [
            {"name": n, "tags": sorted(t["tags"]), "description": t["description"][:80]}
            for n, t in self._tools.items()
        ]


# 历史说明: 这里曾有一个 build_default_registry(), 引用 tools/python_exec、
# tools/rag 等 6 个从未迁入本仓库的模块 (lazy import, 不调就不炸, 但调了必炸)。
# 本项目实际的工具构建路径是 base_tools.py + skill 闭包注册, 不走它。
# 死代码已删除 — 见 ARCHITECTURE.md "评测与代码卫生" 一节。

__all__ = ["ToolRegistry"]
