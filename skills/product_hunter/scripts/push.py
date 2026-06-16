"""
push.py — 把选定产品推到用户 Telegram (最终交付)。

用法:
    python skills/product_hunter/scripts/push.py --ids gh1 ph3 --header "🚀 今日 AI 产品精选"

推送格式自动带分数/分类/中文简介/创新点/前景/链接, 所以推之前最好先 classify。
"""

import argparse
import os

import _common
from skills.product_hunter.core.notifier import TelegramNotifier
from memory_store import MemoryStore, product_fingerprint


def main() -> int:
    ap = argparse.ArgumentParser(description="推送到 Telegram")
    ap.add_argument("--ids", nargs="+", required=True, help="要推送的产品 id 列表")
    ap.add_argument("--header", default="🚀 今日 AI 产品精选", help="推送标题")
    ap.add_argument("--force", action="store_true",
                    help="忽略去重, 连之前推过的也照推")
    args = ap.parse_args()

    store = _common.load_store()
    items = _common.resolve_ids(store, args.ids)
    prods = [p for _, p in items]
    if not prods:
        _common.emit({"error": "没有要推送的产品 (ids 没匹配到)。"})
        return 0

    # 跨会话去重: 过滤掉之前已经推过的 (除非 --force)
    mem = MemoryStore()
    skipped = []
    if not args.force:
        unpushed_fps = mem.filter_unpushed(product_fingerprint(p) for p in prods)
        to_send = [p for p in prods if product_fingerprint(p) in unpushed_fps]
        skipped = [p.name[:36] for p in prods
                   if product_fingerprint(p) not in unpushed_fps]
    else:
        to_send = prods

    if not to_send:
        # 全是推过的 — 不打扰 Telegram, 直接回报
        _common.emit({"pushed": False, "count": 0, "skipped_already_pushed": skipped,
                      "note": "这些产品之前都推过了, 没有新内容 (要强推加 --force)。"})
        return 0

    try:
        notifier = TelegramNotifier()
    except Exception as e:
        _common.emit({"error": f"Telegram 未配置, 无法推送: {e}"})
        return 0

    # 反馈按钮: 每个产品生成 12 位短 hash (callback_data 限 64 字节, item_id 可能超),
    # hash → 产品元数据 存进记忆库, 收反馈时 feedback.py 反查。
    import hashlib
    fb_hashes, fb_mapping = {}, {}
    for p in to_send:
        fp = product_fingerprint(p)
        h = hashlib.sha1(fp.encode("utf-8")).hexdigest()[:12]
        fb_hashes[p.item_id] = h
        fb_mapping[h] = {"fingerprint": fp, "name": p.name, "source": p.source,
                         "category": p.category, "maker": p.maker}
    mem.register_feedback_targets(fb_mapping)

    ok = notifier.send(to_send, header=args.header, feedback_hashes=fb_hashes)
    if ok:
        mem.record_pushed(to_send, session_id=os.getenv("HUNTER_SESSION_ID", ""))
    _common.emit({"pushed": ok, "count": len(to_send),
                  "names": [p.name[:36] for p in to_send],
                  "skipped_already_pushed": skipped})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
