"""Verified Examples 零向量匹配与校验（OPT-12）。

纯 Python 实现，零向量数据库依赖：
1. validate_example_sql: 基于 sql_guard.check_read_query 强校验只读单条 SQL；
2. match_examples: 仅匹配 status=='published' 且作用域重叠的样例，
   使用英文/数字词元 + 中文二字 bigram 重叠度打分；
3. format_examples_for_prompt: 格式化为注入 System Prompt 的紧凑文本。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from sqlglot import exp

from .sql_guard import check_read_query

_ASCII_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_STOP_ASCII = frozenset({"the", "and", "for", "of", "in", "to", "a", "an", "is", "are", "by", "on"})


def validate_example_sql(sql: str) -> str:
    """校验 Verified Example SQL 必须是合法的单条只读查询语句。"""
    raw = (sql or "").strip()
    guard = check_read_query(raw)
    if not guard.valid:
        detail = "; ".join(guard.problems) if guard.problems else "SQL 未通过只读安全校验"
        raise ValueError(detail)
    return raw


def _tokenize(text: str) -> set[str]:
    """提取英文/数字词元与中文二字 bigram（单字保留）。"""
    lowered = (text or "").lower().strip()
    if not lowered:
        return set()

    tokens: set[str] = set()
    for tok in _ASCII_TOKEN_RE.findall(lowered):
        if tok not in _STOP_ASCII:
            tokens.add(tok)

    for run in _CJK_RUN_RE.findall(lowered):
        if len(run) == 1:
            tokens.add(run)
        else:
            for idx in range(len(run) - 1):
                tokens.add(run[idx : idx + 2])
    return tokens


def _normalize_dataset_ids(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [str(item).strip() for item in parsed if str(item).strip()]
        except ValueError:
            pass
        return [text]
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        return [str(item).strip() for item in raw if str(item).strip()]
    return []


def _extract_sql_tables(sql_text: str) -> set[str]:
    guard = check_read_query(sql_text)
    if guard.statement is None:
        return set()
    derived = {
        cte.alias_or_name.lower()
        for cte in guard.statement.find_all(exp.CTE)
        if cte.alias_or_name
    }
    derived |= {
        sq.alias.lower() for sq in guard.statement.find_all(exp.Subquery) if sq.alias
    }
    tables: set[str] = set()
    for tbl in guard.statement.find_all(exp.Table):
        name = (tbl.name or "").strip().lower()
        if name and name not in derived:
            tables.add(name)
    return tables


def _score_question_overlap(query_tokens: set[str], query_norm: str, ex_question: str) -> float:
    ex_norm = " ".join((ex_question or "").lower().split())
    if not ex_norm:
        return 0.0
    if query_norm and ex_norm == query_norm:
        return 1.0
    ex_tokens = _tokenize(ex_norm)
    if not query_tokens or not ex_tokens:
        return 0.0
    common = query_tokens & ex_tokens
    if not common:
        return 0.0
    dice = (2.0 * len(common)) / (len(query_tokens) + len(ex_tokens))
    return min(0.99, dice)


def match_examples(
    question: str,
    examples: Sequence[Mapping[str, Any]],
    table_names: Sequence[str] | None = None,
    top_k: int = 3,
    *,
    dataset_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """从样例集中匹配 top_k 条已发布且作用域重叠的高相关样例。

    规则：
    1. 严格过滤 status == "published"；
    2. 若指定 table_names / dataset_ids，优先按 dataset_ids 交集匹配；
       仅当样例未声明 dataset_ids 时才按 SQL 引用表名匹配 table_names；
    3. 基于英文/数字词元 + 中文 bigram 的 Dice 相似度打分，忽略零重叠项。
    """
    if top_k <= 0 or not examples:
        return []

    query_norm = " ".join((question or "").lower().split())
    query_tokens = _tokenize(query_norm)
    if not query_tokens:
        return []

    table_set = {str(t).strip().lower() for t in (table_names or ()) if str(t).strip()}
    scope_set = set(table_set)
    scope_set |= {str(d).strip().lower() for d in (dataset_ids or ()) if str(d).strip()}

    scored: list[tuple[float, int, str, dict[str, Any]]] = []
    for ex in examples:
        status = str(ex.get("status") or "published").strip().lower()
        if status != "published":
            continue

        sql_text = str(ex.get("sql_text") or "").strip()
        ex_question = str(ex.get("question") or "").strip()
        if not sql_text or not ex_question:
            continue

        ex_ds_ids = _normalize_dataset_ids(ex.get("dataset_ids", ex.get("dataset_ids_json")))
        ex_ds_lower = {d.lower() for d in ex_ds_ids}

        if scope_set:
            if ex_ds_lower:
                if not (scope_set & ex_ds_lower):
                    continue
            else:
                sql_tables = _extract_sql_tables(sql_text)
                if not (table_set & sql_tables):
                    continue

        score = _score_question_overlap(query_tokens, query_norm, ex_question)
        if score <= 0.0:
            continue

        use_count = int(ex.get("use_count") or 0)
        ex_id = str(ex.get("id") or "")
        item: dict[str, Any] = {
            "id": ex_id,
            "question": ex_question,
            "sql_text": sql_text,
            "dataset_ids": ex_ds_ids,
            "status": "published",
            "use_count": use_count,
            "updated_at": str(ex.get("updated_at") or ""),
            "score": round(score, 4),
        }
        scored.append((score, use_count, ex_id, item))

    scored.sort(key=lambda row: (-row[0], -row[1], row[2]))
    return [row[3] for row in scored[:top_k]]


def format_examples_for_prompt(examples: Sequence[Mapping[str, Any]]) -> str:
    """将匹配到的 Verified Examples 格式化为 Prompt 注入文本。"""
    lines: list[str] = []
    for item in examples:
        question = str(item.get("question") or "").strip()
        sql_text = str(item.get("sql_text") or "").strip()
        if not question or not sql_text:
            continue
        lines.append(f"- 问题: {question}")
        lines.append(f"  SQL: {sql_text}")
    return "\n".join(lines)
