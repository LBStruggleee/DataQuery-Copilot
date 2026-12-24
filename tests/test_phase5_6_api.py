"""Phase 5-6 v1 API 集成测试：examples / trace / glossary 扩展 / dashboards / reports。"""

import sqlite3

import pandas as pd

from api.datasets import (
    create_example,
    init_dataset_tables,
    list_examples,
    register_upload,
    replace_glossary,
)
from api.models import GlossaryItem, GlossaryItemInput, QueryDataV1
from api.services import DataQueryService
from src.dashboard_store import init_dashboard_tables
from src.data_loader import DataLoader
from src.report_engine import init_report_tables


def _seed_orders_table(db_path: str) -> None:
    df = pd.DataFrame(
        {
            "order_id": [1, 2, 3, 4],
            "category": ["电子产品", "食品饮料", "电子产品", "图书文具"],
            "amount": [1000.0, 200.0, 500.0, 80.0],
            "order_date": ["2026-06-01", "2026-06-02", "2026-06-03", "2026-06-04"],
        }
    )
    conn = sqlite3.connect(db_path)
    try:
        df.to_sql("orders", conn, if_exists="replace", index=False)
        conn.commit()
    finally:
        conn.close()


def test_system_tables_excluded_from_list_user_tables(tmp_path):
    db = str(tmp_path / "sys.db")
    init_dataset_tables(db)
    init_dashboard_tables(db)
    init_report_tables(db)
    _seed_orders_table(db)

    with DataLoader(db) as loader:
        tables = loader.list_user_tables()

    assert tables == ["orders"]


def test_lifespan_initializes_phase6_tables_and_cors_delete(api_test_client):
    with api_test_client() as client:
        conn = sqlite3.connect(client.db)
        try:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
        finally:
            conn.close()
        assert {"verified_examples", "dashboards", "dashboard_widgets", "reports"} <= tables

        preflight = client.options(
            "/api/v1/examples/abc",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "DELETE",
            },
        )
        assert preflight.status_code == 200
        assert "DELETE" in preflight.headers.get("access-control-allow-methods", "")


def test_model_backward_compatibility_for_trace_and_glossary():
    data = QueryDataV1(
        question="q",
        sql="SELECT 1",
        columns=["a"],
        rows=[{"a": 1}],
        row_count=1,
        page=1,
        page_size=10,
        total_pages=1,
        truncated=False,
        chart_hint="table",
        execution_time=0.01,
        valid=True,
        retries=0,
        from_cache=False,
    )
    assert data.trace is None

    g_in = GlossaryItemInput(term="GMV", definition="成交总额")
    assert g_in.status == "published"
    assert g_in.synonyms == ""
    assert g_in.rule_type == "metric"

    g_out = GlossaryItem(
        id="g1",
        dataset_id="orders",
        term="有效订单",
        definition="已完成订单",
        sql_expr="status = '已完成'",
        updated_at="2026-12-20T00:00:00",
    )
    assert g_out.status == "published"
    assert g_out.synonyms == ""
    assert g_out.rule_type == "metric"


def test_glossary_api_preserves_new_fields_and_filters_draft(api_test_client):
    with api_test_client() as client:
        resp = client.put(
            "/api/v1/datasets/orders/glossary",
            json={
                "items": [
                    {
                        "term": "有效订单",
                        "definition": "已完成订单",
                        "sql_expr": "amount > 0",
                        "status": "published",
                        "synonyms": "成交单, 完结单",
                        "rule_type": "filter_rule",
                    },
                    {
                        "term": "草稿口径",
                        "definition": "尚未确认",
                        "status": "draft",
                    },
                ]
            },
        )
        assert resp.status_code == 200, resp.text
        items = {it["term"]: it for it in resp.json()["data"]}
        assert items["有效订单"]["status"] == "published"
        assert items["有效订单"]["synonyms"] == "成交单, 完结单"
        assert items["有效订单"]["rule_type"] == "filter_rule"
        assert items["草稿口径"]["status"] == "draft"
        assert items["草稿口径"]["rule_type"] == "metric"

        get_resp = client.get("/api/v1/datasets/orders/glossary")
        assert get_resp.status_code == 200
        assert len(get_resp.json()["data"]) == 2


def test_query_page_wires_examples_glossary_trace_and_increments_use_count(
    tmp_path, monkeypatch
):
    import api.services as services_module

    db = str(tmp_path / "wired.db")
    _seed_orders_table(db)
    replace_glossary(
        db,
        "orders",
        [
            {"term": "GMV", "definition": "订单金额总和", "sql_expr": "SUM(amount)", "status": "published"},
            {"term": "未发布指标", "definition": "草稿", "status": "draft"},
        ],
    )
    ex = create_example(
        db,
        question="各品类 GMV 汇总",
        sql_text="SELECT category, SUM(amount) AS gmv FROM orders GROUP BY category",
        dataset_ids=["orders"],
        status="published",
    )

    captured_kwargs: dict = {}

    class FakeEngine:
        def __init__(self, **kwargs):
            captured_kwargs.update(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def ask(self, question, clean_result=True, max_retries=2):
            return {
                "question": question,
                "sql": "SELECT category, SUM(amount) AS gmv FROM orders GROUP BY category",
                "data": pd.DataFrame({"category": ["电子产品"], "gmv": [1500.0]}),
                "row_count": 1,
                "execution_time": 0.02,
                "valid": True,
                "error": None,
                "error_code": None,
                "retries": 0,
                "from_cache": False,
                "tables_used": ["orders"],
                "fanout_warning": None,
                "trace": {
                    "matched_glossary": captured_kwargs.get("matched_glossary", []),
                    "matched_examples": captured_kwargs.get("matched_examples", []),
                    "guard_events": [],
                    "probe_events": [],
                    "fanout_events": [],
                    "stage_timings_ms": {"schema": 1.0, "llm": 2.0, "guard": 0.5, "execute": 0.5, "probe": 0.0},
                },
            }

    monkeypatch.setattr(services_module, "QueryEngine", FakeEngine)
    service = DataQueryService(db)

    monkeypatch.setenv("DQC_EXAMPLES_ENABLED", "1")
    res = service.query_page("各品类 GMV 汇总", True, 2, 1, 10, table_name="orders")
    assert res["trace"] is not None
    assert len(res["trace"]["matched_examples"]) == 1
    assert [g["term"] for g in res["trace"]["matched_glossary"]] == ["GMV"]
    assert "SUM(amount)" in captured_kwargs["examples_text"]
    assert list_examples(db)[0]["id"] == ex["id"]
    assert list_examples(db)[0]["use_count"] == 1

    # DQC_EXAMPLES_ENABLED=0 时不注入样例、不递增 use_count
    captured_kwargs.clear()
    monkeypatch.setenv("DQC_EXAMPLES_ENABLED", "0")
    res_off = service.query_page("各品类 GMV 汇总", True, 2, 1, 10, table_name="orders")
    assert captured_kwargs["enable_examples"] is False
    assert "examples_text" not in captured_kwargs
    assert res_off["trace"]["matched_examples"] == []
    assert list_examples(db)[0]["use_count"] == 1


def test_examples_api_crud_and_sql_guard(api_test_client):
    with api_test_client() as client:
        # 拒绝非只读 SQL
        bad = client.post(
            "/api/v1/examples",
            json={
                "question": "删表测试",
                "sql_text": "DROP TABLE orders",
                "dataset_ids": ["orders"],
            },
        )
        assert bad.status_code == 422
        assert bad.json()["code"] == "SQL_REJECTED"

        # 创建 published 与 draft
        c1 = client.post(
            "/api/v1/examples",
            json={
                "question": "各品类销售额",
                "sql_text": "SELECT category, SUM(amount) FROM orders GROUP BY category",
                "dataset_ids": ["orders"],
                "status": "published",
            },
        )
        assert c1.status_code == 200, c1.text
        ex_id = c1.json()["data"]["id"]

        c2 = client.post(
            "/api/v1/examples",
            json={
                "question": "草稿查询",
                "sql_text": "SELECT COUNT(*) FROM other_tbl",
                "dataset_ids": ["ds_other"],
                "status": "draft",
            },
        )
        assert c2.status_code == 200

        filtered = client.get("/api/v1/examples?datasets=orders&status=published")
        assert filtered.status_code == 200
        assert [it["id"] for it in filtered.json()["data"]] == [ex_id]

        deleted = client.delete(f"/api/v1/examples/{ex_id}")
        assert deleted.status_code == 200
        assert deleted.json()["data"] == {"deleted": True, "id": ex_id}

        deleted_again = client.delete(f"/api/v1/examples/{ex_id}")
        assert deleted_again.status_code == 200
        assert deleted_again.json()["data"] == {"deleted": False, "id": ex_id}


def test_dashboards_api_crud_guard_and_zero_llm_refresh(api_test_client):
    with api_test_client(key_kwargs={"daily_quota": 1}) as client:
        _seed_orders_table(client.db)
        uploaded = register_upload(
            client.db,
            "sales.csv",
            b"region,rev\nEast,100\nWest,200\n",
        )

        # 不存在的看板 -> 404
        missing = client.get("/api/v1/dashboards/dash_missing")
        assert missing.status_code == 404
        assert missing.json()["code"] == "TABLE_NOT_FOUND"

        created = client.post(
            "/api/v1/dashboards",
            json={"name": "经营概览", "description": "核心 KPI"},
        )
        assert created.status_code == 200, created.text
        dash_id = created.json()["data"]["id"]
        assert created.json()["data"]["widget_count"] == 0

        # 非只读 SQL -> 422 SQL_REJECTED
        bad_w = client.post(
            f"/api/v1/dashboards/{dash_id}/widgets",
            json={
                "title": "恶意组件",
                "question": "删除",
                "sql_text": "DELETE FROM orders",
                "dataset_ids": ["orders"],
            },
        )
        assert bad_w.status_code == 422
        assert bad_w.json()["code"] == "SQL_REJECTED"

        # 未知 dataset -> 404 TABLE_NOT_FOUND
        bad_ds = client.post(
            f"/api/v1/dashboards/{dash_id}/widgets",
            json={
                "title": "未知数据集",
                "question": "q",
                "sql_text": "SELECT 1",
                "dataset_ids": ["missing_ds"],
            },
        )
        assert bad_ds.status_code == 404
        assert bad_ds.json()["code"] == "TABLE_NOT_FOUND"

        # 合法添加组件（含上传数据集解析表名）
        w1 = client.post(
            f"/api/v1/dashboards/{dash_id}/widgets",
            json={
                "title": "品类金额",
                "question": "各品类总金额",
                "sql_text": "SELECT category, SUM(amount) AS total FROM orders GROUP BY category ORDER BY total DESC",
                "dataset_ids": ["orders"],
                "chart_hint": "bar",
            },
        )
        assert w1.status_code == 200, w1.text
        w1_id = w1.json()["data"]["id"]

        w2 = client.post(
            f"/api/v1/dashboards/{dash_id}/widgets",
            json={
                "title": "区域营收",
                "question": "按区域汇总",
                "sql_text": f'SELECT region, rev FROM "{uploaded["table_name"]}" ORDER BY rev DESC',
                "dataset_ids": [uploaded["id"]],
            },
        )
        assert w2.status_code == 200, w2.text
        assert w2.json()["data"]["table_names"] == [uploaded["table_name"]]

        # 刷新不消耗配额（daily_quota=1，连续刷新 2 次仍均成功）
        r1 = client.post(f"/api/v1/dashboards/{dash_id}/refresh")
        r2 = client.post(f"/api/v1/dashboards/{dash_id}/refresh")
        assert r1.status_code == 200, r1.text
        assert r2.status_code == 200, r2.text
        refreshed = r1.json()["data"]
        assert refreshed["dashboard_id"] == dash_id
        assert len(refreshed["widgets"]) == 2
        assert refreshed["widgets"][0]["error"] is None
        assert refreshed["widgets"][0]["row_count"] == 3
        assert refreshed["widgets"][1]["error"] is None
        assert refreshed["widgets"][1]["row_count"] == 2

        listed = client.get("/api/v1/dashboards")
        assert listed.status_code == 200
        assert listed.json()["data"][0]["widget_count"] == 2

        del_w = client.delete(f"/api/v1/dashboards/{dash_id}/widgets/{w1_id}")
        assert del_w.status_code == 200
        assert del_w.json()["data"] == {"deleted": True, "id": w1_id}

        del_d = client.delete(f"/api/v1/dashboards/{dash_id}")
        assert del_d.status_code == 200
        assert del_d.json()["data"] == {"deleted": True, "id": dash_id}
        assert client.get(f"/api/v1/dashboards/{dash_id}").status_code == 404


def test_reports_api_plan_create_list_get_markdown_and_quota(
    api_test_client, monkeypatch
):
    import api.services as services_module

    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)

    class FakeReportEngine:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def ask(self, question):
            return {
                "question": question,
                "sql": "SELECT category, SUM(amount) AS total FROM orders GROUP BY category",
                "data": pd.DataFrame(
                    {"category": ["电子产品", "食品饮料"], "total": [1500.0, 200.0]}
                ),
                "row_count": 2,
                "execution_time": 0.01,
                "valid": True,
                "error": None,
                "error_code": None,
                "retries": 0,
                "from_cache": False,
                "tables_used": ["orders"],
                "fanout_warning": None,
            }

    monkeypatch.setattr(services_module, "QueryEngine", FakeReportEngine)

    with api_test_client(key_kwargs={"daily_quota": 2}) as client:
        from api.main import get_query_service

        real_service = DataQueryService(client.db)
        client.app.dependency_overrides[get_query_service] = lambda: real_service
        _seed_orders_table(client.db)

        plan_resp = client.post(
            "/api/v1/reports/plan",
            json={"question": "分析各品类销售情况", "datasets": ["orders"]},
        )
        assert plan_resp.status_code == 200, plan_resp.text
        plan_data = plan_resp.json()["data"]
        assert plan_data["question"] == "分析各品类销售情况"
        assert len(plan_data["sub_questions"]) >= 1
        assert plan_data["plan_mode"] in ("llm", "fallback")

        create_resp = client.post(
            "/api/v1/reports",
            json={"question": "分析各品类销售情况", "title": "品类分析报告", "datasets": ["orders"]},
        )
        assert create_resp.status_code == 200, create_resp.text
        doc = create_resp.json()["data"]
        report_id = doc["report_id"]
        assert doc["title"] == "品类分析报告"
        assert doc["generation_mode"] in ("llm", "fallback")
        assert doc["evidence_check"]["verified"] is True
        assert len(doc["artifacts"]) >= 1
        assert len(doc["sections"]) >= 1

        # 配额已耗尽（daily_quota=2：plan 1 + create 1）
        over = client.post(
            "/api/v1/reports/plan",
            json={"question": "再次规划", "datasets": ["orders"]},
        )
        assert over.status_code == 429
        assert over.json()["code"] == "RATE_LIMITED"

        listed = client.get("/api/v1/reports")
        assert listed.status_code == 200
        assert listed.json()["data"][0]["id"] == report_id

        detail = client.get(f"/api/v1/reports/{report_id}")
        assert detail.status_code == 200
        assert detail.json()["data"]["report_id"] == report_id

        md = client.get(f"/api/v1/reports/{report_id}/markdown")
        assert md.status_code == 200
        assert md.json()["data"]["report_id"] == report_id
        assert "# 品类分析报告" in md.json()["data"]["markdown"]

        missing = client.get("/api/v1/reports/rpt_missing")
        assert missing.status_code == 404
        assert missing.json()["code"] == "TABLE_NOT_FOUND"
        assert client.get("/api/v1/reports/rpt_missing/markdown").status_code == 404


def test_phase5_6_routes_require_api_key(api_test_client):
    import api.auth as auth_module

    with api_test_client(with_header=False) as client:
        for method, path, body in [
            ("GET", "/api/v1/examples", None),
            ("POST", "/api/v1/examples", {"question": "q", "sql_text": "SELECT 1", "dataset_ids": ["orders"]}),
            ("DELETE", "/api/v1/examples/x", None),
            ("GET", "/api/v1/dashboards", None),
            ("POST", "/api/v1/dashboards", {"name": "d"}),
            ("GET", "/api/v1/dashboards/x", None),
            ("DELETE", "/api/v1/dashboards/x", None),
            ("POST", "/api/v1/dashboards/x/widgets", {"title": "t", "question": "q", "sql_text": "SELECT 1", "dataset_ids": ["orders"]}),
            ("DELETE", "/api/v1/dashboards/x/widgets/w", None),
            ("POST", "/api/v1/dashboards/x/refresh", None),
            ("POST", "/api/v1/reports/plan", {"question": "q"}),
            ("POST", "/api/v1/reports", {"question": "q"}),
            ("GET", "/api/v1/reports", None),
            ("GET", "/api/v1/reports/x", None),
            ("GET", "/api/v1/reports/x/markdown", None),
        ]:
            # 清空认证失败限流桶，避免超过单 IP 10 次/窗口触发 429
            auth_module._auth_failures.clear()
            resp = client.request(method, path, json=body)
            assert resp.status_code == 401, f"{method} {path} returned {resp.status_code}"
