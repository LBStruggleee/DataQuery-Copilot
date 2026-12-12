"""SQL AST 安全校验与执行前表/列幻觉检查（OPT-02）。

借鉴 NVIDIA/auto-ontology 的确定性校验设计：
1. check_read_query: 基于 sqlglot AST 拦截非只读、多语句、嵌套写/锁节点及危险函数；
2. check_schema_names: 执行前核对物理表名与列名（保守放行 CTE/子查询别名），
   对拼写错误给出 difflib 候选提示，不碰数据库即触发修正。
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import sqlglot
from sqlglot import exp

_WRITING_NODE_NAMES = (
    "Insert",
    "Update",
    "Delete",
    "Merge",
    "Create",
    "Drop",
    "Alter",
    "Command",
    "Into",
    "Lock",
    "Pragma",
    "Attach",
    "Detach",
    "TruncateTable",
)
_WRITING_NODES: tuple[type[exp.Expression], ...] = tuple(
    getattr(exp, name) for name in _WRITING_NODE_NAMES if hasattr(exp, name)
)

_FORBIDDEN_FUNCTIONS = frozenset({"load_extension", "fts3_tokenizer", "writefile", "edit"})
_SYSTEM_READ_TABLES = frozenset({"sqlite_master", "sqlite_temp_master"})
_MAX_PROBLEMS = 10

_FORBIDDEN_KEYWORDS_RE = (
    r"\bINSERT\b",
    r"\bUPDATE\b",
    r"\bDELETE\b",
    r"\bDROP\b",
    r"\bALTER\b",
    r"\bCREATE\b",
    r"\bTRUNCATE\b",
    r"\bATTACH\b",
    r"\bDETACH\b",
    r"\bPRAGMA\b",
)


@dataclass(frozen=True)
class GuardResult:
    """AST 只读安全校验结果。"""

    valid: bool
    statement: exp.Expr | None = None
    problems: tuple[str, ...] = ()
    is_security_violation: bool = False


def validate_sql_regex(sql: str) -> bool:
    """基于正则的只读校验（降级兜底及 ParseError 安全判定共用）。"""
    sql_upper = (sql or "").upper().strip()
    if not sql_upper:
        return False

    sql_clean = re.sub(r"'[^']*'", "''", sql_upper)
    sql_clean = re.sub(r'"[^"]*"', '""', sql_clean)
    sql_clean = re.sub(r"--[^\n]*", "", sql_clean)
    sql_clean = re.sub(r"/\*.*?\*/", "", sql_clean, flags=re.DOTALL)

    statements = [s for s in sql_clean.split(";") if s.strip()]
    if len(statements) > 1:
        return False

    for pattern in _FORBIDDEN_KEYWORDS_RE:
        if re.search(pattern, sql_clean):
            return False

    sql_clean = sql_clean.strip()
    return sql_clean.startswith(("SELECT", "WITH"))


def _looks_like_safe_read_prefix(sql: str) -> bool:
    """判断无法被 sqlglot 解析的语句是否至少满足安全前缀与单语句规则。"""
    return validate_sql_regex(sql)


def _function_name(func: exp.Func) -> str:
    name = func.name if isinstance(func, exp.Anonymous) else func.sql_name()
    return (name or "").lower()


def check_read_query(sql: str, dialect: str = "sqlite") -> GuardResult:
    """解析 SQL 并拒绝任何非单条、非只读或含危险节点的语句。"""
    raw = (sql or "").strip()
    if not raw:
        return GuardResult(False, None, ("SQL 为空",), is_security_violation=True)

    try:
        parsed = sqlglot.parse(raw, read=dialect)
    except sqlglot.errors.ParseError as error:
        first_line = str(error).splitlines()[0] if str(error) else "syntax error"
        is_sec = not _looks_like_safe_read_prefix(raw)
        return GuardResult(
            valid=False,
            statement=None,
            problems=(f"SQL 语法解析失败: {first_line}",),
            is_security_violation=is_sec,
        )

    statements = [
        s for s in parsed if s is not None and not isinstance(s, exp.Semicolon)
    ]
    if len(statements) != 1:
        return GuardResult(
            valid=False,
            statement=None,
            problems=("仅允许单条 SQL 语句",),
            is_security_violation=True,
        )

    statement = statements[0]
    if not isinstance(statement, exp.Query):
        return GuardResult(
            valid=False,
            statement=None,
            problems=(f"仅允许只读查询语句（SELECT / WITH），检测到 {type(statement).__name__}",),
            is_security_violation=True,
        )

    problems: list[str] = []
    for node in statement.walk():
        if _WRITING_NODES and isinstance(node, _WRITING_NODES):
            problems.append(f"禁止在只读查询中使用 {type(node).__name__.upper()}")
        elif isinstance(node, exp.Func):
            fname = _function_name(node)
            if fname in _FORBIDDEN_FUNCTIONS:
                problems.append(f"禁止调用危险函数 {fname}()")

    if problems:
        unique_problems = tuple(dict.fromkeys(problems))[:_MAX_PROBLEMS]
        return GuardResult(
            valid=False,
            statement=None,
            problems=unique_problems,
            is_security_violation=True,
        )

    return GuardResult(valid=True, statement=statement, problems=(), is_security_violation=False)


def _suggest(name: str, options: Sequence[str]) -> str:
    if not options:
        return ""
    unique_opts = list(dict.fromkeys(options))
    lower_map = {opt.lower(): opt for opt in unique_opts}
    close = difflib.get_close_matches(name.lower(), list(lower_map.keys()), n=3, cutoff=0.5)
    if not close:
        return ""
    suggestions = [lower_map[c] for c in close]
    return f" (did you mean: {', '.join(suggestions)}?)"


def check_schema_names(
    statement: exp.Expr,
    table_columns: Mapping[str, Sequence[str]],
    allowed_tables: Sequence[str] | None = None,
) -> list[str]:
    """执行前检查物理表名与列名，拼写错误给出候选建议。

    为避免误报，存在 CTE 或子查询时保守跳过非限定列检查。
    """
    derived = {cte.alias_or_name.lower() for cte in statement.find_all(exp.CTE) if cte.alias_or_name}
    derived |= {sq.alias.lower() for sq in statement.find_all(exp.Subquery) if sq.alias}
    output_aliases = {a.alias.lower() for a in statement.find_all(exp.Alias) if a.alias}

    table_map: dict[str, list[str]] = {
        tbl.lower(): list(cols) for tbl, cols in table_columns.items()
    }
    allowed_set: set[str] | None = None
    if allowed_tables is not None:
        allowed_set = {str(t).lower() for t in allowed_tables}

    problems: list[str] = []
    # qualifier (alias or table name lower) -> column list (None if unknown/system)
    resolved_tables: dict[str, list[str] | None] = {}
    has_system_table = False

    for table in statement.find_all(exp.Table):
        name = table.name
        if not name:
            continue
        name_lower = name.lower()
        if name_lower in derived:
            continue
        alias_key = (table.alias_or_name or name).lower()

        if name_lower in _SYSTEM_READ_TABLES:
            has_system_table = True
            resolved_tables[alias_key] = None
            resolved_tables.setdefault(name_lower, None)
            continue

        if allowed_set is not None and name_lower not in allowed_set:
            resolved_tables[alias_key] = None
            resolved_tables.setdefault(name_lower, None)
            allowed_display = sorted(allowed_set | _SYSTEM_READ_TABLES)
            suggest = _suggest(name, sorted(allowed_set))
            problems.append(
                f"SQL 被拒绝：引用了表白名单之外的表 {name}，"
                f"本次查询仅允许访问表 {allowed_display}{suggest}"
            )
            continue

        if name_lower not in table_map:
            resolved_tables[alias_key] = None
            resolved_tables.setdefault(name_lower, None)
            suggest = _suggest(name, list(table_columns.keys()))
            problems.append(f"no such table: {name}{suggest}")
            continue

        cols = table_map[name_lower]
        resolved_tables[alias_key] = cols
        resolved_tables.setdefault(name_lower, cols)

    known_columns_map: dict[str, str] = {}
    for resolved_cols in resolved_tables.values():
        if resolved_cols:
            for c in resolved_cols:
                known_columns_map.setdefault(c.lower(), c)

    for column in statement.find_all(exp.Column):
        col_name = column.name
        if not col_name or isinstance(column.this, exp.Star):
            continue
        col_lower = col_name.lower()
        qualifier = (column.table or "").lower()
        if qualifier:
            if qualifier in derived or qualifier not in resolved_tables:
                continue
            qual_cols = resolved_tables[qualifier]
            if qual_cols is not None and col_lower not in {c.lower() for c in qual_cols}:
                suggest = _suggest(col_name, qual_cols)
                problems.append(f"no such column: {column.table}.{col_name}{suggest}")
        elif (
            not derived
            and not has_system_table
            and col_lower not in output_aliases
            and resolved_tables
            and all(cols is not None for cols in resolved_tables.values())
            and col_lower not in known_columns_map
        ):
            suggest = _suggest(col_name, list(known_columns_map.values()))
            problems.append(f"no such column: {col_name}{suggest}")

    return list(dict.fromkeys(problems))[:_MAX_PROBLEMS]
