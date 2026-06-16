"""
myagent — A lightweight, dependency-light agent framework.

Public API:
    from myagent import BaseAgent, LLMClient
    from myagent.permissions import PermissionManager, ToolPolicy

Version: 0.4.0 (Phase B - 工程标准化)
"""

__version__ = "0.5.0"

# ============================================================
# Re-export from top-level modules for clean public API
# ============================================================
# 设计说明: 现有代码在仓库根目录用 `from agent import BaseAgent` 这种 unscoped
# import. 直接 pip install 装它会污染全局 namespace (agent / compression / 
# llm_client 这些都是常见词). 这里通过 myagent.__init__ 把它们 re-export
# 到 myagent.* 命名空间下, 让 `import myagent` 用户侧的 import 干净.
#
# 现有 examples/ + eval/ 仍然用 unscoped import 跑, 不破坏向下兼容.

import sys
from pathlib import Path

# 把仓库根目录加进 sys.path, 让 myagent 包能 re-export 根目录的模块
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Re-export 核心 API
from agent import BaseAgent, AgentResult, ToolCallMetric  # noqa: E402
from llm_client import LLMClient, UnifiedResponse, Block, Usage  # noqa: E402
from myagent.skills import Skill, ToolSpec, SkillManager, SkillReattachHook  # noqa: E402

__all__ = [
    "__version__",
    "BaseAgent", "AgentResult", "ToolCallMetric",
    "LLMClient", "UnifiedResponse", "Block", "Usage",
    "Skill", "ToolSpec", "SkillManager", "SkillReattachHook",
]
