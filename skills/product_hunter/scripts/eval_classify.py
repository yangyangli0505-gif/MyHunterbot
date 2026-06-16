"""
eval_classify.py — 量化 classify 分类器的质量 (precision / recall / F1 + 阈值扫描)。

这是整个项目的"验证循环": 没有它, classify.py 的四维打分只是一串没人校准过的数字。

系统的最终推送决策等价于:
    pred_keep(t) = is_ai_product AND (NOT is_foundation_model) AND interest_score >= t

本脚本拿人工标注的 gold_keep 当真值, 对 t=0..10 做阈值扫描, 报每档的
precision / recall / F1, 并在选定阈值下列出两类错误 (沿用内容治理的叫法):
    误杀 = gold_keep=true  但 pred=false  → 好货被毙 (伤召回)
    漏放 = gold_keep=false 但 pred=true   → 垃圾被推 (伤精确)

用法:
    # 真实跑一遍 LLM 分类 (会调 API, 8 线程并发), 结果缓存到 predictions.json
    python skills/product_hunter/scripts/eval_classify.py --run

    # 用上次缓存的预测重新算指标 (不调 API; 改了阈值/标注后重算用)
    python skills/product_hunter/scripts/eval_classify.py --cached

    # 指定汇报错误案例用的阈值 (默认 6)
    python skills/product_hunter/scripts/eval_classify.py --cached --threshold 7

改 prompt 后的标准流程: 改 filter.py 的 LLM_PROMPT → --run → 对比两次的 F1。
predictions.json 是一次性缓存, --run 会整体覆盖; 想留存历史就把 report 落盘
(--save-report) 后再改 prompt。
"""

import argparse
import json

import _common
from skills.product_hunter.core.product import Product

LABELSET = _common.SKILL_DIR / "eval" / "labelset.jsonl"
PREDICTIONS = _common.SKILL_DIR / "eval" / "predictions.json"


# ============================================================
# 数据加载
# ============================================================

def load_labeled() -> list[dict]:
    """读标注集, 只保留已标注 (gold_keep 是 true/false) 的行。"""
    if not LABELSET.exists():
        return []
    rows = []
    for line in LABELSET.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        d = json.loads(line)
        if isinstance(d.get("gold_keep"), bool):
            rows.append(d)
    return rows


def run_classifier(rows: list[dict]) -> dict:
    """对标注集真实跑一遍 LLM 分类, 返回 {item_id: classified product dict}。

    依赖 (llm_client / parallel_map) 延迟 import — --cached 路径完全不需要它们。
    """
    from llm_client import LLMClient
    from myagent.workflow import parallel_map
    from skills.product_hunter.core.filter import llm_classify_one

    prods = []
    for d in rows:
        kw = {k: d.get(k) for k in
              ("source", "item_id", "name", "url", "title",
               "description", "author", "is_open_source")}
        kw["tags"] = d.get("tags") or []
        # JSONL 里可能是 null, dataclass 不吃 None
        for k in ("name", "url", "title", "description", "author", "source"):
            kw[k] = kw[k] or ""
        kw["is_open_source"] = bool(kw["is_open_source"])
        prods.append(Product(**kw))

    llm = LLMClient.from_env()
    parallel_map(lambda p: llm_classify_one(p, llm), prods,
                 max_workers=8, fail_safe=True, label="eval_classify")

    preds = {p.item_id: p.to_dict() for p in prods}
    PREDICTIONS.parent.mkdir(parents=True, exist_ok=True)
    PREDICTIONS.write_text(
        json.dumps(preds, ensure_ascii=False, indent=2), encoding="utf-8")
    return preds


def load_cached_predictions() -> dict:
    if not PREDICTIONS.exists():
        return {}
    return json.loads(PREDICTIONS.read_text(encoding="utf-8"))


# ============================================================
# 指标
# ============================================================

def pred_keep(p: dict, threshold: int) -> bool:
    """复现 push 决策: 是 AI 产品、不是基础模型发布、且综合分过线。"""
    return (bool(p.get("is_ai_product"))
            and not bool(p.get("is_foundation_model"))
            and int(p.get("interest_score") or 0) >= threshold)


def prf(tp: int, fp: int, fn: int) -> tuple[float, float, float]:
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = (2 * precision * recall / (precision + recall)
          if (precision + recall) else 0.0)
    return round(precision, 3), round(recall, 3), round(f1, 3)


def evaluate(rows: list[dict], preds: dict, threshold: int) -> dict:
    paired = []  # (gold: bool, pred_dict)
    missing = []
    for d in rows:
        p = preds.get(d["item_id"])
        if p is None:
            missing.append(d["item_id"])
            continue
        paired.append((d["gold_keep"], p))

    # ---- 阈值扫描 ----
    sweep = []
    for t in range(0, 11):
        tp = sum(1 for g, p in paired if g and pred_keep(p, t))
        fp = sum(1 for g, p in paired if not g and pred_keep(p, t))
        fn = sum(1 for g, p in paired if g and not pred_keep(p, t))
        precision, recall, f1 = prf(tp, fp, fn)
        sweep.append({"threshold": t, "tp": tp, "fp": fp, "fn": fn,
                      "precision": precision, "recall": recall, "f1": f1})

    best = max(sweep, key=lambda s: s["f1"]) if paired else None

    # ---- 选定阈值下的错误案例 ----
    def brief(p: dict) -> dict:
        return {"item_id": p.get("item_id"), "name": (p.get("name") or "")[:40],
                "score": p.get("interest_score"),
                "is_ai_product": p.get("is_ai_product"),
                "is_foundation_model": p.get("is_foundation_model"),
                "summary": (p.get("summary_zh") or "")[:50]}

    misskill = [brief(p) for g, p in paired if g and not pred_keep(p, threshold)]
    leak = [brief(p) for g, p in paired if not g and pred_keep(p, threshold)]

    at_t = next(s for s in sweep if s["threshold"] == threshold)
    return {
        "labeled_total": len(rows),
        "evaluated": len(paired),
        "missing_predictions": missing,
        "threshold": threshold,
        "metrics_at_threshold": at_t,
        "误杀_好货被毙": misskill,
        "漏放_垃圾被推": leak,
        "threshold_sweep": sweep,
        "best_f1_threshold": best,
    }


# ============================================================
# main
# ============================================================

def main() -> int:
    ap = argparse.ArgumentParser(description="评测 classify 分类质量")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--run", action="store_true",
                   help="真实跑 LLM 分类并缓存预测")
    g.add_argument("--cached", action="store_true",
                   help="用 predictions.json 里缓存的预测算指标")
    ap.add_argument("--threshold", type=int, default=6,
                    help="汇报错误案例所用的分数线 (默认 6)")
    ap.add_argument("--save-report", action="store_true",
                    help="把报告另存为 eval/report.json")
    args = ap.parse_args()

    rows = load_labeled()
    if not rows:
        _common.emit({"error": "标注集为空或全部未标注。"
                               "先跑 export_labelset.py 并把 gold_keep 填成 true/false。",
                      "labelset": str(LABELSET)})
        return 0
    if len(rows) < 20:
        print(f"[warn] 已标注样本只有 {len(rows)} 条, 指标方差会很大; 建议 ≥50 条。\n")

    preds = run_classifier(rows) if args.run else load_cached_predictions()
    if not preds:
        _common.emit({"error": "没有可用预测。先 --run 跑一遍真实分类。"})
        return 0

    report = evaluate(rows, preds, args.threshold)
    if args.save_report:
        out = _common.SKILL_DIR / "eval" / "report.json"
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        report["report_saved_to"] = str(out)
    _common.emit(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
