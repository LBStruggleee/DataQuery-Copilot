"""OPT-18 report claim-to-evidence eval & verified_examples benchmark tests."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pandas as pd

from eval import report_eval
from eval.report_eval import (
    DEFAULT_SYNTHETIC_CASES,
    evaluate_report_claims,
    format_report_eval_summary,
)
from eval.report_eval import (
    main as report_eval_main,
)
from eval.run_eval import (
    _build_multi_engine,
    _parse_args,
    format_case_examples,
    load_benchmark,
    run_mode,
)
from src.query_engine import QueryEngine
from tests.test_query_engine import FakeLLM


class TestExamplesBenchmarkAndRunEvalFlags:
    def test_examples_bench_schema_and_all_sql_executable(self, tmp_path: Path):
        cases = load_benchmark("eval/datasets/examples_bench.json")
        assert 8 <= len(cases) <= 10

        required_keys = {
            "id",
            "category",
            "question",
            "gold_sql",
            "order_sensitive",
            "unanswerable",
            "expected_chart_hint",
            "glossary",
            "verified_examples",
        }
        categories = {c["category"] for c in cases}
        assert categories == {
            "tricky_alias",
            "multi_condition",
            "kpi_ratio",
            "monthly_trend",
        }

        db_path = str(tmp_path / "orders_ex.db")
        conn = sqlite3.connect(db_path)
        try:
            pd.DataFrame(
                {
                    "order_id": [1, 2, 3, 4],
                    "order_date": [
                        "2025-08-01 10:00:00",
                        "2026-02-01 10:00:00",
                        "2026-06-05 10:00:00",
                        "2026-06-06 10:00:00",
                    ],
                    "category": ["电子产品", "食品饮料", "图书文具", "服装鞋帽"],
                    "product": ["平板", "牛奶", "小说", "外套"],
                    "amount": [2500.0, 50.0, 80.0, 200.0],
                    "quantity": [3, 1, 2, 1],
                    "user_id": ["U1", "U1", "U1", "U2"],
                    "region": ["华东", "东北", "华南", "华北"],
                    "payment_method": ["货到付款", "微信支付", "支付宝", "信用卡"],
                    "order_status": ["已完成", "已发货", "已取消", "退款中"],
                }
            ).to_sql("orders", conn, if_exists="replace", index=False)

            for case in cases:
                assert required_keys.issubset(case.keys())
                assert len(case["verified_examples"]) >= 1
                df_gold = pd.read_sql_query(case["gold_sql"], conn)
                assert df_gold is not None
                for ex in case["verified_examples"]:
                    assert ex["question"].strip()
                    df_ex = pd.read_sql_query(ex["sql"], conn)
                    assert df_ex is not None
                if "* 100.0" in case["gold_sql"]:
                    assert any(
                        "* 100.0" in ex["sql"] and "ROUND(" not in ex["sql"].upper()
                        for ex in case["verified_examples"]
                    ), f"{case['id']} 缺少未包裹 ROUND() 的百分比示例 SQL"
        finally:
            conn.close()

    def test_cli_examples_flags_and_format_helper(self):
        assert _parse_args([]).examples_enabled is True
        assert _parse_args(["--examples-enabled"]).examples_enabled is True
        assert _parse_args(["--no-examples"]).examples_enabled is False

        formatted = format_case_examples(
            [
                {"question": "食品销售额", "sql": "SELECT SUM(amount) FROM orders WHERE category = '食品饮料'"},
                {"question": "", "sql": "SELECT 1"},
            ]
        )
        assert "食品销售额" in formatted
        assert "食品饮料" in formatted
        assert "SELECT 1" not in formatted

    def test_run_mode_examples_toggle_with_three_arg_factory(self, tmp_path: Path):
        db_path = str(tmp_path / "mini_ex.db")
        conn = sqlite3.connect(db_path)
        try:
            pd.DataFrame({"order_id": [1], "category": ["食品饮料"], "amount": [50.0]}).to_sql(
                "orders", conn, if_exists="replace", index=False
            )
        finally:
            conn.close()

        cases = [
            {
                "id": "ex1",
                "category": "tricky_alias",
                "question": "食品销售额",
                "gold_sql": "SELECT SUM(amount) FROM orders WHERE category = '食品饮料'",
                "order_sensitive": False,
                "unanswerable": False,
                "expected_chart_hint": None,
                "glossary": [],
                "verified_examples": [
                    {
                        "question": "食品订单数",
                        "sql": "SELECT COUNT(*) FROM orders WHERE category = '食品饮料'",
                    }
                ],
            }
        ]
        seen_examples: list[str] = []

        def factory(mode: str, glossary_text: str, examples_text: str) -> QueryEngine:
            seen_examples.append(examples_text)
            eng = QueryEngine(
                db_path=db_path,
                table_name="orders",
                enable_cache=False,
                enable_log=False,
                enable_profile=(mode == "enhanced"),
                enable_sql_guard=(mode == "enhanced"),
                enable_empty_probe=(mode == "enhanced"),
            )

            class ScriptedLLM(FakeLLM):
                def generate_sql(self, question, schema_text, glossary_text=None):
                    return "SELECT SUM(amount) FROM orders WHERE category = '食品饮料'"

            eng.llm = ScriptedLLM()
            return eng

        on_res = run_mode(
            "enhanced",
            cases,
            db_path=db_path,
            engine_factory=factory,
            examples_enabled=True,
        )
        off_res = run_mode(
            "enhanced",
            cases,
            db_path=db_path,
            engine_factory=factory,
            examples_enabled=False,
        )
        assert on_res["examples_enabled"] is True
        assert off_res["examples_enabled"] is False
        assert on_res["passed"] == 1
        assert off_res["passed"] == 1
        assert "食品订单数" in seen_examples[0]
        assert seen_examples[1] == ""

    def test_build_multi_engine_graceful_examples_text_inspection(self, tmp_path: Path):
        db_path = str(tmp_path / "eng_ex.db")
        conn = sqlite3.connect(db_path)
        try:
            pd.DataFrame({"order_id": [1], "amount": [10.0]}).to_sql(
                "orders", conn, if_exists="replace", index=False
            )
        finally:
            conn.close()

        eng = _build_multi_engine(
            mode="enhanced",
            db_path=db_path,
            table_names=["orders"],
            glossary_text="",
            examples_text="- 问题: demo\n  SQL: SELECT 1",
            examples_enabled=True,
        )
        eng.close()


class TestReportEval:
    def test_synthetic_suite_metrics(self):
        assert len(DEFAULT_SYNTHETIC_CASES) >= 10
        res = evaluate_report_claims()
        assert res["total"] == len(DEFAULT_SYNTHETIC_CASES)
        assert res["claim_verification_rate"] == 1.0
        assert res["hallucination_rate"] == 0.0
        assert res["false_positive_rate"] == 0.0
        assert res["accuracy"] == 1.0
        summary = format_report_eval_summary(res)
        assert "claim_verification_rate" in summary
        assert "hallucination_rate" in summary
        assert "false_positive_rate" in summary

    def test_custom_cases_dataframe_units_and_upstream_hook(self, monkeypatch):
        df = pd.DataFrame({"gmv": [200_000_000.0], "ratio": [0.25]})
        cases = [
            {
                "id": "c_ok",
                "expected_supported": True,
                "report_text": "2026年1. 营收达到 2亿 元，转化率为 25%。",
                "artifacts": [{"data": df}],
            },
            {
                "id": "c_bad",
                "expected_supported": False,
                "report_text": "营收达到 9亿 元。",
                "artifacts": [{"data": df}],
            },
        ]
        res = evaluate_report_claims(cases)
        assert res["tp"] == 1
        assert res["tn"] == 1
        assert res["fp"] == 0
        assert res["fn"] == 0

        # 验证误放行幻觉时 hallucination_rate / false_positive_rate 计算准确
        monkeypatch.setattr(
            report_eval,
            "_upstream_verify_report_evidence",
            lambda text, arts: {"verified": True, "unverified_claims": [], "total_claims": 1},
        )
        fp_res = evaluate_report_claims(cases)
        assert fp_res["backend"] == "src.report_engine"
        assert fp_res["fp"] == 1
        assert fp_res["false_positive_rate"] == 1.0
        assert fp_res["hallucination_rate"] == 0.5

    def test_cli_writes_json_report(self, tmp_path: Path):
        out_path = tmp_path / "out" / "report_eval.json"
        rc = report_eval_main(["--out", str(out_path)])
        assert rc == 0
        payload = json.loads(out_path.read_text(encoding="utf-8"))
        assert payload["claim_verification_rate"] == 1.0
        assert payload["hallucination_rate"] == 0.0
        assert payload["false_positive_rate"] == 0.0
