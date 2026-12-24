"""Tests for Phase 6 (OPT-16) traceable report engine."""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from src.report_engine import (
    EvidenceCheckResult,
    ReportArtifact,
    ReportDocument,
    ReportSection,
    execute_report_plan,
    get_report,
    init_report_tables,
    list_reports,
    plan_report_subquestions,
    plan_report_subquestions_with_meta,
    render_report_markdown,
    save_report,
    synthesize_report,
    verify_report_evidence,
)


def _make_fake_llm(content: str, wrap_client: bool = False):
    def _create(**kwargs):
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
        )

    inner = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))
    if wrap_client:
        return SimpleNamespace(client=inner, model="mock-model")
    return inner


def test_dataclass_round_trip() -> None:
    art = ReportArtifact(
        artifact_id="art_1",
        sub_question="总销售额",
        sql="SELECT SUM(amount) AS total FROM sales",
        columns=["total"],
        rows=[{"total": 1234.56}],
        row_count=1,
        truncated=False,
        chart_hint="table",
        execution_time=0.12,
        tables_used=["sales"],
        error=None,
        trace={"valid": True, "retries": 0},
    )
    sec = ReportSection(
        section_id="sec_1",
        heading="概览",
        summary="总销售额为 1,234.56 [art_1]。",
        artifact_ids=["art_1"],
        key_metrics=[{"label": "total", "value": 1234.56}],
    )
    ev = EvidenceCheckResult(
        verified=True,
        total_claims=1,
        verified_claims=1,
        unverified_numbers=[],
        warnings=[],
    )
    doc = ReportDocument(
        report_id="rpt_abc",
        revision=2,
        title="月报",
        question="分析销售",
        dataset_ids=["ds_1"],
        created_at="2025-01-10T00:00:00+00:00",
        sections=[sec],
        artifacts=[art],
        evidence_check=ev,
    )
    restored = ReportDocument.from_dict(doc.to_dict())
    assert restored == doc


def test_plan_report_subquestions_fallback_and_llm() -> None:
    schema = (
        "表名: orders\n列:\n"
        "  - order_date (TEXT)\n"
        "  - category (TEXT)\n"
        "  - amount (REAL)\n"
    )
    # Deterministic decomposition bounded by max_steps
    steps = plan_report_subquestions("分析整体销售情况", schema, llm_client=None, max_steps=3)
    assert len(steps) == 3
    assert steps[0] == "分析整体销售情况"
    assert any("category" in s for s in steps)

    # Multi-clause explicit split
    split_steps = plan_report_subquestions(
        "各品类销售额是多少？；每月订单量趋势？；客单价最高城市？",
        schema,
        max_steps=2,
    )
    assert len(split_steps) == 2

    # Clamp upper bound to 5
    clamped = plan_report_subquestions("分析销售", schema, max_steps=10)
    assert 1 <= len(clamped) <= 5

    # LLM client returning fenced JSON array (wrapper LLMClient style)
    llm_ok = _make_fake_llm(
        '```json\n["总销售额", "按品类拆解", "按月趋势", "超出上限项"]\n```',
        wrap_client=True,
    )
    llm_steps = plan_report_subquestions("分析销售", schema, llm_client=llm_ok, max_steps=3)
    assert llm_steps == ["总销售额", "按品类拆解", "按月趋势"]

    # LLM failure falls back deterministically
    class _BrokenLLM:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=self._boom)
            )

        def _boom(self, **kwargs):
            raise RuntimeError("API down")

    fallback_steps = plan_report_subquestions("分析销售", schema, llm_client=_BrokenLLM(), max_steps=2)
    assert len(fallback_steps) == 2


def test_execute_report_plan_handles_cm_truncation_and_errors() -> None:
    events: list[str] = []

    class _CMEngine:
        def __enter__(self):
            events.append("enter")
            return self

        def __exit__(self, *args):
            events.append("exit")

        def ask(self, q: str) -> dict:
            if "失败" in q:
                raise RuntimeError("boom")
            df = pd.DataFrame(
                {
                    "category": ["A", "B", "C"],
                    "sales": [10.0, float("nan"), math.inf],
                }
            )
            return {
                "question": q,
                "sql": "SELECT category, sales FROM orders",
                "data": df,
                "row_count": 3,
                "execution_time": 0.05,
                "valid": True,
                "error": None,
                "error_code": None,
                "retries": 1,
                "from_cache": False,
                "probed": False,
                "tables_used": ["orders"],
                "fanout_warning": None,
            }

    artifacts = execute_report_plan(
        ["按品类看销售", "这一步失败"],
        engine_factory=_CMEngine,
        max_rows=2,
    )
    assert events == ["enter", "exit", "enter", "exit"]
    assert len(artifacts) == 2

    a1, a2 = artifacts
    assert a1.artifact_id == "art_1"
    assert a1.truncated is True
    assert a1.row_count == 3
    assert len(a1.rows) == 2
    assert a1.rows[1]["sales"] is None
    assert a1.tables_used == ["orders"]
    assert a1.trace["retries"] == 1
    assert a1.error is None

    assert a2.artifact_id == "art_2"
    assert a2.error == "boom"
    assert a2.trace["error_code"] == "STEP_EXCEPTION"

    with pytest.raises(ValueError):
        execute_report_plan(["q"], engine_factory=_CMEngine, max_rows=0)


def test_verify_report_evidence_matches_and_flags_hallucinations() -> None:
    art = ReportArtifact(
        artifact_id="art_1",
        sub_question="核心汇总",
        columns=["revenue", "growth_ratio", "pct_direct", "orders"],
        rows=[
            {
                "revenue": 1234.564,
                "growth_ratio": 0.125,
                "pct_direct": 25.0,
                "orders": 150,
            }
        ],
        row_count=1,
    )
    doc_ok = ReportDocument(
        report_id="rpt_1",
        title="校验通过",
        question="Q",
        artifacts=[art],
        sections=[
            ReportSection(
                section_id="sec_1",
                heading="1. 2024年业绩总结",
                summary=(
                    "2025-01-15 统计显示，第1部分共 150 笔订单，收入 1,234.56 元，"
                    "同比增速 12.5%，占比 25% [art_1]。"
                ),
                artifact_ids=["art_1"],
            )
        ],
    )
    ev_ok = verify_report_evidence(doc_ok)
    assert ev_ok.verified is True
    assert ev_ok.total_claims == 4
    assert ev_ok.verified_claims == 4
    assert ev_ok.unverified_numbers == []

    # Hallucinated numbers & missing artifact warnings
    doc_bad = ReportDocument(
        report_id="rpt_2",
        title="存在幻觉",
        question="Q",
        artifacts=[art],
        sections=[
            ReportSection(
                section_id="sec_1",
                heading="虚构章节",
                summary="收入达 9,999.99 元，增长 48.2% [art_1]。",
                artifact_ids=["art_1", "art_99"],
            ),
            ReportSection(
                section_id="sec_2",
                heading="无证据章节",
                summary="累计客户 320 人。",
                artifact_ids=[],
            ),
        ],
    )
    ev_bad = verify_report_evidence(doc_bad)
    assert ev_bad.verified is False
    assert ev_bad.total_claims == 3
    assert ev_bad.verified_claims == 0
    assert ev_bad.unverified_numbers == ["9,999.99", "48.2%", "320"]
    assert any("art_99" in w for w in ev_bad.warnings)
    assert any("缺少绑定证据" in w for w in ev_bad.warnings)


def test_synthesize_render_and_persistence(tmp_path: Path) -> None:
    db_path = str(tmp_path / "reports.db")
    init_report_tables(db_path)

    art = ReportArtifact(
        artifact_id="art_1",
        sub_question="各品类销售额",
        sql="SELECT category, SUM(amount) AS total FROM sales GROUP BY category",
        columns=["category", "total"],
        rows=[{"category": "Electronics", "total": 2500.5}, {"category": "Books", "total": 300.0}],
        row_count=2,
        chart_hint="bar",
        execution_time=0.04,
    )

    # Deterministic synthesis passes evidence verification
    det_doc = synthesize_report("分析销售表现", ["ds_sales"], [art], llm_client=None)
    assert det_doc.evidence_check.verified is True
    assert len(det_doc.sections) == 1
    assert det_doc.sections[0].artifact_ids == ["art_1"]

    md = render_report_markdown(det_doc)
    assert f"# {det_doc.title}" in md
    assert "```sql" in md
    assert "Electronics" in md
    assert "证据核验" in md
    assert "通过" in md

    # LLM synthesis that hallucinates a number is caught by verify_report_evidence
    llm_hallucinated = _make_fake_llm(
        json.dumps(
            {
                "title": "AI 报告",
                "sections": [
                    {
                        "heading": "品类分析",
                        "summary": "Electronics 贡献 2,500.50，总体利润 88,888 元 [art_1]。",
                        "artifact_ids": ["art_1"],
                        "key_metrics": [{"label": "Electronics", "value": 2500.5}],
                    }
                ],
            },
            ensure_ascii=False,
        )
    )
    llm_doc = synthesize_report("分析销售表现", ["ds_sales"], [art], llm_client=llm_hallucinated)
    assert llm_doc.title == "AI 报告"
    assert llm_doc.evidence_check.verified is False
    assert "88,888" in llm_doc.evidence_check.unverified_numbers
    md_bad = render_report_markdown(llm_doc)
    assert "存在未核验数字" in md_bad
    assert "88,888" in md_bad

    # Persistence round-trip
    meta1 = save_report(db_path, det_doc)
    save_report(db_path, llm_doc)
    assert meta1["id"] == det_doc.report_id
    assert meta1["verified"] is True

    listed = list_reports(db_path, limit=1)
    assert len(listed) == 1
    listed_all = list_reports(db_path, limit=10)
    assert len(listed_all) == 2

    loaded = get_report(db_path, det_doc.report_id)
    assert loaded is not None
    assert loaded.to_dict() == det_doc.to_dict()
    assert get_report(db_path, "rpt_missing") is None


def test_plan_and_synthesize_mode_metadata_and_legacy_from_dict() -> None:
    llm_ok = _make_fake_llm('["子问题 A", "子问题 B"]')
    steps, mode, reason = plan_report_subquestions_with_meta("分析销售", "", llm_client=llm_ok)
    assert steps == ["子问题 A", "子问题 B"]
    assert mode == "llm"
    assert reason is None

    steps_no_llm, mode_no_llm, reason_no_llm = plan_report_subquestions_with_meta(
        "分析销售", "- category (TEXT)\n- order_date (TEXT)", llm_client=None, max_steps=3
    )
    assert len(steps_no_llm) == 3
    assert mode_no_llm == "fallback"
    assert reason_no_llm == "未配置 LLM 客户端"

    def _boom(**_kwargs):
        raise TimeoutError("request timed out")

    llm_fail = SimpleNamespace(
        model="fake-model",
        chat=SimpleNamespace(completions=SimpleNamespace(create=_boom)),
    )
    steps_err, mode_err, reason_err = plan_report_subquestions_with_meta(
        "分析销售", "", llm_client=llm_fail, max_steps=2
    )
    assert len(steps_err) == 2
    assert mode_err == "fallback"
    assert "timed out" in (reason_err or "")

    art = ReportArtifact(
        artifact_id="art_1",
        sub_question="各品类销售额",
        sql="SELECT category, SUM(amount) AS total FROM sales GROUP BY category",
        columns=["category", "total"],
        rows=[{"category": "Electronics", "total": 100.0}],
        row_count=1,
    )
    det_doc = synthesize_report("分析销售", ["orders"], [art], llm_client=None)
    assert det_doc.generation_mode == "fallback"
    assert det_doc.fallback_reason == "未配置 LLM 客户端"
    assert "确定性兜底摘要" in render_report_markdown(det_doc)

    llm_synth = _make_fake_llm(
        json.dumps(
            {
                "title": "LLM 综合报告",
                "sections": [
                    {
                        "heading": "核心表现",
                        "summary": "Electronics 达 100.0 元 [art_1]。",
                        "artifact_ids": ["art_1"],
                        "key_metrics": [],
                    }
                ],
            },
            ensure_ascii=False,
        )
    )
    llm_doc = synthesize_report("分析销售", ["orders"], [art], llm_client=llm_synth)
    assert llm_doc.generation_mode == "llm"
    assert llm_doc.fallback_reason is None
    assert "LLM 综合" in render_report_markdown(llm_doc)

    # Legacy JSON without generation_mode/fallback_reason loads safely
    legacy = ReportDocument.from_dict(
        {
            "report_id": "rpt_legacy",
            "title": "旧报告",
            "question": "Q",
            "dataset_ids": ["orders"],
            "created_at": "2026-01-01T00:00:00+00:00",
            "sections": [],
            "artifacts": [],
            "evidence_check": {},
        }
    )
    assert legacy.generation_mode == "fallback"
    assert legacy.fallback_reason is None


def test_execute_report_plan_concurrent_preserves_order_and_isolates_errors() -> None:
    import time

    class _SlowEngine:
        def ask(self, question: str):
            if "第1步" in question:
                time.sleep(0.08)
            elif "第2步" in question:
                raise RuntimeError("boom on step 2")
            else:
                time.sleep(0.01)
            return {
                "question": question,
                "sql": f"SELECT '{question}' AS q",
                "data": pd.DataFrame({"q": [question]}),
                "row_count": 1,
                "execution_time": 0.01,
                "valid": True,
                "error": None,
            }

        def close(self) -> None:
            return None

    artifacts = execute_report_plan(
        ["第1步慢查询", "第2步异常", "第3步快查询"],
        _SlowEngine,
        max_rows=10,
        max_workers=3,
    )
    assert [a.artifact_id for a in artifacts] == ["art_1", "art_2", "art_3"]
    assert artifacts[0].sub_question == "第1步慢查询"
    assert artifacts[0].error is None
    assert artifacts[1].error == "boom on step 2"
    assert artifacts[1].trace["error_code"] == "STEP_EXCEPTION"
    assert artifacts[2].sub_question == "第3步快查询"
    assert artifacts[2].error is None


def test_report_max_tokens_env_overrides_and_length_truncation_reason(monkeypatch) -> None:
    captured: list[int] = []

    def _create(**kwargs):
        captured.append(int(kwargs["max_tokens"]))
        if len(captured) == 1:
            return SimpleNamespace(
                choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content='["S1"]'))]
            )
        return SimpleNamespace(
            choices=[SimpleNamespace(finish_reason="length", message=SimpleNamespace(content=""))]
        )

    fake_llm = SimpleNamespace(
        model="fake-reasoning-model",
        chat=SimpleNamespace(completions=SimpleNamespace(create=_create)),
    )
    monkeypatch.setenv("DQC_REPORT_PLAN_MAX_TOKENS", "2800")
    monkeypatch.setenv("DQC_REPORT_SYNTH_MAX_TOKENS", "5000")

    steps, plan_mode, plan_reason = plan_report_subquestions_with_meta(
        "分析销售", "", llm_client=fake_llm
    )
    assert steps == ["S1"]
    assert plan_mode == "llm"
    assert plan_reason is None

    art = ReportArtifact(
        artifact_id="art_1",
        sub_question="S1",
        sql="SELECT 1 AS v",
        columns=["v"],
        rows=[{"v": 1}],
        row_count=1,
    )
    doc = synthesize_report("分析销售", ["orders"], [art], llm_client=fake_llm)
    assert doc.generation_mode == "fallback"
    assert "max_tokens" in (doc.fallback_reason or "")
    assert "截断" in (doc.fallback_reason or "")
    assert captured == [2800, 5000]


def test_verify_report_evidence_chinese_units_and_fullwidth_pct() -> None:
    art = ReportArtifact(
        artifact_id="art_1",
        sub_question="核心金额与比例",
        columns=["gmv_total", "gmv_east", "gmv_small", "gmv_q1", "gmv_yi", "ratio"],
        rows=[
            {
                "gmv_total": 3578796,
                "gmv_east": 849361.63,
                "gmv_small": 85308.6,
                "gmv_q1": 125000,
                "gmv_yi": 125000000,
                "ratio": 0.125,
            }
        ],
        row_count=1,
    )
    doc = ReportDocument(
        report_id="rpt_units_ok",
        title="中文单位核验",
        question="Q",
        artifacts=[art],
        sections=[
            ReportSection(
                section_id="sec_1",
                heading="单位换算",
                summary=(
                    "总GMV为 357.88万元，华东 84.94万元，长尾渠道 8.53万元，"
                    "Q1累计 12.5万 元，年度折算 1.25亿元，占比 12.5％ [art_1]。"
                ),
                artifact_ids=["art_1"],
            )
        ],
    )
    ev = verify_report_evidence(doc)
    assert ev.verified is True
    assert ev.total_claims == 6
    assert ev.verified_claims == 6
    assert ev.unverified_numbers == []


def test_verify_report_evidence_rejects_unit_magnitude_errors() -> None:
    art_main = ReportArtifact(
        artifact_id="art_1",
        sub_question="量级边界测试",
        columns=["gmv", "other", "yi_base", "tiny_sales"],
        rows=[
            {
                "gmv": 125000,
                "other": 10000,
                "yi_base": 12500000,
                "tiny_sales": 500,
            }
        ],
        row_count=3,
    )
    art_small = ReportArtifact(
        artifact_id="art_2",
        sub_question="未缩放小值测试",
        columns=["raw_small"],
        rows=[{"raw_small": 12.5}],
        row_count=1,
    )
    doc = ReportDocument(
        report_id="rpt_units_bad",
        title="量级错误核验",
        question="Q",
        artifacts=[art_main, art_small],
        sections=[
            ReportSection(
                section_id="sec_1",
                heading="量级错误",
                summary="累计GMV 125万元，小额 5万元，年度 1.25亿元，零额 0万元 [art_1]。",
                artifact_ids=["art_1"],
            ),
            ReportSection(
                section_id="sec_2",
                heading="未缩放误判防护",
                summary="某单项 12.5万元，零额 0亿元 [art_2]。",
                artifact_ids=["art_2"],
            ),
        ],
    )
    ev = verify_report_evidence(doc)
    assert ev.verified is False
    assert ev.total_claims == 6
    assert ev.verified_claims == 0
    assert ev.unverified_numbers == ["125万", "5万", "1.25亿", "0万", "12.5万", "0亿"]


def test_verify_report_evidence_strips_cjk_adjacent_dates_and_quarters() -> None:
    art = ReportArtifact(
        artifact_id="art_1",
        sub_question="日期区间GMV",
        columns=["gmv"],
        rows=[{"gmv": 3578796}],
        row_count=1,
    )
    doc = ReportDocument(
        report_id="rpt_dates_ok",
        title="日期过滤核验",
        question="Q",
        artifacts=[art],
        sections=[
            ReportSection(
                section_id="sec_1",
                heading="周期汇总",
                summary=(
                    "截至2025-10至2025-12以及2025年10月-12月、2026年Q1"
                    "共实现GMV 357.88万元 [art_1]。"
                ),
                artifact_ids=["art_1"],
            )
        ],
    )
    ev = verify_report_evidence(doc)
    assert ev.verified is True
    assert ev.total_claims == 1
    assert ev.verified_claims == 1
    assert ev.unverified_numbers == []

