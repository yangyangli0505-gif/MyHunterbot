"""
产品猎手 skill —— Claude Code 式: 纯手册 (SKILL.md) + 脚本 (scripts/*.py)。

和早期版本的区别: 不再把能力做成"注册进 self.tools 的程序化工具", 而是对齐 Claude Code——
能力是 scripts/ 下的 CLI 脚本, agent 加载本 skill 拿到手册后, 用常驻的 bash 工具调脚本干活。
所以本 skill 只承载文本手册, 不带任何专属工具 (tools=[])。
"""

from __future__ import annotations

from pathlib import Path

from myagent.skills import Skill

SKILL_MD = Path(__file__).resolve().parent / "SKILL.md"


def build_product_hunter_skill() -> Skill:
    """构造产品猎手 skill: 只读 SKILL.md 手册, 不挂程序化工具 (能力走 scripts/ + bash)。"""
    return Skill.from_md(SKILL_MD)


__all__ = ["build_product_hunter_skill", "SKILL_MD"]
