"""OPT-03 empty_probe 单元测试与 QueryEngine 集成测试。"""

import sqlite3

import pandas as pd
import pytest

from src.data_loader import DataLoader
from src.empty_probe import (
    extract_filter_predicates,
    format_probe_feedback,
    normalize_sql_for_compare,
    probe_filters,
    should_probe_empty_result,
)
from src.query_engine import QueryEngine
from src.sql_guard import check_read_query
from tests.test_query_engine import FakeLLM


@pytest.fixture
def region_db(tmp_path):
    db_path = str(tmp_path / "region.db")
    conn = sqlite3.connect(db_path)
    try:
        df = pd.DataFrame({
            "order_id": [1, 2, 3, 4],
            "region": ["华东", "华北", "华东", "华南"],
            "category": ["电子产品", "家居", "电子产品", "食品"],
            "amount": [100.0, 200.0, 300.0, 50.0],
        })
        df.to_sql("orders", conn, if_exists="replace", index=False)
    finally:
        conn.close()
    return db_path


class TestEmptyProbeUnits:
    """探针判定、谓词提取与真实值采样单测。"""

    def test_should_probe_zero_rows_with_where(self):
        stmt = check_read_query("SELECT * FROM orders WHERE region = '华东区'").statement
        assert should_probe_empty_result(stmt, pd.DataFrame(columns=["order_id"])) is True

    def test_should_not_probe_without_where(self):
        stmt = check_read_query("SELECT * FROM orders").statement
        assert should_probe_empty_result(stmt, pd.DataFrame(columns=["order_id"])) is False

    def test_should_probe_aggregate_count_zero_or_sum_null(self):
        stmt_cnt = check_read_query("SELECT COUNT(*) FROM orders WHERE region = '华东区'").statement
        assert should_probe_empty_result(stmt_cnt, pd.DataFrame({"cnt": [0]})) is True

        stmt_sum = check_read_query("SELECT SUM(amount) FROM orders WHERE region = '华东区'").statement
        assert should_probe_empty_result(stmt_sum, pd.DataFrame({"s": [None]})) is True

    def test_should_not_probe_nonzero_sum_or_grouped_aggregate(self):
        stmt_sum = check_read_query("SELECT SUM(amount) FROM orders WHERE region = '华东'").statement
        # 非 COUNT 聚合返回 0 可能是真实数据求和，不触发
        assert should_probe_empty_result(stmt_sum, pd.DataFrame({"s": [0.0]})) is False

        stmt_grp = check_read_query(
            "SELECT region, COUNT(*) FROM orders WHERE amount > 999 GROUP BY region"
        ).statement
        assert should_probe_empty_result(stmt_grp, pd.DataFrame({"region": ["x"], "c": [0]})) is False

    def test_extract_predicates_limits_to_four_and_strips_alias(self):
        sql = (
            "SELECT * FROM orders o WHERE o.a = 1 AND o.b = 'x' AND o.c > 2 "
            "AND o.d IN ('p', 'q') AND o.e = 5"
        )
        stmt = check_read_query(sql).statement
        preds = extract_filter_predicates(stmt, max_filters=4)
        assert len(preds) == 4
        assert all("o." not in p["predicate_sql"] for p in preds)

    def test_probe_filters_finds_close_chinese_enum_and_range(self, region_db):
        with DataLoader(region_db) as loader:
            stmt = check_read_query(
                "SELECT * FROM orders WHERE region = '华东区' AND amount > 1000"
            ).statement
            preds = extract_filter_predicates(stmt)
            findings = probe_filters(loader, "orders", preds)
            feedback = format_probe_feedback(findings)

        assert len(findings) == 2
        assert all(f.matched_zero for f in findings)
        assert "华东" in feedback
        assert "50.0 ~ 300.0" in feedback


class TestEmptyProbeIntegration:
    """QueryEngine 端到端探针集成测试。"""

    def test_auto_heals_enum_mismatch_once(self, region_db):
        eng = QueryEngine(db_path=region_db, enable_cache=False, enable_log=False)
        eng.llm = FakeLLM("SELECT SUM(amount) AS total FROM orders WHERE region = '华东区'")
        seen_errors = []

        def smart_fix(question, schema_text, failed_sql, error_msg, history=None):
            seen_errors.append(error_msg)
            return "SELECT SUM(amount) AS total FROM orders WHERE region = '华东'"

        eng.llm.fix_sql = smart_fix
        try:
            res = eng.ask("华东订单总金额", max_retries=2)
        finally:
            eng.close()

        assert res["error"] is None
        assert res["probed"] is True
        assert res["retries"] == 1
        assert res["data"].iloc[0]["total"] == pytest.approx(400.0)
        assert len(seen_errors) == 1
        assert "华东" in seen_errors[0]

    def test_converges_when_fix_returns_equivalent_sql(self, region_db):
        """探针后模型确认本就无数据（返回等价 SQL），不死循环。"""
        eng = QueryEngine(db_path=region_db, enable_cache=False, enable_log=False)
        eng.llm = FakeLLM("SELECT * FROM orders WHERE region = '火星'")
        eng.llm.fix_sql = lambda *a, **k: "SELECT * FROM orders WHERE region = '火星';"
        try:
            res = eng.ask("火星订单", max_retries=2)
        finally:
            eng.close()

        assert res["error"] is None
        assert res["probed"] is True
        assert res["row_count"] == 0
        assert res["retries"] == 0

    def test_disabled_by_flag_or_env(self, region_db, monkeypatch):
        monkeypatch.setenv("DQC_EMPTY_PROBE_ENABLED", "0")
        eng = QueryEngine(db_path=region_db, enable_cache=False, enable_log=False)
        eng.llm = FakeLLM("SELECT * FROM orders WHERE region = '华东区'")
        try:
            res = eng.ask("华东订单", max_retries=2)
        finally:
            eng.close()

        assert res["probed"] is False
        assert res["row_count"] == 0
        assert eng.llm.fix_calls == []

    def test_normalize_sql_for_compare(self):
        a = "SELECT * FROM orders WHERE region = '华东';"
        b = "select   *   from orders where region='华东'"
        assert normalize_sql_for_compare(a) == normalize_sql_for_compare(b)

    def test_probe_date_function_returns_min_max_range(self, tmp_path):
        db_path = str(tmp_path / "dates.db")
        conn = sqlite3.connect(db_path)
        try:
            df = pd.DataFrame({
                "order_id": [1, 2],
                "order_date": pd.to_datetime(["2025-07-05 10:00:00", "2026-07-05 20:00:00"]),
                "amount": [10.0, 20.0],
            })
            df.to_sql("orders", conn, if_exists="replace", index=False)
        finally:
            conn.close()

        with DataLoader(db_path) as loader:
            stmt = check_read_query(
                "SELECT * FROM orders WHERE strftime('%Y', order_date) = '2024'"
            ).statement
            preds = extract_filter_predicates(stmt)
            assert len(preds) == 1
            assert preds[0]["is_date_func"] is True
            assert preds[0]["is_text_like"] is False

            findings = probe_filters(loader, "orders", preds)
            assert len(findings) == 1
            assert findings[0].matched_zero is True
            assert "取值范围" in findings[0].hint
            assert "2025-07-05" in findings[0].hint
            assert "2026-07-05" in findings[0].hint


class TestEmptyProbeFallback:
    """§0.4 #1: 探针触发后的异常/失败降级兜底，不覆盖已成功执行的合法空结果。"""

    def test_probe_fix_sql_exception_falls_back_to_original_df(self, region_db):
        eng = QueryEngine(db_path=region_db, enable_cache=False, enable_log=False)
        eng.llm = FakeLLM("SELECT * FROM orders WHERE region = '火星'")

        def timeout_fix(*args, **kwargs):
            raise TimeoutError("upstream timeout")

        eng.llm.fix_sql = timeout_fix
        try:
            res = eng.ask("火星订单", max_retries=2)
        finally:
            eng.close()

        assert res["error"] is None
        assert res["error_code"] is None
        assert res["valid"] is True
        assert res["probed"] is True
        assert res["row_count"] == 0
        assert res["sql"] == "SELECT * FROM orders WHERE region = '火星'"

    def test_probe_revised_bad_sql_exhausts_falls_back_to_original_df(self, region_db):
        eng = QueryEngine(db_path=region_db, enable_cache=False, enable_log=False)
        eng.llm = FakeLLM("SELECT * FROM orders WHERE region = '火星'")
        eng.llm.fix_sql = lambda *a, **k: "SELECT bad_col FROM orders WHERE region = '火星'"
        try:
            res = eng.ask("火星订单", max_retries=1)
        finally:
            eng.close()

        assert res["error"] is None
        assert res["error_code"] is None
        assert res["valid"] is True
        assert res["probed"] is True
        assert res["row_count"] == 0
        assert res["sql"] == "SELECT * FROM orders WHERE region = '火星'"

    def test_probe_revised_rejected_sql_falls_back_to_original_df(self, region_db):
        eng = QueryEngine(db_path=region_db, enable_cache=False, enable_log=False)
        eng.llm = FakeLLM("SELECT * FROM orders WHERE region = '火星'")
        eng.llm.fix_sql = lambda *a, **k: "DROP TABLE orders"
        try:
            res = eng.ask("火星订单", max_retries=2)
        finally:
            eng.close()

        assert res["error"] is None
        assert res["error_code"] is None
        assert res["valid"] is True
        assert res["probed"] is True
        assert res["row_count"] == 0
        assert res["sql"] == "SELECT * FROM orders WHERE region = '火星'"
