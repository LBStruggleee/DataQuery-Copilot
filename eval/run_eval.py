"""Text-to-SQL Execution Accuracy 离线回归评测脚本（OPT-06）。

支持三类运行模式：
- baseline: 关闭 OPT-01~03 与 glossary，作为优化前基线对照
- enhanced: 开启 OPT-01~03 并注入题目 glossary 与新版 Prompt
- compare:  同数据集、同模型依次运行 baseline vs enhanced 并打印分项对比与正负向翻转题号

示例：
    python -m eval.run_eval --mode compare --dataset eval/datasets/orders_bench.json --out eval/reports/latest.json
"""

from __future__ import annotations

import argparse
import json
import math
import numbers
import os
import sys
import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pandas as pd

from src.data_loader import DataLoader
from src.query_engine import QueryEngine
from src.visualizer import Visualizer

DEFAULT_DATASET_PATH = "eval/datasets/orders_bench.json"
DEFAULT_DB_PATH = "data/query.db"
DEFAULT_TABLE = "orders"


def _normalize_scalar(value: Any) -> Any:
    """将标量规范化为易于确定性对比的基础类型。"""
    if value is None or pd.isna(value):
        return None
    if isinstance(value, bool):
        return bool(value)
    if isinstance(value, numbers.Real):
        return float(value)
    return str(value).strip()


def _cells_equal(a: Any, b: Any, tol: float = 1e-4) -> bool:
    na = _normalize_scalar(a)
    nb = _normalize_scalar(b)
    if na is None or nb is None:
        return na is None and nb is None
    if isinstance(na, bool) and isinstance(nb, bool):
        return na is nb
    if isinstance(na, float) and isinstance(nb, float):
        if math.isnan(na) and math.isnan(nb):
            return True
        return abs(na - nb) <= tol
    return na == nb


def _rows_equal(row_a: Sequence[Any], row_b: Sequence[Any], tol: float = 1e-4) -> bool:
    return len(row_a) == len(row_b) and all(
        _cells_equal(a, b, tol=tol) for a, b in zip(row_a, row_b)
    )


def _row_sort_key(row: Sequence[Any]) -> tuple[tuple[int, Any], ...]:
    """生成跨数值/字符串/None 的稳定排序键，用于 order_sensitive=False 语义对齐。"""
    keys: list[tuple[int, Any]] = []
    for raw in row:
        val = _normalize_scalar(raw)
        if val is None:
            keys.append((0, ""))
        elif isinstance(val, bool):
            keys.append((1, int(val)))
        elif isinstance(val, float):
            # 数值四舍五入到 1e-4 便于排序靠拢，最终仍由 _cells_equal 按 tol 精确判定
            keys.append((2, round(val, 4)))
        else:
            keys.append((3, str(val)))
    return tuple(keys)


def results_match(
    gold_df: pd.DataFrame | None,
    pred_df: pd.DataFrame | None,
    order_sensitive: bool = False,
    tol: float = 1e-4,
) -> bool:
    """确定性结果集比对（OPT-06）：忽略列别名、支持 None/NaN 等价、float 容差与无序 multiset。"""
    if gold_df is None or pred_df is None:
        return gold_df is None and pred_df is None
    if gold_df.shape != pred_df.shape:
        return False
    if gold_df.shape[0] == 0:
        return True

    gold_rows = [list(row) for row in gold_df.itertuples(index=False, name=None)]
    pred_rows = [list(row) for row in pred_df.itertuples(index=False, name=None)]

    if order_sensitive:
        return all(_rows_equal(g, p, tol=tol) for g, p in zip(gold_rows, pred_rows))

    gold_sorted = sorted(gold_rows, key=_row_sort_key)
    pred_sorted = sorted(pred_rows, key=_row_sort_key)
    if all(_rows_equal(g, p, tol=tol) for g, p in zip(gold_sorted, pred_sorted)):
        return True

    # 容差边界附近排序位序可能微调，兜底做贪心二分/配对匹配（常规结果集行数较小）
    used = [False] * len(pred_rows)
    for g_row in gold_sorted:
        matched_idx = -1
        for idx, p_row in enumerate(pred_sorted):
            if not used[idx] and _rows_equal(g_row, p_row, tol=tol):
                matched_idx = idx
                break
        if matched_idx < 0:
            return False
        used[matched_idx] = True
    return True


def format_case_glossary(glossary_items: Sequence[dict[str, Any]]) -> str:
    """将评测题目附带的业务口径字典格式化为 QueryEngine 可接收文本。"""
    lines: list[str] = []
    for item in glossary_items:
        term = str(item.get("term") or "").strip()
        definition = str(item.get("definition") or "").strip()
        sql_expr = str(item.get("sql_expr") or "").strip()
        if not term:
            continue
        expr_part = f"；参考 SQL 口径: {sql_expr}" if sql_expr else ""
        lines.append(f"- {term}: {definition}{expr_part}")
    return "\n".join(lines)


def load_benchmark(
    dataset_path: str | Path,
    categories: Sequence[str] | None = None,
    per_category: int | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """加载评测题库并按类别/配额/上限筛选。"""
    raw = json.loads(Path(dataset_path).read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise TypeError(f"评测数据集格式错误，应为 JSON 数组: {dataset_path}")

    items: list[dict[str, Any]] = list(raw)
    if categories:
        allowed = set(categories)
        items = [c for c in items if c.get("category") in allowed]

    if per_category is not None and per_category > 0:
        buckets: dict[str, int] = defaultdict(int)
        filtered: list[dict[str, Any]] = []
        for item in items:
            cat = str(item.get("category") or "unknown")
            if buckets[cat] < per_category:
                filtered.append(item)
                buckets[cat] += 1
        items = filtered

    if limit is not None and limit > 0:
        items = items[:limit]

    return items


def _build_default_engine_factory(
    db_path: str, table_name: str, model: str | None = None
) -> Callable[[str, str], QueryEngine]:
    """创建真实 QueryEngine 工厂；支持按 mode 与题目 glossary 装配。"""

    def factory(mode: str, glossary_text: str) -> QueryEngine:
        is_enhanced = mode == "enhanced"
        engine = QueryEngine(
            db_path=db_path,
            table_name=table_name,
            enable_cache=False,
            enable_log=False,
            enable_profile=is_enhanced,
            enable_sql_guard=is_enhanced,
            enable_empty_probe=is_enhanced,
            glossary_text=(glossary_text or None) if is_enhanced else None,
        )
        if model:
            engine.llm.model = model
        return engine

    return factory


def _is_false_empty(pred_df: pd.DataFrame | None, gold_df: pd.DataFrame | None) -> bool:
    """判定预测是否属于“标准答案非空但模型查出 0 行或单行 0/NULL”的假空结果。"""
    if pred_df is None or gold_df is None or len(gold_df) == 0:
        return False
    # 标量 SUM/AVG 在无匹配时常出现 1x1 None 或 COUNT=0
    if len(gold_df) == 1 and len(gold_df.columns) == 1 and len(pred_df) == 1 and len(pred_df.columns) == 1:
        g_val = _normalize_scalar(gold_df.iloc[0, 0])
        p_val = _normalize_scalar(pred_df.iloc[0, 0])
        if g_val not in (None, 0.0) and p_val in (None, 0.0):
            return True
    return len(pred_df) == 0


def evaluate_case(
    case: dict[str, Any],
    loader: DataLoader,
    engine: QueryEngine,
    table_name: str = DEFAULT_TABLE,
) -> dict[str, Any]:
    """评测单个题目：返回通过状态、耗时、重试、探针与图表检测对比。"""
    expect_unanswerable = bool(case.get("unanswerable", False))
    gold_df: pd.DataFrame | None = None
    if not expect_unanswerable:
        gold_df = loader.execute_query(case["gold_sql"], allowed_tables=(table_name,))

    t0 = time.perf_counter()
    res = engine.ask(case["question"], clean_result=False, max_retries=2)
    elapsed = round(time.perf_counter() - t0, 3)

    pred_df: pd.DataFrame | None = res.get("data")
    err_code = res.get("error_code")
    err_msg = res.get("error")

    chart_hint: str | None = None
    chart_match: bool | None = None
    if expect_unanswerable:
        passed = err_code == "UNANSWERABLE_QUESTION"
        false_empty = False
    else:
        passed = bool(
            err_msg is None
            and results_match(
                gold_df,
                pred_df,
                order_sensitive=bool(case.get("order_sensitive", False)),
            )
        )
        false_empty = (not passed) and (err_msg is None) and _is_false_empty(pred_df, gold_df)
        expected_chart = case.get("expected_chart_hint")
        if expected_chart is not None:
            if pred_df is not None and err_msg is None:
                chart_hint = Visualizer.detect_chart_type(pred_df)
                chart_match = chart_hint == expected_chart
            else:
                chart_match = False

    return {
        "id": case["id"],
        "category": case["category"],
        "question": case["question"],
        "unanswerable": expect_unanswerable,
        "passed": passed,
        "false_empty": false_empty,
        "error_code": err_code,
        "error": err_msg,
        "pred_sql": res.get("sql", ""),
        "retries": int(res.get("retries", 0) or 0),
        "probed": bool(res.get("probed", False)),
        "latency_s": elapsed,
        "expected_chart_hint": case.get("expected_chart_hint"),
        "chart_hint": chart_hint,
        "chart_match": chart_match,
    }


def run_mode(
    mode: str,
    cases: Sequence[dict[str, Any]],
    db_path: str = DEFAULT_DB_PATH,
    table_name: str = DEFAULT_TABLE,
    model: str | None = None,
    engine_factory: Callable[[str, str], QueryEngine] | None = None,
) -> dict[str, Any]:
    """在指定模式（baseline / enhanced）下跑完整批题目并汇总分项指标。"""
    if mode not in {"baseline", "enhanced"}:
        raise ValueError(f"不支持的评测模式: {mode}")

    factory = engine_factory or _build_default_engine_factory(db_path, table_name, model=model)
    records: list[dict[str, Any]] = []
    cached_engines: dict[str, QueryEngine] = {}

    with DataLoader(db_path) as loader:
        try:
            for case in cases:
                glossary_text = format_case_glossary(case.get("glossary") or [])
                key = glossary_text if mode == "enhanced" else ""
                if key not in cached_engines:
                    cached_engines[key] = factory(mode, key)
                rec = evaluate_case(case, loader, cached_engines[key], table_name=table_name)
                records.append(rec)
        finally:
            for eng in cached_engines.values():
                eng.close()

    total = len(records)
    passed_count = sum(1 for r in records if r["passed"])
    answerable = [r for r in records if not r["unanswerable"]]
    false_empty_count = sum(1 for r in answerable if r["false_empty"])
    chart_checks = [r for r in records if r["chart_match"] is not None]
    chart_passed = sum(1 for r in chart_checks if r["chart_match"])

    by_category: dict[str, dict[str, Any]] = {}
    for rec in records:
        cat = str(rec["category"])
        bucket = by_category.setdefault(
            cat, {"total": 0, "passed": 0, "false_empty": 0, "accuracy": 0.0}
        )
        bucket["total"] += 1
        if rec["passed"]:
            bucket["passed"] += 1
        if rec["false_empty"]:
            bucket["false_empty"] += 1
    for bucket in by_category.values():
        bucket["accuracy"] = round(bucket["passed"] / bucket["total"], 4) if bucket["total"] else 0.0

    return {
        "mode": mode,
        "total": total,
        "passed": passed_count,
        "accuracy": round(passed_count / total, 4) if total else 0.0,
        "false_empty_count": false_empty_count,
        "false_empty_rate": round(false_empty_count / len(answerable), 4) if answerable else 0.0,
        "total_retries": sum(r["retries"] for r in records),
        "avg_retries": round(sum(r["retries"] for r in records) / total, 3) if total else 0.0,
        "probed_count": sum(1 for r in records if r["probed"]),
        "avg_latency_s": round(sum(r["latency_s"] for r in records) / total, 3) if total else 0.0,
        "chart_total": len(chart_checks),
        "chart_passed": chart_passed,
        "chart_accuracy": round(chart_passed / len(chart_checks), 4) if chart_checks else 1.0,
        "by_category": by_category,
        "results": records,
    }


def compare_reports(baseline: dict[str, Any], enhanced: dict[str, Any]) -> dict[str, Any]:
    """对比基线与增强模式报告，提取 Fixed 与 Regressed 题目清单。"""
    base_by_id = {r["id"]: r for r in baseline.get("results", [])}
    enh_by_id = {r["id"]: r for r in enhanced.get("results", [])}
    fixed: list[dict[str, str]] = []
    regressed: list[dict[str, str]] = []

    for qid, enh in enh_by_id.items():
        base = base_by_id.get(qid)
        if not base:
            continue
        if (not base["passed"]) and enh["passed"]:
            fixed.append({"id": qid, "category": enh["category"], "question": enh["question"]})
        elif base["passed"] and (not enh["passed"]):
            regressed.append({"id": qid, "category": enh["category"], "question": enh["question"]})

    return {
        "baseline": baseline,
        "enhanced": enhanced,
        "accuracy_delta": round(enhanced["accuracy"] - baseline["accuracy"], 4),
        "false_empty_delta": round(enhanced["false_empty_rate"] - baseline["false_empty_rate"], 4),
        "fixed": fixed,
        "regressed": regressed,
    }


def format_summary_table(payload: dict[str, Any]) -> str:
    """将单臂或双臂对比结果格式化为可读控制台报告。"""
    if "baseline" in payload and "enhanced" in payload:
        b = payload["baseline"]
        e = payload["enhanced"]
        lines = [
            "=== DataQuery-Copilot Execution Accuracy 对照报告 ===",
            (
                f"Baseline : {b['passed']}/{b['total']} ({b['accuracy']*100:.1f}%) | "
                f"假空: {b['false_empty_count']} ({b['false_empty_rate']*100:.1f}%) | "
                f"均耗时: {b['avg_latency_s']}s | 重试: {b['total_retries']} | 图表: {b['chart_passed']}/{b['chart_total']}"
            ),
            (
                f"Enhanced : {e['passed']}/{e['total']} ({e['accuracy']*100:.1f}%) | "
                f"假空: {e['false_empty_count']} ({e['false_empty_rate']*100:.1f}%) | "
                f"均耗时: {e['avg_latency_s']}s | 重试: {e['total_retries']} | 探针: {e['probed_count']} | 图表: {e['chart_passed']}/{e['chart_total']}"
            ),
            f"Delta    : Accuracy {payload['accuracy_delta']*100:+.1f}pp | FalseEmpty {payload['false_empty_delta']*100:+.1f}pp",
            "",
            "分项对比:",
        ]
        all_cats = list(dict.fromkeys([*b["by_category"].keys(), *e["by_category"].keys()]))
        for cat in all_cats:
            bc = b["by_category"].get(cat, {"passed": 0, "total": 0})
            ec = e["by_category"].get(cat, {"passed": 0, "total": 0})
            lines.append(
                f"  - {cat:16s}: {bc['passed']}/{bc['total']} -> {ec['passed']}/{ec['total']}"
            )
        lines.append(f"\nFixed ({len(payload['fixed'])}): {[item['id'] for item in payload['fixed']]}")
        lines.append(f"Regressed ({len(payload['regressed'])}): {[item['id'] for item in payload['regressed']]}")
        return "\n".join(lines)

    r = payload
    lines = [
        f"=== DataQuery-Copilot Execution Accuracy ({r['mode']}) ===",
        (
            f"Total    : {r['passed']}/{r['total']} ({r['accuracy']*100:.1f}%) | "
            f"假空: {r['false_empty_count']} | 均耗时: {r['avg_latency_s']}s | 图表: {r['chart_passed']}/{r['chart_total']}"
        ),
    ]
    for cat, bucket in r["by_category"].items():
        lines.append(f"  - {cat:16s}: {bucket['passed']}/{bucket['total']} ({bucket['accuracy']*100:.1f}%)")
    return "\n".join(lines)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run Text-to-SQL Execution Accuracy benchmark")
    parser.add_argument(
        "--mode",
        choices=["baseline", "enhanced", "compare"],
        default="compare",
        help="评测模式：baseline / enhanced / compare（默认双臂对照）",
    )
    parser.add_argument("--dataset", default=DEFAULT_DATASET_PATH, help="评测题库 JSON 路径")
    parser.add_argument("--db", default=DEFAULT_DB_PATH, help="SQLite 数据库路径")
    parser.add_argument("--table", default=DEFAULT_TABLE, help="目标表名")
    parser.add_argument("--model", default=None, help="可选覆盖环境变量 MODEL_NAME")
    parser.add_argument("--category", action="append", default=None, help="仅运行指定分类（可多次指定）")
    parser.add_argument("--per-category", type=int, default=None, help="每个分类最多取前 N 题")
    parser.add_argument("--limit", type=int, default=None, help="最多运行前 N 题")
    parser.add_argument("--out", default=None, help="输出 JSON 报告路径")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = _parse_args(argv)
    if args.model:
        os.environ["MODEL_NAME"] = args.model

    cases = load_benchmark(
        args.dataset,
        categories=args.category,
        per_category=args.per_category,
        limit=args.limit,
    )
    if not cases:
        print("未筛选出任何评测题目。", file=sys.stderr)
        return 1

    if args.mode == "compare":
        baseline = run_mode("baseline", cases, db_path=args.db, table_name=args.table, model=args.model)
        enhanced = run_mode("enhanced", cases, db_path=args.db, table_name=args.table, model=args.model)
        payload: dict[str, Any] = compare_reports(baseline, enhanced)
    else:
        payload = run_mode(args.mode, cases, db_path=args.db, table_name=args.table, model=args.model)

    print(format_summary_table(payload))

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告已写入: {out_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
