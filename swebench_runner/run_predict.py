"""
run_predict.py — 用本项目的 BaseAgent harness 跑 SWE-bench, 产出官方格式的 predictions.jsonl。

被测的不是产品猎手, 是 **BaseAgent harness 本身**: 给它一个 bash 工具 + 一段
SWE 系统提示词, 扔进真实 GitHub issue 修复任务里, 看它能解决多少。
走 bash-only 路线 (参考 mini-swe-agent): 不给专门的文件编辑工具, 读码/改码/跑测试
全靠 bash —— 和本项目 product_hunter skill "手册 + 脚本 + bash" 的哲学一致。

流程 (两台阶, 本脚本只做第一阶):
    阶段 1 (本脚本): 对每个 instance — clone 仓库 → checkout base_commit →
        agent 在工作区里干活 → `git diff` 收集 patch → 写 predictions.jsonl
    阶段 2 (官方评测, 需要 Docker):
        python -m swebench.harness.run_evaluation \
            --dataset_name princeton-nlp/SWE-bench_Lite \
            --predictions_path predictions.jsonl \
            --max_workers 4 --run_id my_harness_v1

用法:
    # 冒烟测试 (不调 LLM, 验证 clone/checkout/diff/jsonl 管道):
    python swebench_runner/run_predict.py --smoke

    # 先拿 3 题调通, 再扩到 50:
    python swebench_runner/run_predict.py --limit 3
    python swebench_runner/run_predict.py --limit 50

    # 跑指定题:
    python swebench_runner/run_predict.py --instance-ids sympy__sympy-20590

依赖: pip install datasets   (加载 SWE-bench_Lite 需要访问 huggingface.co)
"""

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

RUNNER_DIR = Path(__file__).resolve().parent
REPO_CACHE = RUNNER_DIR / ".repo_cache"     # 裸镜像缓存: 同一仓库多题只 clone 一次
WORK_DIR = RUNNER_DIR / ".workspaces"
PREDICTIONS = RUNNER_DIR / "predictions.jsonl"

SWE_SYSTEM_PROMPT = """你是一个资深 Python 工程师 agent, 任务是修复一个真实开源仓库里的 bug。
你唯一的工具是 bash, 工作目录就是仓库根目录。

工作方法 (严格按此循环):
1. 定位: 用 grep/find/sed 读相关代码, 先看 issue 里提到的报错/函数名/文件名。
   一次看一小段 (sed -n 'X,Yp' file), 不要 cat 整个大文件。
2. 修改: 用 python - <<'EOF' 写一段脚本做精确的字符串替换来改文件
   (读文件 → str.replace 唯一匹配的代码段 → 写回)。不要用交互式编辑器。
3. 验证: **这个工作区没有安装仓库的依赖, 也没编译过 C 扩展** —— 不要试图
   import 仓库本身或跑它的 pytest 来验证 (必然失败, 别在这上面浪费轮次)。
   验证方式改为: 改完后重新读一遍被改的代码段 (sed -n) + 看 git diff,
   静态确认逻辑正确即可。最终判定由官方评测容器 (有完整依赖) 完成。
4. 收尾: 确认 git diff 只包含必要的源码改动 (不要改测试文件、不要留调试打印)。

重要约束:
- 改动尽量小而精准, 解决 issue 描述的问题本身, 不做无关重构。
- 读过的代码记在心里, **不要反复重读同一个文件的同一段**; 一个文件用
  grep -n 定位行号后, 一次 sed -n 'X,Yp' 读够需要的范围。
- 不要 git commit / git stash; 评测靠工作区的 git diff 收集你的改动。
- 如果多轮探索后仍无法定位, 给出你最接近的修改 (部分修复也比空 diff 好)。
"""


# ============================================================
# 工作区准备 (clone 缓存 + checkout)
# ============================================================

def robust_rmtree(path: Path) -> None:
    """Windows 安全删除: git pack 文件是只读的, 普通 rmtree 在 Windows 上删不动
    (WinError 5)。回调里先去掉只读位再重删。Linux 不受影响。"""
    import os
    import stat

    def _make_writable(p):
        try:
            os.chmod(p, stat.S_IWRITE)
        except OSError:
            pass

    try:
        # Python >= 3.12 用 onexc (3.14 已移除旧的 onerror)
        shutil.rmtree(path, onexc=lambda func, p, exc: (_make_writable(p), func(p)))
    except TypeError:
        # Python < 3.12 退回 onerror
        shutil.rmtree(path, onerror=lambda func, p, exc: (_make_writable(p), func(p)))


def sh(cmd: list[str], cwd: Path | None = None, timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=timeout)


def prepare_workspace(repo: str, base_commit: str, instance_id: str) -> Path:
    """repo 形如 'astropy/astropy'。裸镜像缓存 + 本地 clone, 同仓库多题不重复下载。"""
    mirror = REPO_CACHE / repo.replace("/", "__")
    if not mirror.exists():
        REPO_CACHE.mkdir(parents=True, exist_ok=True)
        r = sh(["git", "clone", "--bare", f"https://github.com/{repo}.git", str(mirror)],
               timeout=1800)
        if r.returncode != 0:
            raise RuntimeError(f"clone {repo} failed: {r.stderr[-300:]}")
    ws = WORK_DIR / instance_id
    if ws.exists():
        robust_rmtree(ws)
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    r = sh(["git", "clone", "--local", str(mirror), str(ws)], timeout=600)
    if r.returncode != 0:
        raise RuntimeError(f"local clone failed: {r.stderr[-300:]}")
    r = sh(["git", "checkout", "-q", base_commit], cwd=ws)
    if r.returncode != 0:
        raise RuntimeError(f"checkout {base_commit[:12]} failed: {r.stderr[-300:]}")
    return ws


def collect_patch(ws: Path) -> str:
    sh(["git", "add", "-N", "."], cwd=ws)  # 让新建文件也进 diff
    r = sh(["git", "diff"], cwd=ws)
    return r.stdout or ""


# ============================================================
# bash 工具 (绑定到题目工作区, 与 base_tools 的 bash 同型但 cwd 不同)
# ============================================================

# Windows 上 shell=True 走 cmd.exe, 不支持 heredoc, sed/grep 也不保证有 ——
# 系统提示词教的全是 POSIX 用法, agent 会反复碰壁。装了 Git 的机器都带一个
# 完整的 bash, 优先路由到它; 找不到才退回系统 shell (并知道这会降级)。
import os

_GIT_BASH_CANDIDATES = [
    r"C:\Program Files\Git\bin\bash.exe",
    r"C:\Program Files (x86)\Git\bin\bash.exe",
]


def _find_bash() -> str | None:
    if os.name != "nt":
        return None  # Linux/Mac: shell=True 本来就是 POSIX shell
    for c in _GIT_BASH_CANDIDATES:
        if Path(c).exists():
            return c
    return None


def make_bash_tool(workdir: Path, timeout: int = 300) -> dict:
    git_bash = _find_bash()

    def handler(command: str) -> dict:
        try:
            if git_bash:
                p = subprocess.run([git_bash, "-lc", command], cwd=str(workdir),
                                   capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=timeout)
            else:
                p = subprocess.run(command, shell=True, cwd=str(workdir),
                                   capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=timeout)
            out = (p.stdout or "")[-12000:]
            err = (p.stderr or "")[-4000:]
            return {"exit_code": p.returncode, "stdout": out, "stderr": err}
        except subprocess.TimeoutExpired:
            return {"exit_code": -1, "stdout": "", "stderr": f"timeout after {timeout}s"}

    return {"bash": {
        "description": "在仓库根目录执行 shell 命令, 返回 exit_code/stdout/stderr。",
        "input_schema": {"type": "object",
                         "properties": {"command": {"type": "string"}},
                         "required": ["command"]},
        "handler": handler,
    }}


# ============================================================
# 数据集加载
# ============================================================

def load_instances(args) -> list[dict]:
    if args.smoke:
        # 冒烟: 用一个极小公开仓库 + 已知 commit, 验证管道, 不代表真实题目
        return [{"instance_id": "smoke__hello-world",
                 "repo": "octocat/Hello-World",
                 "base_commit": "7fd1a60b01f91b314f59955a4e4d4e80d8edf11d",
                 "problem_statement": "(smoke test, 不会调 LLM)"}]
    try:
        from datasets import load_dataset
    except ImportError:
        sys.exit("pip install datasets  (加载 SWE-bench_Lite 需要)")
    local = RUNNER_DIR / "swebench_lite_test.parquet"
    if local.exists():
        # 国内网络 fallback: 手动从 hf-mirror 下载的本地 parquet
        # (本地文件加载时 split 名固定叫 train, datasets 库的约定)
        ds = load_dataset("parquet", data_files=str(local), split="train")
    else:
        ds = load_dataset("princeton-nlp/SWE-bench_Lite", split="test")
    rows = list(ds)
    if args.instance_ids:
        wanted = set(args.instance_ids)
        rows = [r for r in rows if r["instance_id"] in wanted]
    if args.limit:
        rows = rows[: args.limit]
    return rows


# ============================================================
# 主流程
# ============================================================

def run_one(inst: dict, args) -> dict:
    iid = inst["instance_id"]
    ws = prepare_workspace(inst["repo"], inst["base_commit"], iid)

    if args.smoke:
        # 不调 LLM: 做一个脚本化的小改动, 只为验证 diff 收集与 jsonl 落盘
        (ws / "README").write_text("smoke edit\n", encoding="utf-8")
    else:
        from agent import BaseAgent
        agent = BaseAgent(
            name=f"swe::{iid}",
            system_prompt=SWE_SYSTEM_PROMPT,
            tools=make_bash_tool(ws),
            max_iterations=args.max_iterations,
            max_tokens=4096,
            verbose=args.verbose,
            enable_compression=True,
            # 关键修复: 默认的激进 tool_result 驱逐在编码任务里制造"失忆循环"
            # (agent 读过的代码两轮后被驱逐成占位符 → 忘了 → 重读 → 再被驱逐)。
            # 编码任务必须让读过的代码留在上下文里; 真超长再由 Layer2 摘要兜底。
            keep_recent_tool_results=12,
        )
        instruction = (f"修复下面这个 issue (仓库 {inst['repo']}, "
                       f"已 checkout 到 base commit):\n\n{inst['problem_statement']}")
        agent.run(instruction)

    patch = collect_patch(ws)
    if not args.keep_workspaces:
        try:
            robust_rmtree(ws)
        except OSError:
            pass  # 清理失败不影响结果; 下次 prepare 会用 robust 版重清
    return {"instance_id": iid,
            "model_name_or_path": args.run_name,
            "model_patch": patch}


def main() -> int:
    ap = argparse.ArgumentParser(description="SWE-bench prediction runner")
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 题")
    ap.add_argument("--instance-ids", nargs="*", default=None)
    ap.add_argument("--smoke", action="store_true",
                    help="管道冒烟测试 (clone/diff/jsonl), 不调 LLM")
    ap.add_argument("--max-iterations", type=int, default=40,
                    help="每题 ReAct 轮数上限 (成本闸门)")
    ap.add_argument("--run-name", default="myagent-bash-only")
    ap.add_argument("--keep-workspaces", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    instances = load_instances(args)
    if not instances:
        sys.exit("没有匹配的 instance。")
    print(f"[predict] {len(instances)} 题, run_name={args.run_name}")

    done = set()
    if PREDICTIONS.exists():  # 断点续跑: 已出过 patch 的题跳过
        for line in PREDICTIONS.read_text(encoding="utf-8").splitlines():
            try:
                done.add(json.loads(line)["instance_id"])
            except Exception:
                pass

    ok = fail = 0
    with PREDICTIONS.open("a", encoding="utf-8") as f:
        for i, inst in enumerate(instances, 1):
            iid = inst["instance_id"]
            if iid in done:
                print(f"[{i}/{len(instances)}] {iid} 已有结果, 跳过")
                continue
            t0 = time.time()
            try:
                pred = run_one(inst, args)
                f.write(json.dumps(pred, ensure_ascii=False) + "\n")
                f.flush()
                ok += 1
                empty = " (空 diff!)" if not pred["model_patch"].strip() else ""
                print(f"[{i}/{len(instances)}] {iid} 完成 "
                      f"{time.time()-t0:.0f}s{empty}")
            except Exception as e:
                fail += 1  # 单题失败不连累整批 — 和 parallel_map fail_safe 同一取向
                print(f"[{i}/{len(instances)}] {iid} 失败: "
                      f"{type(e).__name__}: {str(e)[:200]}", file=sys.stderr)

    print(f"\n完成 {ok} 题, 失败 {fail} 题 → {PREDICTIONS}")
    print("下一步 (需要 Docker):\n"
          "  pip install swebench\n"
          "  python -m swebench.harness.run_evaluation "
          "--dataset_name princeton-nlp/SWE-bench_Lite "
          f"--predictions_path {PREDICTIONS} --max_workers 4 --run_id my_v1")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())