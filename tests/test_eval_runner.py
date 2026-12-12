"""OPT-06 offline execution accuracy benchmark & deterministic comparator tests."""

import json
import sqlite3
import zipfile
from pathlib import Path

import pandas as pd

from eval.run_eval import (
    compare_reports,
    format_summary_table,
    load_benchmark,
    results_match,
    results_match_bird_ex,
    run_mode,
)
from eval.seed_bird import (
    _extract_nested_zips,
    build_bird_benchmark,
    extract_gold_tables,
)
from src.query_engine import QueryEngine
from tests.test_query_engine import FakeLLM


class TestResultsMatch:
    def test_ignores_aliases_and_matches_float_tolerance(self):
        gold = pd.DataFrame({"total_sales": [100.00001], "cat": ["A"]})
        pred = pd.DataFrame({"s": [100.00002], "c": ["A"]})
        assert results_match(gold, pred, order_sensitive=False, tol=1e-4) is True

    def test_order_sensitive_vs_unordered_multiset(self):
        gold = pd.DataFrame({"region": ["华东", "华北"], "cnt": [10, 20]})
        pred = pd.DataFrame({"r": ["华北", "华东"], "c": [20, 10]})
        assert results_match(gold, pred, order_sensitive=False) is True
        assert results_match(gold, pred, order_sensitive=True) is False

    def test_null_and_nan_equivalence_and_shape_mismatch(self):
        gold = pd.DataFrame({"v": [None, 1.0]})
        pred = pd.DataFrame({"val": [float("nan"), 1.0]})
        assert results_match(gold, pred, order_sensitive=True) is True

        wrong_cols = pd.DataFrame({"v": [None, 1.0], "extra": [0, 0]})
        assert results_match(gold, wrong_cols, order_sensitive=False) is False


class TestOrdersBenchmarkDataset:
    def test_benchmark_schema_and_all_gold_sql_executable(self, tmp_path):
        cases = load_benchmark("eval/datasets/orders_bench.json")
        assert 30 <= len(cases) <= 50

        categories = {c["category"] for c in cases}
        assert categories == {
            "basic_agg",
            "filtered_query",
            "temporal_trend",
            "enum_mismatch",
            "glossary_metric",
            "unanswerable",
        }

        # 构造与 orders 结构一致的 SQLite 样本库验证每条非拒答 gold_sql 均可合法执行
        db_path = str(tmp_path / "bench_schema.db")
        conn = sqlite3.connect(db_path)
        try:
            pd.DataFrame({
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
            }).to_sql("orders", conn, if_exists="replace", index=False)

            for case in cases:
                if case["unanswerable"]:
                    assert case["gold_sql"] == ""
                    continue
                df = pd.read_sql_query(case["gold_sql"], conn)
                assert df is not None
        finally:
            conn.close()

        # 若本地 data/query.db 存在，额外核对所有可回答 gold_sql 均能跑出预期数据
        local_db = Path("data/query.db")
        if local_db.is_file():
            conn_local = sqlite3.connect(str(local_db))
            try:
                for case in cases:
                    if not case["unanswerable"]:
                        df_local = pd.read_sql_query(case["gold_sql"], conn_local)
                        assert df_local is not None
            finally:
                conn_local.close()


class TestEvalRunnerPipeline:
    def test_compare_reports_tracks_fixed_and_chart_accuracy(self, tmp_path):
        db_path = str(tmp_path / "mini.db")
        conn = sqlite3.connect(db_path)
        try:
            pd.DataFrame({
                "order_id": [1, 2, 3],
                "order_date": ["2026-01-05", "2026-02-05", "2026-03-05"],
                "category": ["电子产品", "电子产品", "食品饮料"],
                "amount": [100.0, 200.0, 50.0],
            }).to_sql("orders", conn, if_exists="replace", index=False)
        finally:
            conn.close()

        cases = [
            {
                "id": "t1",
                "category": "temporal_trend",
                "question": "每月销售额",
                "gold_sql": "SELECT strftime('%Y-%m', order_date) AS m, SUM(amount) AS s FROM orders GROUP BY m ORDER BY m",
                "order_sensitive": True,
                "unanswerable": False,
                "expected_chart_hint": "line",
                "glossary": [],
            },
            {
                "id": "t2",
                "category": "enum_mismatch",
                "question": "食品销售额",
                "gold_sql": "SELECT SUM(amount) AS s FROM orders WHERE category = '食品饮料'",
                "order_sensitive": False,
                "unanswerable": False,
                "expected_chart_hint": None,
                "glossary": [],
            },
            {
                "id": "t3",
                "category": "unanswerable",
                "question": "广告ROI是多少",
                "gold_sql": "",
                "order_sensitive": False,
                "unanswerable": True,
                "expected_chart_hint": None,
                "glossary": [],
            },
        ]

        def fake_factory(mode: str, glossary_text: str) -> QueryEngine:
            eng = QueryEngine(
                db_path=db_path,
                table_name="orders",
                enable_cache=False,
                enable_log=False,
                enable_profile=(mode == "enhanced"),
                enable_sql_guard=(mode == "enhanced"),
                enable_empty_probe=(mode == "enhanced"),
                glossary_text=glossary_text or None,
            )

            class ScriptedLLM(FakeLLM):
                def generate_sql(self, question, schema_text, glossary_text=None):
                    if "每月" in question:
                        return "SELECT strftime('%Y-%m', order_date) AS m, SUM(amount) AS s FROM orders GROUP BY m ORDER BY m"
                    if "食品" in question:
                        if mode == "baseline":
                            return "SELECT SUM(amount) AS s FROM orders WHERE category = '食品'"
                        return "SELECT SUM(amount) AS s FROM orders WHERE category = '食品饮料'"
                    return "-- UNANSWERABLE: 缺少广告字段"

            eng.llm = ScriptedLLM()
            return eng

        base = run_mode("baseline", cases, db_path=db_path, engine_factory=fake_factory)
        enh = run_mode("enhanced", cases, db_path=db_path, engine_factory=fake_factory)
        comp = compare_reports(base, enh)

        assert base["passed"] == 2
        assert enh["passed"] == 3
        assert enh["chart_passed"] == 1
        assert enh["chart_total"] == 1
        assert [f["id"] for f in comp["fixed"]] == ["t2"]
        assert comp["regressed"] == []
        summary = format_summary_table(comp)
        assert "Execution Accuracy" in summary
        assert json.loads(json.dumps(comp))["enhanced"]["accuracy"] == 1.0


class TestBirdBenchmarkSupport:
    def test_results_match_bird_ex_set_semantics_and_tolerance(self):
        gold = pd.DataFrame({"city": ["BJ", "BJ", "SH"], "val": [1.00001, 1.00002, 2.5]})
        pred = pd.DataFrame({"c": ["SH", "BJ"], "v": [2.5, 1.00003]})
        # 严格 multiset 要求行数一致，bird_ex 忽略重复行并做集合比对
        assert results_match(gold, pred, order_sensitive=False) is False
        assert results_match_bird_ex(gold, pred, tol=1e-4) is True

        null_gold = pd.DataFrame({"x": [None, 1.0]})
        null_pred = pd.DataFrame({"y": [1.0, float("nan")]})
        assert results_match_bird_ex(null_gold, null_pred) is True

        wrong_cols = pd.DataFrame({"c": ["SH", "BJ"], "v": [2.5, 1.0], "extra": [0, 0]})
        assert results_match_bird_ex(gold, wrong_cols) is False

    def test_seed_bird_extracts_tables_nested_zips_and_scopes(self, tmp_path):
        extracted = extract_gold_tables(
            "WITH cte AS (SELECT user_id FROM orders) "
            "SELECT u.name, cte.user_id FROM users u JOIN cte ON u.id = cte.user_id JOIN payments p ON p.uid = u.id"
        )
        assert set(extracted) == {"users", "payments", "orders"}
        assert "cte" not in [t.lower() for t in extracted]

        # 构造带嵌套 zip 与 __MACOSX 干扰的模拟 BIRD 解压目录
        extract_dir = tmp_path / "bird_extract"
        db_dir = extract_dir / "dev_databases" / "shop"
        db_dir.mkdir(parents=True)
        nested_zip = extract_dir / "dev_databases.zip"
        db_path = db_dir / "shop.sqlite"

        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("CREATE TABLE users (user_id INTEGER PRIMARY KEY, city TEXT)")
            conn.execute(
                "CREATE TABLE orders (order_id INTEGER PRIMARY KEY, user_id INTEGER, amount REAL)"
            )
            conn.executemany("INSERT INTO users VALUES (?, ?)", [(1, "BJ"), (2, "SH")])
            conn.executemany("INSERT INTO orders VALUES (?, ?, ?)", [(10, 1, 50.0), (11, 2, 80.0)])
            conn.commit()
        finally:
            conn.close()

        # 打包并测试 _extract_nested_zips 忽略 macOS stubs
        inner_zip = tmp_path / "extra.zip"
        with zipfile.ZipFile(inner_zip, "w") as zf:
            zf.writestr("hello.txt", "world")
        macosx_stub = extract_dir / "__MACOSX"
        macosx_stub.mkdir()
        (macosx_stub / "._dev_databases.zip").write_bytes(b"junk")
        nested_zip.write_bytes(inner_zip.read_bytes())
        _extract_nested_zips(extract_dir)
        assert (extract_dir / "hello.txt").read_text(encoding="utf-8") == "world"

        questions = [
            {
                "question_id": 1,
                "db_id": "shop",
                "question": "Total users?",
                "evidence": "count all rows in users",
                "SQL": "SELECT COUNT(*) FROM users",
                "difficulty": "simple",
            },
            {
                "question_id": 2,
                "db_id": "shop",
                "question": "Amount by city?",
                "evidence": "",
                "SQL": "SELECT u.city, SUM(o.amount) FROM orders o JOIN users u ON o.user_id = u.user_id GROUP BY u.city",
                "difficulty": "moderate",
            },
        ]
        (extract_dir / "dev.json").write_text(json.dumps(questions), encoding="utf-8")

        single_cases = build_bird_benchmark(extract_dir, json_names=("dev.json",), scope="single_table")
        assert len(single_cases) == 1
        assert single_cases[0]["id"] == "bird_1"
        assert single_cases[0]["table_names"] == ["users"]
        assert single_cases[0]["glossary"][0]["definition"] == "count all rows in users"

        full_cases = build_bird_benchmark(extract_dir, json_names=("dev.json",), scope="full")
        assert len(full_cases) == 2
        join_case = next(c for c in full_cases if c["id"] == "bird_2")
        assert join_case["gold_table_count"] == 2
        assert set(join_case["table_names"]) == {"orders", "users"}

    def test_run_mode_bird_ex_multi_table_and_difficulty_summary(self, tmp_path):
        db_path = str(tmp_path / "shop.sqlite")
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("CREATE TABLE users (user_id INTEGER PRIMARY KEY, city TEXT)")
            conn.execute(
                "CREATE TABLE orders (order_id INTEGER PRIMARY KEY, user_id INTEGER, amount REAL)"
            )
            conn.executemany("INSERT INTO users VALUES (?, ?)", [(1, "BJ"), (2, "SH")])
            conn.executemany("INSERT INTO orders VALUES (?, ?, ?)", [(10, 1, 50.0), (11, 2, 80.0)])
            conn.commit()
        finally:
            conn.close()

        cases = [
            {
                "id": "bird_s",
                "category": "bird_simple",
                "difficulty": "simple",
                "db_id": "shop",
                "db_path": db_path,
                "table_name": "users",
                "table_names": ["orders", "users"],
                "gold_table_count": 1,
                "question": "Count users",
                "gold_sql": "SELECT COUNT(*) FROM users",
                "order_sensitive": False,
                "unanswerable": False,
                "expected_chart_hint": None,
                "glossary": [],
            },
            {
                "id": "bird_m",
                "category": "bird_moderate",
                "difficulty": "moderate",
                "db_id": "shop",
                "db_path": db_path,
                "table_name": "orders",
                "table_names": ["orders", "users"],
                "gold_table_count": 2,
                "question": "Total by city",
                "gold_sql": "SELECT u.city, SUM(o.amount) FROM orders o JOIN users u ON o.user_id = u.user_id GROUP BY u.city",
                "order_sensitive": False,
                "unanswerable": False,
                "expected_chart_hint": None,
                "glossary": [{"term": "hint", "definition": "city from users", "sql_expr": ""}],
            },
        ]

        def factory(mode: str, glossary_text: str) -> QueryEngine:
            eng = QueryEngine(
                db_path=db_path,
                table_names=["orders", "users"],
                enable_cache=False,
                enable_log=False,
                enable_profile=(mode == "enhanced"),
                enable_sql_guard=(mode == "enhanced"),
                enable_empty_probe=(mode == "enhanced"),
                enable_fanout_guard=(mode == "enhanced"),
                glossary_text=glossary_text or None,
            )

            class ScriptedBirdLLM(FakeLLM):
                def generate_sql(self, question, schema_text, glossary_text=None):
                    if "Count" in question:
                        return "SELECT COUNT(*) FROM users"
                    if mode == "baseline":
                        return "SELECT city, SUM(amount) FROM orders GROUP BY city"
                    return "SELECT u.city, SUM(o.amount) FROM orders o JOIN users u ON o.user_id = u.user_id GROUP BY u.city"

            eng.llm = ScriptedBirdLLM()
            return eng

        base = run_mode("baseline", cases, engine_factory=factory, scoring="bird_ex")
        enh = run_mode("enhanced", cases, engine_factory=factory, scoring="bird_ex")
        comp = compare_reports(base, enh)
        assert base["passed"] == 1
        assert enh["passed"] == 2
        assert enh["by_difficulty"]["moderate"]["passed"] == 1
        assert enh["by_table_scope"]["multi_table"]["passed"] == 1
        summary = format_summary_table(comp)
        assert "scoring=bird_ex" in summary
        assert "按难度对比" in summary
        assert "单表 vs 多表 JOIN 对比" in summary
