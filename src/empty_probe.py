"""空结果过滤条件自动探针（OPT-03）。

借鉴 NVIDIA/auto-ontology 的 empty_result.py：
当带 WHERE/HAVING 过滤的查询语法合法但返回 0 行（或无 GROUP BY 的纯聚合返回 0/NULL）时，
拆解单列谓词单独试探，对单独匹配 0 行的条件捞取真实枚举值或极值范围，反馈给 LLM 自动修正。
"""

from __future__ import annotations

import logging
import numbers
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import pandas as pd
import sqlglot
from sqlglot import errors as sqlglot_errors
from sqlglot import exp

from .data_loader import DataLoader

logger = logging.getLogger(__name__)

_PREDICATE_TYPES = (
    exp.EQ,
    exp.In,
    exp.Like,
    exp.ILike,
    exp.GT,
    exp.GTE,
    exp.LT,
    exp.LTE,
    exp.Between,
)
_TEXT_PREDICATES = (exp.EQ, exp.In, exp.Like, exp.ILike)
_DATE_FUNC_NODES = tuple(
    cls
    for cls in (
        getattr(exp, "TimeToStr", None),
        getattr(exp, "StrToTime", None),
        getattr(exp, "StrToDate", None),
        getattr(exp, "Date", None),
        getattr(exp, "DateStrToDate", None),
        getattr(exp, "TsOrDsToDate", None),
        getattr(exp, "TsOrDsToTimestamp", None),
    )
    if cls is not None
)
_DATE_ANON_FUNCS = {"strftime", "date", "datetime", "time", "julianday", "unixepoch"}
_DISALLOWED_INSIDE = (exp.AggFunc, exp.Window, exp.Subquery, exp.Select)
_MAX_FILTERS = 4
_MAX_SAMPLES = 10


@dataclass(frozen=True)
class ProbeFinding:
    """单个过滤条件探查结果。"""

    column: str
    predicate_sql: str
    matched_zero: bool
    hint: str = ""


def _bare_expr(expr: exp.Expr) -> exp.Expr:
    unwrapped = expr.unnest()
    if isinstance(unwrapped, exp.Filter):
        return unwrapped.this.unnest()
    return unwrapped


def _is_aggregate_only_expr(expr: exp.Expr) -> bool:
    if expr.find(exp.Window, exp.Subquery, exp.Select):
        return False
    if expr.find(exp.AggFunc) is None:
        return False
    return all(
        col.find_ancestor(exp.AggFunc, exp.Filter) is not None
        for col in expr.find_all(exp.Column)
    )


def _is_zero_number(val: Any) -> bool:
    if isinstance(val, bool):
        return False
    return isinstance(val, numbers.Real) and float(val) == 0.0


def should_probe_empty_result(
    statement: exp.Expr | None, df: pd.DataFrame | None
) -> bool:
    """判定执行结果是否属于可疑的“空结果”或“空聚合单行”。"""
    if not isinstance(statement, exp.Select) or df is None:
        return False
    if not (statement.args.get("where") or statement.args.get("having")):
        return False

    if len(df) == 0:
        return True

    if len(df) != 1 or statement.args.get("group"):
        return False

    outputs = [e.unalias() for e in statement.expressions]
    if not outputs or not all(_is_aggregate_only_expr(out) for out in outputs):
        return False

    row_values = list(df.iloc[0].tolist())
    if len(row_values) != len(outputs):
        return False

    return all(
        pd.isna(val) or (isinstance(_bare_expr(out), exp.Count) and _is_zero_number(val))
        for out, val in zip(outputs, row_values)
    )


def _has_date_function(node: exp.Expr) -> bool:
    """判断谓词中是否包裹了 SQLite 常见日期/时间函数。"""
    for fn in node.find_all(exp.Func):
        if _DATE_FUNC_NODES and isinstance(fn, _DATE_FUNC_NODES):
            return True
        if isinstance(fn, exp.Anonymous) and str(fn.this).lower() in _DATE_ANON_FUNCS:
            return True
    return False


def extract_filter_predicates(
    statement: exp.Expr, max_filters: int = _MAX_FILTERS
) -> list[dict[str, Any]]:
    """从 WHERE / HAVING 中提取最多 max_filters 个单列字面量比较谓词。"""
    if not isinstance(statement, exp.Select):
        return []

    found: list[dict[str, Any]] = []
    seen_sql: set[str] = set()

    for clause_name in ("where", "having"):
        clause = statement.args.get(clause_name)
        if clause is None:
            continue
        for node in clause.find_all(*_PREDICATE_TYPES):
            anc = node.find_ancestor(exp.Not, *_DISALLOWED_INSIDE)
            if anc is not None and anc is not statement:
                continue
            if node.find(*_DISALLOWED_INSIDE) is not None:
                continue
            cols = list(node.find_all(exp.Column))
            if len(cols) != 1:
                continue
            lits = list(node.find_all(exp.Literal))
            if not lits:
                continue

            col_name = cols[0].name
            if not col_name:
                continue
            qualifier = (cols[0].table or "").strip() or None

            node_copy = node.copy()
            for c in node_copy.find_all(exp.Column):
                c.set("table", None)
            pred_sql = node_copy.sql(dialect="sqlite")
            if pred_sql in seen_sql:
                continue
            seen_sql.add(pred_sql)

            is_date_func = _has_date_function(node)
            is_text_like = (
                not is_date_func
                and isinstance(node, _TEXT_PREDICATES)
                and any(lit.is_string for lit in lits)
            )
            found.append({
                "column": col_name,
                "qualifier": qualifier,
                "predicate_sql": pred_sql,
                "is_date_func": is_date_func,
                "is_text_like": is_text_like,
                "keywords": [
                    str(lit.this).strip("%_")
                    for lit in lits
                    if lit.is_string and str(lit.this).strip("%_")
                ],
            })
            if len(found) >= max_filters:
                return found

    return found


def _escape_sql_str(text: str) -> str:
    return text.replace("'", "''")


def _escape_like_kw(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_").replace("'", "''")


def probe_filters(
    loader: DataLoader, table_name: str, predicates: list[dict[str, Any]]
) -> list[ProbeFinding]:
    """对单列过滤谓词逐条在 SQLite 白名单内试探，找出 0 匹配条件并采样真实值。"""
    if not predicates:
        return []

    loader.validate_table_name(table_name)
    table_info = loader.get_table_info(table_name)
    col_map = {c["name"].lower(): c["name"] for c in table_info.get("columns", [])}
    col_type_map = {
        c["name"].lower(): str(c.get("type") or "").upper()
        for c in table_info.get("columns", [])
    }
    findings: list[ProbeFinding] = []

    for pred in predicates:
        col_raw = str(pred.get("column") or "")
        real_col = col_map.get(col_raw.lower())
        if not real_col:
            # 跳过非物理列（例如 HAVING 中的输出别名）
            continue

        pred_sql = str(pred["predicate_sql"])
        col_escaped = real_col.replace('"', '""')

        try:
            probe_df = loader.execute_query(
                f'SELECT 1 AS hit FROM "{table_name}" WHERE {pred_sql} LIMIT 1',
                max_rows=1,
                allowed_tables=(table_name,),
            )
        except Exception:
            logger.debug("探针试跑谓词失败，已跳过: %s", pred_sql, exc_info=True)
            continue

        if len(probe_df) > 0:
            findings.append(
                ProbeFinding(column=real_col, predicate_sql=pred_sql, matched_zero=False)
            )
            continue

        col_type = col_type_map.get(col_raw.lower(), "")
        hint = _collect_column_hint(
            loader, table_name, real_col, col_escaped, pred, col_type=col_type
        )
        findings.append(
            ProbeFinding(
                column=real_col,
                predicate_sql=pred_sql,
                matched_zero=True,
                hint=hint,
            )
        )

    return findings


def probe_filters_multi(
    loader: DataLoader,
    table_columns: Mapping[str, Sequence[str]],
    statement: exp.Expr,
    predicates: list[dict[str, Any]],
) -> list[ProbeFinding]:
    """多表场景按 AST 表别名或唯一归属物理表路由过滤谓词并探针试跑。"""
    if not predicates or not table_columns:
        return []

    derived = {
        cte.alias_or_name.lower()
        for cte in statement.find_all(exp.CTE)
        if cte.alias_or_name
    }
    derived |= {sq.alias.lower() for sq in statement.find_all(exp.Subquery) if sq.alias}

    canonical_tables = {str(t).lower(): str(t) for t in table_columns}
    alias_to_table: dict[str, str] = {}
    referenced_tables: list[str] = []
    seen_ref: set[str] = set()

    for tbl in statement.find_all(exp.Table):
        name = (tbl.name or "").strip()
        if not name:
            continue
        name_l = name.lower()
        if name_l in derived:
            continue
        canonical = canonical_tables.get(name_l)
        if not canonical:
            continue
        alias_l = (tbl.alias_or_name or name).lower()
        alias_to_table[alias_l] = canonical
        alias_to_table.setdefault(name_l, canonical)
        if name_l not in seen_ref:
            seen_ref.add(name_l)
            referenced_tables.append(canonical)

    col_scope_tables = referenced_tables or list(table_columns.keys())
    col_owners: dict[str, list[str]] = {}
    for tbl_name in col_scope_tables:
        for col in table_columns.get(tbl_name, ()):
            col_owners.setdefault(str(col).lower(), []).append(tbl_name)

    grouped: dict[str, list[dict[str, Any]]] = {}
    for pred in predicates:
        col_raw = str(pred.get("column") or "")
        if not col_raw:
            continue
        qualifier = str(pred.get("qualifier") or "").strip().lower()
        target_table: str | None = None
        if qualifier:
            if qualifier in derived:
                continue
            target_table = alias_to_table.get(qualifier)
        else:
            owners = col_owners.get(col_raw.lower(), [])
            if len(owners) == 1:
                target_table = owners[0]

        if target_table:
            grouped.setdefault(target_table, []).append(pred)

    all_findings: list[ProbeFinding] = []
    for tbl_name, preds in grouped.items():
        all_findings.extend(probe_filters(loader, tbl_name, preds))
    return all_findings


def _collect_column_hint(
    loader: DataLoader,
    table_name: str,
    real_col: str,
    col_escaped: str,
    pred: dict[str, Any],
    col_type: str = "",
) -> str:
    """采集单独匹配为 0 行的列的真实存储值或极值范围。"""
    is_temporal_col = bool(pred.get("is_date_func")) or any(
        tok in col_type for tok in ("DATE", "TIME")
    )
    if pred.get("is_text_like") and not is_temporal_col:
        keywords = pred.get("keywords") or []
        like_samples: list[Any] = []
        for kw in keywords[:2]:
            kw_esc = _escape_like_kw(str(kw).lower())
            try:
                like_df = loader.execute_query(
                    f'SELECT DISTINCT "{col_escaped}" AS v FROM "{table_name}" '
                    f"WHERE LOWER(CAST(\"{col_escaped}\" AS TEXT)) LIKE '%{kw_esc}%' ESCAPE '\\' "
                    f"LIMIT {_MAX_SAMPLES}",
                    max_rows=_MAX_SAMPLES,
                    allowed_tables=(table_name,),
                )
                if len(like_df) > 0:
                    like_samples = like_df["v"].dropna().tolist()
                    break
            except Exception:
                logger.debug("探针模糊匹配失败: %s", real_col, exc_info=True)

        if like_samples:
            return f"相近存储值: {like_samples}"

        try:
            dist_df = loader.execute_query(
                f'SELECT DISTINCT "{col_escaped}" AS v FROM "{table_name}" '
                f'WHERE "{col_escaped}" IS NOT NULL LIMIT {_MAX_SAMPLES}',
                max_rows=_MAX_SAMPLES,
                allowed_tables=(table_name,),
            )
            vals = dist_df["v"].dropna().tolist()
            if vals:
                return f"该列实际存储值示例: {vals}"
            return "该列所有行均为 NULL"
        except Exception:
            logger.debug("探针枚举采样失败: %s", real_col, exc_info=True)
            return ""

    # 数值 / 日期范围探查
    try:
        range_df = loader.execute_query(
            f'SELECT MIN("{col_escaped}") AS min_v, MAX("{col_escaped}") AS max_v '
            f'FROM "{table_name}" WHERE "{col_escaped}" IS NOT NULL',
            max_rows=1,
            allowed_tables=(table_name,),
        )
        if len(range_df) > 0:
            min_v = range_df.iloc[0]["min_v"]
            max_v = range_df.iloc[0]["max_v"]
            if min_v is not None and not pd.isna(min_v):
                return f"该列实际取值范围: {min_v} ~ {max_v}"
            return "该列所有行均为 NULL"
    except Exception:
        logger.debug("探针范围查询失败: %s", real_col, exc_info=True)
    return ""


def format_probe_feedback(findings: list[ProbeFinding]) -> str:
    """将匹配为 0 行的探查线索格式化为发给 fix_sql 的诊断说明。"""
    zero_items = [f for f in findings if f.matched_zero]
    if not zero_items:
        return ""

    lines = [
        (
            "上次 SQL 未报错但返回空结果（0 行或纯聚合为 0/NULL）。"
            "经对单个过滤条件独立探查，以下条件在表中匹配 0 行："
        )
    ]
    for item in zero_items:
        detail = f"（{item.hint}）" if item.hint else ""
        lines.append(f"- 条件 `{item.predicate_sql}` 匹配 0 行{detail}")
    lines.append(
        "请核对过滤字面量是否与表中实际值存在简称/全称、中英文、大小写、日期格式或类型差异，"
        "并按实际存储值修正 SQL；若确认业务上本就无匹配数据，可保留原过滤条件。"
    )
    return "\n".join(lines)


def normalize_sql_for_compare(sql: str) -> str:
    """将 SQL 规范化用于探针后的等价收敛比对，避免陷入死循环。"""
    raw = (sql or "").strip().rstrip(";")
    if not raw:
        return ""
    try:
        parsed = sqlglot.parse_one(raw, read="sqlite")
        return parsed.sql(dialect="sqlite")
    except (sqlglot_errors.ParseError, ValueError):
        return " ".join(raw.split()).lower()
