"""
fetch.py — 从指定源按关键词抓候选产品, 落盘并回每条的短 id。

用法:
    python skills/product_hunter/scripts/fetch.py --sources github producthunt \
        --keywords agent rag --limit 30

输出 JSON: {fetched_total, new_count, already_pushed_count, per_source, items:[{id, source, name, pushed}]}。
每条带 pushed 标 (true=之前推过): 只标不删, 你据此优先挑 pushed=false 的新货,
新货不够就继续抓 / 换词。真正的去重拦截在 push.py (最后一道保险)。
完整 Product 落盘到 .store/products.json, 不进 agent 上下文; agent 用 id 引用。
"""

import argparse

import _common
from memory_store import MemoryStore, product_fingerprint


def main() -> int:
    ap = argparse.ArgumentParser(description="抓候选产品")
    ap.add_argument("--sources", nargs="+", required=True,
                    choices=["github", "producthunt", "x", "xiaohongshu"],
                    help="要抓的源 (x/xiaohongshu 需本地 Chrome 登录, 拿不到自动返空)")
    ap.add_argument("--keywords", nargs="*", default=None,
                    help="搜索词 (github/x/xiaohongshu 用; producthunt 忽略)")
    ap.add_argument("--limit", type=int, default=30, help="每源最多抓多少条")
    args = ap.parse_args()

    store = _common.load_store()
    mem = MemoryStore()
    added = []
    per_source = {}
    new_count = 0
    for s in args.sources:
        src = _common.make_source(s, args.keywords or None, args.limit)
        if src is None:
            per_source[s] = "unknown source"
            continue
        prods = src.safe_fetch()  # 失败自动返回 []
        ids = _common.add_products(store, prods)
        per_source[s] = len(ids)
        for sid in ids:
            p = _common.get_product(store, sid)
            pushed = mem.is_pushed(product_fingerprint(p))  # 之前推过吗 (按 item_id)
            if not pushed:
                new_count += 1
            added.append({"id": sid, "source": s, "name": p.name[:36],
                          "pushed": pushed})
    _common.save_store(store)

    already = len(added) - new_count
    _common.emit({
        "fetched_total": len(added),
        "new_count": new_count,
        "already_pushed_count": already,
        "per_source": per_source,
        "items": added[:150],
        "note": (f"其中 {new_count} 个是新的 (pushed=false), {already} 个之前推过。"
                 "下一步 classify.py --ids all 打标; 优先挑新货, 新货不够就再抓/换词。"),
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
