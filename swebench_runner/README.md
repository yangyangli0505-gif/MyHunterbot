# SWE-bench 评测 — 操作手册

被测对象是 **BaseAgent harness**(bash-only 路线),不是产品猎手业务。

## 跑之前明确预期
- 用 SWE-bench **Lite**(300 题),先 3 题调通 → 25-50 题出数字。全量 2294 题别碰。
- 成本:每题约 20-60 次 LLM 调用。50 题用中转站模型估 ¥30-100(取决于模型单价),
  跑之前算一下,`--max-iterations 40` 是成本闸门。
- 合格线:自建 harness + 非顶级模型,Lite 子集 resolved 15-25% 就是能写上简历的成绩。
  这个数字的价值在"量化了",不在高低。

## 步骤
```bash
# 0. 依赖 (你的 venv 里)
pip install datasets swebench

# 1. 管道冒烟 (不调 LLM, 验证 clone/diff/jsonl, 已在沙箱里通过一次)
python swebench_runner/run_predict.py --smoke

# 2. 先 3 题调通 (盯着 --verbose 输出看 agent 行为对不对)
python swebench_runner/run_predict.py --limit 3 --verbose

# 3. 扩到 50 题 (支持断点续跑: 已出 patch 的题自动跳过)
python swebench_runner/run_predict.py --limit 50

# 4. 官方评测 (需要 Docker Desktop + WSL2 集成; 镜像很占盘, 预留 50GB+)
python -m swebench.harness.run_evaluation \
  --dataset_name princeton-nlp/SWE-bench_Lite \
  --predictions_path swebench_runner/predictions.jsonl \
  --max_workers 4 --run_id my_v1
# 结果在 evaluation_results/, 看 resolved 比例
```

## 已知坑
- 阶段 1 的工作区**没有安装各仓库的依赖**, agent 跑 pytest 可能因缺依赖失败 ——
  这会让它少一层验证, 但 diff 仍然有效 (官方评测容器里有完整依赖, 以那边为准)。
  想给 agent 完整验证能力, 进阶做法是阶段 1 也在官方 docker 镜像里跑 (工作量大, 先别)。
- datasets 加载需要访问 huggingface.co, 国内网络自备办法。
- 评测端 Docker 在 Windows 上务必走 WSL2 后端, 否则极慢。
- 每题独立 try/except, 单题失败不连累整批 (和 parallel_map fail_safe 同一取向)。

## 迭代方向 (出第一个数字之后)
改 SWE_SYSTEM_PROMPT / 加 str_replace 专用工具 / 调 max_iterations, 每改一版
换一个 --run-name 重跑, 对比 resolved% —— 和 product_hunter 的 eval 闭环是同一个方法论。
