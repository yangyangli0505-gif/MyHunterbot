"""
classify.py — 用 LLM 给产品批量打标+打分, 写回 store, 回按分降序的摘要。

用法:
    python skills/product_hunter/scripts/classify.py --ids all
    python skills/product_hunter/scripts/classify.py --ids gh1 gh2 ph3

内部 8 线程并发; 几十上百条没问题。输出 JSON:
    {classified, results:[{id, name, score, summary, is_ai_product, is_recent, is_foundation_model}]}
"""

import argparse

import _common
from myagent.workflow import parallel_map
from skills.product_hunter.core.filter import llm_classify_one
from llm_client import LLMClient


def main() -> int:
    ap = argparse.ArgumentParser(description="LLM 打标打分")
    ap.add_argument("--ids", nargs="+", required=True,
                    help="产品 id 列表; 传 all 给全部已抓取的打标")
    args = ap.parse_args()

    store = _common.load_store()
    items = _common.resolve_ids(store, args.ids)
    if not items:
        _common.emit({"error": "没有匹配的产品 id, 先跑 fetch.py 抓取。"})
        return 0

    llm = LLMClient.from_env()
    prods = [p for _, p in items]

    # 偏好注入: 把用户近期 Telegram 👍/👎 摘要带进打分 prompt。
    # preference_block 自带冷启动保护 (反馈 <5 条返回空串 → 行为同历史版本)。
    from memory_store import MemoryStore
    prefs = ""
    try:
        prefs = MemoryStore().preference_block(days=30)
    except Exception:
        pass  # 记忆库不可用不影响分类

    # llm_classify_one 原地改 Product; model=None → 内部按 env LLM_MODEL 解析
    parallel_map(lambda p: llm_classify_one(p, llm, prefs=prefs), prods,
                 max_workers=2, fail_safe=True, label="script_classify")

    out = []
    for sid, p in items:
        _common.put_product(store, sid, p)
        out.append({
            "id": sid, "name": p.name[:36],
            "is_ai_product": p.is_ai_product,
            "is_recent": p.is_recent,
            "is_foundation_model": p.is_foundation_model,
            "score": p.interest_score,
            "summary": p.summary_zh,
        })
    _common.save_store(store)

    out.sort(key=lambda d: d["score"], reverse=True)
    _common.emit({"classified": len(out), "results": out})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
