"""
agent 入口 — 发一句指令, BaseAgent 自主调工具把活干完。

用法:
    .venv_win\\Scripts\\python.exe hunt.py "找今天 GitHub 上最有趣的 5 个 agent 类产品, 挑两个读下详情再推给我"

跑的是仓库根的 harness (BaseAgent: ReAct 循环 / 三层 context 压缩 / 权限三防御 /
per-tool metrics / checkpoint)。具体能力以 skill 形式挂在 skills/ 下, 这里默认注册
skills/product_hunter——agent 按需 load_skill 拉它的手册和工具。
"""

import sys
import argparse
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT))

# Windows 控制台默认 GBK, 中文 / emoji 会 UnicodeEncodeError, 强制 utf-8。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

try:
    from dotenv import load_dotenv
    env_file = PROJECT_ROOT / ".env"
    if env_file.exists():
        load_dotenv(env_file)
        print(f"[hunter-agent] loaded .env from {env_file}")
except ImportError:
    print("[hunter-agent] WARN: python-dotenv not installed")

import logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(message)s",
                    datefmt="%H:%M:%S")
for noisy in ("httpx", "httpcore", "urllib3", "openai"):
    logging.getLogger(noisy).setLevel(logging.WARNING)

from myagent import BaseAgent, SkillManager
from llm_client import LLMClient

from skills.product_hunter.skill import build_product_hunter_skill
from skills.product_hunter.scripts import _common as hunter_store
from base_tools import build_base_tools
from checkpoint_store import SQLiteCheckpointStore
from memory_store import MemoryStore

# checkpoint 数据库: 所有 session 的 messages/metrics 落这里 (WAL 模式)
CHECKPOINT_DB = PROJECT_ROOT / ".checkpoints" / "hunter.db"


# 瘦身后的 system_prompt: 只剩 agent 的身份 + 工作风格。产品猎手的操作手册收进 product_hunter
# skill (SKILL.md), 由 SkillManager 注入菜单, 模型按需 load_skill; 能力是 scripts/ 下的脚本,
# 模型加载手册后用常驻 bash 工具调它们。
BASE_SYSTEM_PROMPT = """你是一名帮 vibecoding 时代年轻 AI 开发者干活的 agent。
用户给你一句指令, 你**自主用工具把活干完**, 别中途停下来问他, 干完用一段话汇报结果。
判断任务该用哪个 skill, 先 load_skill 加载它的操作手册, 再照手册执行 (手册里的能力多为脚本, 用 bash 工具调)。"""


def build_agent(verbose: bool = True, max_iterations: int = 20,
                checkpoint_store=None, reset_products: bool = True) -> BaseAgent:
    llm = LLMClient.from_env()
    # 每次新会话开局清空磁盘 store, 和原内存 ProductStore 一样"每次干净"。
    # resume 时不清: 旧 messages 里引用的 product id 还要能查到。
    if reset_products:
        hunter_store.reset_store()

    # 跨会话长期记忆 (永不 reset): 去重历史 + notes。push.py 走同一个默认 .db。
    memory_store = MemoryStore()

    skills = SkillManager()
    skills.register(build_product_hunter_skill())

    agent = skills.build_agent(
        name="hunter_agent",
        base_system_prompt=BASE_SYSTEM_PROMPT,
        client=llm,
        model=None,  # 从 env LLM_MODEL 解析
        # 常驻: get_current_date / list_skills / web_search / bash / memory
        base_tools=build_base_tools(skills, memory_store=memory_store),
        max_iterations=max_iterations,
        verbose=verbose,
        checkpoint_store=checkpoint_store,  # Phase C: 每轮 messages+metrics 落 SQLite
    )
    print(f"[hunter-agent] provider={llm.provider}, model={agent.model}")
    print(f"[hunter-agent] skills={skills.names()} (渐进披露: 初始只有 load_skill)")
    print(f"[hunter-agent] 常驻工具: {[t for t in agent.tools]}")
    return agent


def _print_result(result):
    print("\n" + "=" * 60)
    print(result.final_text)
    print("=" * 60)
    print(f"[hunter-agent] iterations={result.iterations} | "
          f"tokens={result.total_tokens} | tool_calls={len(result.tool_metrics)} | "
          f"denials={result.permission_denials} | ok={result.success}")
    return 0 if result.success else 1


def main():
    parser = argparse.ArgumentParser(description="产品猎手 Agent (交互式, CLI)")
    parser.add_argument("query", nargs="?",
                        help="给 agent 的指令, 如: 找今天 GitHub 上最有趣的5个 agent 产品推给我")
    parser.add_argument("--max-iter", type=int, default=20, help="最大 ReAct 轮数")
    parser.add_argument("--quiet", action="store_true", help="少打中间过程")
    parser.add_argument("--resume", metavar="SESSION_ID",
                        help="从 checkpoint 续跑某个 8 位 hex session (崩溃恢复)")
    parser.add_argument("--list-sessions", action="store_true",
                        help="列出历史 session (id / 状态 / 轮数 / 指令), 然后退出")
    args = parser.parse_args()

    store = SQLiteCheckpointStore(CHECKPOINT_DB)

    # ---- 历史查询 ----
    if args.list_sessions:
        rows = store.list_sessions(limit=50)
        if not rows:
            print("(无历史 session)")
        for r in rows:
            print(f"{r['session_id']}  {r['status']:<9} rounds={r['rounds']:<3} "
                  f"{r['created_at']}  {(r['user_query'] or '')[:50]}")
        return 0

    # ---- 崩溃恢复: 从最后存盘的那一轮续跑 ----
    if args.resume:
        agent = build_agent(verbose=not args.quiet, max_iterations=args.max_iter,
                            checkpoint_store=store, reset_products=False)
        result = agent.resume(args.resume)
        return _print_result(result)

    # ---- 正常新跑 ----
    if not args.query:
        parser.error("需要 query (或用 --resume / --list-sessions)")
    agent = build_agent(verbose=not args.quiet, max_iterations=args.max_iter,
                        checkpoint_store=store)
    result = agent.run(args.query)
    print(f"[hunter-agent] session_id={agent.session_id} "
          f"(崩溃后可 --resume {agent.session_id})")
    return _print_result(result)


if __name__ == "__main__":
    sys.exit(main())
