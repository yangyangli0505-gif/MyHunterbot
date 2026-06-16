"""
产品猎手脚本的公共底座 (Claude Code 式 skill: 能力是脚本, agent 用 bash 调)。

每个脚本是独立进程, 没法共享内存里的 ProductStore, 所以这里提供一个**磁盘 store**:
抓到的完整 Product 落盘成 JSON, 每条发一个短 id (gh1/xhs2...); 脚本只把 id+摘要打到
stdout (进 agent 上下文), 完整 payload 留在盘上, agent 用 id 引用。这保留了原工具
"回摘要不回完整 payload"的取向, 只是把跨调用的共享状态从内存挪到了磁盘。

import 本模块时自动 bootstrap: 把项目根加进 sys.path、强制 utf-8、加载 .env。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

# scripts/ -> product_hunter/ -> skills/ -> 项目根
PROJECT_ROOT = Path(__file__).resolve().parents[3]
SKILL_DIR = Path(__file__).resolve().parents[1]
STORE_DIR = SKILL_DIR / ".store"
STORE_FILE = STORE_DIR / "products.json"

_ABBR = {"github": "gh", "xiaohongshu": "xhs", "x": "x", "producthunt": "ph"}


def _bootstrap() -> None:
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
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
    except ImportError:
        pass


_bootstrap()

# bootstrap 之后才能按包路径 import 项目内模块
from skills.product_hunter.core.product import Product  # noqa: E402


# ============================================================
# 磁盘 store
# ============================================================

def load_store() -> dict:
    if STORE_FILE.exists():
        return json.loads(STORE_FILE.read_text(encoding="utf-8"))
    return {"counter": {}, "products": {}}


def save_store(store: dict) -> None:
    STORE_DIR.mkdir(parents=True, exist_ok=True)
    STORE_FILE.write_text(
        json.dumps(store, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )


def reset_store() -> None:
    """清空 store (每次新的 agent 会话开局调一次, 保持和原内存 store 一样的"每次干净")。"""
    if STORE_FILE.exists():
        STORE_FILE.unlink()


def add_products(store: dict, products: list) -> list[str]:
    """把抓到的 Product 落盘, 各发一个短 id, 返回 id 列表。"""
    ids = []
    for p in products:
        ab = _ABBR.get(p.source, p.source[:2])
        store["counter"][ab] = store["counter"].get(ab, 0) + 1
        sid = f"{ab}{store['counter'][ab]}"
        store["products"][sid] = p.to_dict()
        ids.append(sid)
    return ids


def get_product(store: dict, sid: str):
    d = store["products"].get(sid)
    return Product(**d) if d else None


def put_product(store: dict, sid: str, product) -> None:
    store["products"][sid] = product.to_dict()


def resolve_ids(store: dict, ids: list[str]) -> list[tuple]:
    """把 id 列表解析成 [(id, Product)]; 传 ['all'] 取全部已抓取的 (按落盘顺序)。"""
    if not ids:
        return []
    if "all" in ids:
        return [(sid, Product(**d)) for sid, d in store["products"].items()]
    out = []
    for i in ids:
        d = store["products"].get(i)
        if d:
            out.append((i, Product(**d)))
    return out


# ============================================================
# source 工厂 (源构造重, 用到才 import)
# ============================================================

def make_source(name: str, keywords, limit: int):
    if name == "github":
        from skills.product_hunter.sources import GitHubSource
        return GitHubSource(queries=keywords, max_repos=limit, recent_days=365,
                            min_stars=8, timeout_s=60)
    if name == "producthunt":
        from skills.product_hunter.sources import ProductHuntSource
        return ProductHuntSource(first=min(limit, 20))
    if name == "x":
        from skills.product_hunter.sources import XBrowserSource
        return XBrowserSource(keywords=keywords, count=min(limit, 50))
    if name == "xiaohongshu":
        from skills.product_hunter.sources import XiaohongshuBrowserSource
        return XiaohongshuBrowserSource(keywords=keywords, max_per_keyword=min(limit, 15))
    return None


def emit(obj: dict) -> None:
    """统一打印 JSON 结果到 stdout (给 agent 读)。"""
    print(json.dumps(obj, ensure_ascii=False, indent=2))
