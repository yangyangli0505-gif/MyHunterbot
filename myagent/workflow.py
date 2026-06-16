"""
Workflow 框架 — Day 37 交付.
=================================

回应批评 #1 "工具多但任务层薄": 把 hunter 的硬编码 5 步 pipeline 抽出
通用 Stage / Workflow 抽象, 让 hunter 只是 Workflow 的一个实例,
后续 paper-hunter / repo-monitor / 任何"多阶段处理任务"都能零成本复用.

设计原则:
    1. Stage 之间通过一个 dict (ctx) 流转数据 — 简单, 序列化友好
    2. 失败容错: 每个 Stage 可声明 continue_on_failure (失败不挂 workflow)
    3. 自带 observability: 每个 Stage 进出都打结构化 log + 计时
    4. 内置并发 helper: parallel_map() 给 Stage 内部要并发的循环用
    5. 不引入外部依赖, 纯 stdlib

非目标 (KISS, 留给以后):
    - 不做 DAG (任意分支/合并). 当前所有 workflow 都是线性 stage list,
      复杂场景再上 LangGraph / Temporal.
    - 不做 cross-process resume. 单进程内崩了就重跑.
    - 不做 stage retry policy 框架. 谁要重试自己在 Stage.run() 里写循环,
      避免过度设计.

L1 vs L2:
    L1: 线性 stage list, 失败可继续, 计时 / 日志统一
    L2: stage 内部并发 (parallel_map helper)
    本文件落 L1 + 部分 L2 能力.
"""

from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Iterable, Optional

logger = logging.getLogger("myagent.workflow")


# ============================================================
# Stage
# ============================================================

class Stage(ABC):
    """
    Workflow 中的一个阶段.

    子类实现 run(ctx) -> dict, 返回值 merge 进 ctx 给下游.

    约定:
        - run() 永远不该 return None (返回 {} 表示无变化)
        - 不修改入参 ctx, 只 return delta. Workflow 替你 merge.
        - 慢的 stage 自己内部决定要不要并发 (用 parallel_map helper)
    """

    name: str = "unnamed_stage"
    continue_on_failure: bool = False  # True = 这个 stage 抛了不挂 workflow

    @abstractmethod
    def run(self, ctx: dict) -> dict:
        """执行 stage. 返回要 merge 进 ctx 的 delta."""
        ...

    def __repr__(self) -> str:
        return f"<Stage {self.name}>"


class FunctionStage(Stage):
    """
    把一个普通函数包成 Stage 用. 适合简单的 transform.

    用法:
        Workflow([
            FunctionStage("dedup", lambda ctx: {"items": list(set(ctx["items"]))}),
            ...
        ])
    """

    def __init__(self, name: str, fn: Callable[[dict], dict],
                 continue_on_failure: bool = False):
        self.name = name
        self.fn = fn
        self.continue_on_failure = continue_on_failure

    def run(self, ctx: dict) -> dict:
        return self.fn(ctx) or {}


# ============================================================
# Workflow
# ============================================================

class Workflow:
    """
    线性 Stage 编排器.

    用法:
        wf = Workflow([
            FetchStage(...),
            DedupStage(),
            LLMFilterStage(...),
            NotifyStage(...),
        ], name="hunter")
        result = wf.run(initial_ctx={"seen_ids": set()})
        # result 是最终的 ctx, stage 输出全在里面

    特性:
        - 每个 stage 自动计时 / 打 log
        - stage 抛异常: continue_on_failure=True 跳过, False 抛出
        - 跑完 ctx 里多一个 _stage_metrics: list[{name, elapsed_s, ok, error}]
          方便 debug 和写 report
    """

    def __init__(self, stages: list[Stage], name: str = "workflow"):
        self.stages = stages
        self.name = name
        # 防御: stage name 重复会让 metrics 难看
        names = [s.name for s in stages]
        if len(names) != len(set(names)):
            logger.warning(f"[{self.name}] duplicate stage names: {names}")

    def run(self, initial_ctx: Optional[dict] = None) -> dict:
        ctx: dict = dict(initial_ctx or {})
        ctx.setdefault("_stage_metrics", [])

        start_total = time.time()
        logger.info(f"[{self.name}] START with {len(self.stages)} stages: "
                    f"{[s.name for s in self.stages]}")

        for stage in self.stages:
            metric = self._run_one_stage(stage, ctx)
            ctx["_stage_metrics"].append(metric)
            if not metric["ok"] and not stage.continue_on_failure:
                logger.error(f"[{self.name}] aborting: {stage.name} failed and "
                             f"continue_on_failure=False")
                break

        elapsed = time.time() - start_total
        logger.info(f"[{self.name}] DONE in {elapsed:.1f}s. "
                    f"metrics: {self._format_metrics(ctx['_stage_metrics'])}")
        ctx["_workflow_elapsed_s"] = round(elapsed, 2)
        return ctx

    def _run_one_stage(self, stage: Stage, ctx: dict) -> dict:
        t0 = time.time()
        log_prefix = f"[{self.name}::{stage.name}]"
        logger.info(f"{log_prefix} START")
        try:
            delta = stage.run(ctx) or {}
            if not isinstance(delta, dict):
                raise TypeError(f"{stage.name}.run() must return dict, got {type(delta).__name__}")
            ctx.update(delta)
            elapsed = time.time() - t0
            # 简短描述 delta: 哪些 key 变了, 列表长度多少
            delta_summary = ", ".join(
                f"{k}={len(v)}" if isinstance(v, (list, set, dict)) else f"{k}={v!r}"
                for k, v in delta.items()
            )
            logger.info(f"{log_prefix} OK in {elapsed:.1f}s | {delta_summary}")
            return {"name": stage.name, "elapsed_s": round(elapsed, 2),
                    "ok": True, "error": None}
        except Exception as e:
            elapsed = time.time() - t0
            logger.error(f"{log_prefix} FAIL in {elapsed:.1f}s: "
                         f"{type(e).__name__}: {e}",
                         exc_info=stage.continue_on_failure is False)
            return {"name": stage.name, "elapsed_s": round(elapsed, 2),
                    "ok": False, "error": f"{type(e).__name__}: {e}"}

    @staticmethod
    def _format_metrics(metrics: list[dict]) -> str:
        return " → ".join(
            f"{m['name']}({m['elapsed_s']}s{'!' if not m['ok'] else ''})"
            for m in metrics
        )


# ============================================================
# Concurrency helper — 给 Stage 内部用
# ============================================================

def parallel_map(
    fn: Callable[[Any], Any],
    items: Iterable[Any],
    max_workers: int = 8,
    fail_safe: bool = True,
    label: str = "parallel_map",
) -> list:
    """
    并发跑 fn(item) for item in items, 返回结果列表 (顺序与 items 一致).

    Args:
        fn: 单条处理函数
        items: 要处理的元素
        max_workers: 并发线程数. IO 密集 (HTTP 调用) 设 4-16 都合理.
        fail_safe: True 时单条失败不挂, 该位置返 None; False 则抛出
        label: log 用

    用法:
        results = parallel_map(
            lambda item: llm_filter_one(item, llm), 
            items, 
            max_workers=8,
            label="llm_filter",
        )

    实现说明:
        - 用 ThreadPoolExecutor + map (保序)
        - 不用 asyncio: 调用方很多是 sync HTTP 客户端, 用线程更简单
        - 不引入第三方库
    """
    items_list = list(items)
    if not items_list:
        return []

    t0 = time.time()
    logger.info(f"[{label}] START parallel_map of {len(items_list)} items "
                f"(workers={max_workers})")

    results: list = [None] * len(items_list)
    n_failed = 0

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futures = {ex.submit(fn, item): i for i, item in enumerate(items_list)}
        for fut in as_completed(futures):
            i = futures[fut]
            try:
                results[i] = fut.result()
            except Exception as e:
                n_failed += 1
                if fail_safe:
                    logger.warning(f"[{label}] item[{i}] failed: "
                                   f"{type(e).__name__}: {e}")
                    results[i] = None
                else:
                    raise

    elapsed = time.time() - t0
    logger.info(f"[{label}] DONE in {elapsed:.1f}s "
                f"({len(items_list) - n_failed}/{len(items_list)} ok)")
    return results


__all__ = ["Stage", "FunctionStage", "Workflow", "parallel_map"]
