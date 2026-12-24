"""Phase 6 (OPT-16): 可追溯分析报告引擎。

提供多步骤分析拆解、顺序执行取证、确定性数字证据核验、报告综合、
Markdown 导出与本地 SQLite 持久化。不依赖向量库、Redis 或重型 Agent 框架。
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import secrets
import sqlite3
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd

from .visualizer import Visualizer

logger = logging.getLogger(__name__)

_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
_SCHEMA_COL_RE = re.compile(r"^\s*-\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(", re.MULTILINE)
_ISO_DATE_RE = re.compile(
    r"(?<!\d)\d{4}[-/]\d{1,2}(?:[-/]\d{1,2}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?)?(?!\d)"
)
_CN_DATE_RE = re.compile(
    r"(?<!\d)(?:19|20)\d{2}\s*年(?:\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*[日号])?)?"
    r"(?:\s*[-~～至到]\s*(?:(?:19|20)\d{2}\s*年\s*)?\d{1,2}\s*月(?:\s*\d{1,2}\s*[日号])?)?"
)
_QUARTER_RE = re.compile(r"(?<![A-Za-z0-9])Q[1-4](?![A-Za-z0-9])", re.IGNORECASE)
_CITATION_ID_RE = re.compile(r"\b(?:art|sec|rpt|wdg)_\d+\b", re.IGNORECASE)
_NUMBER_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])([-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?:\s*(%|％|万|亿))?(?![A-Za-z0-9_])"
)
_LIST_PREFIX_RE = re.compile(r"(?m)^\s*\d+[.、)]\s+")
_NUMERIC_STR_RE = re.compile(r"^[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?[%％]?$")

_TIME_COL_HINTS = ("date", "time", "month", "year", "day", "week", "quarter", "dt")
_DIM_COL_HINTS = ("category", "region", "city", "channel", "status", "type", "segment", "product", "brand")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(6)}"


def _connect(db_path: str) -> sqlite3.Connection:
    if db_path != ":memory:":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _to_json_scalar(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, (bytes, bytearray)):
        return bytes(val).decode("utf-8", errors="replace")
    if isinstance(val, (pd.Timestamp, datetime, date)):
        return val.isoformat()
    if isinstance(val, Decimal):
        fval = float(val)
        return None if (math.isnan(fval) or math.isinf(fval)) else fval
    if isinstance(val, bool):
        return val
    if isinstance(val, float):
        return None if (math.isnan(val) or math.isinf(val)) else val
    try:
        if pd.isna(val):
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(val, "item"):
        item = val.item()
        if isinstance(item, float) and (math.isnan(item) or math.isinf(item)):
            return None
        return item
    return val


def _extract_json_payload(raw_text: str) -> Any:
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("LLM 返回为空")
    match = _CODE_FENCE_RE.search(text)
    if match:
        text = match.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        for opener, closer in (("[", "]"), ("{", "}")):
            start = text.find(opener)
            end = text.rfind(closer)
            if start != -1 and end > start:
                return json.loads(text[start : end + 1])
        raise


def _resolve_int_env(name: str, default: int, minimum: int) -> int:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        parsed = int(raw)
    except ValueError:
        return default
    return max(minimum, parsed)


def _call_chat_completion(
    llm_client: Any,
    messages: list[dict[str, str]],
    temperature: float = 0.1,
    max_tokens: int = 1200,
) -> str:
    """兼容 OpenAI SDK client 与项目内 LLMClient 包装对象，并显式识别长度截断。"""
    model = getattr(llm_client, "model", None) or "deepseek-chat"
    if hasattr(llm_client, "chat") and hasattr(llm_client.chat, "completions"):
        target = llm_client
    elif hasattr(llm_client, "client") and hasattr(llm_client.client, "chat"):
        target = llm_client.client
    else:
        raise TypeError("llm_client 不支持 chat.completions.create 接口")
    response = target.chat.completions.create(
        model=model,
        messages=messages,
        temperature=temperature,
        max_tokens=max_tokens,
    )
    choice = response.choices[0]
    content = (choice.message.content or "").strip()
    if not content and getattr(choice, "finish_reason", None) == "length":
        raise ValueError("LLM 输出达到 max_tokens 上限被截断（推理 token 耗尽配额）")
    return content


@dataclass
class ReportArtifact:
    """单个子问题的查询证据工件。"""

    artifact_id: str
    sub_question: str
    sql: str = ""
    columns: list[str] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    chart_hint: str = "table"
    execution_time: float = 0.0
    tables_used: list[str] = field(default_factory=list)
    error: str | None = None
    trace: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "sub_question": self.sub_question,
            "sql": self.sql,
            "columns": list(self.columns),
            "rows": [dict(r) for r in self.rows],
            "row_count": self.row_count,
            "truncated": self.truncated,
            "chart_hint": self.chart_hint,
            "execution_time": self.execution_time,
            "tables_used": list(self.tables_used),
            "error": self.error,
            "trace": dict(self.trace),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReportArtifact:
        return cls(
            artifact_id=str(data.get("artifact_id", "")),
            sub_question=str(data.get("sub_question", "")),
            sql=str(data.get("sql", "")),
            columns=[str(c) for c in data.get("columns", [])],
            rows=[dict(r) for r in data.get("rows", [])],
            row_count=int(data.get("row_count", 0)),
            truncated=bool(data.get("truncated", False)),
            chart_hint=str(data.get("chart_hint", "table")),
            execution_time=float(data.get("execution_time", 0.0)),
            tables_used=[str(t) for t in data.get("tables_used", [])],
            error=None if data.get("error") is None else str(data.get("error")),
            trace=dict(data.get("trace", {})),
        )


@dataclass
class ReportSection:
    """报告章节，绑定可追溯的证据工件 ID 列表。"""

    section_id: str
    heading: str
    summary: str
    artifact_ids: list[str] = field(default_factory=list)
    key_metrics: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "section_id": self.section_id,
            "heading": self.heading,
            "summary": self.summary,
            "artifact_ids": list(self.artifact_ids),
            "key_metrics": [dict(m) for m in self.key_metrics],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReportSection:
        return cls(
            section_id=str(data.get("section_id", "")),
            heading=str(data.get("heading", "")),
            summary=str(data.get("summary", "")),
            artifact_ids=[str(a) for a in data.get("artifact_ids", [])],
            key_metrics=[dict(m) for m in data.get("key_metrics", [])],
        )


@dataclass
class EvidenceCheckResult:
    """报告数字声明与绑定证据的一致性核验结果。"""

    verified: bool = True
    total_claims: int = 0
    verified_claims: int = 0
    unverified_numbers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "verified": self.verified,
            "total_claims": self.total_claims,
            "verified_claims": self.verified_claims,
            "unverified_numbers": list(self.unverified_numbers),
            "warnings": list(self.warnings),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EvidenceCheckResult:
        return cls(
            verified=bool(data.get("verified", True)),
            total_claims=int(data.get("total_claims", 0)),
            verified_claims=int(data.get("verified_claims", 0)),
            unverified_numbers=[str(n) for n in data.get("unverified_numbers", [])],
            warnings=[str(w) for w in data.get("warnings", [])],
        )


@dataclass
class ReportDocument:
    """完整的可追溯分析报告文档。"""

    report_id: str
    revision: int = 1
    title: str = ""
    question: str = ""
    dataset_ids: list[str] = field(default_factory=list)
    created_at: str = ""
    sections: list[ReportSection] = field(default_factory=list)
    artifacts: list[ReportArtifact] = field(default_factory=list)
    evidence_check: EvidenceCheckResult = field(default_factory=EvidenceCheckResult)
    generation_mode: str = "fallback"
    fallback_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_id": self.report_id,
            "revision": self.revision,
            "title": self.title,
            "question": self.question,
            "dataset_ids": list(self.dataset_ids),
            "created_at": self.created_at,
            "sections": [s.to_dict() for s in self.sections],
            "artifacts": [a.to_dict() for a in self.artifacts],
            "evidence_check": self.evidence_check.to_dict(),
            "generation_mode": self.generation_mode,
            "fallback_reason": self.fallback_reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReportDocument:
        raw_mode = str(data.get("generation_mode") or "fallback")
        generation_mode = raw_mode if raw_mode in ("llm", "fallback") else "fallback"
        raw_reason = data.get("fallback_reason")
        return cls(
            report_id=str(data.get("report_id", "")),
            revision=int(data.get("revision", 1)),
            title=str(data.get("title", "")),
            question=str(data.get("question", "")),
            dataset_ids=[str(d) for d in data.get("dataset_ids", [])],
            created_at=str(data.get("created_at", "")),
            sections=[ReportSection.from_dict(s) for s in data.get("sections", [])],
            artifacts=[ReportArtifact.from_dict(a) for a in data.get("artifacts", [])],
            evidence_check=EvidenceCheckResult.from_dict(data.get("evidence_check", {})),
            generation_mode=generation_mode,
            fallback_reason=None if raw_reason is None else str(raw_reason),
        )


def _fallback_decompose(question: str, schema_text: str, cap: int) -> list[str]:
    clean_q = (question or "").strip()
    if not clean_q:
        return []

    parts = [p.strip() for p in re.split(r"[；;？?\n]+", clean_q) if p.strip()]
    if len(parts) >= 2:
        deduped = list(dict.fromkeys(parts))
        return deduped[:cap]

    cols = _SCHEMA_COL_RE.findall(schema_text or "")
    dim_col = next(
        (c for c in cols if any(h in c.lower() for h in _DIM_COL_HINTS)),
        None,
    )
    time_col = next(
        (c for c in cols if any(h in c.lower() for h in _TIME_COL_HINTS)),
        None,
    )

    steps = [clean_q]
    if cap >= 2:
        steps.append(f"针对「{clean_q}」，统计整体记录数与核心数值汇总指标")
    if cap >= 3:
        if dim_col:
            steps.append(f"针对「{clean_q}」，按 {dim_col} 维度分组对比核心指标")
        elif time_col:
            steps.append(f"针对「{clean_q}」，按 {time_col} 观察变化趋势")
        else:
            steps.append(f"针对「{clean_q}」，查看核心指标排名前列的明细记录")
    if cap >= 4:
        if time_col and dim_col:
            steps.append(f"针对「{clean_q}」，按 {time_col} 观察变化趋势")
        else:
            steps.append(f"针对「{clean_q}」，识别数值最高或异常波动的记录")
    if cap >= 5:
        steps.append(f"针对「{clean_q}」，补充关键分布特征与明细样本")

    return list(dict.fromkeys(steps))[:cap]


def plan_report_subquestions_with_meta(
    question: str,
    schema_text: str,
    llm_client: Any = None,
    max_steps: int = 4,
) -> tuple[list[str], str, str | None]:
    """将复杂分析问题拆解为 1~5 个子问题，并显式返回规划模式与回退原因。"""
    cap = max(1, min(5, int(max_steps)))
    clean_q = (question or "").strip()
    if not clean_q:
        raise ValueError("分析问题不能为空")

    fallback_reason: str | None = None
    if llm_client is not None:
        system_prompt = (
            "你是数据分析规划助手。根据用户问题和数据库表结构，"
            f"将问题拆解为 1 到 {cap} 个互不重复、可通过单条只读 SQL 回答的子问题。"
            "请简短直接输出 JSON 字符串数组，不要进行长篇推理、不要输出额外说明或 Markdown。"
        )
        user_prompt = f"分析问题：{clean_q}\n\n表结构：\n{schema_text}"
        try:
            raw = _call_chat_completion(
                llm_client,
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.1,
                max_tokens=_resolve_int_env("DQC_REPORT_PLAN_MAX_TOKENS", 2400, 256),
            )
            payload = _extract_json_payload(raw)
            if isinstance(payload, list):
                cleaned = [
                    str(item).strip()
                    for item in payload
                    if isinstance(item, (str, int, float)) and str(item).strip()
                ]
                deduped = list(dict.fromkeys(cleaned))[:cap]
                if deduped:
                    return deduped, "llm", None
            fallback_reason = "LLM 规划输出未包含有效子问题列表"
        except Exception as exc:  # noqa: BLE001 - LLM 失败时安全回退到确定性拆解
            logger.warning("报告子问题 LLM 规划失败，回退到确定性拆解: %s", exc)
            fallback_reason = str(exc)[:200] or exc.__class__.__name__
    else:
        fallback_reason = "未配置 LLM 客户端"

    return _fallback_decompose(clean_q, schema_text, cap), "fallback", fallback_reason


def plan_report_subquestions(
    question: str,
    schema_text: str,
    llm_client: Any = None,
    max_steps: int = 4,
) -> list[str]:
    """将复杂分析问题拆解为 1~5 个可独立取证的子问题（兼容旧签名）。"""
    steps, _, _ = plan_report_subquestions_with_meta(
        question, schema_text, llm_client=llm_client, max_steps=max_steps
    )
    return steps


def _resolve_report_max_workers(explicit: int | None) -> int:
    if explicit is not None:
        return max(1, min(5, int(explicit)))
    raw = os.getenv("DQC_REPORT_MAX_WORKERS", "3")
    try:
        parsed = int(raw)
    except ValueError:
        parsed = 3
    return max(1, min(5, parsed))


def _execute_single_step(
    idx: int,
    raw_q: str,
    engine_factory: Callable[[], Any],
    max_rows: int,
) -> ReportArtifact:
    sub_q = str(raw_q).strip()
    artifact_id = f"art_{idx}"
    try:
        engine = engine_factory()
        if hasattr(engine, "__enter__") and hasattr(engine, "__exit__"):
            with engine as active_engine:
                res = active_engine.ask(sub_q)
        else:
            try:
                res = engine.ask(sub_q)
            finally:
                if hasattr(engine, "close"):
                    engine.close()

        data = res.get("data")
        sql_text = str(res.get("sql") or "")
        exec_time = float(res.get("execution_time") or 0.0)
        tables_used = [str(t) for t in (res.get("tables_used") or [])]
        error = None if res.get("error") is None else str(res.get("error"))
        reported_row_count = int(res.get("row_count") or 0)

        if isinstance(data, pd.DataFrame):
            columns = [str(c) for c in data.columns]
            truncated = bool(len(data) > max_rows or res.get("truncated", False))
            clipped = data.head(max_rows)
            rows = [
                {str(c): _to_json_scalar(v) for c, v in rec.items()}
                for rec in clipped.to_dict(orient="records")
            ]
            row_count = max(reported_row_count, len(data))
            chart_hint = Visualizer.detect_chart_type(clipped)
        else:
            columns = []
            rows = []
            row_count = reported_row_count
            truncated = bool(res.get("truncated", False))
            chart_hint = "table"

        trace = {
            "valid": bool(res.get("valid", error is None)),
            "error_code": res.get("error_code"),
            "retries": int(res.get("retries", 0) or 0),
            "from_cache": bool(res.get("from_cache", False)),
            "probed": bool(res.get("probed", False)),
            "fanout_warning": res.get("fanout_warning"),
        }
        return ReportArtifact(
            artifact_id=artifact_id,
            sub_question=sub_q,
            sql=sql_text,
            columns=columns,
            rows=rows,
            row_count=row_count,
            truncated=truncated,
            chart_hint=chart_hint,
            execution_time=exec_time,
            tables_used=tables_used,
            error=error,
            trace=trace,
        )
    except Exception as exc:  # noqa: BLE001 - 单步失败需隔离以保障部分报告完成
        logger.warning("报告步骤 %s 执行失败: %s", artifact_id, exc)
        return ReportArtifact(
            artifact_id=artifact_id,
            sub_question=sub_q,
            error=str(exc),
            trace={"valid": False, "error_code": "STEP_EXCEPTION"},
        )


def execute_report_plan(
    sub_questions: Sequence[str],
    engine_factory: Callable[[], Any],
    max_rows: int = 100,
    max_workers: int | None = None,
) -> list[ReportArtifact]:
    """执行子问题计划并按 art_1..art_N 严格保序收集工件（支持有界并发与单步故障隔离）。"""
    if max_rows < 1:
        raise ValueError(f"max_rows 必须为正整数，当前为: {max_rows}")

    steps = list(sub_questions)
    if not steps:
        return []

    workers = _resolve_report_max_workers(max_workers)
    if workers <= 1 or len(steps) <= 1:
        return [
            _execute_single_step(idx, raw_q, engine_factory, max_rows)
            for idx, raw_q in enumerate(steps, start=1)
        ]

    with ThreadPoolExecutor(max_workers=min(workers, len(steps))) as executor:
        futures = [
            executor.submit(_execute_single_step, idx, raw_q, engine_factory, max_rows)
            for idx, raw_q in enumerate(steps, start=1)
        ]
        return [future.result() for future in futures]


def _parse_numeric_value(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float, Decimal)):
        fval = float(val)
        return None if (math.isnan(fval) or math.isinf(fval)) else fval
    if isinstance(val, str):
        text = val.strip()
        if not text or not _NUMERIC_STR_RE.fullmatch(text):
            return None
        is_pct = text.endswith(("%", "％"))
        raw = text[:-1] if is_pct else text
        try:
            fval = float(raw.replace(",", ""))
            return None if (math.isnan(fval) or math.isinf(fval)) else fval
        except ValueError:
            return None
    return None


def _collect_artifact_numbers(artifacts: Sequence[ReportArtifact]) -> list[float]:
    numbers: list[float] = []
    for art in artifacts:
        numbers.append(float(art.row_count))
        numbers.append(float(len(art.rows)))
        for row in art.rows:
            for val in row.values():
                num = _parse_numeric_value(val)
                if num is not None:
                    numbers.append(num)
    return numbers


def _extract_numeric_claims(summary: str) -> list[tuple[str, float, str]]:
    """从章节摘要提取需要核验的数字声明 (原始词元, 数值, 归一化单位)。"""
    cleaned = _CITATION_ID_RE.sub(" ", summary or "")
    cleaned = _ISO_DATE_RE.sub(" ", cleaned)
    cleaned = _CN_DATE_RE.sub(" ", cleaned)
    cleaned = _QUARTER_RE.sub(" ", cleaned)
    cleaned = _LIST_PREFIX_RE.sub("", cleaned)

    claims: list[tuple[str, float, str]] = []
    for match in _NUMBER_TOKEN_RE.finditer(cleaned):
        raw_num = match.group(1)
        raw_unit = match.group(2) or ""
        unit = "%" if raw_unit == "％" else raw_unit
        token = f"{raw_num}{raw_unit}"
        has_decimal = "." in raw_num
        has_comma = "," in raw_num
        try:
            val = float(raw_num.replace(",", ""))
        except ValueError:
            continue
        if math.isnan(val) or math.isinf(val):
            continue

        # 跳过平凡小整数、年份区间（仅限无单位、非小数、非千分位）
        if not unit and not has_decimal and not has_comma:
            if abs(val) < 10:
                continue
            if val.is_integer() and 1900 <= val <= 2100:
                continue

        claims.append((token, val, unit))
    return claims


def _matches_candidate(claim_val: float, unit: str, candidates: Sequence[float]) -> bool:
    min_scaled_for_decimals = (10.0, 1.0, 0.1)
    for cand in candidates:
        if unit == "万":
            targets = (cand / 10_000.0,)
        elif unit == "亿":
            targets = (cand / 100_000_000.0,)
        elif unit == "%":
            targets = (cand, cand * 100.0)
        else:
            targets = (cand,)
        for target in targets:
            if unit in ("万", "亿") and claim_val == 0.0:
                if abs(target) <= 1e-9:
                    return True
                continue
            tol = max(1e-4, 1e-4 * abs(target))
            if abs(claim_val - target) <= tol:
                return True
            for decimals in (0, 1, 2):
                if unit in ("万", "亿") and abs(target) < min_scaled_for_decimals[decimals]:
                    continue
                if abs(claim_val - round(target, decimals)) <= 1e-6:
                    return True
    return False


def verify_report_evidence(document: ReportDocument) -> EvidenceCheckResult:
    """确定性核验报告章节摘要中的数字声明是否存在于绑定工件数据中。"""
    artifact_map = {art.artifact_id: art for art in document.artifacts}
    total_claims = 0
    verified_claims = 0
    unverified_numbers: list[str] = []
    seen_unverified: set[str] = set()
    warnings: list[str] = []

    for section in document.sections:
        bound_artifacts: list[ReportArtifact] = []
        for aid in section.artifact_ids:
            art = artifact_map.get(aid)
            if art is None:
                warnings.append(f"章节「{section.heading}」引用了不存在的工件 ID: {aid}")
            else:
                bound_artifacts.append(art)

        candidates = _collect_artifact_numbers(bound_artifacts)
        claims = _extract_numeric_claims(section.summary)
        for token, val, unit in claims:
            total_claims += 1
            if bound_artifacts and _matches_candidate(val, unit, candidates):
                verified_claims += 1
            else:
                if token not in seen_unverified:
                    seen_unverified.add(token)
                    unverified_numbers.append(token)
                if not bound_artifacts:
                    warnings.append(
                        f"章节「{section.heading}」中的数字 {token} 缺少绑定证据工件"
                    )
                else:
                    refs = ", ".join(a.artifact_id for a in bound_artifacts)
                    warnings.append(
                        f"章节「{section.heading}」中的数字 {token} 未在工件 [{refs}] 中找到匹配依据"
                    )

    return EvidenceCheckResult(
        verified=len(unverified_numbers) == 0,
        total_claims=total_claims,
        verified_claims=verified_claims,
        unverified_numbers=unverified_numbers,
        warnings=warnings,
    )


def _format_num_for_summary(val: Any) -> str:
    if isinstance(val, bool) or val is None:
        return str(val)
    if isinstance(val, int):
        return f"{val:,}"
    if isinstance(val, float):
        if val.is_integer():
            return f"{int(val):,}"
        return f"{val:,.2f}"
    return str(val)


def _build_deterministic_sections(artifacts: Sequence[ReportArtifact]) -> list[ReportSection]:
    if not artifacts:
        return [
            ReportSection(
                section_id="sec_1",
                heading="执行概览",
                summary="本次分析未生成任何查询工件。",
                artifact_ids=[],
                key_metrics=[],
            )
        ]

    sections: list[ReportSection] = []
    for idx, art in enumerate(artifacts, start=1):
        sec_id = f"sec_{idx}"
        heading = art.sub_question or f"分析步骤 {idx}"
        if art.error:
            sections.append(
                ReportSection(
                    section_id=sec_id,
                    heading=heading,
                    summary=f"该步骤执行失败：{art.error} [{art.artifact_id}]。",
                    artifact_ids=[art.artifact_id],
                    key_metrics=[],
                )
            )
            continue

        key_metrics: list[dict[str, Any]] = []
        if art.rows:
            first_row = art.rows[0]
            parts: list[str] = []
            for col, val in list(first_row.items())[:4]:
                if _parse_numeric_value(val) is not None:
                    formatted = _format_num_for_summary(val)
                    parts.append(f"{col}={formatted}")
                    key_metrics.append({"label": col, "value": val, "artifact_id": art.artifact_id})
                elif val is not None:
                    parts.append(f"{col}={val}")
            detail = "，".join(parts)
            summary = (
                f"查询共返回 {art.row_count} 行结果"
                f"（展示前 {len(art.rows)} 行）"
                f"{('，首行核心结果：' + detail) if detail else ''}"
                f" [{art.artifact_id}]。"
            )
        else:
            summary = f"查询执行成功，但返回 0 行结果 [{art.artifact_id}]。"

        sections.append(
            ReportSection(
                section_id=sec_id,
                heading=heading,
                summary=summary,
                artifact_ids=[art.artifact_id],
                key_metrics=key_metrics,
            )
        )
    return sections


def synthesize_report(
    question: str,
    dataset_ids: Sequence[str],
    artifacts: Sequence[ReportArtifact],
    llm_client: Any = None,
    title: str | None = None,
) -> ReportDocument:
    """将执行收集的证据工件综合为结构化报告，并执行确定性证据核验。"""
    resolved_title = (title or question or "分析报告").strip()[:120]
    artifact_list = list(artifacts)
    valid_ids = {a.artifact_id for a in artifact_list}
    sections: list[ReportSection] | None = None
    generation_mode = "fallback"
    fallback_reason: str | None = None

    if llm_client is not None and artifact_list:
        compact_artifacts = [
            {
                "artifact_id": a.artifact_id,
                "sub_question": a.sub_question,
                "sql": a.sql,
                "row_count": a.row_count,
                "truncated": a.truncated,
                "columns": a.columns,
                "sample_rows": a.rows[:10],
                "error": a.error,
            }
            for a in artifact_list
        ]
        system_prompt = (
            "你是严谨的数据分析报告撰写助手。必须严格基于提供的查询工件结果撰写报告："
            "1. 每个章节必须通过 artifact_ids 绑定证据工件，并在 summary 中用 [art_N] 标注引用；"
            "2. 严禁编造或推算工件中不存在的任何数字；"
            "3. 请简洁直接返回合法 JSON 对象，不要长篇推理或输出 Markdown："
            '{"title": "...", "sections": [{"heading": "...", "summary": "...", '
            '"artifact_ids": ["art_1"], "key_metrics": [{"label": "...", "value": 123}]}]}'
        )
        user_prompt = (
            f"核心问题：{question}\n\n"
            f"证据工件 JSON：\n{json.dumps(compact_artifacts, ensure_ascii=False)}"
        )
        try:
            raw = _call_chat_completion(
                llm_client,
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.1,
                max_tokens=_resolve_int_env("DQC_REPORT_SYNTH_MAX_TOKENS", 4096, 512),
            )
            payload = _extract_json_payload(raw)
            if isinstance(payload, dict) and isinstance(payload.get("sections"), list):
                parsed_sections: list[ReportSection] = []
                for idx, item in enumerate(payload["sections"], start=1):
                    if not isinstance(item, dict):
                        continue
                    heading = str(item.get("heading") or f"章节 {idx}").strip()
                    summary = str(item.get("summary") or "").strip()
                    raw_ids = item.get("artifact_ids") or []
                    art_ids = [str(aid) for aid in raw_ids if str(aid) in valid_ids]
                    metrics = item.get("key_metrics") if isinstance(item.get("key_metrics"), list) else []
                    parsed_sections.append(
                        ReportSection(
                            section_id=str(item.get("section_id") or f"sec_{idx}"),
                            heading=heading,
                            summary=summary,
                            artifact_ids=art_ids,
                            key_metrics=[m for m in metrics if isinstance(m, dict)],
                        )
                    )
                if parsed_sections:
                    sections = parsed_sections
                    generation_mode = "llm"
                    if title is None and payload.get("title"):
                        resolved_title = str(payload["title"]).strip()[:120]
            if sections is None:
                fallback_reason = "LLM 综合输出未包含有效章节结构"
        except Exception as exc:  # noqa: BLE001 - LLM 失败时安全回退到确定性综合
            logger.warning("报告 LLM 综合失败，回退到确定性综合: %s", exc)
            sections = None
            fallback_reason = str(exc)[:200] or exc.__class__.__name__
    elif llm_client is None:
        fallback_reason = "未配置 LLM 客户端"
    else:
        fallback_reason = "无可用查询证据工件"

    if sections is None:
        sections = _build_deterministic_sections(artifact_list)

    document = ReportDocument(
        report_id=_new_id("rpt"),
        revision=1,
        title=resolved_title,
        question=(question or "").strip(),
        dataset_ids=[str(d) for d in dataset_ids],
        created_at=_now_iso(),
        sections=sections,
        artifacts=artifact_list,
        generation_mode=generation_mode,
        fallback_reason=None if generation_mode == "llm" else fallback_reason,
    )
    document.evidence_check = verify_report_evidence(document)
    return document


def _md_cell(val: Any) -> str:
    if val is None:
        return ""
    return str(val).replace("|", "\\|").replace("\n", " ")


def _render_artifact_md(art: ReportArtifact, preview_limit: int = 20) -> list[str]:
    lines = [f"### 证据工件 `{art.artifact_id}`：{art.sub_question}"]
    if art.error:
        lines.append(f"\n> 执行错误：{art.error}")
        if art.sql:
            lines.extend(["", "```sql", art.sql, "```"])
        return lines

    if art.sql:
        lines.extend(["", "```sql", art.sql, "```"])

    if art.columns and art.rows:
        preview = art.rows[:preview_limit]
        header = "| " + " | ".join(_md_cell(c) for c in art.columns) + " |"
        sep = "| " + " | ".join("---" for _ in art.columns) + " |"
        lines.extend(["", header, sep])
        for row in preview:
            lines.append("| " + " | ".join(_md_cell(row.get(c)) for c in art.columns) + " |")
        note = f"\n共 {art.row_count} 行"
        if art.truncated or len(art.rows) > preview_limit:
            note += f"（当前展示前 {len(preview)} 行）"
        lines.append(note + f"，图表建议：`{art.chart_hint}`，耗时：{art.execution_time:.3f}s。")
    else:
        lines.append(f"\n查询返回 0 行（耗时：{art.execution_time:.3f}s）。")
    return lines


def render_report_markdown(document: ReportDocument) -> str:
    """将结构化报告渲染为可导出的 Markdown 文档。"""
    mode_label = "LLM 综合" if document.generation_mode == "llm" else "确定性兜底摘要"
    mode_line = f"- **生成模式**：{mode_label}"
    if document.generation_mode != "llm" and document.fallback_reason:
        mode_line += f"（原因：{document.fallback_reason}）"
    lines: list[str] = [
        f"# {document.title}",
        "",
        f"- **报告 ID**：`{document.report_id}`（修订版 r{document.revision}）",
        f"- **分析问题**：{document.question}",
        f"- **数据集**：{', '.join(document.dataset_ids) if document.dataset_ids else '无'}",
        f"- **生成时间**：{document.created_at}",
        mode_line,
        "",
    ]

    artifact_map = {a.artifact_id: a for a in document.artifacts}
    rendered_artifacts: set[str] = set()

    for section in document.sections:
        lines.append(f"## {section.heading}")
        lines.append("")
        lines.append(section.summary)
        if section.artifact_ids:
            lines.append("")
            lines.append(f"**引用证据**：{', '.join(f'`{aid}`' for aid in section.artifact_ids)}")
        if section.key_metrics:
            lines.extend(["", "| 指标 | 数值 |", "| --- | --- |"])
            for metric in section.key_metrics:
                lines.append(
                    f"| {_md_cell(metric.get('label', ''))} | {_md_cell(metric.get('value', ''))} |"
                )
        for aid in section.artifact_ids:
            art = artifact_map.get(aid)
            if art is not None and aid not in rendered_artifacts:
                rendered_artifacts.add(aid)
                lines.append("")
                lines.extend(_render_artifact_md(art))
        lines.append("")

    remaining = [a for a in document.artifacts if a.artifact_id not in rendered_artifacts]
    if remaining:
        lines.append("## 附录：其他证据工件")
        for art in remaining:
            lines.append("")
            lines.extend(_render_artifact_md(art))
        lines.append("")

    ev = document.evidence_check
    status_label = "通过" if ev.verified else "存在未核验数字"
    lines.extend(
        [
            "---",
            "",
            "## 证据核验",
            "",
            f"- **核验状态**：{status_label}",
            f"- **已核验声明**：{ev.verified_claims} / {ev.total_claims}",
        ]
    )
    if ev.unverified_numbers:
        lines.append(f"- **未核验数字**：{', '.join(f'`{n}`' for n in ev.unverified_numbers)}")
    if ev.warnings:
        lines.append("- **告警详情**：")
        for w in ev.warnings:
            lines.append(f"  - {w}")

    return "\n".join(lines).strip() + "\n"


def init_report_tables(db_path: str) -> None:
    """幂等初始化分析报告存储表。"""
    conn = _connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS reports ("
            "id TEXT PRIMARY KEY, "
            "title TEXT NOT NULL, "
            "question TEXT NOT NULL, "
            "dataset_ids_json TEXT NOT NULL, "
            "revision INTEGER NOT NULL DEFAULT 1, "
            "document_json TEXT NOT NULL, "
            "created_at TEXT NOT NULL"
            ")"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_reports_created_at "
            "ON reports (created_at DESC)"
        )
        conn.commit()
    finally:
        conn.close()


def save_report(db_path: str, document: ReportDocument) -> dict[str, Any]:
    """将分析报告持久化至 SQLite 并返回元数据摘要。"""
    init_report_tables(db_path)
    created_at = document.created_at or _now_iso()
    doc_payload = document.to_dict()
    doc_payload["created_at"] = created_at
    conn = _connect(db_path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO reports ("
            "id, title, question, dataset_ids_json, revision, document_json, created_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                document.report_id,
                document.title,
                document.question,
                json.dumps(document.dataset_ids, ensure_ascii=False),
                int(document.revision),
                json.dumps(doc_payload, ensure_ascii=False),
                created_at,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return {
        "id": document.report_id,
        "title": document.title,
        "question": document.question,
        "dataset_ids": list(document.dataset_ids),
        "revision": int(document.revision),
        "created_at": created_at,
        "verified": bool(document.evidence_check.verified),
        "section_count": len(document.sections),
        "artifact_count": len(document.artifacts),
    }


def list_reports(db_path: str, limit: int = 20) -> list[dict[str, Any]]:
    """按创建时间倒序返回历史报告摘要列表。"""
    init_report_tables(db_path)
    cap = max(1, int(limit))
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT id, title, question, dataset_ids_json, revision, document_json, created_at "
            "FROM reports ORDER BY created_at DESC, id DESC LIMIT ?",
            (cap,),
        ).fetchall()
    finally:
        conn.close()

    results: list[dict[str, Any]] = []
    for row in rows:
        try:
            ds_ids = json.loads(row["dataset_ids_json"])
            if not isinstance(ds_ids, list):
                ds_ids = []
        except (json.JSONDecodeError, TypeError):
            ds_ids = []
        verified = True
        section_count = 0
        artifact_count = 0
        try:
            doc_dict = json.loads(row["document_json"])
            if isinstance(doc_dict, dict):
                ev = doc_dict.get("evidence_check") or {}
                verified = bool(ev.get("verified", True))
                section_count = len(doc_dict.get("sections") or [])
                artifact_count = len(doc_dict.get("artifacts") or [])
        except (json.JSONDecodeError, TypeError):
            pass
        results.append(
            {
                "id": str(row["id"]),
                "title": str(row["title"]),
                "question": str(row["question"]),
                "dataset_ids": [str(x) for x in ds_ids],
                "revision": int(row["revision"]),
                "created_at": str(row["created_at"]),
                "verified": verified,
                "section_count": section_count,
                "artifact_count": artifact_count,
            }
        )
    return results


def get_report(db_path: str, report_id: str) -> ReportDocument | None:
    """按报告 ID 读取完整的 ReportDocument。"""
    init_report_tables(db_path)
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT document_json FROM reports WHERE id = ?",
            (report_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    data = json.loads(row["document_json"])
    return ReportDocument.from_dict(data)
