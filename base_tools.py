"""
hunter agent 的**常驻工具** (开局就发给模型, 不用 load_skill)。

和 skill 工具的区别:
    skill 工具 (fetch/classify/read/push) 走渐进披露, load_skill 后才解锁;
    常驻工具开局就在 tools 字段里, 任何任务、还没 load 任何 skill 时就能用。

放这三个的理由:
    - get_current_date: SKILL.md 要求"优先推近一年的新东西", 但 LLM 不知道今天几号,
      没这个就判断不了"近一年"。零依赖。
    - list_skills:     让模型主动查"有哪些 skill 可加载 / 各自何时用" (菜单虽在 system,
      但 skill 多了之后主动查更灵活)。闭包持 SkillManager, 零依赖。
    - web_search:      通用联网搜索 (Tavily), 不 load 产品猎手也能查资料 / 答事实问题。
"""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

from myagent.skills import ToolSpec
from permissions import ToolPolicy

PROJECT_ROOT = Path(__file__).resolve().parent


# ============================================================
# get_current_date
# ============================================================

GET_CURRENT_DATE_SCHEMA = {
    "name": "get_current_date",
    "description": (
        "返回今天的日期 (本地时区 + UTC) 和星期。判断'近一年/最近发布'这类时效性时先调它, "
        "因为模型本身不知道今天几号。无需参数。"
    ),
    "input_schema": {"type": "object", "properties": {}},
}


def _get_current_date() -> dict:
    now = datetime.now().astimezone()
    return {
        "today": now.date().isoformat(),
        "weekday": now.strftime("%A"),
        "local_time": now.strftime("%Y-%m-%d %H:%M:%S %z"),
        "utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "one_year_ago": date(now.year - 1, now.month, min(now.day, 28)).isoformat(),
    }


# ============================================================
# list_skills (闭包持 SkillManager)
# ============================================================

LIST_SKILLS_SCHEMA = {
    "name": "list_skills",
    "description": (
        "列出当前可加载的所有 skill (名字 / 一句话描述 / 何时用)。想确认有哪些专项能力、"
        "或拿不准该 load 哪个时调它。返回后用 load_skill(name) 加载需要的那个。无需参数。"
    ),
    "input_schema": {"type": "object", "properties": {}},
}


def _make_list_skills(skills_manager):
    def list_skills() -> dict:
        items = []
        for name in skills_manager.names():
            sk = skills_manager.get(name)
            items.append({
                "name": sk.name,
                "description": sk.description,
                "when_to_use": sk.when_to_use,
            })
        return {"skills": items, "count": len(items),
                "note": "用 load_skill(name) 加载需要的 skill, 才会解锁它的工具和手册。"}
    return list_skills


# ============================================================
# web_search (Tavily)
# ============================================================

WEB_SEARCH_SCHEMA = {
    "name": "web_search",
    "description": (
        "联网搜索 (Tavily)。需要查事实、找资料、确认某个产品/项目的最新信息时用。"
        "返回若干条 {title, url, content 摘要}, 以及 Tavily 给的简短直答 (若有)。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "搜索词"},
            "max_results": {"type": "integer", "description": "返回条数, 默认 5, 上限 10"},
        },
        "required": ["query"],
    },
}

TAVILY_URL = "https://api.tavily.com/search"


def _web_search(query: str, max_results: int = 5) -> dict:
    api_key = os.getenv("TAVILY_API_KEY")
    if not api_key:
        return {"error": "未配置 TAVILY_API_KEY, 无法联网搜索。"}
    k = max(1, min(int(max_results or 5), 10))
    import httpx
    try:
        r = httpx.post(
            TAVILY_URL,
            json={"api_key": api_key, "query": query,
                  "search_depth": "basic", "max_results": k},
            timeout=20.0,
        )
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        return {"error": f"搜索失败: {type(e).__name__}: {e}"}
    results = [
        {"title": it.get("title", ""), "url": it.get("url", ""),
         "content": (it.get("content", "") or "")[:500]}
        for it in (data.get("results") or [])
    ]
    out = {"query": query, "results": results, "count": len(results)}
    if data.get("answer"):
        out["answer"] = data["answer"]
    return out


def _validate_query(inp: dict) -> tuple[bool, str]:
    q = (inp.get("query") or "").strip()
    return (True, "ok") if q else (False, "query 不能为空")


# ============================================================
# bash — 执行 shell 命令 (Claude Code 式 skill 的执行底座)
# ============================================================

BASH_SCHEMA = {
    "name": "bash",
    "description": (
        "在项目根目录执行一条 shell 命令, 返回 exit_code / stdout / stderr。"
        "skill 的能力以脚本形式提供 (load_skill 后看手册里给的脚本路径), 用本工具调 python "
        "跑它们, 例: python skills/product_hunter/scripts/fetch.py --sources github --limit 30。"
        "命令里开头的 python / python3 会自动用当前解释器 (保证用对 venv 和依赖)。"
        "stdout 过长会从尾部截断。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "command": {"type": "string", "description": "要执行的 shell 命令"},
            "timeout": {"type": "integer", "description": "超时秒数, 默认 300"},
        },
        "required": ["command"],
    },
}


def _run_bash(command: str, timeout: int = 300) -> dict:
    cmd = command.strip()
    # 把开头的 python/python3 换成当前解释器, 保证脚本用对 venv (Windows 下尤其重要)
    for prefix in ("python3 ", "python "):
        if cmd.startswith(prefix):
            cmd = f'"{sys.executable}" ' + cmd[len(prefix):]
            break
    try:
        r = subprocess.run(
            cmd, shell=True, cwd=str(PROJECT_ROOT),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=int(timeout or 300),
        )
    except subprocess.TimeoutExpired:
        return {"error": f"命令超时 (>{timeout}s)", "command": command}
    except Exception as e:
        return {"error": f"执行失败: {type(e).__name__}: {e}", "command": command}
    return {
        "exit_code": r.returncode,
        "stdout": (r.stdout or "")[-12000:],
        "stderr": (r.stderr or "")[-3000:],
    }


def _validate_command(inp: dict) -> tuple[bool, str]:
    c = (inp.get("command") or "").strip()
    return (True, "ok") if c else (False, "command 不能为空")


# ============================================================
# memory — 跨会话长期记忆 (闭包持 MemoryStore)
# ============================================================

MEMORY_SCHEMA = {
    "name": "memory",
    "description": (
        "跨会话长期记忆 (上次会话写的, 这次还在)。开干前先 recall/recent_pushes 看看历史, "
        "别重复推之前推过的, 也能延续之前记下的判断。action:\n"
        "  remember  —— 记一条值得长期记住的事 (text, 可选 tags)。如某类产品用户不感冒、某个判断结论。\n"
        "  recall    —— 按关键词 (query) 搜之前记的 notes。\n"
        "  recent_pushes —— 看最近推过哪些产品 (可选 days/limit), 即'上周推了啥', 用来避免重复推。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string",
                       "enum": ["remember", "recall", "recent_pushes"]},
            "text": {"type": "string", "description": "remember 时要记的内容"},
            "tags": {"type": "string", "description": "remember 时的可选标签"},
            "query": {"type": "string", "description": "recall 时的搜索关键词"},
            "days": {"type": "integer", "description": "recent_pushes 只看近 N 天"},
            "limit": {"type": "integer", "description": "返回条数上限, 默认 20"},
        },
        "required": ["action"],
    },
}


def _make_memory_tool(memory_store):
    def memory(action: str, text: str = "", tags: str = "", query: str = "",
               days: int = None, limit: int = 20) -> dict:
        limit = max(1, min(int(limit or 20), 100))
        if action == "remember":
            if not (text or "").strip():
                return {"error": "remember 需要 text"}
            nid = memory_store.add_note(text.strip(), (tags or "").strip())
            return {"ok": True, "note_id": nid}
        if action == "recall":
            return {"notes": memory_store.search_notes(query or "", limit=limit)}
        if action == "recent_pushes":
            return {"pushed": memory_store.list_pushed(
                limit=limit, days=int(days) if days else None)}
        return {"error": f"未知 action: {action!r}"}
    return memory


def _validate_memory(inp: dict) -> tuple[bool, str]:
    a = inp.get("action")
    if a not in ("remember", "recall", "recent_pushes"):
        return False, "action 必须是 remember / recall / recent_pushes"
    if a == "remember" and not (inp.get("text") or "").strip():
        return False, "remember 需要非空 text"
    return True, "ok"


# ============================================================
# 组装
# ============================================================

def build_base_tools(skills_manager, memory_store=None) -> list[ToolSpec]:
    """构造 hunter agent 的常驻工具列表 (传给 SkillManager.build_agent 的 base_tools)。

    memory_store: 给了就挂 memory 常驻工具 (跨会话记忆/去重历史)。None 则不挂。
    """
    tools = [
        ToolSpec(
            schema=GET_CURRENT_DATE_SCHEMA, handler=_get_current_date,
            tags={"base", "read-only"},
            policy=ToolPolicy(name="get_current_date", danger_level="low"),
        ),
        ToolSpec(
            schema=LIST_SKILLS_SCHEMA, handler=_make_list_skills(skills_manager),
            tags={"base", "meta"},
            policy=ToolPolicy(name="list_skills", danger_level="low"),
        ),
        ToolSpec(
            schema=WEB_SEARCH_SCHEMA, handler=_web_search,
            tags={"base", "read-only", "network"},
            policy=ToolPolicy(name="web_search", param_validator=_validate_query,
                              danger_level="low"),
        ),
        ToolSpec(
            schema=BASH_SCHEMA, handler=_run_bash,
            tags={"base", "exec"},
            # 任意命令执行: 标 high; CLI 下无 confirm_callback → 自动放行但留审计。
            policy=ToolPolicy(name="bash", param_validator=_validate_command,
                              danger_level="high"),
        ),
    ]
    if memory_store is not None:
        tools.append(ToolSpec(
            schema=MEMORY_SCHEMA, handler=_make_memory_tool(memory_store),
            tags={"base", "memory"},
            policy=ToolPolicy(name="memory", param_validator=_validate_memory,
                              danger_level="low"),
        ))
    return tools


__all__ = ["build_base_tools", "_get_current_date", "_web_search", "_make_list_skills",
           "_run_bash", "_make_memory_tool", "GET_CURRENT_DATE_SCHEMA",
           "LIST_SKILLS_SCHEMA", "WEB_SEARCH_SCHEMA", "BASH_SCHEMA", "MEMORY_SCHEMA"]
