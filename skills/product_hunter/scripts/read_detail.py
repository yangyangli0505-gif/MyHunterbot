"""
read_detail.py — 读某条产品的完整内容 (深挖某条、推送前核对细节时用)。

用法:
    python skills/product_hunter/scripts/read_detail.py --id gh1
"""

import argparse

import _common


def main() -> int:
    ap = argparse.ArgumentParser(description="读单条产品详情")
    ap.add_argument("--id", required=True, help="产品短 id, 如 gh1 / xhs2")
    args = ap.parse_args()

    store = _common.load_store()
    p = _common.get_product(store, args.id)
    if not p:
        _common.emit({"error": f"未知 id: {args.id}"})
        return 0

    _common.emit({
        "id": args.id, "name": p.name, "source": p.source,
        "url": p.repo_url or p.url, "author": p.author,
        "is_open_source": p.is_open_source, "tags": p.tags,
        "title": p.title, "description": (p.description or "")[:3000],
        "summary": p.summary_zh, "innovation": p.innovation,
        "prospect": p.prospect, "score": p.interest_score,
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
