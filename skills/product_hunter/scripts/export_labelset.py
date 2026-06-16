"""
export_labelset.py — 把当前 .store 里抓到的产品导出成"待标注集" (golden set 的原料)。

为什么需要这个:
    classify.py 的打分准不准, 在有人工标注之前是不可知的。这个脚本把抓到的真实
    产品导出成 JSONL, 你逐条把 gold_keep 填成 true(该推的好货) / false(不该推),
    之后 eval_classify.py 就能量化 LLM 分类器的 precision / recall。

用法:
    1. 先正常跑一次 fetch.py (抓一批真实候选)
    2. python skills/product_hunter/scripts/export_labelset.py
    3. 打开 skills/product_hunter/eval/labelset.jsonl, 把每行的 "gold_keep": null
       改成 true / false (判据 = SKILL.md 里的"好货"标准, 即"你本人想不想在
       Telegram 里收到这条")
    4. python skills/product_hunter/scripts/eval_classify.py --run

特性:
    - 追加 + 按 item_id 去重: 多次 fetch 后反复运行, 标注集只增不重。
      已标注的行原样保留 (不会覆盖你的 gold_keep)。
    - 只导出 LLM 输入会用到的字段, 不带任何 LLM 输出 (防止把模型预测当真值)。
"""

import argparse
import json

import _common

LABELSET = _common.SKILL_DIR / "eval" / "labelset.jsonl"

# 只保留 LLM_PROMPT 实际会读到的输入字段 + 去重键
INPUT_FIELDS = [
    "item_id", "source", "name", "title", "url",
    "description", "author", "is_open_source", "tags",
]


def load_existing() -> dict:
    """读已有标注集, 返回 {item_id: 整行 dict}。"""
    rows = {}
    if LABELSET.exists():
        for line in LABELSET.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            d = json.loads(line)
            rows[d["item_id"]] = d
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description="导出待标注集")
    ap.add_argument("--include-labeled-count", action="store_true",
                    help="只统计, 不写入")
    args = ap.parse_args()

    store = _common.load_store()
    existing = load_existing()

    added = 0
    for sid, d in store["products"].items():
        iid = d.get("item_id") or f"{d.get('source','?')}:{d.get('url','')}"
        if iid in existing:
            continue  # 已在标注集里 (可能已标注), 不动
        row = {k: d.get(k) for k in INPUT_FIELDS}
        row["item_id"] = iid
        row["gold_keep"] = None  # 待人工填 true/false
        existing[iid] = row
        added += 1

    LABELSET.parent.mkdir(parents=True, exist_ok=True)
    with LABELSET.open("w", encoding="utf-8") as f:
        for d in existing.values():
            f.write(json.dumps(d, ensure_ascii=False) + "\n")

    labeled = sum(1 for d in existing.values() if d.get("gold_keep") is not None)
    _common.emit({
        "labelset": str(LABELSET),
        "total": len(existing),
        "newly_added": added,
        "labeled": labeled,
        "unlabeled": len(existing) - labeled,
        "next_step": "打开 labelset.jsonl 把 gold_keep 填成 true/false, 然后跑 eval_classify.py --run",
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
