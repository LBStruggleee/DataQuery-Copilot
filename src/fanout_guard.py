"""JOIN 扇出统计膨胀防护（OPT-09）。

移植 NVIDIA/auto-ontology 的 fanout.py 确定性校验思想：
当多表 JOIN 把「一」侧表（如 orders）按 1:N 或 M:N 展开成明细行后，
若直接对外层未按关联键预聚合的「一」侧度量列做 SUM / AVG / 非 DISTINCT COUNT，
会产生静默重复累加（fanout）；本模块在执行前基于 sqlglot 作用域分析识别此类风险。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Optional

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope

_CHECKED_AGG_TYPES = (exp.Sum, exp.Avg, exp.Count)


def _iter_conjuncts(node: exp.Expr | None) -> list[exp.Expr]:
    if node is None:
        return []
    unwrapped = node.unnest()
    if isinstance(unwrapped, exp.And):
        return _iter_conjuncts(unwrapped.left) + _iter_conjuncts(unwrapped.right)
    return [unwrapped]


def _extract_profile_unique_status(
    profiles: Mapping[str, dict[str, Any]] | None,
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """从 Profiling 元数据提取已知唯一列与已知非唯一列。"""
    unique_cols: dict[str, set[str]] = {}
    non_unique_cols: dict[str, set[str]] = {}
    if not profiles:
        return unique_cols, non_unique_cols

    for tbl_name, prof in profiles.items():
        tbl_l = str(tbl_name).lower()
        u_set = unique_cols.setdefault(tbl_l, set())
        nu_set = non_unique_cols.setdefault(tbl_l, set())
        for col in prof.get("columns") or []:
            col_name = str(col.get("name") or "").lower()
            if not col_name:
                continue
            distinct_ratio = float(col.get("distinct_ratio") or 0.0)
            distinct_count = int(col.get("distinct_count") or 0)
            null_ratio = float(col.get("null_ratio") if col.get("null_ratio") is not None else 1.0)
            is_u = bool(col.get("is_unique")) or (
                distinct_ratio >= 0.999 and distinct_count >= 2 and null_ratio == 0.0
            )
            if is_u:
                u_set.add(col_name)
            elif distinct_count > 0 and distinct_ratio < 0.95:
                nu_set.add(col_name)
    return unique_cols, non_unique_cols


def _collect_relation_constraints(
    relations: Sequence[Any],
    unique_cols: dict[str, set[str]],
    non_unique_cols: dict[str, set[str]],
) -> None:
    """将已知表间关系的基数语义补充到唯一性集合。"""
    for rel in relations:
        if isinstance(rel, Mapping):
            lt = str(rel.get("left_table") or "").lower()
            lc = str(rel.get("left_col") or "").lower()
            rt = str(rel.get("right_table") or "").lower()
            rc = str(rel.get("right_col") or "").lower()
            card = str(rel.get("cardinality") or "N:1").upper()
        else:
            lt = str(getattr(rel, "left_table", "") or "").lower()
            lc = str(getattr(rel, "left_col", "") or "").lower()
            rt = str(getattr(rel, "right_table", "") or "").lower()
            rc = str(getattr(rel, "right_col", "") or "").lower()
            card = str(getattr(rel, "cardinality", "N:1") or "N:1").upper()

        if not (lt and lc and rt and rc):
            continue

        if card == "N:1":
            unique_cols.setdefault(rt, set()).add(rc)
            non_unique_cols.setdefault(lt, set()).add(lc)
        elif card == "1:N":
            unique_cols.setdefault(lt, set()).add(lc)
            non_unique_cols.setdefault(rt, set()).add(rc)
        elif card == "1:1":
            unique_cols.setdefault(lt, set()).add(lc)
            unique_cols.setdefault(rt, set()).add(rc)
        elif card == "M:N":
            non_unique_cols.setdefault(lt, set()).add(lc)
            non_unique_cols.setdefault(rt, set()).add(rc)


def _derived_scope_unique_cols(scope: Scope) -> set[str]:
    """若 CTE/子查询按单列 GROUP BY 降维，将该列记为输出唯一键。"""
    expr = scope.expression
    if not isinstance(expr, exp.Select):
        return set()
    group = expr.args.get("group")
    if not group or not group.expressions or len(group.expressions) != 1:
        return set()
    g_expr = group.expressions[0].unnest()
    if not isinstance(g_expr, exp.Column) or not g_expr.name:
        return set()

    g_col = g_expr.name.lower()
    unique_names: set[str] = set()
    for proj in expr.expressions:
        if isinstance(proj, exp.Alias):
            inner = proj.this.unnest()
            if isinstance(inner, exp.Column) and inner.name.lower() == g_col and proj.alias:
                unique_names.add(proj.alias.lower())
        elif isinstance(proj, exp.Column) and proj.name.lower() == g_col:
            unique_names.add(g_col)
    return unique_names


def _source_label(src: exp.Expr | Scope) -> str:
    if isinstance(src, exp.Table):
        return src.name or src.alias_or_name or "table"
    if isinstance(src, Scope):
        return src.expression.alias_or_name or "subquery"
    return "table"


def _col_is_unique(
    src: exp.Expr | Scope,
    col_lower: str,
    unique_cols: Mapping[str, set[str]],
    non_unique_cols: Mapping[str, set[str]],
    derived_uniques: Mapping[int, set[str]],
) -> Optional[bool]:
    if isinstance(src, exp.Table):
        tbl_l = src.name.lower()
        if col_lower in unique_cols.get(tbl_l, ()):
            return True
        if col_lower in non_unique_cols.get(tbl_l, ()):
            return False
        return None
    if isinstance(src, Scope):
        if col_lower in derived_uniques.get(id(src), ()):
            return True
        return None
    return None


def _build_col_owner_map(
    scope: Scope,
    profiles: Mapping[str, dict[str, Any]] | None,
) -> dict[str, str]:
    """当聚合参数未加表前缀时，根据 profiles 确定唯一归属的源别名。"""
    col_to_aliases: dict[str, list[str]] = {}
    if not profiles:
        return {}
    prof_cols = {
        str(tbl).lower(): {
            str(c.get("name") or "").lower()
            for c in (p.get("columns") or [])
            if c.get("name")
        }
        for tbl, p in profiles.items()
    }
    for alias, src in scope.sources.items():
        if not isinstance(src, exp.Table):
            continue
        tbl_l = src.name.lower()
        for col_l in prof_cols.get(tbl_l, ()):
            col_to_aliases.setdefault(col_l, []).append(alias.lower())
    return {c: owners[0] for c, owners in col_to_aliases.items() if len(owners) == 1}


def _agg_belongs_to_select(agg: exp.Expr, select_node: exp.Select) -> bool:
    """确认聚合函数属于当前 SELECT 作用域（非嵌套子查询或窗口函数）。"""
    if agg.find_ancestor(exp.Window) is not None:
        return False
    parent_select = agg.find_ancestor(exp.Select)
    return parent_select is select_node


def check_join_fanout(
    statement: exp.Expr,
    relations: Sequence[Any] = (),
    profiles: Mapping[str, dict[str, Any]] | None = None,
) -> list[str]:
    """检测多表 JOIN 后对「一」侧度量直接 SUM/AVG/COUNT 导致的扇出膨胀风险。"""
    if statement.find(exp.Join) is None or statement.find(*_CHECKED_AGG_TYPES) is None:
        return []

    unique_cols, non_unique_cols = _extract_profile_unique_status(profiles)
    _collect_relation_constraints(relations, unique_cols, non_unique_cols)

    if not unique_cols and not non_unique_cols:
        return []

    try:
        scopes = traverse_scope(statement)
    except Exception:
        return []

    derived_uniques: dict[int, set[str]] = {}
    warnings: list[str] = []

    for scope in scopes:
        derived_uniques[id(scope)] = _derived_scope_unique_cols(scope)

        select_expr = scope.expression
        if not isinstance(select_expr, exp.Select):
            continue
        joins = select_expr.args.get("joins") or []
        if not joins:
            continue

        # alias_lower -> (source_table_label, partner_table_label, cardinality_str)
        expanded_aliases: dict[str, tuple[str, str, str]] = {}
        all_edge_records: list[tuple[str, str, str, str, Optional[bool], Optional[bool]]] = []
        alias_map = {k.lower(): v for k, v in scope.sources.items()}
        unqualified_owner = _build_col_owner_map(scope, profiles)
        from_expr = select_expr.args.get("from_") or select_expr.args.get("from")
        seen_aliases: list[str] = []
        if from_expr is not None and from_expr.this is not None:
            first_alias = (from_expr.this.alias_or_name or "").lower()
            if first_alias in alias_map:
                seen_aliases.append(first_alias)

        for join in joins:
            join_target = join.this
            right_alias = (
                (join_target.alias_or_name or getattr(join_target, "name", "") or "").lower()
                if join_target is not None
                else ""
            )

            join_pairs: list[tuple[str, str, str, str]] = []
            for pred in _iter_conjuncts(join.args.get("on")):
                if not isinstance(pred, exp.EQ):
                    continue
                if not isinstance(pred.left, exp.Column) or not isinstance(pred.right, exp.Column):
                    continue
                la = (pred.left.table or "").lower()
                ra = (pred.right.table or "").lower()
                lc = pred.left.name.lower()
                rc = pred.right.name.lower()
                if not la:
                    la = unqualified_owner.get(lc, "")
                if not ra:
                    ra = unqualified_owner.get(rc, "")
                if la in alias_map and ra in alias_map and lc and rc:
                    join_pairs.append((la, lc, ra, rc))

            using_cols = join.args.get("using") or []
            if using_cols and right_alias in alias_map and seen_aliases:
                for u_col in using_cols:
                    u_name = (getattr(u_col, "name", None) or str(u_col)).lower()
                    if u_name:
                        join_pairs.append((seen_aliases[0], u_name, right_alias, u_name))

            edge_records: list[tuple[str, str, str, str, Optional[bool], Optional[bool]]] = []
            for a_alias, a_col, b_alias, b_col in join_pairs:
                src_a = alias_map[a_alias]
                src_b = alias_map[b_alias]
                u_a = _col_is_unique(src_a, a_col, unique_cols, non_unique_cols, derived_uniques)
                u_b = _col_is_unique(src_b, b_col, unique_cols, non_unique_cols, derived_uniques)
                edge_records.append((a_alias, b_alias, _source_label(src_a), _source_label(src_b), u_a, u_b))

                label_a = _source_label(src_a)
                label_b = _source_label(src_b)

                if u_b is False and (u_a is True or u_a is False):
                    card = "1:N" if u_a is True else "M:N"
                    expanded_aliases.setdefault(a_alias, (label_a, label_b, card))
                if u_a is False and (u_b is True or u_b is False):
                    card = "1:N" if u_b is True else "M:N"
                    expanded_aliases.setdefault(b_alias, (label_b, label_a, card))

            all_edge_records.extend(edge_records)

            if right_alias and right_alias in alias_map and right_alias not in seen_aliases:
                seen_aliases.append(right_alias)

        # 传播经由 1:1 / N:1 链传递的行膨胀（仅向「一」侧 u_* is True 传播）
        changed = True
        while changed and expanded_aliases:
            changed = False
            for a_alias, b_alias, label_a, label_b, u_a, u_b in all_edge_records:
                if a_alias in expanded_aliases and b_alias not in expanded_aliases and u_b is True:
                    _, partner, card = expanded_aliases[a_alias]
                    expanded_aliases[b_alias] = (label_b, partner, card)
                    changed = True
                if b_alias in expanded_aliases and a_alias not in expanded_aliases and u_a is True:
                    _, partner, card = expanded_aliases[b_alias]
                    expanded_aliases[a_alias] = (label_a, partner, card)
                    changed = True

        if not expanded_aliases:
            continue

        for agg in select_expr.find_all(*_CHECKED_AGG_TYPES):
            if not _agg_belongs_to_select(agg, select_expr):
                continue
            if isinstance(agg.this, exp.Distinct):
                continue
            if isinstance(agg, exp.Count):
                inner = agg.this
                if isinstance(inner, exp.Star) or (
                    isinstance(inner, exp.Column) and isinstance(inner.this, exp.Star)
                ):
                    continue

            for col in agg.find_all(exp.Column):
                if isinstance(col.this, exp.Star):
                    continue
                col_l = col.name.lower()
                alias_l = (col.table or "").lower()
                if not alias_l:
                    alias_l = unqualified_owner.get(col_l, "")
                if alias_l not in expanded_aliases:
                    continue

                tbl_label, partner_label, card = expanded_aliases[alias_l]
                agg_name = agg.sql_name().upper()
                warnings.append(
                    f"检测到 JOIN 扇出膨胀风险：{tbl_label} 与 {partner_label} 为 {card} 关系，"
                    f"直接对 {tbl_label}.{col.name} 求 {agg_name} 会导致重复累加；"
                    "请先在 CTE 或子查询中按关联键预聚合，或改用 COUNT(DISTINCT ...)"
                )

    return list(dict.fromkeys(warnings))
