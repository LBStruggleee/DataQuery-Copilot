"""只读 MCP Server（OPT-07）。

基于官方 MCP Python SDK（兼容 `mcp 2.x` 的 `MCPServer` 与 `mcp 1.x` 的 `FastMCP`）
以 `"dataquery-copilot"` 暴露 4 个纯只读工具：
1. `list_datasets`: 列出默认 `orders` 表及已注册数据集（支持多表组标识）
2. `describe_dataset`: 返回表结构、Profiling 摘要、业务口径词典及表间关联关系
3. `check_answerable`: 无 LLM 轻量化可行性预判与缺失概念提示
4. `ask_dataset`: 通过 `QueryEngine` 执行单表或多表查询，强制只读白名单与 100 行截断
"""

from __future__ import annotations

import argparse
import importlib
import os
import re
import sqlite3
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from api.datasets import (
    get_dataset_profile,
    get_examples_text_for_tables,
    get_glossary_text_for_table,
    get_glossary_text_for_tables,
    get_published_glossary_items_for_tables,
    get_relations_for_tables,
    list_glossary,
    list_relations,
    resolve_tables,
)
from api.datasets import (
    list_datasets as _api_list_datasets,
)
from api.errors import APIError
from api.services import V1_MAX_ROWS, DataQueryService
from src.data_loader import DataLoader
from src.query_engine import QueryEngine
from src.relation_inferrer import infer_table_relations
from src.visualizer import Visualizer

MCP_MAX_ROWS = V1_MAX_ROWS
DEFAULT_DB_PATH_ENV = "DB_PATH"

# 常见在标准电商/业务表中易缺失的核心概念及英文别名，用于零开销预判提醒
_UNSUPPORTED_CONCEPT_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("成本/进价", ("成本", "进价", "cost", "cogs")),
    ("利润/毛利", ("利润", "毛利", "净利", "profit", "margin")),
    ("广告投放/ROI", ("广告", "投放", "roi", "roas", "ctr", "点击率", "曝光")),
    ("库存数量", ("库存", "备货", "inventory", "stock")),
    ("退货/售后原因", ("退货率", "返修", "售后原因", "return_reason")),
    ("用户人口统计(性别/年龄)", ("性别", "年龄", "gender", "age")),
)
_WORD_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]{2,}")


def _resolve_db_path(db_path: str | None = None) -> str:
    return db_path or os.getenv(DEFAULT_DB_PATH_ENV) or "data/query.db"


def _existing_tables(db_path: str) -> set[str]:
    if not Path(db_path).is_file():
        return set()
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
        return {str(r[0]) for r in rows}
    finally:
        conn.close()


def _safe_list_glossary(db_path: str, dataset_id: str) -> list[dict[str, Any]]:
    if "dataset_glossary" not in _existing_tables(db_path):
        return []
    return list_glossary(db_path, dataset_id)


def _safe_list_relations(
    db_path: str, dataset_ids: Sequence[str]
) -> list[dict[str, Any]]:
    if "dataset_relations" not in _existing_tables(db_path):
        return []
    return list_relations(db_path, dataset_ids)


def _resolve_scope_pairs(
    db_path: str,
    dataset_id: str = "orders",
    dataset_ids: Sequence[str] | None = None,
) -> list[tuple[str, str]]:
    if not Path(db_path).is_file():
        raise FileNotFoundError(f"数据库文件不存在: {db_path}")
    try:
        if dataset_ids is not None:
            return resolve_tables(db_path, list(dataset_ids))
        return resolve_tables(db_path, None, single_dataset=dataset_id)
    except APIError as exc:
        raise ValueError(exc.message) from exc


def list_datasets(db_path: str | None = None) -> list[dict[str, Any]]:
    """返回默认表 `orders` 及 `datasets` 表已注册数据集列表（纯只读）。"""
    resolved_db = _resolve_db_path(db_path)
    existing = _existing_tables(resolved_db)
    if not existing:
        return []

    items: list[dict[str, Any]] = []
    if "orders" in existing:
        with DataLoader(resolved_db) as loader:
            cnt_df = loader.execute_query(
                'SELECT COUNT(*) AS cnt FROM "orders"',
                max_rows=1,
                allowed_tables=("orders",),
            )
            row_count = int(cnt_df.iloc[0]["cnt"]) if len(cnt_df) > 0 else 0
        items.append({
            "id": "orders",
            "name": "电商订单样本（默认）",
            "table_name": "orders",
            "rows": row_count,
            "created_at": "",
            "group_id": None,
        })

    if "datasets" in existing:
        registered = _api_list_datasets(resolved_db)
        for item in registered:
            if item.get("id") != "orders":
                items.append(item)

    return items


def describe_dataset(
    dataset_id: str = "orders",
    dataset_ids: Sequence[str] | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    """返回单表或多表结构、Profiling 摘要、已配 Glossary 及表间关联摘要。"""
    resolved_db = _resolve_db_path(db_path)
    pairs = _resolve_scope_pairs(resolved_db, dataset_id=dataset_id, dataset_ids=dataset_ids)
    ds_meta = {
        str(d["id"]): d
        for d in list_datasets(resolved_db)
    }

    dataset_summaries: list[dict[str, Any]] = []
    profiles_map: dict[str, dict[str, Any]] = {}
    glossary_items: list[dict[str, Any]] = []
    seen_glossary_ids: set[str] = set()

    with DataLoader(resolved_db) as loader:
        for ds_id, tbl_name in pairs:
            info = loader.get_table_info(tbl_name)
            if not info.get("columns"):
                raise ValueError(f"数据表不存在或无有效列: {tbl_name}")

            prof = get_dataset_profile(resolved_db, tbl_name)
            if prof is None:
                prof = loader.profile_table(tbl_name)
            profiles_map[tbl_name] = prof

            meta = ds_meta.get(ds_id, {})
            dataset_summaries.append({
                "dataset_id": ds_id,
                "name": str(meta.get("name") or tbl_name),
                "table_name": tbl_name,
                "group_id": meta.get("group_id"),
                "row_count": int(prof.get("row_count", 0)),
                "columns": prof.get("columns", []),
            })

            for g_item in _safe_list_glossary(resolved_db, ds_id):
                gid = str(g_item.get("id") or f"{ds_id}:{g_item.get('term')}")
                if gid not in seen_glossary_ids:
                    seen_glossary_ids.add(gid)
                    glossary_items.append(g_item)

        table_names = [tbl for _, tbl in pairs]
        relations_out: list[dict[str, Any]] = []
        if len(pairs) >= 2:
            ds_ids = [ds_id for ds_id, _ in pairs]
            stored = _safe_list_relations(resolved_db, ds_ids)
            if stored:
                relations_out = stored
            else:
                tbl_to_ds = {tbl: ds_id for ds_id, tbl in pairs}
                inferred = infer_table_relations(loader, table_names, profiles=profiles_map)
                for idx, rel in enumerate(inferred, 1):
                    if rel.left_table in tbl_to_ds and rel.right_table in tbl_to_ds:
                        relations_out.append({
                            "id": f"inferred_{idx}",
                            "left_dataset_id": tbl_to_ds[rel.left_table],
                            "left_col": rel.left_col,
                            "right_dataset_id": tbl_to_ds[rel.right_table],
                            "right_col": rel.right_col,
                            "cardinality": rel.cardinality,
                            "source": rel.source,
                            "confidence": rel.confidence,
                        })

            rel_for_text = get_relations_for_tables(resolved_db, pairs)
            if not rel_for_text:
                pairs_map = {d: t for d, t in pairs}
                rel_for_text = [
                    {
                        "left_table": pairs_map[r["left_dataset_id"]],
                        "left_col": r["left_col"],
                        "right_table": pairs_map[r["right_dataset_id"]],
                        "right_col": r["right_col"],
                        "cardinality": r.get("cardinality", "N:1"),
                        "confidence": r.get("confidence", 0.9),
                    }
                    for r in relations_out
                    if r["left_dataset_id"] in pairs_map
                    and r["right_dataset_id"] in pairs_map
                ]
            schema_text = loader.get_multi_table_schema_text(
                table_names,
                profiles=profiles_map,
                relations=rel_for_text,
                include_profile=True,
            )
        else:
            schema_text = loader.get_schema_text(
                table_names[0],
                include_profile=True,
                profile=profiles_map[table_names[0]],
            )

    return {
        "datasets": dataset_summaries,
        "glossary": glossary_items,
        "relations": relations_out,
        "schema_text": schema_text,
    }


def check_answerable(
    question: str,
    dataset_id: str = "orders",
    dataset_ids: Sequence[str] | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    """零 LLM 消耗的可行性预判：核对列名、Profiling 样本与 Glossary 口径覆盖度。"""
    cleaned_q = (question or "").strip()
    resolved_db = _resolve_db_path(db_path)
    pairs = _resolve_scope_pairs(resolved_db, dataset_id=dataset_id, dataset_ids=dataset_ids)
    ds_scope = [ds_id for ds_id, _ in pairs]

    if not cleaned_q:
        return {
            "answerable": False,
            "confidence": "low",
            "reason": "问题不能为空",
            "datasets": ds_scope,
            "matched_columns": [],
            "matched_glossary_terms": [],
            "all_null_columns": [],
            "missing_hints": ["问题为空"],
        }

    desc = describe_dataset(
        dataset_id=dataset_id, dataset_ids=dataset_ids, db_path=resolved_db
    )
    q_lower = cleaned_q.lower()
    q_tokens = set(_WORD_TOKEN_RE.findall(q_lower))

    matched_columns: list[str] = []
    all_null_columns: list[str] = []
    corpus_parts: list[str] = []

    for ds in desc["datasets"]:
        tbl = ds["table_name"]
        for col in ds.get("columns", []):
            cname = str(col.get("name") or "")
            cname_l = cname.lower()
            corpus_parts.append(cname_l)
            if col.get("is_all_null"):
                all_null_columns.append(f"{tbl}.{cname}")

            samples = [str(s).lower() for s in (col.get("sample_values") or [])]
            corpus_parts.extend(samples)

            col_parts = [p for p in cname_l.split("_") if len(p) >= 2]
            if (
                cname_l in q_lower
                or any(tok in cname_l for tok in q_tokens if len(tok) >= 2)
                or any(p in q_lower for p in col_parts)
                or any(s and s in q_lower for s in samples)
            ):
                matched_columns.append(f"{tbl}.{cname}")

    matched_glossary: list[str] = []
    for item in desc.get("glossary", []):
        term = str(item.get("term") or "").strip()
        definition = str(item.get("definition") or "").strip()
        sql_expr = str(item.get("sql_expr") or "").strip()
        corpus_parts.extend([term.lower(), definition.lower(), sql_expr.lower()])
        if term and (term.lower() in q_lower or any(tok in term.lower() for tok in q_tokens if len(tok) >= 2)):
            matched_glossary.append(term)

    full_corpus = " ".join(corpus_parts)
    missing_hints: list[str] = []
    for concept_label, aliases in _UNSUPPORTED_CONCEPT_HINTS:
        asked = any(alias in q_lower for alias in aliases)
        supported = any(alias in full_corpus for alias in aliases)
        if asked and not supported:
            missing_hints.append(f"问题涉及「{concept_label}」，但当前表字段与业务词典中均未见相关口径")

    if missing_hints:
        return {
            "answerable": False,
            "confidence": "medium" if (matched_columns or matched_glossary) else "high",
            "reason": "；".join(missing_hints),
            "datasets": ds_scope,
            "matched_columns": matched_columns,
            "matched_glossary_terms": matched_glossary,
            "all_null_columns": all_null_columns,
            "missing_hints": missing_hints,
        }

    has_anchor = bool(matched_columns or matched_glossary)
    return {
        "answerable": True,
        "confidence": "high" if has_anchor else "medium",
        "reason": (
            "命中匹配字段或业务词典口径，可直接查询"
            if has_anchor
            else "未触发缺失概念冲突，需结合完整表结构由查询引擎语义映射"
        ),
        "datasets": ds_scope,
        "matched_columns": matched_columns,
        "matched_glossary_terms": matched_glossary,
        "all_null_columns": all_null_columns,
        "missing_hints": [],
    }


def _summarize_trace(trace: Mapping[str, Any] | None) -> dict[str, Any]:
    """将 QueryEngine trace 压缩为适合 MCP 返回的轻量摘要（OPT-14）。"""
    t = trace if isinstance(trace, Mapping) else {}
    timings = t.get("stage_timings_ms")
    return {
        "matched_glossary_count": len(t.get("matched_glossary") or ()),
        "matched_examples_count": len(t.get("matched_examples") or ()),
        "guard_events_count": len(t.get("guard_events") or ()),
        "probe_events_count": len(t.get("probe_events") or ()),
        "fanout_events_count": len(t.get("fanout_events") or ()),
        "stage_timings_ms": dict(timings) if isinstance(timings, Mapping) else {},
    }


def ask_dataset(
    question: str,
    dataset_id: str = "orders",
    dataset_ids: Sequence[str] | None = None,
    clean_result: bool = True,
    max_retries: int = 2,
    db_path: str | None = None,
) -> dict[str, Any]:
    """执行只读自然语言查询，返回 SQL、至多 100 行结果与图表建议。"""
    cleaned_q = (question or "").strip()
    if not cleaned_q:
        raise ValueError("question 不能为空")

    safe_retries = max(0, min(3, int(max_retries)))
    resolved_db = _resolve_db_path(db_path)
    pairs = _resolve_scope_pairs(resolved_db, dataset_id=dataset_id, dataset_ids=dataset_ids)
    table_names = [tbl for _, tbl in pairs]
    scope_ds_ids = [ds_id for ds_id, _ in pairs]
    published_glossary = get_published_glossary_items_for_tables(resolved_db, pairs)
    examples_text, matched_examples = get_examples_text_for_tables(
        resolved_db, cleaned_q, scope_ds_ids
    )

    if len(pairs) > 1:
        profiles_map = {
            tbl: prof
            for tbl in table_names
            if (prof := get_dataset_profile(resolved_db, tbl)) is not None
        }
        glossary_text = get_glossary_text_for_tables(resolved_db, pairs)
        relations = get_relations_for_tables(resolved_db, pairs)
        engine_kwargs: dict[str, Any] = {
            "db_path": resolved_db,
            "table_name": table_names[0],
            "table_names": table_names,
            "enable_cache": False,
            "enable_log": False,
            "table_profiles": profiles_map,
        }
        if relations:
            engine_kwargs["relations"] = relations
        if glossary_text:
            engine_kwargs["glossary_text"] = glossary_text
    else:
        single_tbl = table_names[0]
        cached_prof = get_dataset_profile(resolved_db, single_tbl)
        glossary_text = get_glossary_text_for_table(resolved_db, single_tbl)
        engine_kwargs = {
            "db_path": resolved_db,
            "table_name": single_tbl,
            "enable_cache": False,
            "enable_log": False,
            "table_profile": cached_prof,
        }
        if glossary_text:
            engine_kwargs["glossary_text"] = glossary_text

    if published_glossary:
        engine_kwargs["matched_glossary"] = published_glossary
    if examples_text:
        engine_kwargs["examples_text"] = examples_text
        engine_kwargs["matched_examples"] = matched_examples

    with QueryEngine(**engine_kwargs) as engine:
        result = engine.ask(
            cleaned_q, clean_result=clean_result, max_retries=safe_retries
        )

    trace_summary = _summarize_trace(result.get("trace"))
    if result.get("error"):
        return {
            "question": result.get("question", cleaned_q),
            "sql": result.get("sql", ""),
            "columns": [],
            "rows": [],
            "row_count": 0,
            "total_rows": 0,
            "truncated": False,
            "chart_hint": "table",
            "execution_time": float(result.get("execution_time") or 0.0),
            "valid": False,
            "retries": int(result.get("retries") or 0),
            "probed": bool(result.get("probed", False)),
            "tables_used": list(result.get("tables_used") or []),
            "fanout_warning": result.get("fanout_warning"),
            "trace_summary": trace_summary,
            "error": result["error"],
            "error_code": result.get("error_code"),
        }

    df = result.get("data")
    total_rows = len(df) if df is not None else 0
    truncated = total_rows > MCP_MAX_ROWS
    frame = df.iloc[:MCP_MAX_ROWS] if df is not None else None
    rows = DataQueryService._records(frame) if frame is not None else []
    visible_count = len(frame) if frame is not None else 0
    chart_hint = Visualizer.detect_chart_type(df) if df is not None else "table"

    return {
        "question": result.get("question", cleaned_q),
        "sql": result.get("sql", ""),
        "columns": list(df.columns) if df is not None else [],
        "rows": rows,
        "row_count": visible_count,
        "total_rows": total_rows,
        "truncated": truncated,
        "chart_hint": chart_hint,
        "execution_time": float(result.get("execution_time") or 0.0),
        "valid": bool(result.get("valid", True)),
        "retries": int(result.get("retries") or 0),
        "probed": bool(result.get("probed", False)),
        "tables_used": list(result.get("tables_used") or []),
        "fanout_warning": result.get("fanout_warning"),
        "trace_summary": trace_summary,
        "error": None,
        "error_code": None,
    }


def _resolve_mcp_server_cls() -> Any:
    """兼容 mcp 2.x (`MCPServer`) 与 mcp 1.x (`FastMCP`)，未安装时给出安装指引。"""
    try:
        from mcp.server.mcpserver import MCPServer

        return MCPServer
    except ImportError:
        pass
    try:
        fastmcp_mod = importlib.import_module("mcp.server.fastmcp")
        fastmcp_cls = getattr(fastmcp_mod, "FastMCP", None)
        if fastmcp_cls is not None:
            return fastmcp_cls
    except ImportError as exc:
        raise RuntimeError(
            '未安装可选依赖 mcp，请先运行: pip install -e ".[mcp]"'
        ) from exc
    raise RuntimeError('未安装可选依赖 mcp，请先运行: pip install -e ".[mcp]"')


def create_mcp_server(db_path: str | None = None) -> Any:
    """构建仅注册 4 个只读工具的 MCP Server 实例。"""
    server_cls = _resolve_mcp_server_cls()
    mcp = server_cls("dataquery-copilot")

    @mcp.tool(name="list_datasets", description="列出默认 orders 表及已注册数据集元信息（只读）")
    def _tool_list_datasets() -> list[dict[str, Any]]:
        return list_datasets(db_path=db_path)

    @mcp.tool(
        name="describe_dataset",
        description="读取单表或多表结构、列画像摘要、业务口径词典与表间关联关系（只读）",
    )
    def _tool_describe_dataset(
        dataset_id: str = "orders",
        dataset_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        return describe_dataset(
            dataset_id=dataset_id, dataset_ids=dataset_ids, db_path=db_path
        )

    @mcp.tool(
        name="check_answerable",
        description="基于表结构与业务词典轻量预判问题是否具备回答依据（只读，不消耗 LLM）",
    )
    def _tool_check_answerable(
        question: str,
        dataset_id: str = "orders",
        dataset_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        return check_answerable(
            question=question,
            dataset_id=dataset_id,
            dataset_ids=dataset_ids,
            db_path=db_path,
        )

    @mcp.tool(
        name="ask_dataset",
        description="用自然语言查询指定单表或多表数据（只读白名单校验，最多返回 100 行）",
    )
    def _tool_ask_dataset(
        question: str,
        dataset_id: str = "orders",
        dataset_ids: list[str] | None = None,
        clean_result: bool = True,
    ) -> dict[str, Any]:
        return ask_dataset(
            question=question,
            dataset_id=dataset_id,
            dataset_ids=dataset_ids,
            clean_result=clean_result,
            db_path=db_path,
        )

    return mcp


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run DataQuery-Copilot Read-Only MCP Server")
    parser.add_argument("--db", default=None, help="SQLite 数据库路径（默认读取 DB_PATH 或 data/query.db）")
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default="stdio",
        help="MCP 传输协议（默认 stdio）",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = _parse_args(argv)
    server = create_mcp_server(db_path=args.db)
    server.run(transport=args.transport)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
