"""
智能查询引擎 - Query Engine

核心模块：整合 DataLoader + LLMClient + DataCleaner，
实现「自然语言 → SQL 生成 → 安全校验 → 执行 → 清洗 → 返回」全链路。
"""

import copy
import hashlib
import json
import logging
import os
import re
import time
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Optional

import pandas as pd
from sqlglot import exp
from tabulate import tabulate

from .data_cleaner import DataCleaner
from .data_loader import DataLoader
from .empty_probe import (
    extract_filter_predicates,
    format_probe_feedback,
    normalize_sql_for_compare,
    probe_filters,
    probe_filters_multi,
    should_probe_empty_result,
)
from .fanout_guard import check_join_fanout
from .llm_client import LLMClient
from .relation_inferrer import infer_table_relations
from .sql_guard import GuardResult, check_read_query, check_schema_names

logger = logging.getLogger(__name__)

# 查询缓存上限（LRU 淘汰），防止长会话内存无界增长
CACHE_MAX_ENTRIES = 100
# JSONL 查询日志单文件大小上限，超过后轮转为 *.1
LOG_MAX_BYTES = 5 * 1024 * 1024


def _resolve_bool_flag(explicit: Optional[bool], env_name: str, default: bool = True) -> bool:
    if explicit is not None:
        return bool(explicit)
    raw = os.getenv(env_name)
    if raw is None:
        return default
    return raw != "0"


def _parse_unanswerable(sql: str) -> Optional[str]:
    """检测约定不可回答标记 `-- UNANSWERABLE: <reason>`，避免误伤普通注释前缀查询。"""
    raw = (sql or "").strip()
    if not raw:
        return None
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        return None
    match = re.match(r"^--\s*UNANSWERABLE\s*:\s*(.*)$", lines[0], re.IGNORECASE)
    if not match:
        return None
    # 若首行之后紧跟实际 SQL 语句（而非注释），视为普通注释前缀 SQL，不作拒答处理
    if any(not line.startswith("--") for line in lines[1:]):
        return None
    return match.group(1).strip() or "当前数据表缺少回答该问题所需的字段或指标"


def _extract_tables_used(
    sql: str,
    statement: Optional[exp.Expr],
    allowed_tables: Sequence[str],
) -> list[str]:
    """从终版 SQL AST 提取实际引用的物理白名单表名（排除 CTE 别名）。"""
    stmt = statement
    if stmt is None and sql:
        guard = check_read_query(sql)
        stmt = guard.statement
    if stmt is None:
        return []
    derived = {cte.alias_or_name.lower() for cte in stmt.find_all(exp.CTE) if cte.alias_or_name}
    derived |= {sq.alias.lower() for sq in stmt.find_all(exp.Subquery) if sq.alias}
    canonical = {str(t).lower(): str(t) for t in allowed_tables}
    used: list[str] = []
    seen: set[str] = set()
    for tbl in stmt.find_all(exp.Table):
        name_l = (tbl.name or "").lower()
        if not name_l or name_l in derived:
            continue
        real = canonical.get(name_l)
        if real and name_l not in seen:
            seen.add(name_l)
            used.append(real)
    return sorted(used)


class QueryEngine:
    """智能查询引擎：自然语言 -> SQL -> 结果"""

    def __init__(
        self,
        db_path: str = "data/query.db",
        table_name: str = "orders",
        enable_cache: bool = True,
        enable_log: bool = True,
        enable_profile: Optional[bool] = None,
        enable_sql_guard: Optional[bool] = None,
        enable_empty_probe: Optional[bool] = None,
        table_profile: Optional[dict] = None,
        glossary_text: Optional[str] = None,
        table_names: Optional[Sequence[str]] = None,
        table_profiles: Optional[Mapping[str, dict[str, Any]]] = None,
        relations: Optional[Sequence[Any]] = None,
        enable_fanout_guard: Optional[bool] = None,
        examples_text: Optional[str] = None,
        matched_examples: Optional[Sequence[dict]] = None,
        matched_glossary: Optional[Sequence[dict]] = None,
        enable_examples: Optional[bool] = None,
    ):
        self.loader = DataLoader(db_path)
        self.cleaner = DataCleaner()
        self.llm = LLMClient()
        if table_names is not None:
            deduped: list[str] = []
            seen: set[str] = set()
            for raw_t in table_names:
                t = self.loader.validate_table_name(raw_t)
                if t.lower() not in seen:
                    seen.add(t.lower())
                    deduped.append(t)
            if not deduped:
                raise ValueError("table_names 不能为空")
            self.table_names: tuple[str, ...] = tuple(deduped)
            self.table_name = self.table_names[0]
        else:
            self.table_names = (table_name,)
            self.table_name = table_name

        self.enable_profile = _resolve_bool_flag(enable_profile, "DQC_SCHEMA_PROFILE_ENABLED", True)
        self.enable_sql_guard = _resolve_bool_flag(enable_sql_guard, "DQC_SQLGLOT_GUARD_ENABLED", True)
        self.enable_empty_probe = _resolve_bool_flag(enable_empty_probe, "DQC_EMPTY_PROBE_ENABLED", True)
        self.enable_fanout_guard = _resolve_bool_flag(enable_fanout_guard, "DQC_FANOUT_GUARD_ENABLED", True)
        self.enable_examples = _resolve_bool_flag(enable_examples, "DQC_EXAMPLES_ENABLED", True)
        self._table_profile = table_profile
        self._table_profiles: dict[str, dict[str, Any]] = dict(table_profiles) if table_profiles else {}
        self._relations: Optional[list[Any]] = list(relations) if relations is not None else None
        cleaned_glossary = glossary_text.strip() if glossary_text else ""
        self._glossary_text: Optional[str] = cleaned_glossary or None
        cleaned_examples = examples_text.strip() if examples_text else ""
        self._examples_text: Optional[str] = (cleaned_examples or None) if self.enable_examples else None
        self._matched_examples: list[dict[str, Any]] = (
            [dict(item) for item in (matched_examples or ())]
            if self.enable_examples
            else []
        )
        self._matched_glossary: list[dict[str, Any]] = [
            dict(item) for item in (matched_glossary or ())
        ]

        # 查询缓存：相同问题不重复调用 API，省成本 + 提速
        # OrderedDict 实现 LRU：命中即移到队尾，超限淘汰队首
        self.enable_cache = enable_cache
        self._cache: OrderedDict = OrderedDict()

        # 查询日志：记录每次查询到 JSONL 文件，可追溯
        self.enable_log = enable_log
        self._log_dir = "logs"
        self._log_max_bytes = LOG_MAX_BYTES
        if enable_log:
            os.makedirs(self._log_dir, exist_ok=True)
            self._log_file = os.path.join(self._log_dir, "query_log.jsonl")
        else:
            self._log_file = None

    def ask(
        self,
        question: str,
        clean_result: bool = True,
        max_retries: int = 2,
        handle_missing: bool = False,
    ) -> dict:
        """
        自然语言查询（核心方法）

        完整流程:
        1. 获取表结构
        2. 调用 LLM 生成 SQL
        3. 安全校验
        4. 执行查询
        5. 可选：清洗结果
        6. 返回结果 + 元信息

        Args:
            question: 自然语言问题
            clean_result: 是否清洗查询结果
            max_retries: SQL 执行失败时的自动重试次数（容错设计），必须 >= 0
            handle_missing: 是否对结果做缺失值填充（接入 DataCleaner，默认关闭）

        Returns:
            {
                "question": "上个月销售额最高的品类",
                "sql": "SELECT category, ...",
                "data": DataFrame,
                "row_count": 5,
                "execution_time": 0.23,
                "valid": True,
                "error": None,
                "error_code": None,  # 失败时为 SQL_GENERATION_FAILED/SQL_REJECTED/EXECUTION_FAILED/EXECUTION_TIMEOUT
                "retries": 0,
                "from_cache": False,
            }
        """
        if max_retries < 0:
            raise ValueError(f"max_retries 不能为负数，当前为: {max_retries}")

        # 0. 缓存检查：相同问题（同一表集合、同口径配置）不重复调用 API
        # 缓存键必须包含表名：切换表后同问题的正确答案不同；单表且未配置 glossary 时保持历史键格式兼容
        table_scope_key = (
            self.table_name
            if len(self.table_names) == 1
            else "|".join(sorted(self.table_names))
        )
        cache_key = f"{table_scope_key}::{question.strip().lower()}"
        if self._glossary_text:
            g_hash = hashlib.sha1(self._glossary_text.encode("utf-8")).hexdigest()[:8]
            cache_key = f"{cache_key}::g={g_hash}"
        if self.enable_examples and self._examples_text:
            e_hash = hashlib.sha1(self._examples_text.encode("utf-8")).hexdigest()[:8]
            cache_key = f"{cache_key}::e={e_hash}"
        if self.enable_cache and cache_key in self._cache:
            self._cache.move_to_end(cache_key)
            cached = self._copy_result(self._cache[cache_key])
            cached["from_cache"] = True
            logger.info("[缓存] 命中缓存，跳过 API 调用")
            return cached

        stage_timings_ms: dict[str, float] = {
            "schema": 0.0,
            "llm": 0.0,
            "guard": 0.0,
            "execute": 0.0,
            "probe": 0.0,
        }
        trace: dict[str, Any] = {
            "matched_glossary": [dict(g) for g in self._matched_glossary],
            "matched_examples": (
                [dict(ex) for ex in self._matched_examples]
                if self.enable_examples
                else []
            ),
            "guard_events": [],
            "probe_events": [],
            "fanout_events": [],
            "stage_timings_ms": stage_timings_ms,
        }

        result: dict[str, Any] = {
            "question": question,
            "sql": "",
            "data": None,
            "row_count": 0,
            "execution_time": 0,
            "valid": False,
            "error": None,
            "error_code": None,
            "retries": 0,
            "from_cache": False,
            "probed": False,
            "tables_used": [],
            "fanout_warning": None,
            "trace": trace,
        }

        def _add_timing(stage: str, started: float) -> None:
            stage_timings_ms[stage] = round(
                stage_timings_ms[stage] + (time.perf_counter() - started) * 1000.0, 2
            )

        # 1. 获取表结构（OPT-01 / OPT-08：单表或带关系摘要的多表上下文；优先使用外部注入缓存）
        schema_started = time.perf_counter()
        table_columns: dict[str, list[str]] = {}
        for tbl in self.table_names:
            t_info = self.loader.get_table_info(tbl)
            cols = [c["name"] for c in t_info.get("columns", [])]
            if cols:
                table_columns[tbl] = cols

        profiles_map: dict[str, dict[str, Any]] = {}
        if len(self.table_names) == 1:
            single_prof = self._table_profile or self._table_profiles.get(self.table_name)
            if single_prof is not None:
                profiles_map[self.table_name] = single_prof
            schema_text = self.loader.get_schema_text(
                self.table_name,
                include_profile=self.enable_profile,
                profile=single_prof,
            )
        else:
            if self.enable_profile or self.enable_fanout_guard:
                for tbl in self.table_names:
                    prof = self._table_profiles.get(tbl)
                    if prof is None:
                        try:
                            prof = self.loader.profile_table(tbl)
                            self._table_profiles[tbl] = prof
                        except Exception:
                            prof = None
                    if prof is not None:
                        profiles_map[tbl] = prof
            if self._relations is None:
                self._relations = infer_table_relations(
                    self.loader, self.table_names, profiles=profiles_map or None
                )
            schema_text = self.loader.get_multi_table_schema_text(
                self.table_names,
                profiles=profiles_map if self.enable_profile else None,
                relations=self._relations,
                include_profile=self.enable_profile,
            )
        _add_timing("schema", schema_started)

        llm_optional_kwargs: dict[str, Any] = {}
        if self._glossary_text:
            llm_optional_kwargs["glossary_text"] = self._glossary_text
        if self.enable_examples and self._examples_text:
            llm_optional_kwargs["examples_text"] = self._examples_text

        # 2. 调用 LLM 生成 SQL
        llm_started = time.perf_counter()
        try:
            sql = self.llm.generate_sql(question, schema_text, **llm_optional_kwargs)
            result["sql"] = sql
        except Exception as e:
            _add_timing("llm", llm_started)
            result["error"] = f"SQL 生成失败: {e}"
            result["error_code"] = "SQL_GENERATION_FAILED"
            self._log_query(result)
            return result
        _add_timing("llm", llm_started)

        # 2b. OPT-04：不可回答协议拦截（不计入 SQL_REJECTED，不浪费重试）
        unanswerable_reason = _parse_unanswerable(sql)
        if unanswerable_reason is not None:
            result["error"] = f"当前数据表无法回答该问题: {unanswerable_reason}"
            result["error_code"] = "UNANSWERABLE_QUESTION"
            self._log_query(result)
            return result

        # 3. 安全校验（OPT-02：sqlglot AST 拦截；关闭时回退正则校验）
        guard_res: Optional[GuardResult] = None
        guard_started = time.perf_counter()
        if self.enable_sql_guard:
            guard_res = check_read_query(sql)
            _add_timing("guard", guard_started)
            if guard_res.is_security_violation:
                trace["guard_events"].append({
                    "stage": "initial_guard",
                    "action": "blocked",
                    "problems": list(guard_res.problems),
                })
                result["error"] = (
                    f"SQL 安全校验未通过（仅允许 SELECT 语句）\n"
                    f"LLM 生成的 SQL:\n{sql}\n\n"
                    f"校验详情: {'; '.join(guard_res.problems)}"
                )
                result["error_code"] = "SQL_REJECTED"
                self._log_query(result)
                return result
        else:
            is_valid_sql = self.llm.validate_sql(sql)
            _add_timing("guard", guard_started)
            if not is_valid_sql:
                trace["guard_events"].append({
                    "stage": "initial_regex_guard",
                    "action": "blocked",
                    "problems": ["正则只读校验未通过"],
                })
                result["error"] = (
                    f"SQL 安全校验未通过（仅允许 SELECT 语句）\n"
                    f"LLM 生成的 SQL:\n{sql}\n\n"
                    f"请尝试换一种方式提问，或检查 LLM 是否返回了非 SELECT 语句"
                )
                result["error_code"] = "SQL_REJECTED"
                self._log_query(result)
                return result

        result["valid"] = True

        # 4. 执行查询（带执行前表/列幻觉检查 + JOIN 扇出防护 + 自动重试 + 空结果探针 + 探针降级兜底）
        df = None
        failure_history: list = []
        empty_probed = False
        fanout_retried = False
        probe_fallback: Optional[dict[str, Any]] = None

        def _restore_probe_fallback(reason_msg: str) -> pd.DataFrame:
            """探针触发的修正超时或失败时，降级保留原始已执行成功的 df，不覆盖为报错。"""
            assert probe_fallback is not None
            logger.warning("空结果探针修正未生效（%s），降级返回原查询结果", reason_msg)
            result["sql"] = probe_fallback["sql"]
            result["execution_time"] = probe_fallback["execution_time"]
            result["retries"] = probe_fallback["retries"]
            result["valid"] = True
            result["error"] = None
            result["error_code"] = None
            result["probed"] = True
            return probe_fallback["df"]

        def _attempt_fix(current_sql: str, reason: str, attempt_idx: int) -> tuple[Optional[str], Optional[GuardResult], Optional[dict]]:
            """触发一次 LLM 修正并执行只读安全检查；返回 (new_sql, new_guard, error_result)。"""
            failure_history.append({"sql": current_sql, "error": reason})
            if attempt_idx >= max_retries:
                result["error"] = f"SQL 执行失败（已重试 {max_retries} 次）: {reason}（SQL: {current_sql}）"
                result["error_code"] = "EXECUTION_FAILED"
                return None, None, result

            logger.warning(
                "[重试 %s/%s] SQL 执行失败，正在自动修正... 错误: %s",
                attempt_idx + 1,
                max_retries,
                reason,
            )
            fix_llm_started = time.perf_counter()
            try:
                next_sql = self.llm.fix_sql(
                    question,
                    schema_text,
                    current_sql,
                    reason,
                    history=failure_history[:-1],
                    **llm_optional_kwargs,
                )
            except Exception as fix_err:
                _add_timing("llm", fix_llm_started)
                result["error"] = f"SQL 自动修正失败: {fix_err}"
                result["error_code"] = "SQL_GENERATION_FAILED"
                return None, None, result
            _add_timing("llm", fix_llm_started)

            fix_unans = _parse_unanswerable(next_sql)
            if fix_unans is not None:
                result["sql"] = next_sql
                result["valid"] = False
                result["error"] = f"当前数据表无法回答该问题: {fix_unans}"
                result["error_code"] = "UNANSWERABLE_QUESTION"
                return None, None, result

            result["sql"] = next_sql
            result["retries"] = attempt_idx + 1

            next_guard: Optional[GuardResult] = None
            retry_guard_started = time.perf_counter()
            if self.enable_sql_guard:
                next_guard = check_read_query(next_sql)
                _add_timing("guard", retry_guard_started)
                if next_guard.is_security_violation:
                    trace["guard_events"].append({
                        "stage": "retry_guard",
                        "action": "blocked",
                        "attempt": attempt_idx + 1,
                        "problems": list(next_guard.problems),
                    })
                    result["error"] = "修正后的 SQL 安全校验未通过"
                    result["error_code"] = "SQL_REJECTED"
                    return None, None, result
            else:
                retry_ok = self.llm.validate_sql(next_sql)
                _add_timing("guard", retry_guard_started)
                if not retry_ok:
                    trace["guard_events"].append({
                        "stage": "retry_regex_guard",
                        "action": "blocked",
                        "attempt": attempt_idx + 1,
                        "problems": ["正则只读校验未通过"],
                    })
                    result["error"] = "修正后的 SQL 安全校验未通过"
                    result["error_code"] = "SQL_REJECTED"
                    return None, None, result

            return next_sql, next_guard, None

        for attempt in range(max_retries + 1):
            # 4a. OPT-02：执行前 AST 解析 + 表/列拼写幻觉检查
            if self.enable_sql_guard:
                if guard_res is None:
                    g_started = time.perf_counter()
                    guard_res = check_read_query(sql)
                    _add_timing("guard", g_started)
                if not guard_res.valid:
                    trace["guard_events"].append({
                        "stage": "syntax_check",
                        "action": "retry",
                        "attempt": attempt,
                        "problems": list(guard_res.problems),
                    })
                    next_sql, next_guard, err_res = _attempt_fix(
                        sql, "; ".join(guard_res.problems), attempt
                    )
                    if err_res is not None:
                        if probe_fallback is not None:
                            df = _restore_probe_fallback(str(result.get("error") or ""))
                            break
                        self._log_query(err_res)
                        return err_res
                    sql, guard_res = next_sql, next_guard  # type: ignore[assignment]
                    continue

                stmt = guard_res.statement
                if stmt is not None:
                    sc_started = time.perf_counter()
                    schema_problems = check_schema_names(
                        stmt,
                        table_columns,
                        allowed_tables=self.table_names,
                    )
                    _add_timing("guard", sc_started)
                    if schema_problems:
                        trace["guard_events"].append({
                            "stage": "schema_check",
                            "action": "retry",
                            "attempt": attempt,
                            "problems": list(schema_problems),
                        })
                        next_sql, next_guard, err_res = _attempt_fix(
                            sql, "; ".join(schema_problems), attempt
                        )
                        if err_res is not None:
                            if probe_fallback is not None:
                                df = _restore_probe_fallback(str(result.get("error") or ""))
                                break
                            self._log_query(err_res)
                            return err_res
                        sql, guard_res = next_sql, next_guard  # type: ignore[assignment]
                        continue

                    # 4a-2. OPT-09：JOIN 扇出统计膨胀检测（最多自动提示修正 1 次；二次仍同或超限则非阻断告警放行）
                    if self.enable_fanout_guard and stmt.find(exp.Join) is not None:
                        fo_started = time.perf_counter()
                        fanout_warnings = check_join_fanout(
                            stmt,
                            relations=self._relations or (),
                            profiles=profiles_map or None,
                        )
                        _add_timing("guard", fo_started)
                        if fanout_warnings:
                            warning_msg = "; ".join(fanout_warnings)
                            if not fanout_retried and attempt < max_retries:
                                fanout_retried = True
                                prev_sql = sql
                                prev_guard = guard_res
                                prev_norm = normalize_sql_for_compare(sql)
                                next_sql, next_guard, err_res = _attempt_fix(
                                    sql, warning_msg, attempt
                                )
                                if err_res is not None:
                                    logger.warning("JOIN 扇出修正未生效，保留原 SQL 附带告警执行: %s", warning_msg)
                                    trace["fanout_events"].append({
                                        "warning": warning_msg,
                                        "outcome": "fallback_warning",
                                    })
                                    sql = prev_sql
                                    guard_res = prev_guard
                                    result["sql"] = prev_sql
                                    result["error"] = None
                                    result["error_code"] = None
                                    result["valid"] = True
                                    result["fanout_warning"] = warning_msg
                                elif normalize_sql_for_compare(next_sql or "") == prev_norm:
                                    logger.warning("模型二次输出等价 JOIN SQL，非阻断放行并附带告警")
                                    trace["fanout_events"].append({
                                        "warning": warning_msg,
                                        "outcome": "equivalent_sql",
                                    })
                                    sql = prev_sql
                                    guard_res = prev_guard
                                    result["sql"] = prev_sql
                                    result["fanout_warning"] = warning_msg
                                else:
                                    trace["fanout_events"].append({
                                        "warning": warning_msg,
                                        "outcome": "retried",
                                    })
                                    sql, guard_res = next_sql, next_guard  # type: ignore[assignment]
                                    continue
                            else:
                                trace["fanout_events"].append({
                                    "warning": warning_msg,
                                    "outcome": "warning_only",
                                })
                                result["fanout_warning"] = warning_msg

            # 4b. 执行 SQLite 查询
            start_time = time.time()
            exec_started = time.perf_counter()
            try:
                df = self.loader.execute_query(sql, allowed_tables=self.table_names)
                result["execution_time"] = round(time.time() - start_time, 3)
                _add_timing("execute", exec_started)
            except TimeoutError as e:
                result["execution_time"] = round(time.time() - start_time, 3)
                _add_timing("execute", exec_started)
                if probe_fallback is not None:
                    df = _restore_probe_fallback(str(e))
                    break
                result["error"] = str(e)
                result["error_code"] = "EXECUTION_TIMEOUT"
                self._log_query(result)
                return result
            except Exception as e:
                result["execution_time"] = round(time.time() - start_time, 3)
                _add_timing("execute", exec_started)
                next_sql, next_guard, err_res = _attempt_fix(sql, str(e), attempt)
                if err_res is not None:
                    if probe_fallback is not None:
                        df = _restore_probe_fallback(str(result.get("error") or ""))
                        break
                    self._log_query(err_res)
                    return err_res
                sql, guard_res = next_sql, next_guard  # type: ignore[assignment]
                continue

            # 4c. OPT-03：空结果过滤条件自动探针（在 DataCleaner 之前判定，最多触发 1 次）
            if (
                self.enable_empty_probe
                and not empty_probed
                and attempt < max_retries
                and df is not None
            ):
                probe_started = time.perf_counter()
                probe_stmt = guard_res.statement if guard_res is not None else None
                if probe_stmt is None:
                    probe_guard = check_read_query(sql)
                    probe_stmt = probe_guard.statement
                if should_probe_empty_result(probe_stmt, df):
                    predicates = extract_filter_predicates(probe_stmt)  # type: ignore[arg-type]
                    if len(self.table_names) == 1:
                        findings = probe_filters(self.loader, self.table_name, predicates)
                    else:
                        findings = probe_filters_multi(
                            self.loader, table_columns, probe_stmt, predicates  # type: ignore[arg-type]
                        )
                    feedback = format_probe_feedback(findings)
                    _add_timing("probe", probe_started)
                    if feedback:
                        probe_fallback = {
                            "sql": sql,
                            "df": df,
                            "execution_time": result["execution_time"],
                            "retries": result["retries"],
                        }
                        empty_probed = True
                        result["probed"] = True
                        next_sql, next_guard, err_res = _attempt_fix(sql, feedback, attempt)
                        if err_res is not None:
                            trace["probe_events"].append({
                                "triggered": True,
                                "findings_count": len(findings),
                                "feedback": feedback,
                                "outcome": "fallback_restored",
                            })
                            df = _restore_probe_fallback(str(result.get("error") or ""))
                            break
                        assert next_sql is not None
                        if normalize_sql_for_compare(next_sql) == normalize_sql_for_compare(sql):
                            # 模型在看到真实枚举后仍给出等价 SQL，尊重空结果并恢复原记录状态
                            trace["probe_events"].append({
                                "triggered": True,
                                "findings_count": len(findings),
                                "feedback": feedback,
                                "outcome": "equivalent_sql",
                            })
                            result["sql"] = sql
                            result["retries"] = probe_fallback["retries"]
                            probe_fallback = None
                            break
                        trace["probe_events"].append({
                            "triggered": True,
                            "findings_count": len(findings),
                            "feedback": feedback,
                            "outcome": "retried",
                        })
                        sql, guard_res = next_sql, next_guard
                        continue
                else:
                    _add_timing("probe", probe_started)

            probe_fallback = None
            break  # 执行成功且未触发探针，跳出重试循环

        # 5. 可选：清洗结果
        if clean_result and df is not None and len(df) > 0:
            if handle_missing:
                df = self.cleaner.handle_missing_values(df, strategy="auto")
            df = self.cleaner.standardize_formats(df)

        result["data"] = df
        result["row_count"] = len(df) if df is not None else 0
        final_stmt = guard_res.statement if guard_res is not None else None
        result["tables_used"] = _extract_tables_used(
            str(result.get("sql") or ""), final_stmt, self.table_names
        )

        # 6. 写入缓存（DataFrame 一并复制，避免缓存与调用方共享可变对象）
        if self.enable_cache:
            self._cache[cache_key] = self._copy_result(result)
            self._cache.move_to_end(cache_key)
            while len(self._cache) > CACHE_MAX_ENTRIES:
                self._cache.popitem(last=False)

        # 7. 记录日志
        self._log_query(result)

        return result

    @staticmethod
    def _copy_result(result: dict) -> dict:
        """复制结果字典，DataFrame 与 trace 深拷贝，缓存与返回结果互不共享可变对象"""
        copied = dict(result)
        data = copied.get("data")
        copied["data"] = data.copy() if data is not None else None
        if "trace" in copied and copied["trace"] is not None:
            copied["trace"] = copy.deepcopy(copied["trace"])
        return copied

    def print_result(self, result: dict, max_rows: int = 20):
        """格式化打印查询结果（控制台友好，仅 CLI 使用）"""
        print("\n" + "=" * 60)
        print(f"问题: {result['question']}")
        print(f"SQL: {result['sql']}")
        print("-" * 60)

        if result["error"]:
            print(f"错误: {result['error']}")
            print("=" * 60)
            return

        if result["data"] is not None and len(result["data"]) > 0:
            df = result["data"]
            if len(df) > max_rows:
                print(f"结果（前 {max_rows} 行，共 {len(df)} 行）:")
                print(tabulate(df.head(max_rows), headers="keys", tablefmt="grid", showindex=False))
            else:
                print(f"结果（{len(df)} 行）:")
                print(tabulate(df, headers="keys", tablefmt="grid", showindex=False))
            print(f"\n执行时间: {result['execution_time']}s")
        else:
            print("查询结果为空")
            print(f"执行时间: {result['execution_time']}s")

        print("=" * 60)

    def load_data(self, filepath: str, table_name: Optional[str] = None) -> dict:
        """加载数据文件"""
        if table_name:
            self.table_name = table_name

        if filepath.endswith(".csv"):
            info = self.loader.load_csv(filepath, self.table_name)
        elif filepath.endswith((".xlsx", ".xls")):
            info = self.loader.load_excel(filepath, self.table_name)
        else:
            raise ValueError("仅支持 CSV 和 Excel 文件")

        # 数据已更换（同表覆盖或切表），旧缓存与画像缓存全部作废，防止命中过期结果
        self.clear_cache()
        self._table_profile = None
        self._table_profiles.clear()
        self._relations = None
        if len(self.table_names) == 1 or self.table_name not in self.table_names:
            self.table_names = (self.table_name,)

        logger.info("数据加载成功: %s", filepath)
        logger.info("表名: %s", info["table_name"])
        logger.info("行数: %s", info["row_count"])
        logger.info("列: %s", [c["name"] for c in info["columns"]])
        return info

    def show_schema(self) -> str:
        """返回当前表结构文本（展示由调用方决定）"""
        if len(self.table_names) > 1:
            return self.loader.get_multi_table_schema_text(
                self.table_names,
                profiles=self._table_profiles or None,
                relations=self._relations,
                include_profile=self.enable_profile,
            )
        return self.loader.get_schema_text(self.table_name)

    def quality_check(self) -> dict:
        """对全表执行数据质量检查"""
        # 复用 DataLoader 的统一表名白名单校验，不绕过核心库防护
        table_name = self.loader.validate_table_name(self.table_name)
        df = self.loader.execute_query(
            f'SELECT * FROM "{table_name}" LIMIT 10000', allowed_tables=(table_name,)
        )
        self.cleaner.print_quality_report(df)
        return self.cleaner.quality_report(df)

    def _rotate_log_if_needed(self):
        """JSONL 日志简单大小轮转：超过上限时更名为 *.1（旧轮转文件被覆盖）"""
        if not self._log_file or not os.path.exists(self._log_file):
            return
        if os.path.getsize(self._log_file) < self._log_max_bytes:
            return
        rotated = self._log_file + ".1"
        if os.path.exists(rotated):
            os.remove(rotated)
        os.replace(self._log_file, rotated)

    def _log_query(self, result: dict):
        """将查询记录写入 JSONL 日志文件，可追溯"""
        if not self.enable_log or not self._log_file:
            return

        log_entry = {
            "timestamp": datetime.now().isoformat(),
            "question": result["question"],
            "sql": result["sql"],
            "valid": result["valid"],
            "row_count": result["row_count"],
            "execution_time": result["execution_time"],
            "retries": result.get("retries", 0),
            "error": result["error"],
            "error_code": result.get("error_code"),
        }

        try:
            self._rotate_log_if_needed()
            with open(self._log_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
        except Exception:
            pass  # 日志写入失败不影响主流程

    def clear_cache(self):
        """清空查询缓存"""
        self._cache.clear()
        logger.info("缓存已清空")

    def cache_stats(self) -> dict:
        """返回缓存统计信息"""
        return {
            "cache_size": len(self._cache),
            "cached_questions": list(self._cache.keys()),
        }

    def close(self):
        """关闭连接"""
        self.loader.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
