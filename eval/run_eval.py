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
import inspect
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
from src.relation_inferrer import infer_table_relations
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


def results_match_bird_ex(
    gold_df: pd.DataFrame | None,
    pred_df: pd.DataFrame | None,
    tol: float = 1e-4,
) -> bool:
    """BIRD 官方 EX 集合判定：忽略行序并按行集合去重（set(gold) == set(pred)），保留浮点容差。"""
    if gold_df is None or pred_df is None:
        return gold_df is None and pred_df is None
    if gold_df.shape[1] != pred_df.shape[1]:
        return False
    if gold_df.shape[0] == 0 or pred_df.shape[0] == 0:
        return gold_df.shape[0] == pred_df.shape[0]

    gold_rows = [list(row) for row in gold_df.itertuples(index=False, name=None)]
    pred_rows = [list(row) for row in pred_df.itertuples(index=False, name=None)]

    gold_keys = {_row_sort_key(r) for r in gold_rows}
    pred_keys = {_row_sort_key(r) for r in pred_rows}
    if gold_keys == pred_keys:
        return True

    def _dedup_rows(rows: list[list[Any]]) -> list[list[Any]]:
        uniq: list[list[Any]] = []
        for row in rows:
            if not any(_rows_equal(row, existing, tol=tol) for existing in uniq):
                uniq.append(row)
        return uniq

    if len(gold_rows) <= 500 and len(pred_rows) <= 500:
        gold_uniq = _dedup_rows(gold_rows)
        pred_uniq = _dedup_rows(pred_rows)
        if len(gold_uniq) != len(pred_uniq):
            return False
        return all(
            any(_rows_equal(g_row, p_row, tol=tol) for p_row in pred_uniq)
            for g_row in gold_uniq
        )
    return False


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


def format_case_examples(example_items: Sequence[dict[str, Any]]) -> str:
    """将评测题目附带的 verified_examples 格式化为 QueryEngine 可接收文本。"""
    lines: list[str] = []
    for item in example_items:
        question = str(item.get("question") or "").strip()
        sql = str(item.get("sql") or "").strip()
        if not question or not sql:
            continue
        lines.append(f"- 问题: {question}\n  SQL: {sql}")
    return "\n".join(lines)


def load_benchmark(
    dataset_path: str | Path,
    categories: Sequence[str] | None = None,
    per_category: int | None = None,
    limit: int | None = None,
    difficulties: Sequence[str] | None = None,
    per_difficulty: int | None = None,
    db_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """加载评测题库并按类别/难度/数据库/配额筛选。"""
    raw = json.loads(Path(dataset_path).read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise TypeError(f"评测数据集格式错误，应为 JSON 数组: {dataset_path}")

    items: list[dict[str, Any]] = list(raw)
    if categories:
        allowed = set(categories)
        items = [c for c in items if c.get("category") in allowed]

    if difficulties:
        allowed_diff = {d.lower() for d in difficulties}
        items = [c for c in items if str(c.get("difficulty") or "").lower() in allowed_diff]

    if db_ids:
        allowed_dbs = {d.lower() for d in db_ids}
        items = [c for c in items if str(c.get("db_id") or "").lower() in allowed_dbs]

    if per_category is not None and per_category > 0:
        buckets: dict[str, int] = defaultdict(int)
        filtered: list[dict[str, Any]] = []
        for item in items:
            cat = str(item.get("category") or "unknown")
            if buckets[cat] < per_category:
                filtered.append(item)
                buckets[cat] += 1
        items = filtered

    if per_difficulty is not None and per_difficulty > 0:
        diff_buckets: dict[str, int] = defaultdict(int)
        filtered_diff: list[dict[str, Any]] = []
        for item in items:
            diff = str(item.get("difficulty") or "unknown")
            if diff_buckets[diff] < per_difficulty:
                filtered_diff.append(item)
                diff_buckets[diff] += 1
        items = filtered_diff

    if limit is not None and limit > 0:
        items = items[:limit]

    return items


def _resolve_case_tables(case: dict[str, Any], default_table: str) -> list[str]:
    raw_list = case.get("table_names")
    if isinstance(raw_list, Sequence) and not isinstance(raw_list, (str, bytes)):
        cleaned = [str(t).strip() for t in raw_list if str(t).strip()]
        if cleaned:
            return cleaned
    single = str(case.get("table_name") or "").strip()
    return [single or default_table]


def _build_multi_engine(
    mode: str,
    db_path: str,
    table_names: Sequence[str],
    glossary_text: str,
    model: str | None = None,
    table_profiles: dict[str, dict[str, Any]] | None = None,
    relations: Sequence[Any] | None = None,
    examples_text: str = "",
    examples_enabled: bool = True,
) -> QueryEngine:
    is_enhanced = mode == "enhanced"
    kwargs: dict[str, Any] = {
        "db_path": db_path,
        "table_name": table_names[0],
        "enable_cache": False,
        "enable_log": False,
        "enable_profile": is_enhanced,
        "enable_sql_guard": is_enhanced,
        "enable_empty_probe": is_enhanced,
        "enable_fanout_guard": is_enhanced,
        "glossary_text": (glossary_text or None) if is_enhanced else None,
    }
    init_params = inspect.signature(QueryEngine.__init__).parameters
    if "examples_text" in init_params:
        kwargs["examples_text"] = (
            (examples_text or None) if (is_enhanced and examples_enabled) else None
        )
    if len(table_names) > 1:
        kwargs["table_names"] = list(table_names)
        if is_enhanced:
            kwargs["table_profiles"] = table_profiles or {}
            kwargs["relations"] = list(relations) if relations is not None else None
        else:
            kwargs["relations"] = []
    elif table_profiles and table_names[0] in table_profiles and is_enhanced:
        kwargs["table_profile"] = table_profiles[table_names[0]]

    engine = QueryEngine(**kwargs)
    if model:
        engine.llm.model = model
    return engine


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
    table_names: Sequence[str] | None = None,
    scoring: str = "strict",
) -> dict[str, Any]:
    """评测单个题目：返回通过状态、耗时、重试、探针、多表范围与图表检测对比。"""
    if scoring not in {"strict", "bird_ex"}:
        raise ValueError(f"不支持的评分规则: {scoring}")

    allowed_tbls = tuple(table_names) if table_names else (table_name,)
    expect_unanswerable = bool(case.get("unanswerable", False))
    gold_df: pd.DataFrame | None = None
    if not expect_unanswerable:
        gold_df = loader.execute_query(case["gold_sql"], allowed_tables=allowed_tbls)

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
        if scoring == "bird_ex":
            matched = results_match_bird_ex(gold_df, pred_df)
        else:
            matched = results_match(
                gold_df,
                pred_df,
                order_sensitive=bool(case.get("order_sensitive", False)),
            )
        passed = bool(err_msg is None and matched)
        false_empty = (not passed) and (err_msg is None) and _is_false_empty(pred_df, gold_df)
        expected_chart = case.get("expected_chart_hint")
        if expected_chart is not None:
            if pred_df is not None and err_msg is None:
                chart_hint = Visualizer.detect_chart_type(pred_df)
                chart_match = chart_hint == expected_chart
            else:
                chart_match = False

    gold_tbl_cnt = int(case.get("gold_table_count") or max(1, len(allowed_tbls)))
    table_scope = "multi_table" if gold_tbl_cnt >= 2 else "single_table"

    return {
        "id": case["id"],
        "category": case["category"],
        "difficulty": case.get("difficulty"),
        "db_id": case.get("db_id"),
        "table_scope": table_scope,
        "question": case["question"],
        "unanswerable": expect_unanswerable,
        "passed": passed,
        "false_empty": false_empty,
        "error_code": err_code,
        "error": err_msg,
        "pred_sql": res.get("sql", ""),
        "retries": int(res.get("retries", 0) or 0),
        "probed": bool(res.get("probed", False)),
        "tables_used": list(res.get("tables_used") or []),
        "fanout_warning": res.get("fanout_warning"),
        "latency_s": elapsed,
        "expected_chart_hint": case.get("expected_chart_hint"),
        "chart_hint": chart_hint,
        "chart_match": chart_match,
    }


def _aggregate_bucket_stats(records: Sequence[dict[str, Any]], key: str) -> dict[str, dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}
    for rec in records:
        val = rec.get(key)
        if not val:
            continue
        bucket = buckets.setdefault(
            str(val), {"total": 0, "passed": 0, "false_empty": 0, "accuracy": 0.0}
        )
        bucket["total"] += 1
        if rec["passed"]:
            bucket["passed"] += 1
        if rec["false_empty"]:
            bucket["false_empty"] += 1
    for bucket in buckets.values():
        bucket["accuracy"] = round(bucket["passed"] / bucket["total"], 4) if bucket["total"] else 0.0
    return buckets


def run_mode(
    mode: str,
    cases: Sequence[dict[str, Any]],
    db_path: str = DEFAULT_DB_PATH,
    table_name: str = DEFAULT_TABLE,
    model: str | None = None,
    engine_factory: Callable[..., QueryEngine] | None = None,
    scoring: str = "strict",
    examples_enabled: bool = True,
) -> dict[str, Any]:
    """在指定模式（baseline / enhanced）下跑完整批题目并汇总多维度分项指标。"""
    if mode not in {"baseline", "enhanced"}:
        raise ValueError(f"不支持的评测模式: {mode}")
    if scoring not in {"strict", "bird_ex"}:
        raise ValueError(f"不支持的评分规则: {scoring}")

    records: list[dict[str, Any]] = []
    loaders: dict[str, DataLoader] = {}
    cached_engines: dict[tuple[str, tuple[str, ...], str, str], QueryEngine] = {}
    meta_cache: dict[tuple[str, tuple[str, ...]], tuple[dict[str, dict[str, Any]], list[Any]]] = {}

    factory_accepts_examples = False
    if engine_factory is not None:
        try:
            sig = inspect.signature(engine_factory)
            params = list(sig.parameters.values())
            factory_accepts_examples = len(params) >= 3 or any(
                p.kind == inspect.Parameter.VAR_POSITIONAL for p in params
            )
        except (TypeError, ValueError):
            factory_accepts_examples = False

    try:
        total_cases = len(cases)
        for idx, case in enumerate(cases, 1):
            case_db = str(case.get("db_path") or db_path)
            case_tables = _resolve_case_tables(case, table_name)
            tables_key = tuple(case_tables)

            if case_db not in loaders:
                loaders[case_db] = DataLoader(case_db, max_rows=5000, query_timeout=10.0)
            loader = loaders[case_db]

            glossary_text = format_case_glossary(case.get("glossary") or [])
            glossary_key = glossary_text if mode == "enhanced" else ""
            examples_text = format_case_examples(case.get("verified_examples") or [])
            examples_key = examples_text if (mode == "enhanced" and examples_enabled) else ""
            eng_cache_key = (
                ("", (), glossary_key, examples_key if factory_accepts_examples else "")
                if engine_factory is not None
                else (case_db, tables_key, glossary_key, examples_key)
            )
            if eng_cache_key not in cached_engines:
                if engine_factory is not None:
                    if factory_accepts_examples:
                        cached_engines[eng_cache_key] = engine_factory(
                            mode, glossary_key, examples_key
                        )
                    else:
                        cached_engines[eng_cache_key] = engine_factory(mode, glossary_key)
                else:
                    profiles_map: dict[str, dict[str, Any]] = {}
                    relations: list[Any] = []
                    if mode == "enhanced":
                        meta_key = (case_db, tables_key)
                        if meta_key not in meta_cache:
                            for tbl in case_tables:
                                profiles_map[tbl] = loader.profile_table(tbl)
                            if len(case_tables) > 1:
                                relations = infer_table_relations(
                                    loader, case_tables, profiles=profiles_map
                                )
                            meta_cache[meta_key] = (profiles_map, relations)
                        profiles_map, relations = meta_cache[meta_key]
                    cached_engines[eng_cache_key] = _build_multi_engine(
                        mode=mode,
                        db_path=case_db,
                        table_names=case_tables,
                        glossary_text=glossary_key,
                        model=model,
                        table_profiles=profiles_map,
                        relations=relations,
                        examples_text=examples_key,
                        examples_enabled=examples_enabled,
                    )

            rec = evaluate_case(
                case,
                loader,
                cached_engines[eng_cache_key],
                table_name=case_tables[0],
                table_names=case_tables,
                scoring=scoring,
            )
            records.append(rec)
            if total_cases >= 15 and idx % 5 == 0:
                print(
                    f"[{mode}] 进度 {idx}/{total_cases} | 当前累计通过 {sum(1 for r in records if r['passed'])}/{idx}",
                    file=sys.stderr,
                    flush=True,
                )
    finally:
        for eng in cached_engines.values():
            eng.close()
        for dl in loaders.values():
            dl.close()

    total = len(records)
    passed_count = sum(1 for r in records if r["passed"])
    answerable = [r for r in records if not r["unanswerable"]]
    false_empty_count = sum(1 for r in answerable if r["false_empty"])
    chart_checks = [r for r in records if r["chart_match"] is not None]
    chart_passed = sum(1 for r in chart_checks if r["chart_match"])

    by_category = _aggregate_bucket_stats(records, "category")
    by_difficulty = _aggregate_bucket_stats(records, "difficulty")
    by_table_scope = _aggregate_bucket_stats(records, "table_scope")

    return {
        "mode": mode,
        "scoring": scoring,
        "examples_enabled": bool(examples_enabled),
        "total": total,
        "passed": passed_count,
        "accuracy": round(passed_count / total, 4) if total else 0.0,
        "false_empty_count": false_empty_count,
        "false_empty_rate": round(false_empty_count / len(answerable), 4) if answerable else 0.0,
        "sql_rejected_count": sum(1 for r in records if r["error_code"] == "SQL_REJECTED"),
        "fanout_warning_count": sum(1 for r in records if r.get("fanout_warning")),
        "total_retries": sum(r["retries"] for r in records),
        "avg_retries": round(sum(r["retries"] for r in records) / total, 3) if total else 0.0,
        "probed_count": sum(1 for r in records if r["probed"]),
        "avg_latency_s": round(sum(r["latency_s"] for r in records) / total, 3) if total else 0.0,
        "chart_total": len(chart_checks),
        "chart_passed": chart_passed,
        "chart_accuracy": round(chart_passed / len(chart_checks), 4) if chart_checks else 1.0,
        "by_category": by_category,
        "by_difficulty": by_difficulty,
        "by_table_scope": by_table_scope,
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
        scoring = e.get("scoring", "strict")
        lines = [
            f"=== DataQuery-Copilot Execution Accuracy 对照报告 (scoring={scoring}) ===",
            (
                f"Baseline : {b['passed']}/{b['total']} ({b['accuracy']*100:.1f}%) | "
                f"假空: {b['false_empty_count']} ({b['false_empty_rate']*100:.1f}%) | "
                f"SQL拒绝: {b.get('sql_rejected_count', 0)} | "
                f"均耗时: {b['avg_latency_s']}s | 重试: {b['total_retries']} | 图表: {b['chart_passed']}/{b['chart_total']}"
            ),
            (
                f"Enhanced : {e['passed']}/{e['total']} ({e['accuracy']*100:.1f}%) | "
                f"假空: {e['false_empty_count']} ({e['false_empty_rate']*100:.1f}%) | "
                f"SQL拒绝: {e.get('sql_rejected_count', 0)} | 扇出告警: {e.get('fanout_warning_count', 0)} | "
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
        if b.get("by_difficulty") or e.get("by_difficulty"):
            lines.append("\n按难度对比:")
            for diff in ("simple", "moderate", "challenging", "unknown"):
                if diff in b.get("by_difficulty", {}) or diff in e.get("by_difficulty", {}):
                    bd = b.get("by_difficulty", {}).get(diff, {"passed": 0, "total": 0})
                    ed = e.get("by_difficulty", {}).get(diff, {"passed": 0, "total": 0})
                    lines.append(f"  - {diff:16s}: {bd['passed']}/{bd['total']} -> {ed['passed']}/{ed['total']}")
        if b.get("by_table_scope") or e.get("by_table_scope"):
            lines.append("\n单表 vs 多表 JOIN 对比:")
            for scope_k in ("single_table", "multi_table"):
                if scope_k in b.get("by_table_scope", {}) or scope_k in e.get("by_table_scope", {}):
                    bs = b.get("by_table_scope", {}).get(scope_k, {"passed": 0, "total": 0})
                    es = e.get("by_table_scope", {}).get(scope_k, {"passed": 0, "total": 0})
                    lines.append(f"  - {scope_k:16s}: {bs['passed']}/{bs['total']} -> {es['passed']}/{es['total']}")
        lines.append(f"\nFixed ({len(payload['fixed'])}): {[item['id'] for item in payload['fixed']]}")
        lines.append(f"Regressed ({len(payload['regressed'])}): {[item['id'] for item in payload['regressed']]}")
        return "\n".join(lines)

    r = payload
    lines = [
        f"=== DataQuery-Copilot Execution Accuracy ({r['mode']}, scoring={r.get('scoring', 'strict')}) ===",
        (
            f"Total    : {r['passed']}/{r['total']} ({r['accuracy']*100:.1f}%) | "
            f"假空: {r['false_empty_count']} | SQL拒绝: {r.get('sql_rejected_count', 0)} | "
            f"均耗时: {r['avg_latency_s']}s | 图表: {r['chart_passed']}/{r['chart_total']}"
        ),
    ]
    for cat, bucket in r["by_category"].items():
        lines.append(f"  - {cat:16s}: {bucket['passed']}/{bucket['total']} ({bucket['accuracy']*100:.1f}%)")
    if r.get("by_table_scope"):
        for scope_k, bucket in r["by_table_scope"].items():
            lines.append(f"  * {scope_k:16s}: {bucket['passed']}/{bucket['total']} ({bucket['accuracy']*100:.1f}%)")
    return "\n".join(lines)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run Text-to-SQL Execution Accuracy benchmark")
    parser.add_argument(
        "--mode",
        choices=["baseline", "enhanced", "compare"],
        default="compare",
        help="评测模式：baseline / enhanced / compare（默认双臂对照）",
    )
    parser.add_argument(
        "--scoring",
        choices=["strict", "bird_ex"],
        default="strict",
        help="结果判定模式：strict（multiset+顺序敏感）或 bird_ex（BIRD 官方集合等价）",
    )
    parser.add_argument("--dataset", default=DEFAULT_DATASET_PATH, help="评测题库 JSON 路径")
    parser.add_argument("--db", default=DEFAULT_DB_PATH, help="默认 SQLite 数据库路径")
    parser.add_argument("--table", default=DEFAULT_TABLE, help="默认目标表名")
    parser.add_argument("--model", default=None, help="可选覆盖环境变量 MODEL_NAME")
    parser.add_argument("--category", action="append", default=None, help="仅运行指定分类（可多次指定）")
    parser.add_argument("--db-id", action="append", default=None, help="仅运行指定 db_id（可多次指定）")
    parser.add_argument("--per-category", type=int, default=None, help="每个分类最多取前 N 题")
    parser.add_argument("--per-difficulty", type=int, default=None, help="每个难度最多取前 N 题")
    parser.add_argument("--limit", type=int, default=None, help="最多运行前 N 题")
    ex_group = parser.add_mutually_exclusive_group()
    ex_group.add_argument(
        "--examples-enabled",
        dest="examples_enabled",
        action="store_true",
        default=True,
        help="在 enhanced 模式下注入题目 verified_examples（默认开启）",
    )
    ex_group.add_argument(
        "--no-examples",
        dest="examples_enabled",
        action="store_false",
        help="禁用题目 verified_examples 注入（用于消融对照）",
    )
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
        per_difficulty=args.per_difficulty,
        db_ids=args.db_id,
    )
    if not cases:
        print("未筛选出任何评测题目。", file=sys.stderr)
        return 1

    if args.mode == "compare":
        baseline = run_mode(
            "baseline",
            cases,
            db_path=args.db,
            table_name=args.table,
            model=args.model,
            scoring=args.scoring,
            examples_enabled=args.examples_enabled,
        )
        enhanced = run_mode(
            "enhanced",
            cases,
            db_path=args.db,
            table_name=args.table,
            model=args.model,
            scoring=args.scoring,
            examples_enabled=args.examples_enabled,
        )
        payload: dict[str, Any] = compare_reports(baseline, enhanced)
    else:
        payload = run_mode(
            args.mode,
            cases,
            db_path=args.db,
            table_name=args.table,
            model=args.model,
            scoring=args.scoring,
            examples_enabled=args.examples_enabled,
        )

    print(format_summary_table(payload))

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告已写入: {out_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
